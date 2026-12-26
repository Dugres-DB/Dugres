# SPDX-License-Identifier: MIT
import tempfile
from pathlib import Path
import unittest

from check_active_docs import check


class ActiveDocumentationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='dugres-docs-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / 'docs').mkdir()

    def test_current_integration_and_open_requirements_are_allowed(self):
        (self.root / 'README.md').write_text('Actual Velox executes plans. Direct vectors and costed SQL joins remain incomplete.')
        self.assertEqual(check(self.root), 1)

    def test_obsolete_active_claims_are_rejected_with_locations(self):
        for statement in ('Velox is not integrated.', 'Current `vexd` links a custom evaluator.',
                          'Build uses protobuf with no Velox target.', 'pgTAP is not installed/run.'):
            with self.subTest(statement=statement):
                (self.root / 'docs/architecture.md').write_text('# Architecture\n' + statement)
                with self.assertRaisesRegex(ValueError, 'docs/architecture.md:2'):
                    check(self.root)

    def test_named_history_requires_scope_and_other_history_names_are_active(self):
        history = self.root / 'docs/verification.md'
        history.write_text('Velox is not integrated.')
        with self.assertRaisesRegex(ValueError, 'scope banner'):
            check(self.root)
        history.write_text('Historical evidence. Earlier evaluator: Velox is not integrated.')
        check(self.root)
        (self.root / 'docs/another-history.md').write_text('Velox is not integrated.')
        with self.assertRaisesRegex(ValueError, 'another-history.md'):
            check(self.root)

    def test_report_archives_are_outside_active_guides(self):
        (self.root / 'reports').mkdir()
        (self.root / 'reports/old.md').write_text('Velox is not integrated.')
        check(self.root)


if __name__ == '__main__':
    unittest.main()
