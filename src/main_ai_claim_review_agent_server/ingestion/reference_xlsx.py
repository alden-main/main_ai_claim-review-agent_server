"""시범 약제·치료재료 XLSX에서 원본 셀과 확인된 필드 후보를 추출한다."""

import gzip
import hashlib
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from zipfile import ZipFile

from .fee_xlsx import _cell, _shared_strings, _sheets

DRUG_HEADER = ['연번', '투여', '분류', '식약분류', '주성분코드\n_동일제형', '주성분코드', '주성분\n개수', '주성분명', '제품코드', '제품명', '업체명', '규격', '단위', '상한금액표 금액', '전일', '비고']
MATERIAL_HEADER = ['코드', '중분류', '중분류코드', '품명', '규격', '단위', '제조회사', '재질', '제조·수입업소', '상한금액\n(V.A.T 포함)', '최초등재일자', '적용일자', '종료일자', '고시번호', '본인부담률50/100', '본인부담률80/100', '본인부담률90/100', '중복인정여부', '비고']
EXCESS_HEADER = MATERIAL_HEADER[:12] + ['허가초과\n시행일자'] + MATERIAL_HEADER[12:]
NONBILLABLE_HEADER = ['행위구분', '중분류', '품명', '제조회사', '수입(판매)업소', '용도', '상한금액', '고시번호']
MATERIAL_SHEETS = {'본인일부부담', *(f'{letter}군' for letter in 'ABCDEFGHIJKLMPT'), 'N군(정액수가)',
                   '100분의 100미만 본인부담품목(선별급여)', '비급여(치료재료)', '비급여(인체조직)',
                   '별도산정불가', '허가초과', '희소필수'}
VERSIONS = {'drug': 'sample-drug-20261101-v1', 'material': 'sample-material-20261101-v1'}
DRUG_FIELDS = {'ingredient_code_same_form': 'E', 'ingredient_code': 'F', 'ingredient_name': 'H',
               'product_code': 'I', 'product_name': 'J', 'manufacturer': 'K', 'specification': 'L',
               'unit': 'M', 'listed_ceiling_amount': 'N'}
MATERIAL_FIELDS = {'code': 'A', 'category': 'B', 'category_code': 'C', 'name': 'D', 'specification': 'E',
                   'unit': 'F', 'manufacturer': 'G', 'material': 'H', 'supplier': 'I', 'listed_ceiling_amount': 'J',
                   'first_listed_date': 'K', 'effective_date': 'L', 'end_date': 'M', 'notice_number': 'N'}


def _expected_header(kind: str, sheet: str) -> list[str] | None:
    if kind == 'drug':
        return DRUG_HEADER
    if sheet == '본인일부부담':
        return None
    if sheet == '별도산정불가':
        return NONBILLABLE_HEADER
    return EXCESS_HEADER if sheet == '허가초과' else MATERIAL_HEADER


def _fields(kind: str, sheet: str, cells: list[dict]) -> dict:
    """확인한 원본 열을 논리 필드 후보에 연결하고 셀 정보를 보존한다.

    Args:
        kind: 자료 유형 drug 또는 material.
        sheet: 원본 시트명.
        cells: 원본 셀 주소·값·유형 목록.
    Returns:
        논리 필드별 원본 셀 정보. 원천의 업무적 의미는 확정하지 않는다.
    """
    if kind == 'drug':
        mapping = DRUG_FIELDS
    elif sheet == '별도산정불가':
        mapping = {'category': 'B', 'name': 'C', 'manufacturer': 'D', 'supplier': 'E',
                   'usage': 'F', 'listed_ceiling_amount': 'G', 'notice_number': 'H'}
    elif sheet == '허가초과':
        mapping = {**MATERIAL_FIELDS, 'off_label_effective_date': 'M', 'end_date': 'N', 'notice_number': 'O'}
    else:
        mapping = MATERIAL_FIELDS
    by_column = {re.sub(r'\d+$', '', cell['cell'] or ''): cell for cell in cells}
    return {field: by_column.get(column) for field, column in mapping.items()}


def _classify(kind: str, sheet: str, cells: list[dict], fields: dict, after_header: bool) -> tuple[str, str | None]:
    """행을 데이터 후보·설명·검토로 구분하며 판정 불가 행을 보존한다.

    Args:
        kind: 자료 유형 drug 또는 material.
        sheet: 원본 시트명.
        cells: 해당 행의 원본 셀 목록.
        fields: 원본 열에서 연결한 필드 후보.
        after_header: 확인된 헤더 이후의 행 여부.
    Returns:
        행 상태와 검토가 필요한 경우의 사유.
    """
    nonempty = [cell for cell in cells if cell['value'] is not None or 'formula' in cell]
    if not after_header:
        return 'context', None
    if any('formula' in cell or cell['type'] == 'e' for cell in nonempty):
        return 'review', '수식 또는 오류 셀'
    if kind == 'material' and len(nonempty) == 1:
        cell = nonempty[0]
        if cell['cell'] and cell['cell'].startswith('A') and re.fullmatch(r'[A-Za-z0-9]{8,12}', str(cell['value'] or '')):
            return 'review', '코드만 있는 불완전한 행'
        return 'context', None
    if kind == 'material' and sheet == '별도산정불가':
        return 'review', '별도산정불가 행의 업무 의미 확인 필요'
    code = fields.get('product_code' if kind == 'drug' else 'code')
    name = fields.get('product_name' if kind == 'drug' else 'name')
    if not code or code['type'] not in {'s', 'inlineStr', 'str'} or not str(code['value'] or '').strip() or not name or name['type'] not in {'s', 'inlineStr', 'str'} or not str(name['value'] or '').strip():
        return 'review', '코드 또는 명칭이 없거나 문자열이 아님'
    if kind == 'material' and not re.fullmatch(r'[A-Za-z0-9]{8,12}', str(code['value'])):
        return 'review', '치료재료 코드 형식 확인 필요'
    return 'candidate', None


def _write_sheet(archive: ZipFile, path: str, name: str, kind: str, strings: list[str], output, artifact: str) -> dict:
    """시트의 헤더를 확인하고 모든 비어 있지 않은 행을 추출한다.

    Args:
        archive: 원본 XLSX 압축 파일.
        path: 워크시트 XML 경로.
        name: 원본 시트명.
        kind: 자료 유형 drug 또는 material.
        strings: XLSX 공유 문자열 목록.
        output: JSON Lines 출력 스트림.
        artifact: 원본 파일 SHA-256.
    Returns:
        헤더 위치와 행 유형별 건수.
    Raises:
        ValueError: 예상 헤더를 찾지 못하거나 여러 번 발견한 경우.
    """
    header = _expected_header(kind, name)
    found = None
    counts = {'sheet': name, 'header_row': None, 'candidate': 0, 'context': 0, 'review': 0, 'empty': 0}
    with archive.open(path) as source:
        events = ET.iterparse(source, events=('start', 'end'))
        _, root = next(events)
        for event, row in events:
            if event != 'end' or not row.tag.endswith('}row'):
                continue
            number = int(row.get('r'))
            cells = [_cell(cell, strings) for cell in row.findall('{*}c')]
            present = [cell for cell in cells if cell['value'] is not None or 'formula' in cell]
            if not present:
                counts['empty'] += 1
            else:
                values = [cell['value'] for cell in present]
                if header is not None and values == header and [re.sub(r'\d+$', '', c['cell']) for c in present] == [chr(65+i) for i in range(len(header))]:
                    if found is not None:
                        raise ValueError(f'중복된 헤더: {name}')
                    found = number
                    counts['header_row'] = number
                    counts['headers'] = header
                    row_type = 'header'
                    reason = None
                    fields = {}
                else:
                    fields = _fields(kind, name, cells) if found else {}
                    row_type, reason = _classify(kind, name, cells, fields, found is not None)
                    if header is None and (len(present) > 1 or number != 3):
                        row_type, reason = 'review', '설명 시트 행의 구조 확인 필요'
                    if found and (len({c['cell'] for c in cells}) != len(cells) or any(not re.fullmatch(r'[A-Z]+' + str(number), c['cell'] or '') or re.sub(r'\d+$', '', c['cell'] or '') not in {chr(65+i) for i in range(len(header))} for c in cells)):
                        row_type, reason = 'review', '중복·헤더 범위 밖 또는 잘못된 셀 주소'
                    counts[row_type] += 1
                record = {'artifact_sha256': artifact, 'data_type': kind, 'sheet': name, 'row': number,
                          'mapping_version': VERSIONS[kind], 'row_type': row_type, 'review_reason': reason, 'cells': cells, 'fields': fields}
                output.write(json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n')
            row.clear()
            root.clear()
    if header is not None and found is None:
        raise ValueError(f'확인된 헤더를 찾지 못했습니다: {name}')
    return counts


def extract_reference_workbook(source: Path, destination: Path, kind: str) -> dict:
    """약제 또는 치료재료 시범 XLSX를 검증해 압축 JSONL로 추출한다.

    Args:
        source: 수동으로 확보한 XLSX 경로.
        destination: 새로 생성할 압축 JSONL 경로.
        kind: 명시적 자료 유형 drug 또는 material.
    Returns:
        원본 해시, 매핑 버전과 시트별 행 유형 집계.
    Raises:
        ValueError: 자료 유형 또는 시트·헤더 구성이 예상과 다를 때.
        OSError: 원본 읽기 또는 결과 저장에 실패할 때.
    """
    if kind not in VERSIONS:
        raise ValueError('자료 유형은 drug 또는 material이어야 합니다')
    source, destination = Path(source), Path(destination)
    if source.resolve() == destination.resolve():
        raise ValueError('입력과 출력 경로가 같습니다')
    with source.open('rb') as file:
        digest = hashlib.file_digest(file, 'sha256').hexdigest()
    report = {'artifact_sha256': digest, 'data_type': kind, 'mapping_version': VERSIONS[kind],
              'quality_status': 'pending', 'completeness': 'unverified', 'sheets': []}
    with ZipFile(source) as archive:
        sheets = _sheets(archive)
        if (kind == 'drug' and len(sheets) != 1) or (kind == 'material' and set(sheets) != MATERIAL_SHEETS):
            raise ValueError('확인된 시범 파일과 시트 구성이 다릅니다')
        strings = _shared_strings(archive)
        with destination.open('xb') as target:
            try:
                with gzip.open(target, 'wt', encoding='utf-8') as output:
                    for name, path in sheets.items():
                        report['sheets'].append(_write_sheet(archive, path, name, kind, strings, output, digest))
            except BaseException:
                destination.unlink(missing_ok=True)
                raise
    return report
