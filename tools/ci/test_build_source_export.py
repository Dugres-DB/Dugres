# SPDX-License-Identifier: MIT
"""Exercise immutable source exports using real local Git repositories."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dependencies"))
from export_build_sources import export_source
from resolve_sources import anonymous_environment


class BuildSourceExportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="dugres-export-test-")
        self.root = Path(self.temporary.name)
        self.environment = anonymous_environment()
        self.environment.update(GIT_AUTHOR_NAME="Dugres-DB", GIT_COMMITTER_NAME="Dugres-DB",
                                GIT_AUTHOR_EMAIL="311344842+Dugres-DB@users.noreply.github.com",
                                GIT_COMMITTER_EMAIL="311344842+Dugres-DB@users.noreply.github.com")
        self.source = self.repository("parent", "main.c", "original parent\n")
        self.url = "https://example.invalid/fixture.git"
        self.git(self.source, "remote", "add", "origin", self.url)
        self.lock = self.root / "sources.lock.json"
        self.update_lock()

    def tearDown(self):
        self.temporary.cleanup()

    def git(self, path, *args):
        return subprocess.check_output(["git", "-c", "credential.helper=", "-c", "http.extraHeader=",
                                        "-C", str(path), *args], env=self.environment,
                                       stderr=subprocess.DEVNULL, text=True).strip()

    def repository(self, name, filename, contents):
        path = self.root / name
        path.mkdir()
        self.git(path, "init", "-q")
        (path / filename).write_text(contents)
        self.git(path, "add", filename)
        self.git(path, "commit", "-qm", "Add fixture source")
        return path

    def update_lock(self):
        self.pin = self.git(self.source, "rev-parse", "HEAD")
        self.lock.write_text(json.dumps({"sources": [{"name": "fixture", "url": self.url, "commit": self.pin}]}))

    def test_exports_actual_recursively_pinned_source_objects(self):
        child = self.repository("child", "child.c", "original child\n")
        self.git(self.source, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(child), "deps/child")
        self.git(self.source, "commit", "-qam", "Pin child source")
        self.update_lock()
        destination = self.root / "build"
        report = export_source("fixture", self.source, destination, self.lock)
        self.assertEqual((destination / "main.c").read_text(), "original parent\n")
        self.assertEqual((destination / "deps/child/child.c").read_text(), "original child\n")
        self.assertEqual(report["modules"][0]["commit"], self.git(child, "rev-parse", "HEAD"))
        self.assertFalse((destination / ".git").exists())
        self.assertFalse((destination / "deps/child/.git").exists())

    def test_uses_pinned_objects_even_when_worktree_change_is_hidden(self):
        self.git(self.source, "update-index", "--assume-unchanged", "main.c")
        (self.source / "main.c").write_text("untrusted working tree change\n")
        destination = self.root / "build"
        export_source("fixture", self.source, destination, self.lock)
        self.assertEqual((destination / "main.c").read_text(), "original parent\n")
        self.assertEqual((self.source / "main.c").read_text(), "untrusted working tree change\n")

    def test_does_not_replace_existing_unmatched_build_files(self):
        destination = self.root / "build"
        destination.mkdir()
        (destination / "keep.txt").write_text("user-owned contents")
        with self.assertRaises(ValueError):
            export_source("fixture", self.source, destination, self.lock)
        self.assertEqual((destination / "keep.txt").read_text(), "user-owned contents")

    def test_reused_inputs_are_verified_without_removing_generated_files(self):
        destination = self.root / "build"
        export_source("fixture", self.source, destination, self.lock)
        (destination / "generated.h").write_text("generated build output\n")
        report = export_source("fixture", self.source, destination, self.lock)
        self.assertTrue(report["existing_source_inputs_verified"])
        self.assertEqual((destination / "generated.h").read_text(), "generated build output\n")
        (destination / "main.c").write_text("changed build input\n")
        with self.assertRaisesRegex(ValueError, "immutable objects"):
            export_source("fixture", self.source, destination, self.lock)
        self.assertEqual((destination / "main.c").read_text(), "changed build input\n")

    def test_reused_source_cannot_redirect_an_input_through_a_symlink(self):
        destination = self.root / "build"
        export_source("fixture", self.source, destination, self.lock)
        replacement = self.root / "replacement.c"
        replacement.write_text("original parent\n")
        (destination / "main.c").unlink()
        (destination / "main.c").symlink_to(replacement)
        with self.assertRaisesRegex(ValueError, "input type"):
            export_source("fixture", self.source, destination, self.lock)

    def test_missing_pinned_submodule_is_rejected_before_export(self):
        child = self.repository("child", "child.c", "original child\n")
        self.git(self.source, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(child), "deps/child")
        self.git(self.source, "commit", "-qam", "Pin child source")
        self.update_lock()
        shutil.rmtree(self.source / "deps/child")
        destination = self.root / "build"
        with self.assertRaises((ValueError, subprocess.SubprocessError)):
            export_source("fixture", self.source, destination, self.lock)
        self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
