"""파일 기반 파이프라인의 재실행과 실패 격리를 검증한다."""

import os
import json
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from main_ai_claim_review_agent_server.ingestion.fee_xlsx import SCHEMAS
from main_ai_claim_review_agent_server.ingestion.file_pipeline import _inputs, run_fee_files
from main_ai_claim_review_agent_server.ingestion.postgres import PostgresStore


def make_workbook(path: Path, *, review: bool = False) -> None:
    """시범 수가 구조를 가진 작은 합성 XLSX를 만든다.

    Args:
        path: 생성할 파일의 경로.
        review: 첫 수가코드를 숫자로 저장해 검토 대상으로 만들지 여부.
    Returns:
        없음. 테스트용 XLSX를 지정 경로에 생성한다.
    """
    ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    rel_ns = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    workbook = ET.Element(f'{{{ns}}}workbook')
    sheets = ET.SubElement(workbook, f'{{{ns}}}sheets')
    rels = ET.Element('Relationships', xmlns='http://schemas.openxmlformats.org/package/2006/relationships')
    with ZipFile(path, 'w') as archive:
        archive.comment = os.urandom(16)
        for index, (name, header) in enumerate(SCHEMAS.items(), 1):
            ET.SubElement(sheets, f'{{{ns}}}sheet', {'name': name, 'sheetId': str(index), f'{{{rel_ns}}}id': f'rId{index}'})
            ET.SubElement(rels, 'Relationship', {'Id': f'rId{index}', 'Target': f'worksheets/sheet{index}.xml'})
            sheet = ET.Element(f'{{{ns}}}worksheet')
            data = ET.SubElement(sheet, f'{{{ns}}}sheetData')
            first = ET.SubElement(data, f'{{{ns}}}row', {'r': '1'})
            for col, label in enumerate(header):
                cell = ET.SubElement(first, f'{{{ns}}}c', {'r': f'{chr(65 + col)}1', 't': 'inlineStr'})
                inline = ET.SubElement(cell, f'{{{ns}}}is')
                ET.SubElement(inline, f'{{{ns}}}t').text = label
            row = ET.SubElement(data, f'{{{ns}}}row', {'r': '2'})
            code = ET.SubElement(row, f'{{{ns}}}c', {'r': 'A2', 't': 'n' if review and index == 1 else 'inlineStr'})
            if review and index == 1:
                ET.SubElement(code, f'{{{ns}}}v').text = '1'
            else:
                inline = ET.SubElement(code, f'{{{ns}}}is')
                ET.SubElement(inline, f'{{{ns}}}t').text = f'00{index}'
            column = 'B' if name == '약국_급여_전체' else 'D'
            cell = ET.SubElement(row, f'{{{ns}}}c', {'r': f'{column}2', 't': 'inlineStr'})
            inline = ET.SubElement(cell, f'{{{ns}}}is')
            ET.SubElement(inline, f'{{{ns}}}t').text = f'합성수가{index}'
            archive.writestr(f'xl/worksheets/sheet{index}.xml', ET.tostring(sheet))
        archive.writestr('xl/workbook.xml', ET.tostring(workbook))
        archive.writestr('xl/_rels/workbook.xml.rels', ET.tostring(rels))


class FileInputsTest(unittest.TestCase):
    """명시된 XLSX 입력만 선택하고 빈 입력을 거부한다."""

    def test_directory_and_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / 'b.xlsx').touch()
            (path / 'a.XLSX').touch()
            (path / 'other.txt').touch()
            self.assertEqual([p.name for p in _inputs(path)], ['a.XLSX', 'b.xlsx'])
            with self.assertRaises(ValueError):
                _inputs(path / 'other.txt')


@unittest.skipUnless(os.environ.get('CLAIM_TEST_DATABASE_URL'), '격리된 PostgreSQL 테스트 주소가 필요합니다')
class FilePipelineIntegrationTest(unittest.TestCase):
    """합성 XLSX의 전체 처리·재실행·실패와 잠금을 검사한다."""

    def test_cli_runs_and_reports(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'fixture.xlsx'
            make_workbook(source)
            env = dict(os.environ, DATABASE_URL=os.environ['CLAIM_TEST_DATABASE_URL'])
            command = [sys.executable, '-m', 'main_ai_claim_review_agent_server.ingestion', '--store', str(root / 'store')]
            run = subprocess.run(command + ['file-fee-ingest', str(source), '--source', 'SRC-02', '--scope', '합성 원본'],
                                 env=env, capture_output=True, text=True, check=True)
            report = json.loads(run.stdout)
            self.assertEqual(report['status'], 'COMPLETED')
            retrieved = subprocess.run(command + ['file-report', report['id']], env=env,
                                       capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(retrieved.stdout)['items'][0]['result']['searchable'], 7)

    def test_pipeline_and_partial_failure(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'DATABASE_URL': os.environ['CLAIM_TEST_DATABASE_URL']}):
            root = Path(directory)
            inputs = root / 'inputs'
            inputs.mkdir()
            valid = inputs / 'valid.xlsx'
            make_workbook(valid)
            store = PostgresStore(root / 'store')
            try:
                first = run_fee_files(store, valid, source_id='SRC-02', scope='합성 시범')
                self.assertEqual(first['status'], 'COMPLETED')
                item = first['items'][0]
                self.assertEqual(item['result']['searchable'], 7)
                digest = item['artifact_sha256']
                again = run_fee_files(store, valid, source_id='SRC-02', scope='재실행')
                self.assertEqual(again['status'], 'COMPLETED')
                self.assertEqual(store.connection.execute('SELECT count(*) AS n FROM fee_rows WHERE artifact_sha256=%s', (digest,)).fetchone()['n'], 7)
                self.assertEqual(store.connection.execute('SELECT count(*) AS n FROM observations WHERE sha256=%s', (digest,)).fetchone()['n'], 2)
                (inputs / 'bad.xlsx').write_bytes(b'not an xlsx')
                partial = run_fee_files(store, inputs, source_id='SRC-02', scope='혼합 입력')
                self.assertEqual((partial['status'], partial['succeeded'], partial['failed']), ('PARTIAL_SUCCESS', 1, 1))
                failure = next(item for item in partial['items'] if item['status'] == 'FAILED')
                self.assertEqual(failure['stage'], 'EXTRACT')
                self.assertIsNotNone(failure['collection_run_id'])
                make_workbook(inputs / 'bad.xlsx')
                recovered = run_fee_files(store, inputs / 'bad.xlsx', source_id='SRC-02', scope='실패 파일 재처리')
                self.assertEqual(recovered['status'], 'COMPLETED')
                previous = store.connection.execute('SELECT status FROM file_pipeline_items WHERE id=%s', (failure['id'],)).fetchone()
                self.assertEqual(previous['status'], 'FAILED')
                review = root / 'review.xlsx'
                make_workbook(review, review=True)
                flagged = run_fee_files(store, review, source_id='SRC-02', scope='검토 행')
                self.assertEqual(flagged['status'], 'REVIEW_REQUIRED')
                self.assertEqual(flagged['items'][0]['result']['review'], 1)
                other = PostgresStore(root / 'store')
                try:
                    store.connection.execute("SELECT pg_advisory_lock(hashtext('claim_file_pipeline_v1'))")
                    with self.assertRaises(RuntimeError):
                        run_fee_files(other, valid, source_id='SRC-02', scope='동시 실행')
                    store.connection.execute("SELECT pg_advisory_unlock(hashtext('claim_file_pipeline_v1'))")
                finally:
                    other.close()
            finally:
                store.close()
