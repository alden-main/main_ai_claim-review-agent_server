"""의·치과 수가 게시물과 첨부의 관측 이력을 남기는 보고 전용 작업."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from .hira_board import FEEDS, FILE_LIMIT, PAGE_LIMIT, feed_posts, fetch, post_address, read_post
from .store import save_raw

SCHEMA = """
CREATE TABLE IF NOT EXISTS hira_targets (
    post_id TEXT PRIMARY KEY, url TEXT NOT NULL, last_discovered TEXT NOT NULL,
    post_sha256 TEXT, attachments TEXT
);
CREATE TABLE IF NOT EXISTS hira_runs (
    id TEXT PRIMARY KEY, report TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hira_attachment_hashes (
    post_id TEXT NOT NULL, url TEXT NOT NULL, sha256 TEXT NOT NULL,
    PRIMARY KEY (post_id, url)
);
"""


def _file_format(data: bytes) -> str:
    if data.startswith(b"%PDF-") and b"%%EOF" in data[-2048:]:
        return "pdf"
    if data.startswith(bytes.fromhex("d0cf11e0a1b11ae1")) and len(data) >= 512:
        return "ole"
    if data.startswith(b"PK"):
        try:
            with ZipFile(BytesIO(data)) as archive:
                names = set(archive.namelist())
                if {"[Content_Types].xml", "xl/workbook.xml"} <= names:
                    return "xlsx"
                if "Contents/content.hpf" in names:
                    return "hwpx"
                if names:
                    return "zip"
        except BadZipFile:
            pass
    raise ValueError("첨부 응답이 지원하는 파일 형식으로 확인되지 않습니다")


def _ordered(attachments: list[dict]) -> list[tuple[str, str]]:
    return sorted((item["name"], item["sha256"]) for item in attachments)


def _observe_post(root: Path, target: sqlite3.Row) -> tuple[dict, str | None, str | None]:
    url = target["url"]
    result = {"post_id": target["post_id"], "url": url, "changes": [], "attachments": [], "errors": []}
    try:
        data = fetch(url, PAGE_LIMIT)
        raw_sha, html_path = save_raw(root, data)
        result.update(html_sha256=raw_sha, html_path=str(html_path))
        post = read_post(data, url)
        snapshot = json.dumps({"title": post["title"], "body": post["body"]}, ensure_ascii=False).encode()
        post_sha, post_path = save_raw(root, snapshot)
    except (OSError, ValueError) as exc:
        result["errors"].append({"stage": "post", "reason": str(exc)})
        return result, None, None

    old_post_sha = target["post_sha256"]
    result.update(title=post["title"], post_sha256=post_sha, previous_post_sha256=old_post_sha,
                  post_path=str(post_path))
    if old_post_sha is None:
        result["changes"].append("NEW_POST")
    elif old_post_sha != post_sha:
        result["changes"].append("POST_CHANGED")

    result["errors"].extend({"stage": "attachment_link", **error} for error in post["attachment_errors"])
    if not post["attachments"] and not post["attachment_errors"]:
        result["errors"].append({"stage": "attachment_link", "reason": "첨부 표시를 확인할 수 없습니다"})

    for name, download_url in post["attachments"]:
        try:
            content = fetch(download_url, FILE_LIMIT, referer=url, timeout=60)
            kind = _file_format(content)
            sha, path = save_raw(root, content)
            result["attachments"].append({
                "name": name, "url": download_url, "sha256": sha, "path": str(path),
                "size": len(content), "format": kind,
            })
        except (OSError, ValueError) as exc:
            result["errors"].append({"stage": "attachment_download", "name": name,
                                     "url": download_url, "reason": str(exc)})

    old_attachments = json.loads(target["attachments"]) if target["attachments"] is not None else None
    result["previous_attachments"] = old_attachments
    if result["errors"]:
        return result, post_sha, None
    if old_attachments is None:
        result["changes"].append("ATTACHMENTS_FIRST_OBSERVED")
    elif _ordered(old_attachments) != _ordered(result["attachments"]):
        result["changes"].append("ATTACHMENTS_CHANGED")
    return result, post_sha, json.dumps(result["attachments"], ensure_ascii=False)


def _discover(report: dict, root: Path, since: datetime) -> dict[str, str]:
    discovered = {}
    for url in FEEDS:
        observation = {"url": url}
        report["feeds"].append(observation)
        try:
            data = fetch(url, PAGE_LIMIT)
            digest, path = save_raw(root, data)
            observation.update(sha256=digest, path=str(path))
            count, posts = feed_posts(data, since=since)
            observation.update(status="COMPLETED", items=count, candidates=len(posts))
            discovered.update(posts)
        except (OSError, ValueError) as exc:
            observation.update(status="FAILED", reason=str(exc))
    return discovered


def _record_attachment_hashes(conn: sqlite3.Connection, result: dict) -> None:
    """성공한 개별 첨부는 다른 첨부가 실패해도 비교 기준을 갱신한다."""
    changes = []
    for item in result["attachments"]:
        key = (result["post_id"], item["url"])
        previous = conn.execute(
            "SELECT sha256 FROM hira_attachment_hashes WHERE post_id=? AND url=?", key,
        ).fetchone()
        if previous is not None and previous["sha256"] != item["sha256"]:
            changes.append({"name": item["name"], "url": item["url"],
                            "previous_sha256": previous["sha256"], "sha256": item["sha256"]})
        conn.execute(
            """INSERT INTO hira_attachment_hashes VALUES (?, ?, ?)
               ON CONFLICT (post_id, url) DO UPDATE SET sha256=excluded.sha256""",
            (*key, item["sha256"]),
        )
    result["attachment_content_changes"] = changes
    if changes and result["errors"]:
        result["changes"].append("ATTACHMENT_CONTENT_CHANGED")


def watch_hira_fees(
    root: Path, *, post_urls: list[str] | None = None, recheck_days: int = 30,
    known_posts_only: bool = False,
) -> dict:
    """한 번 조회하고 최근 게시물을 재확인해 결과를 JSON과 로컬 DB에 남긴다."""
    if not 1 <= recheck_days <= 365:
        raise ValueError("recheck_days는 1~365여야 합니다")
    explicit_posts = dict(post_address(url) for url in post_urls or ())
    if known_posts_only and not explicit_posts:
        raise ValueError("--known-posts-only에는 --post-url이 필요합니다")

    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    started = datetime.now(UTC)
    started_at = started.isoformat()
    since = started - timedelta(days=recheck_days)
    cutoff = since.isoformat()
    report = {
        "id": uuid4().hex, "source": "SRC-02", "started_at": started_at,
        "discovery": "explicit_posts" if known_posts_only else "rss",
        "completeness": "unverified", "recheck_days": recheck_days, "recheck_since": cutoff,
        "feeds": [], "posts": [],
    }
    with closing(sqlite3.connect(root / "hira-fee-watch.sqlite3", timeout=0)) as conn:
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript(SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise OSError("같은 저장소에서 다른 수가 게시판 수집이 실행 중입니다") from None
            raise
        with conn:
            discovered = {} if known_posts_only else _discover(report, root, since)
            discovered.update(explicit_posts)
            conn.executemany(
                """INSERT INTO hira_targets (post_id, url, last_discovered) VALUES (?, ?, ?)
                   ON CONFLICT (post_id) DO UPDATE SET url=excluded.url, last_discovered=excluded.last_discovered""",
                ((key, url, started_at) for key, url in discovered.items()),
            )
            targets = conn.execute(
                "SELECT * FROM hira_targets WHERE last_discovered >= ? ORDER BY post_id", (cutoff,)
            ).fetchall()
            for target in targets:
                if known_posts_only and target["post_id"] not in explicit_posts:
                    continue
                result, post_sha, attachments = _observe_post(root, target)
                _record_attachment_hashes(conn, result)
                report["posts"].append(result)
                conn.execute(
                    """UPDATE hira_targets SET post_sha256=COALESCE(?, post_sha256),
                       attachments=COALESCE(?, attachments) WHERE post_id=?""",
                    (post_sha, attachments, target["post_id"]),
                )
            checked = sum(not item["errors"] for item in report["posts"])
            posts_read = sum("post_sha256" in item for item in report["posts"])
            errors = sum(feed["status"] == "FAILED" for feed in report["feeds"]) + len(report["posts"]) - checked
            successes = posts_read + sum(feed["status"] == "COMPLETED" for feed in report["feeds"])
            report.update(
                status=("PARTIAL_SUCCESS" if successes else "FAILED") if errors else "COMPLETED",
                finished_at=datetime.now(UTC).isoformat(), discovered_posts=len(discovered),
                posts_read=posts_read, checked_posts=checked, posts_with_errors=len(report["posts"]) - checked,
                changed_posts=sum(bool(item["changes"]) for item in report["posts"]),
            )
            conn.execute("INSERT INTO hira_runs VALUES (?, ?)", (report["id"], json.dumps(report, ensure_ascii=False)))
    return report
