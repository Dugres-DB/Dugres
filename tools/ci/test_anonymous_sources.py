# SPDX-License-Identifier: MIT
"""Anonymous source fetches retain explicit TLS trust without account state."""
import importlib.util
from pathlib import Path
import os
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    'dugres_source_resolver', Path(__file__).resolve().parents[1] / 'dependencies/resolve_sources.py')
RESOLVER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RESOLVER)


class AnonymousSourceEnvironmentTests(unittest.TestCase):
    def test_build_ca_survives_without_inherited_authentication(self):
        supplied = {
            'PATH': '/usr/bin', 'GIT_SSL_CAINFO': '/run/secrets/build_ca',
            'GH_TOKEN': 'synthetic-token', 'GITHUB_TOKEN': 'synthetic-token',
            'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'http.extraHeader',
            'GIT_CONFIG_VALUE_0': 'synthetic-auth-header',
            'GIT_SSL_NO_VERIFY': 'true', 'GIT_PROXY_COMMAND': '/tmp/untrusted-proxy',
            'GIT_ASKPASS': '/tmp/untrusted-auth',
        }
        with patch.dict(os.environ, supplied, clear=True):
            result = RESOLVER.anonymous_environment()
        self.assertEqual(result['GIT_SSL_CAINFO'], '/run/secrets/build_ca')
        self.assertEqual(result['PATH'], '/usr/bin')
        for key in supplied:
            if key not in {'PATH', 'GIT_SSL_CAINFO', 'GIT_ASKPASS'}:
                self.assertNotIn(key, result)
        self.assertEqual(result['GIT_ASKPASS'], '/bin/false')
        self.assertEqual(result['GIT_CONFIG_GLOBAL'], '/dev/null')
        self.assertEqual(result['GIT_CONFIG_NOSYSTEM'], '1')
        self.assertEqual(result['GIT_TERMINAL_PROMPT'], '0')

    def test_no_ca_is_invented(self):
        with patch.dict(os.environ, {'PATH': '/usr/bin'}, clear=True):
            result = RESOLVER.anonymous_environment()
        self.assertNotIn('GIT_SSL_CAINFO', result)


if __name__ == '__main__':
    unittest.main()
