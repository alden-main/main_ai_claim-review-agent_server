"""공개 수가 게시물의 변경 감지와 실패 후 재시도를 검증한다."""

import io
import json
import sqlite3
import unittest
from contextlib import closing, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.sax.saxutils import escape
from zipfile import ZipFile

from main_ai_claim_review_agent_server.ingestion.cli import main
from main_ai_claim_review_agent_server.ingestion.config import load_config
from main_ai_claim_review_agent_server.ingestion.hira_board import ACT_FEED, NOTICE_FEED, ORIGIN, feed_posts
from main_ai_claim_review_agent_server.ingestion.hira_watch import watch_hira_fees

TITLE = "[행위] 의·치과 수가파일 (전체판 포함)"
POST = ORIGIN + "/bbsDummy.do?brdBltNo=12319&brdScnBltNo=4&pgmid=HIRAA020002000100"
FILE = ORIGIN + "/files/fee.xlsx"


def rss(title, url, published=""):
    return f"""<rss><channel><title>공지사항</title>
        <item><title>{title}</title><link>{escape(url)}</link><pubDate>{published}</pubDate></item>
        </channel></rss>""".encode()


def page(body="2026-11-01 시행", views=10, href="/files/fee.xlsx", onclick=""):
    return f"""<div class="viewCont mt05">
        <div class="title">{TITLE}</div>
        <ul class="writer"><li><span>조회수</span>{views}</li></ul>
        <div class="fileBox"><ul><li><span class="obj-sr-only">xls</span>수가반영내역.xlsx
            <a class="btn_file" href="{href}" onclick="{onclick}">첨부파일 다운로드</a>
        </li></ul></div>
        <div class="view"><p>{body}</p></div>
    </div>""".encode()


def workbook(marker):
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("xl/workbook.xml", f"<workbook>{marker}</workbook>")
    return buffer.getvalue()


class HiraWatchTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.other_feed = rss("의료 기관 이용 안내", POST)
        self.responses = {NOTICE_FEED: rss(TITLE, POST), ACT_FEED: self.other_feed,
                          POST: page(), FILE: workbook(1)}
        self.fetch = self.enterContext(patch(
            "main_ai_claim_review_agent_server.ingestion.hira_watch.fetch", side_effect=self._get,
        ))

    def _get(self, url, limit, *, referer=None, timeout=10):
        data = self.responses[url]
        if isinstance(data, Exception):
            raise data
        return data

    def watch(self):
        return watch_hira_fees(self.root)

    def test_new_post_body_correction_and_same_name_replacement(self):
        first = self.watch()["posts"][0]
        self.assertEqual(first["changes"], ["NEW_POST", "ATTACHMENTS_FIRST_OBSERVED"])
        self.assertEqual((self.root / first["attachments"][0]["path"]).read_bytes(), workbook(1))

        self.responses[NOTICE_FEED] = self.other_feed
        self.responses[POST] = page("2026-11-01 시행", views=22)
        repeated = self.watch()
        self.assertEqual(repeated["discovered_posts"], 0)
        self.assertEqual(repeated["posts"][0]["changes"], [])
        self.assertNotEqual(repeated["posts"][0]["html_sha256"], first["html_sha256"])

        self.responses[POST] = page("2026-11-02 시행", views=23)
        corrected = self.watch()["posts"][0]
        self.assertEqual(corrected["changes"], ["POST_CHANGED"])
        self.assertEqual(corrected["previous_post_sha256"], first["post_sha256"])
        self.assertEqual(
            json.loads((self.root / corrected["post_path"]).read_bytes())["body"], "2026-11-02 시행",
        )

        self.responses[FILE] = workbook(2)
        replaced = self.watch()["posts"][0]
        self.assertEqual(replaced["changes"], ["ATTACHMENTS_CHANGED"])
        self.assertEqual(replaced["attachments"][0]["name"], first["attachments"][0]["name"])
        self.assertNotEqual(replaced["attachments"][0]["sha256"], first["attachments"][0]["sha256"])
        self.assertEqual(replaced["previous_attachments"], first["attachments"])
        self.assertTrue((self.root / first["attachments"][0]["path"]).exists())
        with closing(sqlite3.connect(self.root / "hira-fee-watch.sqlite3")) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM hira_runs").fetchone()[0], 4)

    def test_attachment_failure_preserves_baseline_and_records_body_changes(self):
        original = self.watch()["posts"][0]
        self.responses[POST] = page("정정된 시행일")
        self.responses[FILE] = b"<html>200 error</html>"
        result = self.watch()
        self.assertEqual(result["status"], "PARTIAL_SUCCESS")
        self.assertEqual(result["posts"][0]["changes"], ["POST_CHANGED"])
        self.assertEqual(result["posts"][0]["errors"][0]["stage"], "attachment_download")
        self.responses[FILE] = workbook(2)
        retry = self.watch()["posts"][0]
        self.assertEqual(retry["changes"], ["ATTACHMENTS_CHANGED"])
        self.assertEqual(retry["previous_attachments"], original["attachments"])

    def test_detects_available_attachment_replacement_during_partial_download(self):
        missing = ORIGIN + "/files/full.xlsx"
        self.responses[missing] = TimeoutError("timed out")
        self.responses[POST] = page().replace(b"</ul></div>", b"""
            <li>full.xlsx <a class="btn_file" href="/files/full.xlsx">download</a></li>
            </ul></div>""")
        first = self.watch()["posts"][0]
        self.assertIsNone(first["previous_attachments"])
        self.responses[FILE] = workbook(2)
        changed = self.watch()["posts"][0]
        self.assertEqual(changed["changes"], ["ATTACHMENT_CONTENT_CHANGED"])
        self.assertEqual(changed["attachment_content_changes"][0]["previous_sha256"],
                         first["attachments"][0]["sha256"])
        self.assertIsNone(changed["previous_attachments"])

    def test_rss_failure_is_distinct_from_successful_zero_candidates(self):
        self.responses[NOTICE_FEED] = self.other_feed
        empty = self.watch()
        self.assertEqual((empty["status"], empty["discovered_posts"]), ("COMPLETED", 0))
        self.responses[ACT_FEED] = b"<html>200 error</html>"
        failure = self.watch()
        self.assertEqual(failure["status"], "PARTIAL_SUCCESS")
        self.assertEqual(failure["feeds"][1]["status"], "FAILED")

    def test_overlapping_run_fails_before_fetching(self):
        self.watch()
        self.fetch.reset_mock()
        with closing(sqlite3.connect(self.root / "hira-fee-watch.sqlite3")) as conn:
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(OSError, "다른 수가 게시판 수집"):
                self.watch()
        self.fetch.assert_not_called()

    def test_unknown_detail_and_non_direct_attachments_fail_at_the_right_stage(self):
        self.responses[POST] = f"<h4>{TITLE}</h4><div>오류 페이지</div>".encode()
        result = watch_hira_fees(self.root, post_urls=[POST], known_posts_only=True)
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["posts"][0]["errors"][0]["stage"], "post")

        self.responses[POST] = page(href="javascript:download()")
        result = watch_hira_fees(self.root, post_urls=[POST], known_posts_only=True)
        self.assertEqual(result["status"], "PARTIAL_SUCCESS")
        self.assertEqual(result["posts"][0]["errors"][0]["stage"], "attachment_link")
        self.assertEqual(self.fetch.call_count, 2)

    def test_feed_rejects_matching_external_link(self):
        with self.assertRaises(ValueError):
            feed_posts(rss(TITLE, "https://example.com/notice"))
        with self.assertRaises(ValueError):
            feed_posts(b"<rss><channel><title>feed</title></channel></rss>")

    def test_rss_publication_window_uses_korea_time(self):
        cutoff = datetime(2026, 11, 1, tzinfo=UTC)
        self.assertEqual(feed_posts(rss(TITLE, POST, "20261101 08:59:59"), since=cutoff), (1, {}))
        self.assertEqual(feed_posts(rss(TITLE, POST, "20261101 09:00:00"), since=cutoff), (1, {
            "HIRAA020002000100/4/12319": POST,
        }))

    def test_public_attachment_button_uses_confirmed_hira_endpoint(self):
        self.responses[POST] = page(href="#none", onclick="downLoadBbs('2','12319','2','157');")
        download = ORIGIN + "/bbs/bbsCDownLoad.do?apndNo=2&apndBrdBltNo=12319&apndBrdTyNo=2&apndBltNo=157"
        self.responses[download] = workbook(1)
        result = watch_hira_fees(self.root, post_urls=[POST], known_posts_only=True)
        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(result["posts"][0]["attachments"][0]["name"], "수가반영내역.xlsx")
        self.fetch.assert_called_with(download, 64 * 1024 * 1024, referer=POST, timeout=60)

        self.responses[POST] = page(href="#none", onclick="downLoadBbs('2','999','2','157');")
        result = watch_hira_fees(self.root, post_urls=[POST], known_posts_only=True)
        self.assertEqual(result["posts"][0]["errors"][0]["stage"], "attachment_link")
        self.fetch.assert_called_with(POST, 4 * 1024 * 1024)

    def test_cli_reports_failure_and_returns_nonzero(self):
        self.responses[POST] = TimeoutError("timed out")
        stdout = io.StringIO()
        with redirect_stdout(stdout), self.assertRaises(SystemExit) as failure:
            main(["--store", str(self.root), "hira-fee-watch", "--known-posts-only", "--post-url", POST])
        self.assertEqual(failure.exception.code, 1)
        self.assertEqual(json.loads(stdout.getvalue())["status"], "FAILED")

    def test_config_uses_local_store_and_recheck_days(self):
        config = self.root / "hira.toml"
        config.write_text('[pipeline]\nstore = "watch"\n[[jobs]]\ncommand = "hira-fee-watch"\nrecheck_days = 15\n')
        jobs, _ = load_config(config)
        self.assertEqual(jobs[0].store, self.root.resolve() / "watch")
        self.assertEqual(jobs[0].recheck_days, 15)
