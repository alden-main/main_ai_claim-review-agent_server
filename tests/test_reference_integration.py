"""격리된 PostgreSQL에서 약제·치료재료 처리와 중복 방지를 검증한다."""

import gzip
import json
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from main_ai_claim_review_agent_server.ingestion.file_pipeline import run_files
from main_ai_claim_review_agent_server.ingestion.postgres import PostgresStore
from main_ai_claim_review_agent_server.ingestion.reference_store import list_reference_review, search_reference_rows
from main_ai_claim_review_agent_server.ingestion.reference_xlsx import DRUG_HEADER, MATERIAL_SHEETS, _expected_header


def make_reference_workbook(path: Path, kind: str) -> None:
    """약제 또는 치료재료 구조의 합성 XLSX를 생성한다.

    Args:
        path: 생성할 XLSX 경로.
        kind: drug 또는 material.
    Returns:
        없음. 시범 헤더와 테스트 행을 가진 파일을 저장한다.
    """
    ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    rel_ns = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    wb = ET.Element(f'{{{ns}}}workbook')
    sheets = ET.SubElement(wb, f'{{{ns}}}sheets')
    rels = ET.Element('Relationships', xmlns='http://schemas.openxmlformats.org/package/2006/relationships')
    names = ['약제표'] if kind == 'drug' else sorted(MATERIAL_SHEETS)
    with ZipFile(path, 'w') as archive:
        archive.comment = os.urandom(16)
        for idx, name in enumerate(names, 1):
            ET.SubElement(sheets, f'{{{ns}}}sheet', {'name': name, 'sheetId': str(idx), f'{{{rel_ns}}}id': f'rId{idx}'})
            ET.SubElement(rels, 'Relationship', {'Id': f'rId{idx}', 'Target': f'worksheets/sheet{idx}.xml'})
            root = ET.Element(f'{{{ns}}}worksheet')
            data = ET.SubElement(root, f'{{{ns}}}sheetData')
            header = _expected_header(kind, name)
            if header is None:
                row = ET.SubElement(data, f'{{{ns}}}row', {'r': '3'})
                cell = ET.SubElement(row, f'{{{ns}}}c', {'r': 'A3', 't': 'inlineStr'})
                ET.SubElement(ET.SubElement(cell, f'{{{ns}}}is'), f'{{{ns}}}t').text = '설명'
            else:
                header_row = 1 if kind == 'drug' else 5
                row = ET.SubElement(data, f'{{{ns}}}row', {'r': str(header_row)})
                for col, label in enumerate(header):
                    cell = ET.SubElement(row, f'{{{ns}}}c', {'r': f'{chr(65+col)}{header_row}', 't': 'inlineStr'})
                    ET.SubElement(ET.SubElement(cell, f'{{{ns}}}is'), f'{{{ns}}}t').text = label
                row = ET.SubElement(data, f'{{{ns}}}row', {'r': str(header_row + 1)})
                if kind == 'drug':
                    cells = [('I', '001234567'), ('J', '합성약제'), ('N', '123.45')]
                elif name == '별도산정불가':
                    cells = [('A', '제1장'), ('C', '특수재료')]
                else:
                    cells = [('A', 'B1234567'), ('D', '합성재료'), ('J', '0')]
                for col, value in cells:
                    cell = ET.SubElement(row, f'{{{ns}}}c', {'r': f'{col}{header_row+1}', 't': 'inlineStr'})
                    ET.SubElement(ET.SubElement(cell, f'{{{ns}}}is'), f'{{{ns}}}t').text = value
            archive.writestr(f'xl/worksheets/sheet{idx}.xml', ET.tostring(root))
        archive.writestr('xl/workbook.xml', ET.tostring(wb))
        archive.writestr('xl/_rels/workbook.xml.rels', ET.tostring(rels))


@unittest.skipUnless(os.environ.get('CLAIM_TEST_DATABASE_URL'), '격리된 PostgreSQL 테스트 주소가 필요합니다')
class ReferenceIntegrationTest(unittest.TestCase):
    """데이터와 검토 행을 구분하고 원본 위치·중복을 검증한다."""

    def test_cli_review_and_candidate_search(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'material.xlsx'
            make_reference_workbook(source, 'material')
            env = dict(os.environ, DATABASE_URL=os.environ['CLAIM_TEST_DATABASE_URL'])
            prefix = [sys.executable, '-m', 'main_ai_claim_review_agent_server.ingestion', '--store', str(root / 'store')]
            result = subprocess.run(prefix + ['file-reference-ingest', str(source), '--kind', 'material',
                                               '--source', 'SRC-06', '--scope', '합성 파일'], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            report = json.loads(result.stdout)
            self.assertEqual(report['status'], 'REVIEW_REQUIRED')
            sha = report['items'][0]['artifact_sha256']
            review = subprocess.run(prefix + ['file-reference-review', '--kind', 'material', '--artifact', sha],
                                    env=env, capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(review.stdout)['results'][0]['sheet'], '별도산정불가')
            search = subprocess.run(prefix + ['file-reference-search', '--kind', 'material', '--artifact', sha, '--code', 'B1234567'],
                                    env=env, capture_output=True, text=True, check=True)
            self.assertGreater(len(json.loads(search.stdout)['results']), 0)

    def test_pipeline_drug_material_and_replay(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'DATABASE_URL': os.environ['CLAIM_TEST_DATABASE_URL']}):
            root = Path(directory)
            store = PostgresStore(root / 'store')
            try:
                drug, material = root / 'drug.xlsx', root / 'material.xlsx'
                make_reference_workbook(drug, 'drug')
                make_reference_workbook(material, 'material')
                first = run_files(store, drug, kind='drug', source_id='SRC-05', scope='합성 약제')
                self.assertEqual(first['status'], 'COMPLETED')
                sha = first['items'][0]['artifact_sha256']
                row = search_reference_rows(store.connection, kind='drug', code='001234567', artifact_sha256=sha)['results'][0]
                self.assertEqual(row['fields']['listed_ceiling_amount']['value'], '123.45')
                self.assertEqual(row['fields']['listed_ceiling_amount']['cell'], 'N2')
                self.assertEqual(run_files(store, drug, kind='drug', source_id='SRC-05', scope='재실행')['status'], 'COMPLETED')
                self.assertEqual(store.connection.execute('SELECT count(*) AS n FROM reference_file_rows WHERE artifact_sha256=%s', (sha,)).fetchone()['n'], 2)
                materials = run_files(store, material, kind='material', source_id='SRC-06', scope='합성 치료재료')
                self.assertEqual(materials['status'], 'REVIEW_REQUIRED')
                item = materials['items'][0]
                self.assertEqual(item['result']['review'], 1)
                review_rows = list_reference_review(store.connection, kind='material', artifact_sha256=item['artifact_sha256'])['results']
                self.assertEqual(review_rows[0]['sheet'], '별도산정불가')
                self.assertEqual(review_rows[0]['cells'][1]['value'], '특수재료')
                result = search_reference_rows(store.connection, kind='material', code='B1234567', artifact_sha256=item['artifact_sha256'])
                self.assertGreater(len(result['results']), 1)
                self.assertEqual(result['period_status'], 'unverified')
                mismatch = run_files(store, drug, kind='material', source_id='SRC-06', scope='유형 오류')
                self.assertEqual((mismatch['status'], mismatch['items'][0]['stage']), ('FAILED', 'EXTRACT'))
            finally:
                store.close()
