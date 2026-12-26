# SPDX-License-Identifier: MIT
"""Offline checks for anonymous acquisition and locked artifact evidence."""

import hashlib
import json
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from tools.dependencies.resolve_sources import SOURCES, anonymous_environment

ROOT = Path(__file__).resolve().parents[2]


class DependencyEvidenceTests(unittest.TestCase):
    def test_anonymous_environment_discards_credentials_and_git_overrides(self):
        with patch.dict("os.environ", {"GH_TOKEN": "fixture", "GITHUB_TOKEN": "fixture",
                                     "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_VALUE_0": "fixture",
                                     "GIT_SSH_COMMAND": "fixture", "GIT_DIR": "fixture"}):
            environment = anonymous_environment()
        for name in ("GH_TOKEN", "GITHUB_TOKEN", "GIT_CONFIG_COUNT", "GIT_CONFIG_VALUE_0", "GIT_SSH_COMMAND", "GIT_DIR"):
            self.assertNotIn(name, environment)
        self.assertEqual(environment["GIT_CONFIG_GLOBAL"], "/dev/null")
        self.assertEqual(environment["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(environment["GIT_ASKPASS"], "/bin/false")

    def test_source_manifest_is_explicit_immutable_acquisition_only(self):
        lock = json.loads((ROOT / "tools/dependencies/sources.lock.json").read_text())
        self.assertTrue(lock["acquisition_only"])
        names = set()
        for source in lock["sources"]:
            self.assertNotIn(source["name"], names)
            names.add(source["name"])
            self.assertRegex(source["commit"], r"^[0-9a-f]{40}$")
            self.assertRegex(source["url"], r"^https://(?:github\.com|codeberg\.org)/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\.git$")
            self.assertFalse(source["license_verified"])
        self.assertEqual(names, {source[0] for source in SOURCES})

    def test_python_hashes_and_copied_license_evidence_match(self):
        lock = json.loads((ROOT / "tools/dependencies/python-clients.lock.json").read_text())
        requirements = (ROOT / "requirements-clients.lock").read_text().splitlines()
        indexed = {line.split()[0]: set(re.findall(r"--hash=sha256:([0-9a-f]{64})", line))
                   for line in requirements if line and not line.startswith("#")}
        self.assertEqual(len(indexed), 6)
        for package in lock["dependencies"]:
            identity = package["name"] + "==" + package["version"]
            self.assertEqual(indexed[identity], {artifact["sha256"] for artifact in package["artifacts"]})
            for artifact in package["artifacts"]:
                self.assertTrue(artifact["url"].startswith("https://files.pythonhosted.org/"))
                self.assertRegex(artifact["sha256"], r"^[0-9a-f]{64}$")
            self.assertTrue(package["license_files"])
            for evidence in package["license_files"]:
                relative = Path(evidence["path"])
                self.assertFalse(relative.is_absolute())
                self.assertNotIn("..", relative.parts)
                self.assertEqual(hashlib.sha256((ROOT / relative).read_bytes()).hexdigest(), evidence["sha256"])


if __name__ == "__main__":
    unittest.main()
