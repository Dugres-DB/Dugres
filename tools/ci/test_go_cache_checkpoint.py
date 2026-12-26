# SPDX-License-Identifier: MIT
"""Verify durable cache recovery by building and rerunning a real Go program."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


HELPER = Path(__file__).resolve().parents[1] / 'dependencies/checkpoint_go_cache.py'


class GoCacheCheckpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.go = shutil.which('go')
        if not cls.go:
            raise RuntimeError('Required Go cache acceptance cannot run: a real Go compiler is missing from PATH')

    def test_actual_compiler_cache_restore_and_corruption_rejection(self):
        with tempfile.TemporaryDirectory(prefix='dugres-go-checkpoint-') as directory:
            root = Path(directory)
            if shutil.disk_usage(root).free < 400 * 1024 * 1024:
                raise RuntimeError('Required Go cache acceptance needs at least 400 MiB free in TMPDIR; preserve the filesystem reserve')
            source, cache = root / 'source', root / 'cache'
            source.mkdir()
            (source / 'go.mod').write_text('module dugres/checkpointfixture\n\ngo 1.18\n')
            (source / 'main.go').write_text('package main\nimport "fmt"\nfunc main(){fmt.Println("durable-cache")}\n')
            environment = dict(os.environ, GOCACHE=str(cache), GOMODCACHE=str(root / 'modules'),
                               CGO_ENABLED='0', GOTOOLCHAIN='local', GOMAXPROCS='1', GOENV='off',
                               GOPROXY='off', GOSUMDB='off', GOWORK='off', GOFLAGS='')
            environment.pop('GOROOT', None)
            def run(arguments, check=True):
                result = subprocess.run([str(x) for x in arguments], cwd=source, env=environment,
                                        text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
                if check:
                    self.assertEqual(result.returncode, 0, result.stdout)
                return result
            run([self.go, 'build', '-trimpath', '-o', root / 'program', '.'])
            self.assertEqual(run([root / 'program']).stdout.strip(), 'durable-cache')
            archive = root / 'cache.tar.gz'
            run([sys.executable, HELPER, 'capture', '--cache', cache, '--output', archive])
            proof = json.loads(archive.with_suffix('.gz.json').read_text())
            self.assertGreater(proof['compiled_bytes'], 0)
            shutil.rmtree(cache)
            run([sys.executable, HELPER, 'restore', '--cache', cache, '--output', archive])
            result = run([self.go, 'build', '-x', '-trimpath', '-o', root / 'restored-program', '.'])
            self.assertNotIn('/compile ', result.stdout, result.stdout)
            self.assertEqual(run([root / 'restored-program']).stdout.strip(), 'durable-cache')
            shutil.rmtree(cache)
            archive.write_bytes(archive.read_bytes() + b'damaged archive')
            result = run([sys.executable, HELPER, 'restore', '--cache', cache, '--output', archive], check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('checksum mismatch', result.stdout)
            self.assertFalse(cache.exists(), 'Corrupt archives must be rejected before publishing cache files')


if __name__ == '__main__':
    unittest.main()
