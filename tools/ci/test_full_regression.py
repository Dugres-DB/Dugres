# SPDX-License-Identifier: MIT
"""Black-box checks that native provenance cannot approve changed inputs."""
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).with_name('full-regression.py')
SPEC = importlib.util.spec_from_file_location('dugres_full_regression', SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class NativeProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='dugres-provenance-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.script = self.root / 'tools/ci/full-regression.py'
        self.script.parent.mkdir(parents=True)
        shutil.copy2(SCRIPT, self.script)
        inputs = ['CMakeLists.txt', 'Dockerfile', 'versions.lock', 'requirements-clients.lock',
                  'docker-compose.yml', '.dockerignore', 'start.bat', 'stop.bat', 'proto/plan_ir.proto',
                  'src/pvbridge/Makefile', 'src/pvbridge/dugres.control', 'src/vexd/CMakeLists.txt',
                  'tools/dugres-ctl', 'deploy/postgresql.conf.template', 'test/fixtures/input.bin']
        for name in inputs:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'original provenance fixture\n')
        self.library = self.root / 'pg/lib/postgresql/dugres.so'
        self.library.parent.mkdir(parents=True)
        self.library.write_bytes(b'kernel checksum fixture')
        self.engine = self.root / 'native-engine'
        self.engine.write_bytes(b'engine checksum fixture')
        self.reports = self.root / 'reports'
        self.reports.mkdir()
        self.checkpoint = self.reports / 'checkpoint.json'
        self.checkpoint.write_text(json.dumps({'status': 'passed', 'extension_sha256': sha(self.library),
            'source_sha256': MODULE.source_hashes(self.root),
            'artifact_sha256': {str(self.library): sha(self.library), str(self.engine): sha(self.engine)}}))

    def check(self, passed):
        result = subprocess.run([sys.executable, str(self.script), '--pg-prefix', str(self.root / 'pg'),
            '--reports', str(self.reports), '--check-current'], capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, passed, result.stdout + result.stderr)
        return result

    def test_matching_checkpoint_and_reverted_bytes_pass(self):
        self.check(True)
        original = self.engine.read_bytes()
        self.engine.write_bytes(b'changed binary')
        result = self.check(False)
        self.assertIn('native binary inputs', result.stderr)
        self.engine.write_bytes(original)
        self.check(True)

    def test_build_protocol_control_script_and_fixture_changes_are_stale(self):
        for name in ('proto/plan_ir.proto', 'src/pvbridge/Makefile', 'src/pvbridge/dugres.control',
                     'src/vexd/CMakeLists.txt', 'tools/dugres-ctl', 'deploy/postgresql.conf.template',
                     'test/fixtures/input.bin'):
            with self.subTest(path=name):
                path = self.root / name
                original = path.read_bytes()
                path.write_bytes(original + b'changed')
                result = self.check(False)
                self.assertIn('source inventory', result.stderr)
                path.write_bytes(original)
        self.check(True)

    def test_added_removed_source_and_missing_binary_are_stale(self):
        added = self.root / 'tools/new-extensionless-command'
        added.write_bytes(b'new input')
        self.check(False)
        added.unlink()
        removed = self.root / 'src/pvbridge/Makefile'
        original = removed.read_bytes()
        removed.unlink()
        self.check(False)
        removed.write_bytes(original)
        self.engine.unlink()
        self.check(False)

    def test_checkpoint_without_native_input_evidence_is_rejected(self):
        report = json.loads(self.checkpoint.read_text())
        report.pop('artifact_sha256')
        self.checkpoint.write_text(json.dumps(report))
        self.check(False)


if __name__ == '__main__':
    unittest.main()
