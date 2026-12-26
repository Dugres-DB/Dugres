# SPDX-License-Identifier: MIT
"""Check installed migration asset discovery without starting a database."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
SPEC = importlib.util.spec_from_file_location('dugres_schema_supervisor', ROOT / 'tools/supervise.py')
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class DevelopmentSchemaTests(unittest.TestCase):
    def test_selected_pg_config_asset_is_loaded(self):
        with tempfile.TemporaryDirectory() as directory:
            shared = Path(directory)
            asset = shared / 'extension/dugres-development-schema.sql'
            asset.parent.mkdir()
            asset.write_text('BEGIN; SELECT 1; COMMIT;\n')
            with patch.object(MODULE.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, str(shared) + '\n')) as run:
                self.assertEqual(MODULE.development_schema_sql(), asset.read_text())
                self.assertEqual(run.call_args.args[0], ['pg_config', '--sharedir'])

    def test_missing_empty_and_symlink_assets_fail_with_reinstall_guidance(self):
        with tempfile.TemporaryDirectory() as directory:
            shared = Path(directory)
            asset = shared / 'extension/dugres-development-schema.sql'
            asset.parent.mkdir()
            with patch.object(MODULE.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, str(shared))):
                with self.assertRaisesRegex(RuntimeError, 'install the rebuilt'):
                    MODULE.development_schema_sql()
                asset.write_text('')
                with self.assertRaisesRegex(RuntimeError, 'empty; reinstall'):
                    MODULE.development_schema_sql()
                asset.unlink()
                other = shared / 'other.sql'
                other.write_text('SELECT 1;')
                asset.symlink_to(other)
                with self.assertRaisesRegex(RuntimeError, 'install the rebuilt'):
                    MODULE.development_schema_sql()

    def test_failed_or_relative_pg_config_result_is_rejected(self):
        for code, path in [(1, '/untrusted'), (0, 'relative/share'), (0, '')]:
            with self.subTest(code=code, path=path), patch.object(MODULE.subprocess, 'run', return_value=subprocess.CompletedProcess([], code, path)):
                with self.assertRaisesRegex(RuntimeError, 'cannot locate'):
                    MODULE.development_schema_sql()


if __name__ == '__main__':
    unittest.main()
