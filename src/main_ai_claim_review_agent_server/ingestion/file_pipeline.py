"""수동 확보한 수가·약제·치료재료 XLSX의 파일 처리 단계를 연결한다."""

import json
import tempfile
from pathlib import Path
from uuid import uuid4

from .fee_search import normalize_fees
from .fee_xlsx import extract_workbook
from .reference_store import import_reference_rows
from .reference_xlsx import extract_reference_workbook
from .store import _now


def _inputs(path: Path) -> list[Path]:
    """파일 하나 또는 디렉터리의 최상위 XLSX 파일들을 반환한다.

    Args:
        path: 수동 확보 파일 또는 파일이 있는 디렉터리.
    Returns:
        이름 순으로 정렬한 XLSX 파일 경로 목록.
    Raises:
        ValueError: 입력이 없거나 처리할 XLSX가 없는 경우.
    """
    if path.is_file():
        files = [path] if path.suffix.lower() == '.xlsx' else []
    elif path.is_dir():
        files = sorted((p for p in path.iterdir() if p.is_file() and p.suffix.lower() == '.xlsx'), key=lambda p: p.name)
    else:
        files = []
    if not files:
        raise ValueError('처리할 XLSX 파일이 없습니다')
    return files


def _update_item(connection, item_id: str, *, stage: str, status: str = 'RUNNING',
                 collection_run_id: str | None = None, artifact_sha256: str | None = None,
                 error: Exception | None = None, result: dict | None = None) -> None:
    """파일별 처리 단계와 종료 상태를 실행 이력에 저장한다.

    Args:
        connection: PostgreSQL 연결.
        item_id: 파일 작업 식별자.
        stage: 현재 또는 실패 단계.
        status: 파일 처리 상태.
        collection_run_id: 연결할 원본 수집 실행 ID.
        artifact_sha256: 연결할 원본 내용 해시.
        error: 실패 시 오류 객체.
        result: 처리 건수 등 결과 정보.
    Returns:
        없음. DB 기록 오류는 호출자에게 전달한다.
    """
    from psycopg.types.json import Jsonb
    message = str(error)[:1000] if error else None
    connection.execute('''UPDATE file_pipeline_items SET stage=%s,status=%s,
        collection_run_id=COALESCE(%s,collection_run_id),
        artifact_sha256=COALESCE(%s,artifact_sha256), error_type=%s,error_message=%s,
        result=%s, finished_at=%s WHERE id=%s''',
        (stage, status, collection_run_id, artifact_sha256,
         type(error).__name__ if error else None, message,
         Jsonb(result) if result is not None else None,
         _now() if status != 'RUNNING' else None, item_id))


def _process_file(store, pipeline_run_id: str, path: Path, source_id: str, scope: str, kind: str) -> str:
    """파일의 각 처리 단계를 수행하고 성공·검토·실패 이력을 남긴다.

    Args:
        store: PostgreSQL과 원본 저장소를 관리하는 객체.
        pipeline_run_id: 파일 파이프라인 실행 ID.
        path: 처리할 수동 확보 XLSX 경로.
        source_id: 원본 수집 출처 ID.
        scope: 수집 범위와 입수 경로 설명.
        kind: 자료 유형 fee, drug 또는 material.
    Returns:
        파일 처리 상태: COMPLETED, REVIEW_REQUIRED 또는 FAILED.
    """
    item_id = uuid4().hex
    store.connection.execute('''INSERT INTO file_pipeline_items
        (id,pipeline_run_id,input_path,stage,status,started_at) VALUES (%s,%s,%s,%s,%s,%s)''',
        (item_id, pipeline_run_id, str(path), 'COLLECT', 'RUNNING', _now()))
    stage = 'COLLECT'
    try:
        run_id = store.collect_files(source_id, [path], scope)
        _update_item(store.connection, item_id, stage=stage, collection_run_id=run_id)
        report = store.report(run_id)
        if report['status'] != 'COMPLETED':
            reason = report['failures'][0]['reason'] if report['failures'] else '원본 수집 실패'
            raise OSError(reason)
        observation = store.connection.execute('''SELECT o.sha256,a.path FROM observations o
            JOIN artifacts a ON a.sha256=o.sha256 WHERE o.run_id=%s''', (run_id,)).fetchone()
        if observation is None:
            raise ValueError('수집된 원본 관측을 찾을 수 없습니다')
        sha = observation['sha256']
        stage = 'EXTRACT'
        _update_item(store.connection, item_id, stage=stage, artifact_sha256=sha)
        with tempfile.TemporaryDirectory(prefix='fee-pipeline-') as directory:
            rows = Path(directory) / 'rows.jsonl.gz'
            summary = Path(directory) / 'report.json'
            extracted = (extract_workbook(store.root / observation['path'], rows) if kind == 'fee'
                         else extract_reference_workbook(store.root / observation['path'], rows, kind))
            if extracted['artifact_sha256'] != sha:
                raise ValueError('보관된 원본과 추출 원본의 해시가 일치하지 않습니다')
            summary.write_text(json.dumps(extracted, ensure_ascii=False), encoding='utf-8')
            stage = 'LOAD'
            _update_item(store.connection, item_id, stage=stage)
            if kind == 'fee':
                loaded = store.import_fees(rows, summary)
                stage = 'NORMALIZE'
                _update_item(store.connection, item_id, stage=stage)
                normalized = normalize_fees(store.connection, sha, extracted['mapping_version'])
                result = {'data_type': kind, 'extracted_rows': loaded['processed'],
                          'searchable': normalized['searchable'], 'review': normalized['review'],
                          'mapping_version': extracted['mapping_version'], 'quality_status': 'pending',
                          'completeness': 'unverified'}
            else:
                result = import_reference_rows(store.connection, rows, summary)
        status = 'REVIEW_REQUIRED' if result['review'] else 'COMPLETED'
        _update_item(store.connection, item_id, stage='DONE', status=status, result=result)
        return status
    except Exception as error:
        _update_item(store.connection, item_id, stage=stage, status='FAILED', error=error)
        return 'FAILED'


def run_fee_files(store, input_path: Path, *, source_id: str, scope: str) -> dict:
    return run_files(store, input_path, kind='fee', source_id=source_id, scope=scope)


def run_files(store, input_path: Path, *, kind: str, source_id: str, scope: str) -> dict:
    """명시한 자료 유형의 XLSX 파일을 순서대로 처리하고 집계한다.

    Args:
        store: 초기화된 PostgreSQL 원본 저장소.
        input_path: XLSX 파일 또는 최상위 XLSX들을 처리할 디렉터리.
        kind: 처리할 자료 유형 fee, drug 또는 material.
        source_id: 출처 식별자.
        scope: 수동 입수 경로와 대상 범위를 설명하는 문자열.
    Returns:
        실행 ID, 파일별 상태 및 처리 건수가 담긴 보고서.
    Raises:
        ValueError: 대상 파일이나 출처·범위가 없을 때.
        RuntimeError: 다른 파일 파이프라인 실행이 진행 중일 때.
    """
    if kind not in {'fee', 'drug', 'material'}:
        raise ValueError('지원하지 않는 파일 자료 유형입니다')
    if not source_id.strip() or not scope.strip():
        raise ValueError('출처와 수집 범위가 필요합니다')
    files = _inputs(Path(input_path))
    lock = store.connection.execute("SELECT pg_try_advisory_lock(hashtext('claim_file_pipeline_v1')) AS acquired").fetchone()
    if not lock['acquired']:
        raise RuntimeError('다른 파일 파이프라인이 실행 중입니다')
    run_id = uuid4().hex
    try:
        store.connection.execute('''INSERT INTO file_pipeline_runs
            (id,source_id,scope,input_path,started_at,status,total,data_type) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)''',
            (run_id, source_id, scope, str(input_path), _now(), 'RUNNING', len(files), kind))
        statuses = [_process_file(store, run_id, path, source_id, scope, kind) for path in files]
        succeeded, failed = statuses.count('COMPLETED'), statuses.count('FAILED')
        review = statuses.count('REVIEW_REQUIRED')
        status = ('PARTIAL_SUCCESS' if succeeded or review else 'FAILED') if failed else ('REVIEW_REQUIRED' if review else 'COMPLETED')
        store.connection.execute('''UPDATE file_pipeline_runs SET finished_at=%s,status=%s,
            succeeded=%s,failed=%s WHERE id=%s''', (_now(), status, succeeded, failed, run_id))
        return pipeline_report(store.connection, run_id)
    finally:
        store.connection.execute("SELECT pg_advisory_unlock(hashtext('claim_file_pipeline_v1'))")


def pipeline_report(connection, run_id: str) -> dict:
    """파일 파이프라인 실행과 각 파일의 결과를 조회한다.

    Args:
        connection: PostgreSQL 연결.
        run_id: 파일 파이프라인 실행 ID.
    Returns:
        실행 정보와 파일별 단계, 오류 및 처리 결과.
    Raises:
        KeyError: 해당 실행이 없을 때.
    """
    run = connection.execute('SELECT * FROM file_pipeline_runs WHERE id=%s', (run_id,)).fetchone()
    if run is None:
        raise KeyError(run_id)
    result = dict(run)
    result['items'] = list(connection.execute('''SELECT * FROM file_pipeline_items
        WHERE pipeline_run_id=%s ORDER BY input_path,id''', (run_id,)))
    result['review_required'] = sum(item['status'] == 'REVIEW_REQUIRED' for item in result['items'])
    return result
