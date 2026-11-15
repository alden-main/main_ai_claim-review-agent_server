"""약제·치료재료 시트의 원본 값과 행 유형을 검증한다."""

import io
import json
import unittest
import xml.etree.ElementTree as ET
from zipfile import ZipFile

from main_ai_claim_review_agent_server.ingestion.reference_xlsx import DRUG_HEADER, MATERIAL_HEADER, NONBILLABLE_HEADER, _write_sheet


def sheet_xml(header, header_row, rows):
    """합성 헤더와 셀로 테스트용 워크시트 XML을 만든다.

    Args:
        header: 시트 열 이름 목록.
        header_row: 헤더가 위치한 원본 행 번호.
        rows: 행 번호와 (열, 값, 유형) 셀 목록의 쌍.
    Returns:
        XLSX 워크시트 XML 바이트.
    """
    ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    sheet = ET.Element(f'{{{ns}}}worksheet')
    data = ET.SubElement(sheet, f'{{{ns}}}sheetData')
    entries = [(header_row, [(chr(65+i), value, 's') for i, value in enumerate(header)])] + rows
    for number, cells in sorted(entries):
        row = ET.SubElement(data, f'{{{ns}}}row', {'r': str(number)})
        for col, value, kind in cells:
            cell = ET.SubElement(row, f'{{{ns}}}c', {'r': f'{col}{number}', 't': 'inlineStr' if kind == 's' else kind})
            if kind == 's':
                inline = ET.SubElement(cell, f'{{{ns}}}is')
                ET.SubElement(inline, f'{{{ns}}}t').text = value
            else:
                ET.SubElement(cell, f'{{{ns}}}v').text = value
    return ET.tostring(sheet)


def extract_sheet(name, kind, xml):
    """합성 시트를 추출해 보고서와 레코드를 반환한다.

    Args:
        name: 시트명.
        kind: 자료 유형.
        xml: 워크시트 XML 바이트.
    Returns:
        시트 처리 집계와 JSON 레코드 목록.
    """
    file = io.BytesIO()
    with ZipFile(file, 'w') as archive:
        archive.writestr('s.xml', xml)
    output = io.StringIO()
    with ZipFile(file) as archive:
        report = _write_sheet(archive, 's.xml', name, kind, [], output, 'hash')
    return report, [json.loads(line) for line in output.getvalue().splitlines()]


class ReferenceXlsxTest(unittest.TestCase):
    """자료 유형별 헤더·코드·금액·날짜 보존을 확인한다."""

    def test_drug_code_and_price(self):
        xml = sheet_xml(DRUG_HEADER, 1, [(2, [('I', '001234567', 's'), ('J', '약제명', 's'), ('N', '16.260000000000002', 'n')]),
                                            (3, [('I', '123', 'n'), ('J', '숫자코드', 's')])])
        report, rows = extract_sheet('약제', 'drug', xml)
        self.assertEqual((report['candidate'], report['review']), (1, 1))
        self.assertEqual(rows[1]['fields']['product_code']['value'], '001234567')
        self.assertEqual(rows[1]['fields']['listed_ceiling_amount']['value'], '16.260000000000002')
        self.assertEqual(rows[2]['row_type'], 'review')

    def test_material_header_context_and_dates(self):
        xml = sheet_xml(MATERIAL_HEADER, 7, [(3, [('A', '분류 설명', 's')]),
            (8, [('A', '중분류 설명', 's')]),
            (9, [('A', 'B1234567', 's'), ('D', '치료재료', 's'), ('J', '0', 'n'), ('M', '2958465', 'n')])])
        report, rows = extract_sheet('A군', 'material', xml)
        self.assertEqual((report['header_row'], report['candidate'], report['context']), (7, 1, 2))
        self.assertEqual(rows[-1]['fields']['listed_ceiling_amount']['value'], '0')
        self.assertEqual(rows[-1]['fields']['end_date']['value'], '2958465')
        self.assertEqual(rows[-1]['fields']['end_date']['cell'], 'M9')

    def test_material_single_code_requires_review(self):
        xml = sheet_xml(MATERIAL_HEADER, 7, [(8, [('A', 'B1234567', 's')])])
        report, rows = extract_sheet('A군', 'material', xml)
        self.assertEqual(report['review'], 1)
        self.assertEqual(rows[-1]['row_type'], 'review')

    def test_nonbillable_is_review(self):
        xml = sheet_xml(NONBILLABLE_HEADER, 5, [(6, [('A', '제1장', 's'), ('C', '일회용 재료', 's')])])
        report, rows = extract_sheet('별도산정불가', 'material', xml)
        self.assertEqual(report['review'], 1)
        self.assertEqual(rows[-1]['row_type'], 'review')
        self.assertEqual(rows[-1]['review_reason'], '별도산정불가 행의 업무 의미 확인 필요')

    def test_duplicate_columns_are_reviewed(self):
        xml = sheet_xml(DRUG_HEADER, 1, [(2, [('I', '001', 's'), ('I', '002', 's'), ('J', '약제', 's')])])
        report, rows = extract_sheet('약제', 'drug', xml)
        self.assertEqual(report['review'], 1)
        self.assertIn('중복', rows[-1]['review_reason'])

    def test_unknown_header_is_rejected(self):
        with self.assertRaises(ValueError):
            extract_sheet('약제', 'drug', sheet_xml(['다른 열'], 1, []))
