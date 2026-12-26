#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Verify actual local source bytes against a locked, acquired Git checkout."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess

from resolve_sources import anonymous_environment


def verify_source(name, source, lock):
    source = source.resolve(strict=True)
    entries = json.loads(lock.read_text())["sources"]
    entry = next(item for item in entries if item["name"] == name)
    environment = anonymous_environment()
    command = ["git", "-c", "credential.helper=", "-c", "http.extraHeader=", "-C", str(source)]

    def git(*arguments):
        return subprocess.check_output(command + list(arguments), env=environment,
                                       stderr=subprocess.PIPE)

    if Path(git("rev-parse", "--show-toplevel").decode().strip()).resolve() != source:
        raise ValueError("source is not the root of its acquired Git checkout")
    if git("rev-parse", "HEAD").decode().strip() != entry["commit"]:
        raise ValueError("source HEAD differs from its immutable acquisition pin")
    if git("remote", "get-url", "origin").decode().strip() != entry["url"]:
        raise ValueError("source origin differs from its immutable upstream URL")
    if git("status", "--porcelain", "--untracked-files=no", "--ignore-submodules=none").strip():
        raise ValueError("tracked source has local changes")
    sparse = subprocess.run(command + ["config", "--bool", "core.sparseCheckout"],
                            env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if sparse.returncode not in (0, 1) or sparse.stdout.strip() == b"true":
        raise ValueError("source must be a complete, non-sparse checkout")
    count = 0
    for record in git("ls-files", "--stage", "-z").split(b"\0"):
        if not record:
            continue
        metadata, raw_path = record.split(b"\t", 1)
        mode, expected_blob, stage = metadata.split()
        if stage != b"0":
            raise ValueError("source has an unresolved index entry")
        path = source / os.fsdecode(raw_path)
        if mode == b"160000":
            # This verifier is used for framework sources without submodules.
            # Never count a populated directory as recursive source proof.
            raise ValueError("source requires a recursive submodule verifier")
        if mode == b"120000":
            if not path.is_symlink():
                raise ValueError("tracked source symlink is missing")
            body = os.fsencode(os.readlink(path))
        elif mode in (b"100644", b"100755"):
            if path.is_symlink() or not path.is_file():
                raise ValueError("tracked source file is missing or replaced")
            executable = bool(path.stat().st_mode & stat.S_IXUSR)
            if executable != (mode == b"100755"):
                raise ValueError("tracked source executable mode differs from its Git index")
            body = path.read_bytes()
        else:
            raise ValueError("unsupported tracked source mode")
        actual_blob = hashlib.sha1(f"blob {len(body)}\0".encode() + body).hexdigest().encode()
        if actual_blob != expected_blob:
            raise ValueError("tracked source bytes differ from the acquired Git index")
        count += 1
    if not count:
        raise ValueError("source checkout contains no verified files")
    return {"name": name, "url": entry["url"], "commit": entry["commit"],
            "source_root": str(source), "tracked_files_verified": count,
            "source_files_match_index": True, "source_build_completed": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--lock", type=Path, default=Path(__file__).with_name("sources.lock.json"))
    args = parser.parse_args()
    try:
        report = verify_source(args.name, args.source, args.lock)
    except (OSError, ValueError, StopIteration, subprocess.SubprocessError) as error:
        raise SystemExit(f"Source verification failed: {error}") from error
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
