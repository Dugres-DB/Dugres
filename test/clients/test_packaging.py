# SPDX-License-Identifier: MIT
"""Validate packaged command paths without building an image or importing Arrow."""

import importlib.util
from pathlib import Path
import unittest
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("client_entrypoint", ROOT / "tools/client-entrypoint.py")
ENTRYPOINT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ENTRYPOINT)


class ClientPackagingTests(unittest.TestCase):
    def test_bundled_python_and_source_tree_are_selected(self):
        prefix = Path("/opt/dugres")
        command, environment = ENTRYPOINT.client_command("dugres-load", ["input.csv", "--table", "target"],
            {"PATH": "/usr/bin", "PYTHONPATH": "/unrelated", "PYTHONHOME": "/unrelated", "PGUSER": "fixture"}, prefix)
        self.assertEqual(command, ["/opt/dugres/python/bin/python", "-P", "-m", "src.load.loader", "input.csv", "--table", "target"])
        self.assertEqual(environment["PYTHONPATH"], "/opt/dugres/share/python")
        self.assertNotIn("PYTHONHOME", environment)
        self.assertEqual(environment["PYTHONNOUSERSITE"], "1")
        self.assertEqual(environment["PGUSER"], "fixture")

    def test_flight_environment_configuration_and_cli_precedence(self):
        command, _ = ENTRYPOINT.client_command("/opt/dugres/bin/dugres-flight", ["--port=9000"],
            {"DUGRES_FLIGHT_HOST": "0.0.0.0", "DUGRES_FLIGHT_PORT": "8815",
             "DUGRES_FLIGHT_TLS_CERT": "/run/secrets/flight-cert", "DUGRES_FLIGHT_TLS_KEY": "/run/secrets/flight-key",
             "DUGRES_FLIGHT_MAX_ROWS": "100"}, Path("/opt/dugres"))
        self.assertEqual(command[3], "src.flight.gateway")
        self.assertIn("--tls-cert", command)
        self.assertIn("--tls-key", command)
        self.assertIn("--max-rows", command)
        self.assertNotIn("8815", command)
        self.assertEqual(command[-1], "--port=9000")

    def test_installed_loader_launches_from_an_unrelated_working_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            prefix = Path(directory) / "bundle"
            (prefix / "bin").mkdir(parents=True)
            (prefix / "python/bin").mkdir(parents=True)
            (prefix / "share/python/src").mkdir(parents=True)
            (prefix / "python/bin/python").symlink_to(sys.executable)
            for package in ("flight", "load"):
                (prefix / "share/python/src" / package).symlink_to(ROOT / "src" / package, target_is_directory=True)
            wrapper = prefix / "bin/dugres-load"
            shutil.copyfile(ROOT / "tools/client-entrypoint.py", wrapper)
            environment = os.environ.copy()
            environment["PYTHONPATH"] = "/unrelated"
            result = subprocess.run([sys.executable, str(wrapper), "--help"], cwd=directory,
                                    env=environment, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("COPY FROM STDIN", result.stdout)

    def test_no_flight_service_starts_when_loader_is_requested(self):
        command, _ = ENTRYPOINT.client_command("dugres-load", ["--help"],
            {"DUGRES_FLIGHT_HOST": "0.0.0.0", "DUGRES_FLIGHT_ENABLED": "1"}, Path("/opt/dugres"))
        self.assertNotIn("--host", command)
        self.assertEqual(command[-1], "--help")
        with self.assertRaises(ValueError):
            ENTRYPOINT.client_command("unknown", [], {}, Path("/opt/dugres"))


if __name__ == "__main__":
    unittest.main()
