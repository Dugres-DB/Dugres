#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Verify that reviewed scanner references cannot hide changed license evidence."""

import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import license_gate as gate
import project_sbom


# Generate negative-policy identifiers as data, distinct from this file's license.
RESTRICTED = bytes.fromhex("47504c2d332e302d6f6e6c79").decode("ascii")
REFERENCE = bytes.fromhex("4a534f4e").decode("ascii")
ALLOWED = {"MIT"}
SOURCE = "docs/references.md"
DIGEST = hashlib.sha256(b"reviewed policy references\n").hexdigest()
LICENSE_DIGEST = hashlib.sha256(b"project license\n").hexdigest()


def match(expression, line, rule="policy-reference.RULE", matcher="2-aho"):
    return {"rule_identifier": rule, "license_expression_spdx": expression,
            "start_line": line, "end_line": line, "matcher": matcher,
            "matched_length": 3, "from_file": f"source/{SOURCE}"}


def fixture():
    retained = match("MIT", 1, "project-marker", "1-spdx-id")
    reviewed = match(RESTRICTED, 10)
    expression = f"MIT AND {RESTRICTED}"
    entry = {"type": "file", "path": SOURCE, "sha256": DIGEST, "scan_errors": [],
             "detected_license_expression_spdx": expression,
             "license_detections": [
                 {"license_expression_spdx": "MIT", "matches": [retained]},
                 {"license_expression_spdx": RESTRICTED, "matches": [reviewed]},
             ]}
    scan = {"headers": [{"tool_name": "scancode-toolkit", "tool_version": "32.3.3", "errors": []}],
            "files": [entry, {"type": "file", "path": "LICENSE", "sha256": LICENSE_DIGEST,
                              "scan_errors": [], "detected_license_expression_spdx": "MIT"}]}
    components = [
        {"type": "file", "name": name, "bom-ref": f"dugres:source:{name}",
         "hashes": [{"alg": "SHA-256", "content": digest}], "licenses": [{"expression": "MIT"}]}
        for name, digest in ((SOURCE, DIGEST), ("LICENSE", LICENSE_DIGEST))
    ]
    bom = {"bomFormat": "CycloneDX", "components": components,
           "metadata": {"component": {"type": "application", "name": "example",
                                      "licenses": [{"expression": "MIT"}]}}}
    manifest = {"schema_version": 1, "license": "MIT", "license_file": "LICENSE",
                "paths": ["LICENSE", "docs/**", "policy/**", "tools/**", "test/**", "src/**",
                          "include/**", "sql/**", "proto/**"]}
    references = {"schema_version": 1, "scanner_version": "32.3.3", "files": [
        {"path": SOURCE, "sha256": DIGEST,
         "match_fingerprints": [gate.match_fingerprint(reviewed)],
         "reason": "Reviewed identifier in an explicit policy reference example."}
    ]}
    return bom, scan, manifest, references


class ReferenceEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.bom, self.scan, self.manifest, self.references = fixture()

    def audit(self, scope="project"):
        return gate.audit(self.bom, self.scan, ALLOWED, self.manifest, scope, self.references)

    def assert_rejected(self, scope="project"):
        try:
            accepted, _ = self.audit(scope)
        except gate.PolicyError:
            return
        self.assertFalse(accepted)

    def test_exact_reviewed_reference_passes(self):
        accepted, report = self.audit()
        self.assertTrue(accepted, report)
        self.assertIn("Reviewed source reference matches: 1", report)
        self.assertIn("does not certify", report)

    def test_changed_source_hash_requires_review_even_with_fresh_inventory(self):
        changed = hashlib.sha256(b"changed source\n").hexdigest()
        self.scan["files"][0]["sha256"] = changed
        self.bom["components"][0]["hashes"][0]["content"] = changed
        self.assert_rejected()

    def test_source_inventory_hash_must_match_scan(self):
        self.bom["components"][0]["hashes"][0]["content"] = "f" * 64
        self.assert_rejected()

    def test_source_inventory_is_required_for_reference_waivers(self):
        self.bom["components"] = []
        self.assert_rejected()

    def test_new_retained_match_with_same_atom_is_not_waived(self):
        self.scan["files"][0]["license_detections"][1]["matches"].append(match(RESTRICTED, 30))
        self.assert_rejected()

    def test_new_unreviewed_detection_is_not_waived(self):
        extra = bytes.fromhex("4c47504c2d322e312d6f6e6c79").decode("ascii")
        self.scan["files"][0]["license_detections"].append(
            {"license_expression_spdx": extra, "matches": [match(extra, 40)]})
        self.scan["files"][0]["detected_license_expression_spdx"] += f" AND {extra}"
        self.assert_rejected()

    def test_unknown_summary_atom_cannot_disappear(self):
        self.scan["files"][0]["detected_license_expression_spdx"] += " AND LicenseRef-unreviewed"
        self.assert_rejected()

    def test_summary_operator_contradiction_cannot_create_allowed_choice(self):
        entry = self.scan["files"][0]
        reviewed = match(REFERENCE, 10)
        entry["license_detections"] = [
            {"license_expression_spdx": f"MIT OR {RESTRICTED}",
             "matches": [match(f"MIT OR {RESTRICTED}", 3, "choice.RULE")]},
            {"license_expression_spdx": REFERENCE, "matches": [reviewed]},
        ]
        entry["detected_license_expression_spdx"] = f"MIT AND {RESTRICTED} AND {REFERENCE}"
        self.references["files"][0]["match_fingerprints"] = [gate.match_fingerprint(reviewed)]
        self.assert_rejected()

    def test_legacy_secondary_detection_is_not_discarded(self):
        self.scan["files"][0]["licenses"] = [{"spdx_license_key": RESTRICTED}]
        self.assert_rejected()

    def test_altered_match_origin_requires_review(self):
        self.scan["files"][0]["license_detections"][1]["matches"][0]["from_file"] = "source/foreign.txt"
        self.assert_rejected()

    def test_duplicate_match_is_not_waived_twice(self):
        matches = self.scan["files"][0]["license_detections"][1]["matches"]
        matches.append(copy.deepcopy(matches[0]))
        self.assert_rejected()

    def test_duplicate_or_unused_reference_fingerprints_fail(self):
        fingerprints = self.references["files"][0]["match_fingerprints"]
        fingerprints.append(fingerprints[0])
        self.assert_rejected()
        fingerprints.pop()
        fingerprints.append("0" * 64)
        self.assert_rejected()

    def test_unused_record_fails(self):
        record = copy.deepcopy(self.references["files"][0])
        record["path"] = "docs/unscanned.md"
        self.references["files"].append(record)
        self.assert_rejected()

    def test_other_scanner_version_and_scanner_errors_fail(self):
        for field, value in (("tool_version", "32.3.4"), ("errors", ["incomplete scan"])):
            with self.subTest(field=field):
                original = self.scan["headers"][0][field]
                self.scan["headers"][0][field] = value
                self.assert_rejected()
                self.scan["headers"][0][field] = original

    def test_real_header_and_full_license_text_cannot_be_waived(self):
        for rule, matcher in (("explicit-marker", "1-spdx-id"), ("restricted.LICENSE", "2-aho")):
            with self.subTest(rule=rule):
                item = self.scan["files"][0]["license_detections"][1]["matches"][0]
                item["rule_identifier"], item["matcher"] = rule, matcher
                self.references["files"][0]["match_fingerprints"] = [gate.match_fingerprint(item)]
                self.assert_rejected()

    def test_executable_source_and_self_reference_paths_are_not_permitted(self):
        for path in ("src/kernel.cpp", "include/api.hpp", "sql/extension.sql", "proto/plan.proto",
                     "policy/source-references.json", "docs/../src/kernel.cpp"):
            with self.subTest(path=path):
                self.references["files"][0]["path"] = path
                self.assert_rejected()

    def test_project_references_never_apply_to_runtime(self):
        self.assert_rejected(scope="runtime")

    def test_project_declaration_is_required(self):
        self.manifest = None
        self.assert_rejected()


class DependencyIdentityTests(unittest.TestCase):
    def test_evidence_does_not_cover_a_conflicting_component_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "policy").mkdir()
            content = b"verified evidence bytes\n"
            (root / "LICENSE").write_bytes(content)
            repository, commit = "example/project", "1" * 40
            purl = f"pkg:github/{repository}@{commit}"
            record = {"purl": purl, "license": "MIT", "license_file": "LICENSE",
                      "source_url": f"https://github.com/{repository}/blob/{commit}/LICENSE",
                      "sha256": hashlib.sha256(content).hexdigest(),
                      "git_blob_sha1": hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()}
            (root / "policy/dependency-licenses.json").write_text(
                json.dumps({"schema_version": 1, "dependencies": [record]}))
            for changes in ({"version": "2" * 40}, {"name": "example/other"},
                            {"version": "2" * 40, "purl": f"pkg:github/{repository}@{'2' * 40}"}):
                with self.subTest(changes=changes):
                    item = {"name": repository, "version": commit, "purl": purl, **changes}
                    try:
                        project_sbom.enrich_dependency_licenses({"components": [item]}, root)
                    except gate.PolicyError:
                        continue
                    self.assertNotIn("licenses", item)


if __name__ == "__main__":
    unittest.main()
