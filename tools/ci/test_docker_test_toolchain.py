# SPDX-License-Identifier: MIT
"""Guard test-only Go retention and fail-closed prerequisite behavior."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]


def load_cache_tests():
    path = ROOT / 'tools/ci/test_go_cache_checkpoint.py'
    spec = importlib.util.spec_from_file_location('dugres_required_go_cache_tests', path)
    subject = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(subject)
    return subject


class DockerTestToolchainTests(unittest.TestCase):
    def test_locked_sdk_is_retained_before_cleanup_and_test_stage_inherits_path(self):
        recipe = (ROOT / 'Dockerfile').read_text()
        build = recipe.split('FROM engine-sources AS build\n', 1)[1].split('FROM build AS test\n', 1)[0]
        retained = 'mv /build/components/operations/prometheus/tools/go /build/toolchains/go'
        self.assertIn('ENV PATH=/build/toolchains/go/bin:/opt/pg/bin:$PATH', build)
        self.assertLess(build.index(retained), build.index('rm -rf /build/components/operations'))
        self.assertIn('/build/toolchains/go/bin/go version > /build/reports/components/test-go-toolchain.txt', build)
        test_stage = recipe.split('FROM build AS test\n', 1)[1].split('\nFROM ', 1)[0]
        self.assertIn('RUN python3 /src/dugres/tools/ci/full-regression.py', test_stage)

    def test_runtime_artifacts_exclude_build_toolchains(self):
        recipe = (ROOT / 'Dockerfile').read_text()
        artifacts = recipe.split('FROM scratch AS binary-artifacts\n', 1)[1].split('\nFROM ', 1)[0]
        self.assertEqual(artifacts.strip(), 'COPY --from=build /opt /opt')
        runtime = recipe.split('FROM runtime-base AS runtime\n', 1)[1].split('\nFROM ', 1)[0]
        self.assertNotIn('/build/toolchains', runtime)

    def test_missing_go_is_an_error_instead_of_skipped_acceptance(self):
        subject = load_cache_tests()
        with patch.object(subject.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'real Go compiler is missing'):
                subject.GoCacheCheckpointTests.setUpClass()

    def test_insufficient_test_space_is_an_error_instead_of_skipped_acceptance(self):
        subject = load_cache_tests()
        acceptance = subject.GoCacheCheckpointTests('test_actual_compiler_cache_restore_and_corruption_rejection')
        with patch.object(subject.shutil, 'disk_usage', return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(RuntimeError, 'at least 400 MiB free in TMPDIR'):
                acceptance.test_actual_compiler_cache_restore_and_corruption_rejection()


if __name__ == '__main__':
    unittest.main()
