#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Export immutable acquired Git sources and recursively pinned submodules."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import stat
import tarfile
import tempfile

from resolve_sources import anonymous_environment


def export_source(name, source, destination, lock):
    entry = next(item for item in json.loads(Path(lock).read_text())["sources"] if item["name"] == name)
    source, destination = Path(source), Path(destination)
    environment = anonymous_environment()

    def git(root, *arguments):
        command = ["git", "-c", "credential.helper=", "-c", "http.extraHeader=", "-C", str(root), *arguments]
        return subprocess.check_output(command, env=environment, stderr=subprocess.PIPE)

    def verify(root, commit, expected_origin=None):
        if Path(os.fsdecode(git(root, "rev-parse", "--show-toplevel")).strip()).resolve() != root.resolve():
            raise ValueError(f"{name}: acquired source root is missing")
        if git(root, "rev-parse", "HEAD").decode().strip() != commit:
            raise ValueError(f"{name}: acquired source differs from its immutable pin")
        origin = git(root, "remote", "get-url", "origin").decode().strip()
        if expected_origin is not None and origin != expected_origin:
            raise ValueError(f"{name}: acquired source origin differs from its immutable upstream")
        if git(root, "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=none").strip():
            raise ValueError(f"{name}: acquired source has tracked changes")
        modules = []
        for record in git(root, "ls-tree", "-r", "-z", commit).split(b"\0"):
            if not record:
                continue
            metadata, raw_path = record.split(b"\t", 1)
            mode, kind, object_id = metadata.split()
            if mode == b"160000":
                relative = Path(os.fsdecode(raw_path))
                if relative.is_absolute() or ".." in relative.parts:
                    raise ValueError(f"{name}: invalid submodule path")
                child = root / relative
                child_commit = object_id.decode()
                child_modules = verify(child, child_commit)
                modules.append({"path": relative.as_posix(), "commit": child_commit,
                                "modules": child_modules})
        return modules

    modules = verify(source, entry["commit"], entry["url"])
    identity = {key: entry[key] for key in ("name", "url", "commit")}
    marker = destination / ".dugres-source.json"
    existing = destination.exists()
    if existing:
        if (destination / ".git").exists():
            verify(destination, entry["commit"], entry["url"])
        elif not marker.is_file() or any(json.loads(marker.read_text()).get(key) != value for key, value in identity.items()):
            raise ValueError(f"{name}: existing build source has no matching provenance")

    def extract(root, commit, target, children):
        target.mkdir(parents=True, exist_ok=True)
        command = ["git", "-c", "credential.helper=", "-c", "http.extraHeader=", "-C", str(root),
                   "archive", "--format=tar", commit]
        process = subprocess.Popen(command, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
                archive.extractall(target, filter="data")
            process.stdout.close()
            if process.wait():
                raise ValueError(f"{name}: cannot export acquired source objects")
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait()
            process.stdout.close()
            process.stderr.close()
        for module in children:
            relative = Path(module["path"])
            extract(root / relative, module["commit"], target / relative, module["modules"])

    result = dict(identity, export_type="immutable-git-object-export", modules=modules,
                  source_build_completed=False)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".dugres-source-", dir=destination.parent) as temporary:
        stage = Path(temporary) / "source"
        extract(source, entry["commit"], stage, modules)
        if existing:
            # Build tools may add generated files, but every exported input must
            # still match fresh immutable objects. A provenance marker alone is
            # not evidence that a reused source file remained unchanged.
            def digest(path):
                value = hashlib.sha256()
                with path.open('rb') as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b''):
                        value.update(block)
                return value.digest()

            for expected in stage.rglob('*'):
                actual = destination / expected.relative_to(stage)
                try:
                    wanted, observed = expected.lstat(), actual.lstat()
                except FileNotFoundError:
                    raise ValueError(f"{name}: reused build source is missing an immutable input") from None
                if stat.S_IFMT(wanted.st_mode) != stat.S_IFMT(observed.st_mode):
                    raise ValueError(f"{name}: reused build source changed an immutable input type")
                if expected.is_symlink():
                    matches = os.readlink(expected) == os.readlink(actual)
                elif expected.is_file():
                    matches = (wanted.st_mode & 0o111) == (observed.st_mode & 0o111) and digest(expected) == digest(actual)
                else:
                    matches = True
                if not matches:
                    raise ValueError(f"{name}: reused build source differs from immutable objects")
            result['existing_source_inputs_verified'] = True
            return result
        (stage / marker.name).write_text(json.dumps(result, indent=2) + "\n")
        stage.replace(destination)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--lock", type=Path, default=Path(__file__).with_name("sources.lock.json"))
    args = parser.parse_args()
    print(json.dumps(export_source(args.name, args.source, args.destination, args.lock), indent=2))


if __name__ == "__main__":
    main()
