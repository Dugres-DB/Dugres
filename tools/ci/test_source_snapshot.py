# SPDX-License-Identifier: MIT
"""Check acquired-source integrity across Git checkout text transformations."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dependencies'))
from source_snapshot import convert_git_archive, restore_snapshot


class SourceSnapshotTests(unittest.TestCase):
    def fixture(self, base):
        source = base / 'fixture'
        source.mkdir()
        env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1',
                   GIT_AUTHOR_NAME='DUGRES tests', GIT_AUTHOR_EMAIL='tests@dugres.invalid',
                   GIT_COMMITTER_NAME='DUGRES tests', GIT_COMMITTER_EMAIL='tests@dugres.invalid')
        def git(*args):
            return subprocess.check_output(['git', '-C', str(source), *args], env=env,
                                           stderr=subprocess.DEVNULL, text=True).strip()
        git('init', '--quiet')
        git('remote', 'add', 'origin', 'https://example.invalid/fixtures/source.git')
        (source / '.gitattributes').write_text('*.bat text eol=crlf\n')
        (source / 'bootstrap.bat').write_bytes(b'@echo off\necho source\n')
        git('add', '.gitattributes', 'bootstrap.bat')
        git('commit', '--quiet', '-m', 'Source integrity fixture')
        commit = git('rev-parse', 'HEAD')
        git('checkout', '--quiet', '--detach', commit)
        (source / 'bootstrap.bat').write_bytes(b'@echo off\r\necho source\r\n')
        return source, commit

    def archive(self, base, source, commit):
        archive = base / 'acquired.tar.gz'
        with tarfile.open(archive, 'w:gz') as stream:
            stream.add(source, arcname='fixture')
        prior = dict(name='fixture', url='https://example.invalid/fixtures/source.git',
                     locked_commit=commit, actual_head=commit, sparse_checkout=False,
                     archive_sha256=hashlib.sha256(archive.read_bytes()).hexdigest())
        return archive, prior

    def test_crlf_checkout_restores_exact_indexed_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source, commit = self.fixture(base)
            archive, prior = self.archive(base, source, commit)
            snapshot = base / 'snapshot.tar.gz'
            manifest = convert_git_archive(archive, prior, snapshot)
            self.assertTrue(manifest['completed'])
            self.assertFalse(manifest['is_git_checkout'])
            restored = base / 'restored'
            restore_snapshot(snapshot, restored, manifest['archive_sha256'])
            self.assertEqual((restored / 'fixture/bootstrap.bat').read_bytes(),
                             b'@echo off\necho source\n')
            self.assertFalse((restored / 'fixture/.git').exists())

    def test_changed_source_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source, commit = self.fixture(base)
            (source / 'bootstrap.bat').write_bytes(b'@echo off\r\necho modified\r\n')
            archive, prior = self.archive(base, source, commit)
            with self.assertRaisesRegex(ValueError, 'differ from the acquired Git index'):
                convert_git_archive(archive, prior, base / 'invalid.tar.gz')


if __name__ == '__main__':
    unittest.main()
