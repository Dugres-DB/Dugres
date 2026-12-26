#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise license expression and evidence-policy boundaries."""

import copy
from contextlib import redirect_stdout
import io
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import license_gate as gate
import project_sbom


ALLOWED = {"MIT", "BSD-3-Clause", "Apache-2.0", "PostgreSQL", "GCC-exception-3.1"}


def component(expression="MIT"):
    return {"type": "library", "name": "example", "licenses": [{"expression": expression}]}


def bom():
    return {"bomFormat": "CycloneDX", "components": [component()]}


def scan(expression="MIT"):
    return {"files": [{"type": "file", "path": "src/main.cpp", "scan_errors": [],
                       "detected_license_expression_spdx": expression}]}


class ExpressionTests(unittest.TestCase):
    def test_allowed_identifier(self):
        self.assertEqual(gate.evaluate_expression("MIT", ALLOWED), (True, "MIT"))

    def test_forbidden_families(self):
        for expression in ("GPL-3.0-only", "LGPL-2.1-only", "AGPL-3.0-or-later", "SSPL-1.0",
                           "BUSL-1.1", "LicenseRef-unknown", "UNKNOWN", "NONE", "NOASSERTION"):
            with self.subTest(expression=expression):
                self.assertFalse(gate.evaluate_expression(expression, ALLOWED)[0])

    def test_substring_is_not_license(self):
        self.assertFalse(gate.evaluate_expression("NotMIT", ALLOWED)[0])

    def test_and_requires_every_operand(self):
        self.assertFalse(gate.evaluate_expression("MIT AND GPL-3.0-only", ALLOWED)[0])
        self.assertTrue(gate.evaluate_expression("MIT AND Apache-2.0", ALLOWED)[0])

    def test_or_records_selected_branch(self):
        self.assertEqual(gate.evaluate_expression("GPL-3.0-only OR MIT", ALLOWED), (True, "MIT"))

    def test_operator_precedence(self):
        self.assertTrue(gate.evaluate_expression("MIT OR GPL-3.0-only AND LGPL-2.1-only", ALLOWED)[0])
        self.assertFalse(gate.evaluate_expression("(MIT OR GPL-3.0-only) AND LGPL-2.1-only", ALLOWED)[0])

    def test_gcc_runtime_exception(self):
        self.assertTrue(gate.evaluate_expression("GPL-3.0-or-later WITH GCC-exception-3.1", ALLOWED)[0])
        self.assertFalse(gate.evaluate_expression("GCC-exception-3.1", ALLOWED)[0])
        self.assertFalse(gate.evaluate_expression("MIT WITH GCC-exception-3.1", ALLOWED)[0])
        self.assertFalse(gate.evaluate_expression("GPL-2.0-only WITH GCC-exception-3.1", ALLOWED)[0])
        self.assertFalse(gate.evaluate_expression("GPL-3.0-only WITH Classpath-exception-2.0", ALLOWED)[0])

    def test_malformed_syntax(self):
        for expression in ("", "MIT OR", "MIT AND", "(MIT", "MIT)", "MIT Apache-2.0",
                           "MIT | GPL-3.0-only", "MIT;GPL-3.0-only", "MIT WITH", "OR MIT",
                           "(MIT AND Apache-2.0) WITH GCC-exception-3.1"):
            with self.subTest(expression=expression):
                with self.assertRaises(gate.PolicyError):
                    gate.evaluate_expression(expression, ALLOWED)


class EvidenceTests(unittest.TestCase):
    def test_clean_evidence(self):
        self.assertTrue(gate.audit(bom(), scan(), ALLOWED)[0])

    def test_unknown_package_fails(self):
        data = bom()
        data["components"].append({"name": "unlicensed"})
        self.assertFalse(gate.audit(data, scan(), ALLOWED)[0])

    def test_empty_inventory_fails(self):
        with self.assertRaises(gate.PolicyError):
            gate.audit({"bomFormat": "CycloneDX", "components": []}, scan(), ALLOWED)
        with self.assertRaises(gate.PolicyError):
            gate.audit(bom(), {"files": []}, ALLOWED)

    def test_wrong_bom_format_fails(self):
        with self.assertRaises(gate.PolicyError):
            gate.audit({"components": [component()]}, scan(), ALLOWED)

    def test_metadata_component_checked(self):
        data = bom()
        data["metadata"] = {"component": component("LGPL-2.1-only")}
        self.assertFalse(gate.audit(data, scan(), ALLOWED)[0])

    def test_nested_component_checked(self):
        data = bom()
        data["components"][0]["components"] = [component("GPL-3.0-only")]
        self.assertFalse(gate.audit(data, scan(), ALLOWED)[0])

    def test_multiple_license_entries_all_checked(self):
        data = bom()
        data["components"][0]["licenses"].append({"license": {"id": "LGPL-2.1-only"}})
        self.assertFalse(gate.audit(data, scan(), ALLOWED)[0])

    def test_non_spdx_name_does_not_pass(self):
        data = bom()
        data["components"][0]["licenses"] = [{"license": {"name": "MIT License"}}]
        self.assertFalse(gate.audit(data, scan(), ALLOWED)[0])

    def test_scanner_error_fails(self):
        data = scan()
        data["files"][0]["scan_errors"] = ["failed to read"]
        self.assertFalse(gate.audit(bom(), data, ALLOWED)[0])

    def test_unknown_scan_expression_fails(self):
        self.assertFalse(gate.audit(bom(), scan("LicenseRef-scancode-unknown"), ALLOWED)[0])

    def test_scan_detection_spdx_required(self):
        data = scan(None)
        data["files"][0]["license_detections"] = [{"license_expression": "unknown"}]
        self.assertFalse(gate.audit(bom(), data, ALLOWED)[0])

    def test_detection_cannot_hide_forbidden_secondary_match(self):
        data = scan()
        data["files"][0]["license_detections"] = [{"license_expression_spdx": "GPL-3.0-only"}]
        self.assertFalse(gate.audit(bom(), data, ALLOWED)[0])

    def test_no_license_requires_explicit_declaration(self):
        self.assertFalse(gate.audit(bom(), scan(None), ALLOWED)[0])
        manifest = {"license": "MIT", "license_file": "LICENSE", "paths": ["src/**", "LICENSE"]}
        data = scan(None)
        data["files"].append({"type": "file", "path": "LICENSE", "detected_license_expression_spdx": "MIT"})
        self.assertTrue(gate.audit(bom(), data, ALLOWED, manifest)[0])

    def test_declaration_never_overrides_detection(self):
        manifest = {"license": "MIT", "license_file": "LICENSE", "paths": ["**"]}
        data = scan("GPL-3.0-only")
        data["files"].append({"type": "file", "path": "LICENSE", "detected_license_expression_spdx": "MIT"})
        self.assertFalse(gate.audit(bom(), data, ALLOWED, manifest)[0])

    def test_manifest_must_have_scanned_license_file(self):
        manifest = {"license": "MIT", "license_file": "LICENSE", "paths": ["src/**"]}
        self.assertFalse(gate.audit(bom(), scan(None), ALLOWED, manifest)[0])

    def test_path_traversal_not_covered(self):
        manifest = {"license": "MIT", "paths": ["**"]}
        for path in ("../foreign.c", "/usr/lib/libc.so", "src/../../foreign.c"):
            self.assertIsNone(gate.declared_source_license(path, manifest))

    def test_source_hashes_and_scan_inventory_must_agree(self):
        data = bom()
        source = component()
        source.update({"type": "file", "name": "src/main.cpp", "bom-ref": "dugres:source:src/main.cpp",
                       "hashes": [{"alg": "SHA-256", "content": "a" * 64}]})
        data["components"].append(source)
        evidence = scan()
        evidence["files"][0]["sha256"] = "a" * 64
        self.assertTrue(gate.audit(data, evidence, ALLOWED)[0])
        evidence["files"][0]["sha256"] = "b" * 64
        self.assertFalse(gate.audit(data, evidence, ALLOWED)[0])
        evidence["files"][0]["path"] = "src/other.cpp"
        self.assertFalse(gate.audit(data, evidence, ALLOWED)[0])

    def test_invalid_json_nonzero(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "allowed").write_text("MIT\n")
            (root / "bad.json").write_text("{not json}")
            output = io.StringIO()
            with redirect_stdout(output):
                result = gate.main([str(root / "bad.json"), str(root / "bad.json"), str(root / "allowed")])
            self.assertEqual(result, 1)
            self.assertIn("license policy: FAIL", output.getvalue())


class SourceInventoryTests(unittest.TestCase):
    def test_dependency_evidence_is_exact_and_does_not_overwrite_findings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "policy").mkdir()
            data = b"verified license bytes\n"
            (root / "LICENSE").write_bytes(data)
            commit = "1" * 40
            purl = f"pkg:github/example/project@{commit}"
            record = {"purl": purl, "license": "MIT",
                      "source_url": f"https://github.com/example/project/blob/{commit}/LICENSE",
                      "license_file": "LICENSE", "sha256": hashlib.sha256(data).hexdigest(),
                      "git_blob_sha1": hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()}
            (root / "policy/dependency-licenses.json").write_text(json.dumps({"schema_version": 1, "dependencies": [record]}))
            result = {"components": [{"name": "example/project", "version": commit, "purl": purl},
                                     {"name": "other", "purl": purl + "unknown"},
                                     {"name": "example/project", "version": commit, "purl": purl, "licenses": [{"expression": "GPL-3.0-only"}]}]}
            project_sbom.enrich_dependency_licenses(result, root)
            self.assertEqual(result["components"][0]["licenses"], [{"expression": "MIT"}])
            self.assertNotIn("licenses", result["components"][1])
            self.assertEqual(result["components"][2]["licenses"], [{"expression": "GPL-3.0-only"}])
            conflict = {"components": [{"name": "example/project", "version": "2" * 40, "purl": purl}]}
            with self.assertRaises(gate.PolicyError):
                project_sbom.enrich_dependency_licenses(conflict, root)
            (root / "LICENSE").write_bytes(b"tampered")
            with self.assertRaises(gate.PolicyError):
                project_sbom.enrich_dependency_licenses(result, root)

    def test_hash_inventory_preserves_syft_components(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "LICENSE").write_text("example")
            manifest = {"license": "MIT", "paths": ["LICENSE"]}
            result = project_sbom.enrich(copy.deepcopy(bom()), root, manifest, "0.1.0")
            self.assertEqual(result["components"][0]["name"], "example")
            self.assertEqual(result["components"][1]["name"], "LICENSE")
            self.assertEqual(len(result["components"][1]["hashes"][0]["content"]), 64)
            self.assertEqual(result["metadata"]["component"]["name"], "DUGRES")

    def test_uncovered_source_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "foreign.c").write_text("example")
            with self.assertRaises(gate.PolicyError):
                project_sbom.enrich(bom(), root, {"license": "MIT", "paths": ["LICENSE"]}, "0.1.0")

    def test_symlink_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "LICENSE").symlink_to("/etc/passwd")
            with self.assertRaises(gate.PolicyError):
                project_sbom.enrich(bom(), root, {"license": "MIT", "paths": ["LICENSE"]}, "0.1.0")


if __name__ == "__main__":
    unittest.main()
