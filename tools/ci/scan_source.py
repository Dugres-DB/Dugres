#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Run ScanCode and explicitly scan regular files skipped by its VCS filter."""

import argparse
import json
from pathlib import Path
import subprocess
import tempfile

from license_gate import PolicyError, load_json


def run_scan(scanner: str, source: Path, bom: dict, output: Path, processes: int):
    expected = {
        component["name"]: component["hashes"][0]["content"]
        for component in bom.get("components", [])
        if str(component.get("bom-ref", "")).startswith("dugres:source:")
    }
    if not expected:
        raise PolicyError("source scanning requires a declared hashed source inventory")
    options = [scanner, "--info", "--license", "--copyright", "--package"]
    with tempfile.TemporaryDirectory(prefix="dugres-source-scan-") as directory:
        temporary = Path(directory)
        primary = temporary / "primary.json"
        subprocess.run(options + ["--strip-root", "--processes", str(processes),
                                  "--json-pp", str(primary), str(source)], check=True)
        report = load_json(primary)
        scanned = {entry.get("path") for entry in report.get("files", []) if entry.get("type") == "file"}
        for index, path in enumerate(sorted(expected.keys() - scanned)):
            target = source / path
            if not target.is_file() or target.is_symlink() or source.resolve() not in target.resolve().parents:
                raise PolicyError("supplemental scanner input is not a regular source file")
            extra = temporary / f"supplement-{index}.json"
            subprocess.run(options + ["--processes", "1", "--json-pp", str(extra), str(target)], check=True)
            supplemental = load_json(extra)
            files = [entry for entry in supplemental.get("files", []) if entry.get("type") == "file"]
            if len(files) != 1 or files[0].get("sha256") != expected[path]:
                raise PolicyError("supplemental scanner evidence does not match the declared source file")
            files[0]["path"] = path
            report["files"].append(files[0])
            report.setdefault("headers", []).extend(supplemental.get("headers", []))
            report.setdefault("license_detections", []).extend(supplemental.get("license_detections", []))
        output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scanner")
    parser.add_argument("source", type=Path)
    parser.add_argument("sbom", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--processes", type=int, default=2)
    args = parser.parse_args(argv)
    try:
        run_scan(args.scanner, args.source, load_json(args.sbom), args.output, args.processes)
    except (PolicyError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"source scanning failed: {exc}\n")


if __name__ == "__main__":
    main()
