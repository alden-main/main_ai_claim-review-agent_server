"""기존 명령행 인자를 해석하고 수집·조회 작업을 실행한다."""

import argparse
import json
from pathlib import Path

from .fee_xlsx import MAPPING_VERSION, extract_workbook
from .fee_search import normalize_fees, search_fees
from .fee_api import FeeAPIError, fetch_pharmacy_page
from .file_pipeline import pipeline_report, run_fee_files, run_files
from .hira_watch import watch_hira_fees
from .law import LawAPIError, fetch_rule
from .postgres import PostgresStore
from .reference_store import list_reference_review, search_reference_rows

STATUS_COMMANDS = {"collect", "file-fee-ingest", "file-reference-ingest", "hira-fee-watch"}


def build_parser(parser_type: type[argparse.ArgumentParser] = argparse.ArgumentParser) -> argparse.ArgumentParser:
    """수집·조회 작업에 필요한 명령행 인자 정의를 생성한다.

    Args:
        parser_type: 오류 처리 방식을 지정할 ArgumentParser 클래스.
    Returns:
        명령별 입력 규칙이 등록된 파서.
    """
    parser = parser_type(
        description="공식 기준 원본 수집·처리",
        epilog="설정 파일 실행: python -m main_ai_claim_review_agent_server.ingestion --config ingestion.toml",
    )
    parser.add_argument("--store", type=Path, help="원본 및 카탈로그 저장 경로")
    commands = parser.add_subparsers(dest="command", required=True)
    collect = commands.add_parser("collect", help="파일 수집")
    collect.add_argument("--source", required=True)
    collect.add_argument("--scope", required=True)
    collect.add_argument("files", nargs="+", type=Path)
    report = commands.add_parser("report", help="실행 보고")
    report.add_argument("run_id")
    law = commands.add_parser("law-fetch", help="행정규칙 본문 XML 조회")
    law.add_argument("rule_id", help="행정규칙 일련번호")
    law.add_argument("output", type=Path, help="새 XML 파일 경로")
    fee = commands.add_parser("fee-pharmacy-fetch", help="약국수가 한 페이지 조회")
    fee.add_argument("output", type=Path, help="새 XML 파일 경로")
    fee.add_argument("--page", type=int, default=1)
    fee.add_argument("--page-size", type=int, default=10)
    fee.add_argument("--code")
    fee.add_argument("--category")
    fee.add_argument("--name")
    xlsx = commands.add_parser("fee-xlsx-extract", help="시범 수가 XLSX 추출")
    xlsx.add_argument("source", type=Path)
    xlsx.add_argument("output", type=Path, help="새 .jsonl.gz 파일 경로")
    load = commands.add_parser("fee-xlsx-load", help="수가 XLSX 추출 행을 PostgreSQL에 적재")
    load.add_argument("rows", type=Path)
    load.add_argument("report", type=Path)
    normal = commands.add_parser("fee-normalize", help="수가코드·명칭 검색용 정규화")
    normal.add_argument("artifact_sha256", help="원본 파일 SHA-256")
    normal.add_argument("--mapping-version", default=MAPPING_VERSION)
    search = commands.add_parser("fee-search", help="수가코드·명칭 검색")
    terms = search.add_mutually_exclusive_group(required=True)
    terms.add_argument("--code", help="정확히 일치할 수가코드")
    terms.add_argument("--name", help="명칭 포함 검색어")
    search.add_argument("--artifact", help="검색할 원본 SHA-256")
    search.add_argument("--limit", type=int, default=20)
    search.add_argument("--offset", type=int, default=0)
    batch = commands.add_parser("file-fee-ingest", help="수가 XLSX 파일 기반 파이프라인 실행")
    batch.add_argument("input", type=Path, help="수가 XLSX 또는 XLSX가 있는 폴더")
    batch.add_argument("--source", required=True)
    batch.add_argument("--scope", required=True, help="입수 경로와 수집 범위")
    reference = commands.add_parser("file-reference-ingest", help="약제·치료재료 XLSX 파이프라인 실행")
    reference.add_argument("input", type=Path, help="자료 XLSX 또는 XLSX가 있는 폴더")
    reference.add_argument("--kind", choices=("drug", "material"), required=True)
    reference.add_argument("--source", required=True)
    reference.add_argument("--scope", required=True)
    ref_search = commands.add_parser("file-reference-search", help="약제·치료재료 코드·명칭 후보 검색")
    ref_search.add_argument("--kind", choices=("drug", "material"), required=True)
    ref_terms = ref_search.add_mutually_exclusive_group(required=True)
    ref_terms.add_argument("--code")
    ref_terms.add_argument("--name")
    ref_search.add_argument("--artifact")
    ref_search.add_argument("--limit", type=int, default=20)
    ref_search.add_argument("--offset", type=int, default=0)
    ref_review = commands.add_parser("file-reference-review", help="약제·치료재료 검토 대상 행 조회")
    ref_review.add_argument("--kind", choices=("drug", "material"), required=True)
    ref_review.add_argument("--artifact")
    ref_review.add_argument("--limit", type=int, default=20)
    ref_review.add_argument("--offset", type=int, default=0)
    batch_report = commands.add_parser("file-report", help="파일 파이프라인 실행 보고")
    batch_report.add_argument("run_id")
    watch = commands.add_parser("hira-fee-watch", help="심평원 의·치과 수가 공지 변경 보고")
    watch.add_argument("--post-url", action="append", help="추가로 확인할 공개 게시물 URL (반복 가능)")
    watch.add_argument("--recheck-days", type=int, default=30, help="마지막 발견 이후 게시물 재확인 기간")
    watch.add_argument("--known-posts-only", action="store_true", help="지정한 게시물만 확인")
    return parser


def execute_command(args: argparse.Namespace) -> dict:
    """검증된 명령을 실행하고 결과를 반환한다.

    Args:
        args: 명령행 또는 설정 파일에서 구성한 작업 인자.
    Returns:
        실행 결과. 파일 처리 상태는 결과의 status 필드에 담는다.
    """
    if args.command == "fee-xlsx-extract":
        return extract_workbook(args.source, args.output)
    if args.command == "fee-pharmacy-fetch":
        return fetch_pharmacy_page(args.output, page=args.page, page_size=args.page_size,
                                   code=args.code, category=args.category, name=args.name)
    if args.command == "law-fetch":
        return fetch_rule(args.rule_id, args.output)
    if args.command == "hira-fee-watch":
        if args.store is None:
            raise ValueError("hira-fee-watch에는 --store가 필요합니다")
        return watch_hira_fees(args.store, post_urls=args.post_url, recheck_days=args.recheck_days,
                               known_posts_only=args.known_posts_only)
    if args.store is None:
        raise ValueError("DB 관련 명령에는 --store가 필요합니다")
    store = PostgresStore(args.store)
    try:
        if args.command == "file-fee-ingest":
            result = run_fee_files(store, args.input, source_id=args.source, scope=args.scope)
        elif args.command == "file-reference-ingest":
            result = run_files(store, args.input, kind=args.kind, source_id=args.source, scope=args.scope)
        elif args.command == "file-reference-search":
            result = search_reference_rows(store.connection, kind=args.kind, code=args.code, name=args.name,
                                           artifact_sha256=args.artifact, limit=args.limit, offset=args.offset)
        elif args.command == "file-reference-review":
            result = list_reference_review(store.connection, kind=args.kind, artifact_sha256=args.artifact,
                                           limit=args.limit, offset=args.offset)
        elif args.command == "file-report":
            result = pipeline_report(store.connection, args.run_id)
        elif args.command == "fee-normalize":
            result = normalize_fees(store.connection, args.artifact_sha256, args.mapping_version)
        elif args.command == "fee-search":
            result = search_fees(store.connection, code=args.code, name=args.name,
                                 artifact_sha256=args.artifact, limit=args.limit, offset=args.offset)
        elif args.command == "fee-xlsx-load":
            result = store.import_fees(args.rows, args.report)
        else:
            run_id = store.collect_files(args.source, args.files, args.scope) if args.command == "collect" else args.run_id
            result = store.report(run_id)
        return result
    finally:
        store.close()


def main(argv: list[str] | None = None) -> None:
    """명령행 인자를 해석하고 작업 결과를 JSON으로 출력한다.

    Args:
        argv: 명령행 인자 목록. None이면 현재 프로세스 인자를 사용한다.
    Returns:
        없음. 부분 실패나 검토 필요 시 종료 코드 1을 반환한다.
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = execute_command(args)
    except (FeeAPIError, LawAPIError, ValueError, OSError) as exc:
        parser.exit(1, f"작업 실패: {exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    if args.command in ("law-fetch", "fee-pharmacy-fetch"):
        print("원본 등록은 collect 명령으로 수행하세요.")
    if args.command in STATUS_COMMANDS and result["status"] != "COMPLETED":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
