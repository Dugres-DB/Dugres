#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Add a declared, hashed first-party inventory to a Syft CycloneDX report."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re

from license_gate import PolicyError, declared_source_license, load_allowed, load_json, load_manifest


EXCLUDED_DIRECTORIES = {".git", "__pycache__", ".pytest_cache", ".venv", "build", "_build"}


def enrich_dependency_licenses(bom: dict, source: Path):
    evidence_path = source / "policy/dependency-licenses.json"
    if not evidence_path.exists():
        return
    evidence = load_json(evidence_path)
    records = evidence.get("dependencies")
    if evidence.get("schema_version") != 1 or not isinstance(records, list):
        raise PolicyError("invalid dependency license evidence schema")
    indexed = {}
    for record in records:
        if not isinstance(record, dict):
            raise PolicyError("dependency license evidence must be an object")
        purl = record.get("purl")
        match = re.fullmatch(r"pkg:github/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)@([0-9a-f]{40})", purl or "")
        if match is None or purl in indexed:
            raise PolicyError("dependency evidence needs a unique GitHub package pinned by full commit")
        repository, commit = match.groups()
        if record.get("source_url") != f"https://github.com/{repository}/blob/{commit}/LICENSE":
            raise PolicyError("dependency license URL does not match the pinned package")
        license_name = record.get("license")
        if not isinstance(license_name, str) or not license_name:
            raise PolicyError("dependency evidence has no SPDX expression")
        local = record.get("license_file")
        if not isinstance(local, str) or PurePosixPath(local).is_absolute() or ".." in PurePosixPath(local).parts:
            raise PolicyError("dependency license file must be a safe relative path")
        path = source / local
        if path.is_symlink() or source.resolve() not in path.resolve().parents:
            raise PolicyError("dependency license evidence escapes the source root")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != record.get("sha256"):
            raise PolicyError(f"dependency license SHA-256 mismatch: {local}")
        git_blob = hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()
        if git_blob != record.get("git_blob_sha1"):
            raise PolicyError(f"dependency license Git blob mismatch: {local}")
        indexed[purl] = (record, repository, commit)
    pending = list(bom.get("components", []))
    while pending:
        component = pending.pop()
        if not isinstance(component, dict):
            raise PolicyError("SBOM component must be an object")
        pending.extend(component.get("components", []))
        known = indexed.get(component.get("purl"))
        if known is None:
            continue
        record, repository, commit = known
        if component.get("name") != repository or component.get("version") != commit:
            raise PolicyError("dependency package name or version conflicts with pinned license evidence")
        if component.get("licenses") not in (None, []):
            continue
        component["licenses"] = [{"expression": record["license"]}]
        properties = component.setdefault("properties", [])
        references = component.setdefault("externalReferences", [])
        if not isinstance(properties, list) or not isinstance(references, list):
            raise PolicyError("invalid dependency SBOM evidence fields")
        properties.append({"name": "dugres:license:origin", "value": "policy/dependency-licenses.json"})
        references.append({"type": "license", "url": record["source_url"],
                           "hashes": [{"alg": "SHA-256", "content": record["sha256"]}]})


def enrich(bom: dict, source: Path, manifest: dict, version: str) -> dict:
    if bom.get("bomFormat") != "CycloneDX":
        raise PolicyError("input must be a Syft CycloneDX report")
    components = bom.setdefault("components", [])
    if not isinstance(components, list):
        raise PolicyError("SBOM components must be an array")
    metadata = bom.setdefault("metadata", {})
    if not isinstance(metadata, dict):
        raise PolicyError("SBOM metadata must be an object")
    enrich_dependency_licenses(bom, source)
    metadata["component"] = {
        "type": "application",
        "bom-ref": "dugres:project",
        "name": "DUGRES",
        "version": version,
        "licenses": [{"expression": manifest["license"]}],
        "properties": [
            {"name": "dugres:audit:scope", "value": "first-party source"},
            {"name": "dugres:license:origin", "value": "policy/source-license.json"},
        ],
    }
    count = 0
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        if any(part in EXCLUDED_DIRECTORIES for part in relative.parts):
            continue
        if path.is_symlink():
            raise PolicyError(f"source inventory refuses symlink {relative}")
        if not path.is_file():
            continue
        license_expression = declared_source_license(relative.as_posix(), manifest)
        if license_expression is None:
            raise PolicyError(f"source file has no project declaration: {relative}")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while block := stream.read(1024 * 1024):
                digest.update(block)
        components.append({
            "type": "file",
            "bom-ref": f"dugres:source:{relative.as_posix()}",
            "name": relative.as_posix(),
            "hashes": [{"alg": "SHA-256", "content": digest.hexdigest()}],
            "licenses": [{"expression": license_expression}],
            "properties": [{"name": "dugres:license:origin", "value": "project declaration"}],
        })
        count += 1
    if not count:
        raise PolicyError("source inventory is empty")
    return bom


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("syft_sbom", type=Path)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--version", required=True)
    args = parser.parse_args(argv)
    try:
        source = args.source.resolve(strict=True)
        allowed = load_allowed(source / "policy/allowed-licenses.txt")
        manifest = load_manifest(source / "policy/source-license.json", allowed)
        bom = enrich(load_json(args.syft_sbom), source, manifest, args.version)
        args.output.write_text(json.dumps(bom, indent=2) + "\n", encoding="utf-8")
    except (PolicyError, OSError) as exc:
        parser.exit(1, f"project source inventory failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
