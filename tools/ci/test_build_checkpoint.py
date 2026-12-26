# SPDX-License-Identifier: MIT
"""Exercise checkpoint recovery with real CMake, Ninja and compiler outputs."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest


HELPER = Path(__file__).resolve().parents[1] / "dependencies/checkpoint_velox_build.py"


class BuildCheckpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cmake, cls.ninja, cls.cc, cls.tar = (shutil.which(name) for name in ("cmake", "ninja", "cc", "tar"))
        if not all((cls.cmake, cls.ninja, cls.cc, cls.tar)):
            raise unittest.SkipTest("real CMake, Ninja, a C compiler and GNU tar are required")
        version = subprocess.run([cls.tar, "--version"], text=True, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, timeout=10)
        if version.returncode or "GNU tar" not in version.stdout:
            raise unittest.SkipTest("GNU tar is required to preserve exact PAX nanosecond timestamps")

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="dugres-checkpoint-test-")
        self.root = Path(self.temporary.name)
        if shutil.disk_usage(self.root).free < 300 * 1024 * 1024:
            self.temporary.cleanup()
            self.skipTest("checkpoint test preserves the helper's 256 MiB filesystem reserve")
        self.work = self.root / "work"
        self.source, self.build = self.work / "source", self.work / "build"
        self.source.mkdir(parents=True)
        (self.source / "CMakeLists.txt").write_text(
            "cmake_minimum_required(VERSION 3.22)\n"
            "project(CheckpointFixture C)\n"
            "add_executable(checkpoint_fixture main.c)\n")
        (self.source / "answer.h").write_text("#define CHECKPOINT_ANSWER 42\n")
        (self.source / "main.c").write_text(
            '#include "answer.h"\n#include <stdio.h>\n'
            'int main(void) { printf("%d\\n", CHECKPOINT_ANSWER); return 0; }\n')
        self.command([self.cmake, "-S", self.source, "-B", self.build, "-G", "Ninja",
                      "-DCMAKE_MAKE_PROGRAM=" + self.ninja, "-DCMAKE_C_COMPILER=" + self.cc])
        self.command([self.ninja, "-C", self.build])
        self.executable = self.build / "checkpoint_fixture"
        self.object = next(self.build.rglob("*.o"))
        self.output = self.root / "checkpoint.tar.gz"
        self.sidecar = self.root / "checkpoint.tar.gz.json"

    def tearDown(self):
        self.temporary.cleanup()

    def command(self, arguments, *, check=True):
        result = subprocess.run([str(value) for value in arguments], text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout)
        return result

    def checkpoint(self, *, check=True):
        return self.command([sys.executable, HELPER, "--work-dir", self.work,
                             "--output", self.output], check=check)

    def test_restores_real_outputs_and_ingested_header_dependencies(self):
        self.assertEqual(self.command([self.executable]).stdout.strip(), "42")
        dependencies = (self.build / ".ninja_deps").read_bytes()
        self.assertTrue(dependencies)
        timestamps = {path.relative_to(self.work): path.stat().st_mtime_ns for path in
                      (self.object, self.executable, self.source / "answer.h", self.build / ".ninja_deps")}
        self.checkpoint()
        proof = json.loads(self.sidecar.read_text())
        self.assertEqual(hashlib.sha256(self.output.read_bytes()).hexdigest(), proof["sha256"])
        with tarfile.open(self.output, "r:gz") as archive:
            self.assertEqual(archive.extractfile("build/.ninja_deps").read(), dependencies)
            self.assertIn("build/checkpoint_fixture", archive.getnames())
        shutil.rmtree(self.build)
        self.command([self.tar, "-xzf", self.output, "-C", self.work])
        for relative, expected in timestamps.items():
            self.assertEqual((self.work / relative).stat().st_mtime_ns, expected, str(relative))
        result = self.command([self.ninja, "-C", self.build, "-d", "explain"])
        self.assertIn("no work to do", result.stdout, result.stdout)
        self.assertEqual(self.command([self.executable]).stdout.strip(), "42")
        (self.source / "answer.h").write_text("#define CHECKPOINT_ANSWER 43\n")
        result = self.command([self.ninja, "-C", self.build])
        self.assertNotIn("no work to do", result.stdout)
        self.assertEqual(self.command([self.executable]).stdout.strip(), "43")

    def test_omits_completed_outputs_modified_after_the_ninja_record(self):
        for path in (self.object, self.executable):
            path.write_bytes(path.read_bytes() + b"modified after completed build\n")
            metadata = path.stat()
            os.utime(path, ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 1_000_000_000))
        self.checkpoint()
        with tarfile.open(self.output, "r:gz") as archive:
            names = archive.getnames()
            self.assertNotIn(self.object.relative_to(self.work).as_posix(), names)
            self.assertNotIn("build/checkpoint_fixture", names)

    def test_failed_capture_keeps_the_previous_archive_and_removes_partial(self):
        self.checkpoint()
        original, sidecar = self.output.read_bytes(), self.sidecar.read_bytes()
        self.object.unlink()
        self.object.symlink_to(self.work / "missing-compiler-output")
        result = self.checkpoint(check=False)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.output.read_bytes(), original)
        self.assertEqual(self.sidecar.read_bytes(), sidecar)
        self.assertFalse(self.output.with_name(self.output.name + ".partial").exists())


if __name__ == "__main__":
    unittest.main()
