"""TOML 설정을 검증해 여러 수집·조회 작업을 순서대로 실행한다."""

import argparse
import json
import tomllib
from pathlib import Path

from .cli import STATUS_COMMANDS, build_parser, execute_command

# 명령별 위치 인자와 선택 인자. 키 이름은 TOML에서 사용하는 이름이다.
COMMANDS = {
    'collect': (('files',), {'source': '--source', 'scope': '--scope'}),
    'report': (('run_id',), {}),
    'law-fetch': (('rule_id', 'output'), {}),
    'fee-pharmacy-fetch': (('output',), {'page': '--page', 'page_size': '--page-size', 'code': '--code', 'category': '--category', 'name': '--name'}),
    'fee-xlsx-extract': (('source', 'output'), {}),
    'fee-xlsx-load': (('rows', 'report'), {}),
    'fee-normalize': (('artifact_sha256',), {'mapping_version': '--mapping-version'}),
    'fee-search': ((), {'code': '--code', 'name': '--name', 'artifact': '--artifact', 'limit': '--limit', 'offset': '--offset'}),
    'file-fee-ingest': (('input',), {'source': '--source', 'scope': '--scope'}),
    'file-reference-ingest': (('input',), {'kind': '--kind', 'source': '--source', 'scope': '--scope'}),
    'file-reference-search': ((), {'kind': '--kind', 'code': '--code', 'name': '--name', 'artifact': '--artifact', 'limit': '--limit', 'offset': '--offset'}),
    'file-reference-review': ((), {'kind': '--kind', 'artifact': '--artifact', 'limit': '--limit', 'offset': '--offset'}),
    'file-report': (('run_id',), {}),
    'hira-fee-watch': ((), {'recheck_days': '--recheck-days'}),
}
PATH_FIELDS = {'input', 'output', 'rows', 'report', 'files'}
INTEGER_FIELDS = {'page', 'page_size', 'limit', 'offset', 'recheck_days'}
STORE_COMMANDS = set(COMMANDS) - {'law-fetch', 'fee-pharmacy-fetch', 'fee-xlsx-extract'}


class _ConfigParser(argparse.ArgumentParser):
    """설정 파일 검증 시 명령행 오류를 예외로 반환한다."""

    def error(self, message: str) -> None:
        raise ValueError(message)


def _path(value: str, base: Path) -> str:
    path = Path(value).expanduser()
    return str(path if path.is_absolute() else base / path)


def _job_arguments(job: dict, base: Path, store: str | None, index: int) -> argparse.Namespace:
    """작업별 설정을 기존 명령의 인자로 변환하고 유효성을 확인한다.

    Args:
        job: 단일 TOML 작업 설정.
        base: 상대 경로의 기준 디렉터리.
        store: 원본 저장 디렉터리 또는 None.
        index: 오류 보고에 사용할 작업 번호.
    Returns:
        기존 실행 함수가 사용하는 명령 인자 객체.
    Raises:
        ValueError: 알 수 없는 키, 자료형 또는 필수 인자가 잘못됐을 때.
    """
    if not isinstance(job, dict) or not isinstance(job.get('command'), str):
        raise ValueError(f'{index}번 작업에 command 문자열이 필요합니다')
    command = job['command']
    if command not in COMMANDS:
        raise ValueError(f'{index}번 작업의 command가 지원되지 않습니다: {command}')
    positional, options = COMMANDS[command]
    unknown = set(job) - {'command'} - set(positional) - set(options)
    if unknown:
        raise ValueError(f'{index}번 작업에 알 수 없는 설정이 있습니다: {", ".join(sorted(unknown))}')
    if command in STORE_COMMANDS and not store:
        raise ValueError(f'{index}번 작업에는 pipeline.store가 필요합니다')
    argv = (['--store', store] if store and command in STORE_COMMANDS else []) + [command]
    for field in positional:
        if field not in job:
            raise ValueError(f'{index}번 작업에 {field} 설정이 필요합니다')
        values = job[field] if field == 'files' else [job[field]]
        if not isinstance(values, list) or not values or any(not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError(f'{index}번 작업의 {field} 값이 올바르지 않습니다')
        is_path = field in PATH_FIELDS or (command == 'fee-xlsx-extract' and field == 'source')
        argv.extend(_path(value, base) if is_path else value for value in values)
    for field, option in options.items():
        if field not in job:
            continue
        value = job[field]
        valid = isinstance(value, int) and not isinstance(value, bool) if field in INTEGER_FIELDS else isinstance(value, str) and bool(value.strip())
        if not valid:
            raise ValueError(f'{index}번 작업의 {field} 값이 올바르지 않습니다')
        if field in {'page', 'page_size'} and not 1 <= value <= 9999:
            raise ValueError(f'{index}번 작업의 {field}는 1~9999여야 합니다')
        if field == 'limit' and not 1 <= value <= 100:
            raise ValueError(f'{index}번 작업의 limit은 1~100이어야 합니다')
        if field == 'offset' and value < 0:
            raise ValueError(f'{index}번 작업의 offset은 0 이상이어야 합니다')
        if field == 'recheck_days' and not 1 <= value <= 365:
            raise ValueError(f'{index}번 작업의 recheck_days는 1~365여야 합니다')
        argv.extend([option, str(value)])
    try:
        return build_parser(_ConfigParser).parse_args(argv)
    except (SystemExit, ValueError):
        raise ValueError(f'{index}번 작업의 필수 항목 또는 검색 조건이 올바르지 않습니다') from None


def load_config(path: Path) -> tuple[list[argparse.Namespace], bool]:
    """TOML 파일의 모든 작업을 실행 전에 검증한다.

    Args:
        path: pipeline과 jobs를 정의한 TOML 파일 경로.
    Returns:
        검증된 작업 인자 목록과 오류 발생 시 계속 실행 여부.
    Raises:
        ValueError: 설정의 형식이나 작업 내용이 올바르지 않을 때.
        OSError: 설정 파일을 열 수 없을 때.
    """
    path = Path(path).resolve()
    try:
        with path.open('rb') as stream:
            document = tomllib.load(stream)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f'TOML 형식이 올바르지 않습니다: {exc}') from None
    if set(document) - {'pipeline', 'jobs'}:
        raise ValueError('지원하지 않는 최상위 설정이 있습니다')
    pipeline = document.get('pipeline', {})
    if not isinstance(pipeline, dict) or set(pipeline) - {'store', 'continue_on_error'}:
        raise ValueError('pipeline 설정이 올바르지 않습니다')
    store = pipeline.get('store')
    if store is not None and (not isinstance(store, str) or not store.strip()):
        raise ValueError('pipeline.store는 비어 있지 않은 경로여야 합니다')
    store = _path(store, path.parent) if store else None
    continue_on_error = pipeline.get('continue_on_error', False)
    if not isinstance(continue_on_error, bool):
        raise ValueError('pipeline.continue_on_error는 true 또는 false여야 합니다')
    jobs = document.get('jobs')
    if not isinstance(jobs, list) or not jobs:
        raise ValueError('하나 이상의 [[jobs]] 설정이 필요합니다')
    return [_job_arguments(job, path.parent, store, index) for index, job in enumerate(jobs, 1)], continue_on_error


def execute_config(path: Path) -> tuple[dict, int]:
    """설정된 작업을 차례로 실행하고 각 작업의 결과와 실패를 집계한다.

    Args:
        path: 검증할 TOML 설정 파일 경로.
    Returns:
        전체 결과 사전과 종료 코드. 실패나 검토 필요가 있으면 1이다.
    """
    jobs, continue_on_error = load_config(path)
    results = []
    for index, args in enumerate(jobs, 1):
        try:
            result = execute_command(args)
            status = result['status'] if args.command in STATUS_COMMANDS else 'COMPLETED'
            results.append({'index': index, 'command': args.command, 'status': status, 'result': result})
            if status in {'FAILED', 'PARTIAL_SUCCESS'} and not continue_on_error:
                break
        except Exception as exc:
            # DB 드라이버의 연결 오류에는 접속 정보가 포함될 수 있으므로 원문을 출력하지 않는다.
            message = str(exc) if isinstance(exc, (ValueError, OSError)) and not type(exc).__module__.startswith('psycopg') else '작업 실행 중 오류가 발생했습니다'
            results.append({'index': index, 'command': args.command, 'status': 'FAILED',
                            'error_type': type(exc).__name__, 'message': message})
            if not continue_on_error:
                break
    status = 'COMPLETED' if all(item['status'] == 'COMPLETED' for item in results) and len(results) == len(jobs) else 'REVIEW_REQUIRED' if all(item['status'] in {'COMPLETED', 'REVIEW_REQUIRED'} for item in results) and len(results) == len(jobs) else 'FAILED'
    return {'status': status, 'configured_jobs': len(jobs), 'executed_jobs': len(results), 'jobs': results}, 0 if status == 'COMPLETED' else 1


def main(path: Path) -> None:
    """설정 파일을 실행하고 결과를 JSON으로 출력한다.

    Args:
        path: TOML 설정 파일 경로.
    Returns:
        없음. 검토·실패가 있으면 종료 코드 1을 반환한다.
    """
    result, exit_code = execute_config(path)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    if exit_code:
        raise SystemExit(exit_code)
