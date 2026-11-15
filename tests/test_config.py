"""TOML 작업 설정의 검증과 순차 실행을 테스트한다."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from main_ai_claim_review_agent_server.ingestion.config import execute_config, load_config
from test_file_pipeline import make_workbook


class ConfigTest(unittest.TestCase):
    """상대 경로, 작업 조건 및 실패·검토 상태를 검증한다."""

    def make_config(self, directory: str, body: str) -> Path:
        path = Path(directory) / 'settings.toml'
        path.write_text(body, encoding='utf-8')
        return path

    def test_relative_paths_and_multiple_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self.make_config(directory, '''
[pipeline]
store = "db-store"
[[jobs]]
command = "file-fee-ingest"
input = "in/fee.xlsx"
source = "SRC-02"
scope = "시범"
[[jobs]]
command = "file-reference-ingest"
input = "in/drug.xlsx"
kind = "drug"
source = "SRC-05"
scope = "약제"
''')
            jobs, continue_on_error = load_config(config)
            self.assertFalse(continue_on_error)
            self.assertEqual(jobs[0].input, Path(directory).resolve() / 'in/fee.xlsx')
            self.assertEqual(jobs[0].store, Path(directory).resolve() / 'db-store')
            self.assertEqual(jobs[1].kind, 'drug')
            with patch('main_ai_claim_review_agent_server.ingestion.config.execute_command',
                       side_effect=[{'status': 'REVIEW_REQUIRED'}, {'status': 'COMPLETED'}]) as execute:
                result, code = execute_config(config)
            self.assertEqual((result['status'], code, execute.call_count), ('REVIEW_REQUIRED', 1, 2))

    def test_all_jobs_validated_before_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self.make_config(directory, '''
[pipeline]
store = "store"
[[jobs]]
command = "file-fee-ingest"
input = "a.xlsx"
source = "SRC-02"
scope = "시범"
[[jobs]]
command = "file-reference-ingest"
input = "b.xlsx"
kind = "unknown"
source = "SRC-05"
scope = "약제"
''')
            with patch('main_ai_claim_review_agent_server.ingestion.config.execute_command') as execute:
                with self.assertRaises(ValueError):
                    execute_config(config)
            execute.assert_not_called()

    def test_partial_failure_stops_or_continues(self):
        with tempfile.TemporaryDirectory() as directory:
            template = '''
[pipeline]
store = "store"
continue_on_error = %s
[[jobs]]
command = "file-fee-ingest"
input = "a.xlsx"
source = "SRC-02"
scope = "시범"
[[jobs]]
command = "fee-search"
code = "001"
'''
            for setting, calls in [('false', 1), ('true', 2)]:
                config = self.make_config(directory, template % setting)
                with patch('main_ai_claim_review_agent_server.ingestion.config.execute_command',
                           side_effect=[{'status': 'PARTIAL_SUCCESS'}, {'results': []}]) as execute:
                    result, code = execute_config(config)
                self.assertEqual((code, result['status'], execute.call_count), (1, 'FAILED', calls))

    def test_reject_secrets_and_unknown_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            for body in ('''[pipeline]\nstore = "s"\npassword = "secret"\n[[jobs]]\ncommand = "fee-search"\ncode = "A"\n''',
                         '''[pipeline]\nstore = "s"\n[[jobs]]\ncommand = "fee-search"\ncode = "A"\noffset = true\n''',
                         '''[pipeline]\nstore = "s"\n[[jobs]]\ncommand = "fee-search"\ncode = "A"\nname = "B"\n'''):
                with self.assertRaises(ValueError):
                    load_config(self.make_config(directory, body))

    def test_paths_for_extract_and_report(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self.make_config(directory, '''
[[jobs]]
command = "fee-xlsx-extract"
source = "file.xlsx"
output = "output.gz"
''')
            jobs, _ = load_config(config)
            self.assertEqual(jobs[0].source, Path(directory).resolve() / 'file.xlsx')
            self.assertEqual(jobs[0].output, Path(directory).resolve() / 'output.gz')

    def test_cli_executes_multiple_jobs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_workbook(root / 'source.xlsx')
            config = self.make_config(directory, '''
[[jobs]]
command = "fee-xlsx-extract"
source = "source.xlsx"
output = "one.jsonl.gz"
[[jobs]]
command = "fee-xlsx-extract"
source = "source.xlsx"
output = "two.jsonl.gz"
''')
            result = subprocess.run(
                [sys.executable, '-m', 'main_ai_claim_review_agent_server.ingestion', '--config', str(config)],
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(result.stdout)['executed_jobs'], 2)
            self.assertTrue((root / 'one.jsonl.gz').exists())
            self.assertTrue((root / 'two.jsonl.gz').exists())
