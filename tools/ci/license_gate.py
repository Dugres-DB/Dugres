#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Fail-closed SPDX policy checks for CycloneDX and ScanCode evidence."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import re
import sys
from pathlib import Path, PurePosixPath


class PolicyError(ValueError):
    pass


TOKEN = re.compile(r"\s*(\(|\)|[A-Za-z0-9][A-Za-z0-9.+:-]*)")
RUNTIME_LICENSES = frozenset({"GPL-3.0-only", "GPL-3.0-or-later"})
RUNTIME_EXCEPTION = "GCC-exception-3.1"


class ExpressionParser:
    def __init__(self, expression: str):
        if not isinstance(expression, str) or not expression.strip():
            raise PolicyError("missing SPDX expression")
        self.tokens: list[str] = []
        offset = 0
        while offset < len(expression):
            if not expression[offset:].strip():
                break
            match = TOKEN.match(expression, offset)
            if match is None:
                raise PolicyError(f"invalid SPDX syntax at position {offset}")
            self.tokens.append(match.group(1))
            offset = match.end()
        if len(self.tokens) > 512:
            raise PolicyError("SPDX expression is too complex")
        self.position = 0

    def peek(self) -> str | None:
        return self.tokens[self.position] if self.position < len(self.tokens) else None

    def take(self) -> str:
        token = self.peek()
        if token is None:
            raise PolicyError("unexpected end of SPDX expression")
        self.position += 1
        return token

    def parse(self):
        node = self.parse_or()
        if self.peek() is not None:
            raise PolicyError(f"unexpected SPDX token {self.peek()!r}")
        return node

    def parse_or(self):
        node = self.parse_and()
        while self.peek() == "OR":
            self.take()
            node = ("or", node, self.parse_and())
        return node

    def parse_and(self):
        node = self.parse_primary()
        while self.peek() == "AND":
            self.take()
            node = ("and", node, self.parse_primary())
        return node

    def parse_primary(self):
        token = self.take()
        if token == "(":
            node = self.parse_or()
            if self.take() != ")":
                raise PolicyError("unclosed SPDX parentheses")
        elif token in {"AND", "OR", "WITH", ")"}:
            raise PolicyError(f"unexpected SPDX token {token!r}")
        else:
            node = ("license", token)
        if self.peek() == "WITH":
            self.take()
            exception = self.take()
            if node[0] != "license" or exception in {"AND", "OR", "WITH", "(", ")"}:
                raise PolicyError("WITH requires one license and one exception")
            node = ("with", node[1], exception)
        return node


def evaluate_expression(expression: str, allowed: set[str]) -> tuple[bool, str]:
    """Return acceptance and the exact permitted branch selected for an OR."""
    node = ExpressionParser(expression).parse()

    def evaluate(value):
        kind = value[0]
        if kind == "license":
            name = value[1]
            return name in allowed and name != RUNTIME_EXCEPTION, name
        if kind == "with":
            license_name, exception = value[1:]
            accepted = (
                license_name in RUNTIME_LICENSES
                and exception == RUNTIME_EXCEPTION
                and exception in allowed
            )
            return accepted, f"{license_name} WITH {exception}"
        left_ok, left_text = evaluate(value[1])
        right_ok, right_text = evaluate(value[2])
        if kind == "or":
            if left_ok:
                return True, left_text
            if right_ok:
                return True, right_text
            return False, f"({left_text} OR {right_text})"
        return left_ok and right_ok, f"({left_text} AND {right_text})"

    return evaluate(node)


def expression_atoms(node) -> set[str]:
    if node[0] == "license":
        return {node[1]}
    if node[0] == "with":
        return {f"{node[1]} WITH {node[2]}"}
    return expression_atoms(node[1]) | expression_atoms(node[2])


def canonical_expression(node):
    if node[0] in {"license", "with"}:
        return node
    kind = node[0]
    terms = []

    def collect(value):
        if value[0] == kind:
            collect(value[1])
            collect(value[2])
        else:
            terms.append(canonical_expression(value))

    collect(node)
    unique = sorted(set(terms), key=repr)
    return unique[0] if len(unique) == 1 else (kind, tuple(unique))


def remove_expression_atoms(node, removed: set[str]):
    if node[0] in {"license", "with"}:
        return None if expression_atoms(node) <= removed else node
    left = remove_expression_atoms(node[1], removed)
    right = remove_expression_atoms(node[2], removed)
    if left is None:
        return right
    if right is None:
        return left
    return (node[0], left, right)


def render_expression(node) -> str:
    if node[0] == "license":
        return node[1]
    if node[0] == "with":
        return f"{node[1]} WITH {node[2]}"
    return f"({render_expression(node[1])} {node[0].upper()} {render_expression(node[2])})"


def match_fingerprint(match: dict, occurrence: int = 0) -> str:
    fields = [match.get(key) for key in (
        "rule_identifier", "license_expression_spdx", "start_line", "end_line",
        "matcher", "matched_length", "from_file",
    )]
    fields.append(occurrence)
    return hashlib.sha256(json.dumps(fields, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


class ReferencePolicy:
    """Review exact policy/test references without exempting a complete file."""

    def __init__(self, evidence: dict, scan: dict, scope: str, manifest):
        if scope != "project" or manifest is None:
            raise PolicyError("source references require project scope and explicit source declarations")
        if evidence.get("schema_version") != 1 or evidence.get("scanner_version") != "32.3.3":
            raise PolicyError("unsupported source reference evidence version")
        headers = scan.get("headers")
        if not isinstance(headers, list) or not headers or any(
            header.get("tool_name") != "scancode-toolkit" or header.get("tool_version") != evidence["scanner_version"]
            or header.get("errors") for header in headers
        ):
            raise PolicyError("source reference evidence requires the exact successful scanner version")
        records = evidence.get("files")
        if not isinstance(records, list):
            raise PolicyError("source reference file inventory must be an array")
        self.records = {}
        self.used_paths = set()
        self.report = []
        for record in records:
            if not isinstance(record, dict):
                raise PolicyError("invalid source reference record")
            path = record.get("path")
            permitted = isinstance(path, str) and (path == "Dockerfile" or any(
                path.startswith(prefix) for prefix in ("docs/", "policy/", "tools/ci/", "test/")
            ))
            if not permitted or ".." in PurePosixPath(path).parts or path == "policy/source-references.json" \
                    or declared_source_license(path, manifest) is None or path in self.records:
                raise PolicyError("source reference path is outside reviewed policy, documentation, build, or test files")
            signatures = record.get("match_fingerprints")
            if not isinstance(record.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", record["sha256"]) \
                    or not isinstance(signatures, list) or not signatures or len(set(signatures)) != len(signatures) \
                    or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value) for value in signatures) \
                    or not isinstance(record.get("reason"), str) or len(record["reason"]) < 10:
                raise PolicyError("source reference record needs an exact file hash, unique fingerprints, and review reason")
            self.records[path] = record

    def filter_entry(self, entry: dict) -> list[str]:
        path = entry["path"]
        record = self.records.get(path)
        if record is None:
            return file_expressions(entry)
        if entry.get("sha256") != record["sha256"]:
            raise PolicyError("reviewed source hash changed; reference evidence requires review")
        self.used_paths.add(path)
        pending = set(record["match_fingerprints"])
        detections = entry.get("license_detections")
        if not isinstance(detections, list) or not detections:
            raise PolicyError("reviewed references require individual scanner detections")
        expressions = []
        original_nodes = []
        occurrences = {}
        for detection in detections:
            expression = detection.get("license_expression_spdx")
            node = ExpressionParser(expression).parse()
            original_nodes.append(node)
            matches = detection.get("matches")
            if not isinstance(matches, list) or not matches:
                raise PolicyError("reviewed detection has no exact match evidence")
            reviewed_atoms = set()
            retained_atoms = set()
            for match in matches:
                identity = match_fingerprint(match)
                occurrence = occurrences.get(identity, 0)
                occurrences[identity] = occurrence + 1
                fingerprint = match_fingerprint(match, occurrence)
                atoms = expression_atoms(ExpressionParser(match.get("license_expression_spdx")).parse())
                if fingerprint in pending:
                    if match.get("matcher") == "1-spdx-id" or str(match.get("rule_identifier", "")).endswith(".LICENSE"):
                        raise PolicyError("explicit license headers and license texts cannot be reviewed as references")
                    pending.remove(fingerprint)
                    reviewed_atoms |= atoms
                    self.report.append(f"REFERENCE: {path}:{match.get('start_line')}-{match.get('end_line')} "
                                       f"{match.get('rule_identifier')} ({match.get('license_expression_spdx')}); {record['reason']}")
                else:
                    retained_atoms |= atoms
            remaining = remove_expression_atoms(node, reviewed_atoms - retained_atoms)
            if remaining is not None:
                expressions.append(render_expression(remaining))
        direct = entry.get("detected_license_expression_spdx")
        combined = original_nodes[0]
        for node in original_nodes[1:]:
            combined = ("and", combined, node)
        if not direct or canonical_expression(ExpressionParser(direct).parse()) != canonical_expression(combined):
            raise PolicyError("file license summary differs from individual detection evidence")
        legacy = entry.get("licenses", [])
        if not isinstance(legacy, list):
            raise PolicyError("legacy licenses must be an array")
        for match in legacy:
            if not isinstance(match, dict) or not match.get("spdx_license_key"):
                raise PolicyError("legacy license detection has no SPDX identifier")
            expressions.append(match["spdx_license_key"])
        if pending:
            raise PolicyError("reviewed source reference fingerprint is unused or changed")
        return expressions

    def finish(self):
        unused = self.records.keys() - self.used_paths
        if unused:
            raise PolicyError("unscanned source reference records: " + ", ".join(sorted(unused)))


def load_json(path: Path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PolicyError(f"cannot read {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise PolicyError(f"{path}: expected a JSON object")
    return value


def load_allowed(path: Path) -> set[str]:
    try:
        values = {
            line.split("#", 1)[0].strip()
            for line in path.read_text(encoding="utf-8").splitlines()
        } - {""}
    except OSError as exc:
        raise PolicyError(f"cannot read allowlist: {exc}") from exc
    if not values or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+:-]*", x) for x in values):
        raise PolicyError("allowlist is empty or contains invalid identifiers")
    return values


def component_expressions(component: dict) -> list[str]:
    licenses = component.get("licenses")
    if not isinstance(licenses, list) or not licenses:
        raise PolicyError("component has no declared SPDX licenses")
    expressions = []
    for item in licenses:
        if not isinstance(item, dict):
            raise PolicyError("invalid CycloneDX license entry")
        if "expression" in item and "license" not in item:
            expression = item["expression"]
        elif "license" in item and "expression" not in item:
            license_record = item["license"]
            if not isinstance(license_record, dict):
                raise PolicyError("invalid CycloneDX license record")
            expression = license_record.get("id")
            if not expression:
                raise PolicyError("license has no SPDX identifier")
        else:
            raise PolicyError("license entry must contain exactly one license or expression")
        if not isinstance(expression, str) or not expression.strip():
            raise PolicyError("empty component license expression")
        expressions.append(expression)
    return expressions


def check_sbom(bom: dict, allowed: set[str], check, errors: list[str]) -> int:
    if bom.get("bomFormat") != "CycloneDX":
        raise PolicyError("SBOM is not CycloneDX")
    components = bom.get("components", [])
    if not isinstance(components, list):
        raise PolicyError("SBOM components must be an array")
    metadata = bom.get("metadata", {})
    if not isinstance(metadata, dict):
        raise PolicyError("SBOM metadata must be an object")
    root = metadata.get("component")
    pending = ([root] if root is not None else []) + list(components)
    count = 0
    while pending:
        component = pending.pop()
        if not isinstance(component, dict):
            raise PolicyError("SBOM component must be an object")
        name = component.get("name", "<unnamed>")
        label = f"SBOM component {name}"
        count += 1
        try:
            for expression in component_expressions(component):
                check(expression, label)
        except PolicyError as exc:
            errors.append(f"{label}: {exc}")
        nested = component.get("components", [])
        if not isinstance(nested, list):
            raise PolicyError(f"{label}: nested components must be an array")
        pending.extend(nested)
    if count == 0:
        raise PolicyError("SBOM contains no component inventory")
    return count


def load_manifest(path: Path | None, allowed: set[str]):
    if path is None:
        return None
    manifest = load_json(path)
    if manifest.get("schema_version") != 1:
        raise PolicyError("unsupported source license manifest version")
    expression = manifest.get("license")
    accepted, _ = evaluate_expression(expression, allowed)
    paths = manifest.get("paths")
    if not accepted or not isinstance(paths, list) or not paths:
        raise PolicyError("invalid or disallowed source license declaration")
    for pattern in paths:
        if not isinstance(pattern, str) or pattern.startswith("/") or ".." in PurePosixPath(pattern).parts:
            raise PolicyError("source license patterns must be relative safe paths")
    return manifest


def declared_source_license(path: str, manifest) -> str | None:
    if manifest is None:
        return None
    normalized = PurePosixPath(path)
    if normalized.is_absolute() or ".." in normalized.parts:
        return None
    normalized_text = str(normalized)
    if any(fnmatch.fnmatchcase(normalized_text, pattern) for pattern in manifest["paths"]):
        return manifest["license"]
    return None


def file_expressions(entry: dict) -> list[str]:
    expressions: list[str] = []
    direct = entry.get("detected_license_expression_spdx")
    if direct:
        expressions.append(direct)
    detections = entry.get("license_detections", [])
    if not isinstance(detections, list):
        raise PolicyError("license_detections must be an array")
    for detection in detections:
        if not isinstance(detection, dict):
            raise PolicyError("invalid license detection")
        expression = detection.get("license_expression_spdx")
        if expression:
            expressions.append(expression)
        else:
            raise PolicyError("license detection has no SPDX expression")
    # Older ScanCode reports expose SPDX identifiers in individual matches.
    legacy = entry.get("licenses", [])
    if not isinstance(legacy, list):
        raise PolicyError("legacy licenses must be an array")
    for match in legacy:
        if not isinstance(match, dict) or not match.get("spdx_license_key"):
            raise PolicyError("legacy license detection has no SPDX identifier")
        expressions.append(match["spdx_license_key"])
    if not expressions and entry.get("detected_license_expression"):
        raise PolicyError("detected license has no SPDX expression")
    return list(dict.fromkeys(expressions))


def check_scan(scan: dict, manifest, check, errors: list[str], references=None) -> tuple[int, int]:
    files = scan.get("files")
    if not isinstance(files, list) or not files:
        raise PolicyError("ScanCode report contains no file inventory")
    file_count = declared_count = 0
    manifest_license_seen = manifest is None
    for entry in files:
        if not isinstance(entry, dict):
            raise PolicyError("ScanCode file entry must be an object")
        if entry.get("type") == "directory":
            continue
        path = entry.get("path")
        if entry.get("type") != "file" or not isinstance(path, str) or not path:
            raise PolicyError("ScanCode entry has no valid file type and path")
        file_count += 1
        label = f"source file {path}"
        try:
            if entry.get("scan_errors"):
                raise PolicyError("scanner reported an error")
            expressions = references.filter_entry(entry) if references else file_expressions(entry)
            if expressions:
                for expression in expressions:
                    check(expression, label)
                if manifest and path == manifest.get("license_file"):
                    manifest_license_seen = manifest["license"] in expressions
            else:
                declaration = declared_source_license(path, manifest)
                if declaration is None:
                    raise PolicyError("no detected license or explicit source declaration")
                check(declaration, label + " (project declaration)")
                declared_count += 1
        except PolicyError as exc:
            errors.append(f"{label}: {exc}")
    if file_count == 0:
        raise PolicyError("ScanCode inventory contains no files")
    if not manifest_license_seen:
        errors.append("source manifest license_file was not scanned with its declared SPDX license")
    if references:
        references.finish()
    return file_count, declared_count


def check_source_inventory(bom: dict, scan: dict, errors: list[str]):
    """Correlate the declared source hashes with ScanCode's independent inventory."""
    source_files = {}
    for component in bom.get("components", []):
        if not str(component.get("bom-ref", "")).startswith("dugres:source:"):
            continue
        path = component.get("name")
        hashes = component.get("hashes", [])
        sha256 = [item.get("content") for item in hashes
                  if isinstance(item, dict) and item.get("alg") == "SHA-256"]
        if not isinstance(path, str) or path in source_files or len(sha256) != 1 \
                or not isinstance(sha256[0], str) or not re.fullmatch(r"[0-9a-f]{64}", sha256[0]):
            raise PolicyError("declared source inventory has duplicate paths or invalid SHA-256 evidence")
        source_files[path] = sha256[0]
    if not source_files:
        return
    scanned_files = {}
    for entry in scan.get("files", []):
        if entry.get("type") != "file":
            continue
        path = entry["path"]
        if path in scanned_files:
            raise PolicyError(f"duplicate ScanCode file path {path}")
        scanned_files[path] = entry.get("sha256")
    for path, digest in source_files.items():
        if path not in scanned_files:
            errors.append(f"declared source file was not scanned: {path}")
        elif scanned_files[path] != digest:
            errors.append(f"source SHA-256 evidence differs or is missing: {path}")
    for path in scanned_files.keys() - source_files.keys():
        errors.append(f"scanned source file is absent from the SBOM: {path}")


def audit(bom: dict, scan: dict, allowed: set[str], manifest=None, scope="project", reference_evidence=None):
    errors: list[str] = []
    selections: list[str] = []

    def check(expression: str, label: str):
        accepted, selected = evaluate_expression(expression, allowed)
        if not accepted:
            raise PolicyError(f"disallowed SPDX expression {expression!r}")
        if "OR" in ExpressionParser(expression).tokens:
            selections.append(f"{label}: selected {selected} from {expression}")

    if reference_evidence is not None and not any(
        isinstance(component, dict) and str(component.get("bom-ref", "")).startswith("dugres:source:")
        for component in bom.get("components", [])
    ):
        raise PolicyError("source references require the complete hashed first-party SBOM inventory")
    references = ReferencePolicy(reference_evidence, scan, scope, manifest) if reference_evidence is not None else None
    component_count = check_sbom(bom, allowed, check, errors)
    file_count, declared_count = check_scan(scan, manifest, check, errors, references)
    check_source_inventory(bom, scan, errors)
    status = "FAIL" if errors else "PASS"
    lines = [
        f"DUGRES license policy: {status}",
        f"Audit scope: {scope}",
        f"CycloneDX components checked: {component_count}",
        f"ScanCode files checked: {file_count}",
        f"Files covered by explicit project declaration: {declared_count}",
    ]
    lines.extend(selections)
    if references:
        lines.append(f"Reviewed source reference matches: {len(references.report)}")
        lines.extend(references.report)
    lines.extend(f"ERROR: {error}" for error in errors)
    if scope == "project":
        lines.append("Project source evidence does not certify operating-system or runtime dependency licenses.")
    return not errors, "\n".join(lines) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sbom", type=Path)
    parser.add_argument("scan", type=Path)
    parser.add_argument("allowed", type=Path)
    parser.add_argument("--source-manifest", type=Path)
    parser.add_argument("--reference-manifest", type=Path)
    parser.add_argument("--scope", choices=("project", "runtime"), default="project")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    try:
        allowed = load_allowed(args.allowed)
        manifest = load_manifest(args.source_manifest, allowed)
        reference_evidence = load_json(args.reference_manifest) if args.reference_manifest else None
        accepted, report = audit(load_json(args.sbom), load_json(args.scan), allowed, manifest, args.scope, reference_evidence)
    except (PolicyError, RecursionError) as exc:
        accepted, report = False, f"DUGRES license policy: FAIL\nERROR: {exc}\n"
    if args.report:
        try:
            args.report.write_text(report, encoding="utf-8")
        except OSError as exc:
            print(f"cannot write license report: {exc}", file=sys.stderr)
            return 1
    print(report, end="")
    return 0 if accepted else 1


if __name__ == "__main__":
    raise SystemExit(main())
