"""심평원 공개 RSS, 게시물 본문 및 직접 다운로드 링크를 읽는다."""

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree

ORIGIN = "https://www.hira.or.kr"
NOTICE_FEED = ORIGIN + "/cms/inform/01/notice.xml"
ACT_FEED = ORIGIN + "/cms/policy/03/01/01/01/act_notice.xml"
FEEDS = (NOTICE_FEED, ACT_FEED)
NOTICE_BOARD = "HIRAA020002000100"
ACT_BOARD = "HIRAA030069000400"
PAGE_LIMIT = 4 * 1024 * 1024
FILE_LIMIT = 64 * 1024 * 1024
KST = timezone(timedelta(hours=9))
DOWNLOAD_PARAMS = ("apndNo", "apndBrdBltNo", "apndBrdTyNo", "apndBltNo")
DOWNLOAD_HANDLER = re.compile(
    r"""downLoadBbs\(\s*'([0-9]+)'\s*,\s*'([0-9]+)'\s*,\s*'([0-9]+)'\s*,\s*'([0-9]+)'\s*\)\s*;?"""
)


def hira_url(value: str, base: str = ORIGIN) -> str:
    parsed = urlsplit(urljoin(base, value.strip()))
    if parsed.scheme not in {"http", "https"} or parsed.netloc.lower() != "www.hira.or.kr":
        raise ValueError("공개 심평원 HTTPS 주소만 지원합니다")
    return urlunsplit(("https", "www.hira.or.kr", parsed.path, parsed.query, ""))


class _HiraRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = hira_url(newurl, req.full_url)
        return super().redirect_request(req, fp, code, msg, headers, url)


def fetch(url: str, limit: int, *, referer: str | None = None, timeout: int = 10) -> bytes:
    """정상 전체 응답만 읽으며 외부 사이트 리디렉션과 초과 응답을 거절한다."""
    headers = {"User-Agent": "ClaimReview-HIRA-Monitor/0.1"}
    if referer:
        headers["Referer"] = hira_url(referer)
    try:
        request = Request(hira_url(url), headers=headers)
        with build_opener(_HiraRedirect()).open(request, timeout=timeout) as response:
            length = response.headers.get("Content-Length")
            if response.status != 200 or response.headers.get("Content-Range"):
                raise ValueError("HTTP 200 전체 응답이 필요합니다")
            if length is not None and int(length) > limit:
                raise ValueError("응답 크기 제한을 초과했습니다")
            data = response.read(limit + 1)
            if not data or len(data) > limit or (length is not None and int(length) != len(data)):
                raise ValueError("응답이 비어 있거나 불완전하거나 크기 제한을 초과했습니다")
            return data
    except HTTPError as exc:
        raise OSError(f"HTTP {exc.code}") from None
    except URLError as exc:
        raise OSError(f"연결 실패 ({exc.reason})") from None
    except HTTPException as exc:
        raise OSError("HTTP 응답을 끝까지 읽지 못했습니다") from exc


def post_address(value: str) -> tuple[str, str]:
    """추적 키와 쿼리 순서·검색 화면 파라미터를 제거한 상세 URL을 반환한다."""
    parsed = urlsplit(hira_url(value))
    query = parse_qs(parsed.query)
    board, section, number = [query.get(key, [""])[0] for key in ("pgmid", "brdScnBltNo", "brdBltNo")]
    paths = {
        NOTICE_BOARD: {"/bbsDummy.do", "/bbsDummyKR.do"},
        ACT_BOARD: {"/rc/drug/insuadtcrtr/bbsView.do", "/rc/insu/insuadtcrtr/bbsView.do"},
    }
    if parsed.path not in paths.get(board, set()) or not re.fullmatch(r"[0-9]+", number):
        raise ValueError("지원하는 수가 공지 상세 주소가 아닙니다")
    section = section or "4"
    if not re.fullmatch(r"[0-9]+", section):
        raise ValueError("게시물 분류 번호가 올바르지 않습니다")
    params = urlencode({"brdBltNo": number, "brdScnBltNo": section, "pgmid": board})
    return f"{board}/{section}/{number}", f"{ORIGIN}{parsed.path}?{params}"


def _compact(value: str) -> str:
    return re.sub(r"[\s·ㆍ・.]", "", unicodedata.normalize("NFKC", value))


def fee_title(value: str) -> bool:
    title = _compact(value)
    return "수가반영내역" in title or ("의치과" in title and "수가파일" in title)


def feed_posts(data: bytes, *, since: datetime | None = None) -> tuple[int, dict[str, str]]:
    """RSS 항목 수와 대상 게시물 주소를 반환한다."""
    if b"\x00" in data or re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b", data, re.I):
        raise ValueError("외부 선언이 포함된 RSS는 지원하지 않습니다")
    try:
        root = ElementTree.fromstring(data)
    except (ElementTree.ParseError, LookupError, ValueError) as exc:
        raise ValueError("RSS XML을 읽지 못했습니다") from exc
    channel = root.find("channel")
    if root.tag != "rss" or channel is None or not channel.findtext("title", "").strip():
        raise ValueError("예상한 RSS 채널 구조가 아닙니다")
    items = channel.findall("item")
    if not items:
        raise ValueError("RSS에 게시물이 없어 조회 범위를 확인할 수 없습니다")
    posts = {}
    for item in items:
        title = item.findtext("title", "").strip()
        link = item.findtext("link", "").strip()
        if not title or not link:
            raise ValueError("RSS 항목의 제목 또는 주소를 확인할 수 없습니다")
        if not fee_title(title):
            continue
        published = item.findtext("pubDate", "").strip()
        if since is not None and published:
            try:
                date = datetime.strptime(published, "%Y%m%d %H:%M:%S").replace(tzinfo=KST)
            except ValueError as exc:
                raise ValueError("수가 공지의 RSS 게시일 형식을 확인할 수 없습니다") from exc
            if date < since:
                continue
        key, url = post_address(link)
        posts[key] = url
    return len(items), posts


@dataclass
class _Element:
    tag: str
    attrs: dict[str, str | None] = field(default_factory=dict)
    children: list["_Element | str"] = field(default_factory=list)

    def elements(self):
        yield self
        for child in self.children:
            if isinstance(child, _Element):
                yield from child.elements()

    def text(self) -> str:
        if self.tag in {"script", "style", "noscript", "svg", "button"}:
            return ""
        parts = [child.text() if isinstance(child, _Element) else child for child in self.children]
        separator = " " if self.tag in {"a", "div", "p", "ul", "li", "dt", "dd", "tr", "td", "br", "section"} else ""
        return separator + "".join(parts) + separator


class _DetailHTML(HTMLParser):
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.stack = [_Element("document")]

    def handle_starttag(self, tag, attrs):
        if len(self.stack) > 128:
            raise ValueError("게시물 HTML 중첩 한도를 초과했습니다")
        node = _Element(tag, dict(attrs))
        self.stack[-1].children.append(node)
        if tag not in self.VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1].children.append(_Element(tag, dict(attrs)))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def _plain(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", value).split())


def _has_class(element: _Element, name: str) -> bool:
    return name in (element.attrs.get("class") or "").split()


def _download_url(link: _Element, post_url: str) -> str:
    handler = DOWNLOAD_HANDLER.fullmatch((link.attrs.get("onclick") or "").strip())
    if handler:
        post_number = parse_qs(urlsplit(post_url).query)["brdBltNo"][0]
        if handler[2] != post_number:
            raise ValueError("첨부와 게시물 번호가 일치하지 않습니다")
        return ORIGIN + "/bbs/bbsCDownLoad.do?" + urlencode(list(zip(DOWNLOAD_PARAMS, handler.groups())))
    href = (link.attrs.get("href") or "").strip()
    if not href or href.startswith("#"):
        raise ValueError("지원하는 첨부 다운로드 주소가 없습니다")
    return hira_url(href, post_url)


def read_post(data: bytes, url: str) -> dict:
    """공지사항·보험인정기준의 상세 영역과 공개 첨부 버튼을 읽는다."""
    try:
        html = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        html = data.decode("cp949")
    parser = _DetailHTML()
    parser.feed(html)
    parser.close()
    board = next((item for item in parser.stack[0].elements() if _has_class(item, "viewCont")), None)
    if board is None:
        raise ValueError("게시물 상세 영역을 확인할 수 없습니다")
    blocks = [item for item in board.children if isinstance(item, _Element)]
    title = next((_plain(item.text()) for item in blocks if _has_class(item, "title")), "")
    if not fee_title(title):
        raise ValueError("수가 공지 상세 제목을 확인할 수 없습니다")
    body = next((_plain(item.text()) for item in blocks if _has_class(item, "view")), "")
    if not body:
        raise ValueError("게시물 본문 영역을 확인할 수 없습니다")

    attachments = []
    attachment_errors = []
    for box in (item for item in blocks if _has_class(item, "fileBox")):
        for row in (item for item in box.elements() if item.tag == "li"):
            for link in (item for item in row.elements() if _has_class(item, "btn_file")):
                name = _plain("".join(
                    child if isinstance(child, str) else child.text()
                    for child in row.children
                    if isinstance(child, str) or (child is not link and not _has_class(child, "obj-sr-only"))
                )) or _plain(link.attrs.get("download") or link.text())
                try:
                    download = _download_url(link, url)
                except ValueError as exc:
                    attachment_errors.append({"name": name, "reason": str(exc)})
                    continue
                if (name, download) not in attachments:
                    attachments.append((name, download))
    return {"title": title, "body": body, "attachments": attachments, "attachment_errors": attachment_errors}
