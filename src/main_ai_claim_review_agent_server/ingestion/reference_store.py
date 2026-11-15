"""약제·치료재료 파일의 추출 행을 PostgreSQL에 보존한다."""

import gzip
import json
from collections import Counter
from pathlib import Path

from .reference_xlsx import VERSIONS


def import_reference_rows(connection, rows_path: Path, report_path: Path) -> dict:
    """원본과 매핑을 대조한 뒤 추출 행을 한 트랜잭션으로 적재한다.

    Args:
        connection: PostgreSQL 연결.
        rows_path: 추출된 압축 JSON Lines 파일 경로.
        report_path: 동일한 추출 실행의 집계 보고서 경로.
    Returns:
        원본 ID, 자료 유형과 기록된 행 유형별 건수.
    Raises:
        ValueError: 원본·자료 유형·매핑·시트별 건수가 일치하지 않을 때.
    """
    from psycopg.types.json import Jsonb
    report = json.loads(Path(report_path).read_text(encoding='utf-8'))
    artifact, kind, version = report['artifact_sha256'], report['data_type'], report['mapping_version']
    if kind not in VERSIONS or version != VERSIONS[kind]:
        raise ValueError('지원하지 않는 자료 유형 또는 매핑 버전입니다')
    summaries = {sheet['sheet']: sheet for sheet in report['sheets']}
    if len(summaries) != len(report['sheets']):
        raise ValueError('보고서에 중복된 시트가 있습니다')
    counts = Counter()
    with connection.transaction():
        if not connection.execute('SELECT 1 FROM artifacts WHERE sha256=%s', (artifact,)).fetchone():
            raise ValueError('먼저 원본 XLSX를 수집해야 합니다')
        connection.execute('CREATE TEMP TABLE reference_staging (LIKE reference_file_rows INCLUDING DEFAULTS INCLUDING CONSTRAINTS INCLUDING INDEXES) ON COMMIT DROP')
        with connection.cursor().copy('''COPY reference_staging
            (artifact_sha256,data_type,sheet,row_number,mapping_version,row_type,code,name,fields,cells,review_reason) FROM STDIN''') as copy:
            with gzip.open(rows_path, 'rt', encoding='utf-8') as source:
                for line in source:
                    row = json.loads(line)
                    if (row['artifact_sha256'], row['data_type'], row['mapping_version']) != (artifact, kind, version) or row['sheet'] not in summaries:
                        raise ValueError('추출 행의 원본·시트·매핑이 보고서와 다릅니다')
                    row_type = row['row_type']
                    if row_type not in {'candidate', 'context', 'review', 'header'}:
                        raise ValueError('알 수 없는 행 유형입니다')
                    fields = row['fields']
                    code_field = fields.get('product_code' if kind == 'drug' else 'code')
                    name_field = fields.get('product_name' if kind == 'drug' else 'name')
                    code = code_field.get('value') if code_field and row_type == 'candidate' else None
                    name = name_field.get('value') if name_field and row_type == 'candidate' else None
                    copy.write_row((artifact, kind, row['sheet'], row['row'], version, row_type,
                                    code, name, Jsonb(fields), Jsonb(row['cells']), row.get('review_reason')))
                    counts[(row['sheet'], row_type)] += 1
        for sheet, summary in summaries.items():
            for status in ('candidate', 'context', 'review'):
                if counts[(sheet, status)] != summary[status]:
                    raise ValueError(f'시트별 {status} 행 수가 일치하지 않습니다: {sheet}')
            if counts[(sheet, 'header')] != int(summary['header_row'] is not None):
                raise ValueError(f'시트별 헤더 수가 일치하지 않습니다: {sheet}')
        conflicts = connection.execute('''SELECT count(*) AS n FROM reference_staging s
            JOIN reference_file_rows d USING (artifact_sha256,data_type,sheet,row_number,mapping_version)
            WHERE (s.row_type,s.code,s.name,s.fields,s.cells,s.review_reason) IS DISTINCT FROM
                  (d.row_type,d.code,d.name,d.fields,d.cells,d.review_reason)''').fetchone()['n']
        if conflicts:
            raise ValueError('동일 원본·매핑 버전의 기존 데이터와 내용이 다릅니다')
        connection.execute('INSERT INTO reference_file_rows SELECT * FROM reference_staging ON CONFLICT DO NOTHING')
        connection.execute('''INSERT INTO reference_file_imports (artifact_sha256,data_type,mapping_version,report)
            VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING''', (artifact, kind, version, Jsonb(report)))
    return {'artifact_sha256': artifact, 'data_type': kind, 'mapping_version': version,
            **{status: sum(count for (sheet, row_type), count in counts.items() if row_type == status)
               for status in ('candidate', 'context', 'review', 'header')},
            'quality_status': 'pending', 'completeness': 'unverified'}


def search_reference_rows(connection, *, kind: str, code: str | None = None, name: str | None = None,
                          artifact_sha256: str | None = None, limit: int = 20, offset: int = 0) -> dict:
    """자료 유형과 코드 또는 명칭으로 원본 필드 후보를 조회한다.

    Args:
        connection: PostgreSQL 연결.
        kind: 자료 유형 drug 또는 material.
        code: 정확히 일치시킬 제품코드 또는 치료재료 코드.
        name: 포함 여부를 검색할 원본 명칭.
        artifact_sha256: 검색할 원본 파일 해시. 생략 시 모든 원본.
        limit: 반환 최대 건수(1~100).
        offset: 건너뛸 결과 수(0 이상).
    Returns:
        원본 셀 정보와 추적 위치를 포함한 검색 후보 목록.
    Raises:
        ValueError: 자료 유형이나 검색 조건이 유효하지 않을 때.
    """
    if kind not in VERSIONS or (code is None) == (name is None) or not 1 <= limit <= 100 or offset < 0:
        raise ValueError('자료 유형, 코드 또는 명칭 하나와 유효한 페이지 범위가 필요합니다')
    term = (code if code is not None else name).strip()
    if not term:
        raise ValueError('검색어가 비어 있습니다')
    if name is not None:
        term = '%' + term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    condition = 'code = %s' if code is not None else "name ILIKE %s ESCAPE E'\\\\'"
    rows = connection.execute(f'''SELECT artifact_sha256,data_type,sheet,row_number,mapping_version,
        row_type,code,name,fields FROM reference_file_rows WHERE data_type=%s AND row_type='candidate'
        AND {condition} AND (%s::text IS NULL OR artifact_sha256=%s)
        ORDER BY code,artifact_sha256,sheet,row_number,mapping_version LIMIT %s OFFSET %s''',
        (kind, term, artifact_sha256, artifact_sha256, limit + 1, offset)).fetchall()
    return {'results': rows[:limit], 'has_more': len(rows) > limit, 'offset': offset,
            'next_offset': offset + limit if len(rows) > limit else None,
            'quality_status': 'pending', 'period_status': 'unverified',
            'note': '원본 필드 후보이며 업무 승인이나 금액·적용기간 검증 결과가 아닙니다.'}


def list_reference_review(connection, *, kind: str, artifact_sha256: str | None = None,
                          limit: int = 20, offset: int = 0) -> dict:
    """자동 분류하지 못한 행과 원본 셀을 검토용으로 조회한다.

    Args:
        connection: PostgreSQL 연결.
        kind: 자료 유형 drug 또는 material.
        artifact_sha256: 검토할 원본 파일 해시. 생략 시 모든 원본.
        limit: 반환 최대 건수(1~100).
        offset: 건너뛸 결과 수(0 이상).
    Returns:
        원본 위치·셀 및 필드 후보와 다음 페이지 정보.
    Raises:
        ValueError: 자료 유형이나 페이지 범위가 유효하지 않을 때.
    """
    if kind not in VERSIONS or not 1 <= limit <= 100 or offset < 0:
        raise ValueError('자료 유형과 유효한 페이지 범위가 필요합니다')
    rows = connection.execute('''SELECT artifact_sha256,data_type,sheet,row_number,mapping_version,
        row_type,review_reason,fields,cells FROM reference_file_rows WHERE data_type=%s AND row_type='review'
        AND (%s::text IS NULL OR artifact_sha256=%s)
        ORDER BY artifact_sha256,sheet,row_number,mapping_version LIMIT %s OFFSET %s''',
        (kind, artifact_sha256, artifact_sha256, limit + 1, offset)).fetchall()
    return {'results': rows[:limit], 'has_more': len(rows) > limit, 'offset': offset,
            'next_offset': offset + limit if len(rows) > limit else None,
            'note': '원본 셀을 확인해 행의 의미와 적용 범위를 검토해야 합니다.'}
