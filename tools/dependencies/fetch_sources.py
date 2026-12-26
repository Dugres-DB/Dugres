#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Acquire immutable public source pins as populated, detached Git checkouts.

No upstream code is executed. A durable JSON report records successes and errors
per component, so one unavailable upstream does not discard earlier progress.
"""

import argparse
import concurrent.futures
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import threading
import time
import hashlib
import tarfile
import tempfile
import fcntl
from urllib.request import urlopen
from urllib.parse import urlsplit
import copy

from resolve_sources import anonymous_environment

PUBLIC_URL = re.compile(r"https://(?:github\.com|codeberg\.org)/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\.git")
REPORT_LOCK = threading.Lock()
ACQUISITION_ROOT = None
MINIMUM_FREE_BYTES = 256 * 1024 * 1024


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while block := source.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def execute(arguments, timeout=900):
    command = ["git", "-c", "credential.helper=", "-c", "http.extraHeader=",
               "-c", "protocol.file.allow=never", "-c", "protocol.ext.allow=never"]
    with subprocess.Popen(command + arguments, env=anonymous_environment(), text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True) as process:
        deadline = time.monotonic() + timeout
        while True:
            try:
                stdout, stderr = process.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                reason = None
                if time.monotonic() > deadline:
                    reason = "anonymous source operation timed out"
                if ACQUISITION_ROOT is not None and shutil.disk_usage(ACQUISITION_ROOT).free < MINIMUM_FREE_BYTES:
                    reason = "source acquisition stopped at the free-space reserve during operation"
                if reason:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.communicate()
                    raise RuntimeError(reason)
        if process.returncode:
            raise RuntimeError((stderr or stdout).strip()[-3000:])
        return stdout.rstrip("\n")


def inspect(source, directory):
    result = {"name": source["name"], "url": source["url"],
              "requested_ref": source.get("ref", source["commit"]),
              "locked_commit": source["commit"], "path": str(directory),
              "actual_head": None, "worktree_populated": False,
              "detached": False, "submodules": [], "completed": False}
    manifest = directory.with_name(directory.name + ".source.json")
    if manifest.exists():
        try:
            saved = json.loads(manifest.read_text(encoding="utf-8"))
            artifact = Path(saved["archive_path"])
            if saved["locked_commit"] != source["commit"]:
                raise ValueError("saved source artifact does not match immutable commit pin")
            if saved.get("acquisition_type") == "verified-source-snapshot":
                from source_snapshot import verify_snapshot, verify_restored_snapshot, MANIFEST_NAME
                snapshot = verify_snapshot(artifact, saved["archive_sha256"])
                if snapshot["locked_commit"] != source["commit"]:
                    raise ValueError("source snapshot manifest does not match immutable commit pin")
                saved["actual_head"] = None
                saved["is_git_checkout"] = False
                saved["worktree_populated"] = False
                saved["source_files_populated"] = False
                if (directory / ".git").exists():
                    saved["active_git_checkout_path"] = str(directory)
                elif (directory / MANIFEST_NAME).exists():
                    verify_restored_snapshot(directory, snapshot)
                    saved["source_files_populated"] = True
                    saved["path"] = str(directory)
                return saved
            if not (directory / ".git").exists() and artifact.exists() and sha256_file(artifact) == saved["archive_sha256"]:
                if source.get("postgresql_18_evidence"):
                    saved["postgresql_18_evidence"] = source["postgresql_18_evidence"]
                return saved
        except (OSError, ValueError, KeyError, tarfile.TarError) as error:
            result.update(status="error", error="source artifact inspection failed: " + str(error))
            return result
    if not (directory / ".git").exists():
        result["status"] = "not-acquired"
        return result
    try:
        result["actual_head"] = execute(["-C", str(directory), "rev-parse", "HEAD"])
        result["origin"] = execute(["-C", str(directory), "remote", "get-url", "origin"])
        result["detached"] = execute(["-C", str(directory), "rev-parse", "--abbrev-ref", "HEAD"]) == "HEAD"
        tracked = execute(["-C", str(directory), "ls-files", "-z"]).split("\0")
        result["tracked_files"] = len([name for name in tracked if name])
        result["sparse_checkout"] = (directory / ".git/info/sparse-checkout").exists()
        # Every non-gitlink tracked path must exist; empty no-checkout repos fail.
        missing = []
        files = execute(["-C", str(directory), "ls-files", "--stage", "-z"]).split("\0")
        for item in files:
            if not item:
                continue
            metadata, name = item.split("\t", 1)
            if not metadata.startswith("160000 ") and not os.path.lexists(directory / name):
                missing.append(name)
        result["missing_tracked_files"] = len(missing)
        result["worktree_populated"] = result["tracked_files"] > 0 and not missing
        changes = execute(["-C", str(directory), "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=all"])
        result["tracked_changes"] = len(changes.splitlines())
        result["worktree_matches_head"] = not changes
        if (directory / ".gitmodules").exists():
            for line in execute(["-C", str(directory), "submodule", "status", "--recursive"]).splitlines():
                state, text = line[:1], line[1:]
                fields = text.split()
                result["submodules"].append({"path": fields[1], "commit": fields[0],
                                              "initialized": state != "-", "matches_pin": state == " "})
        result["root_checkout_complete"] = (result["actual_head"] == source["commit"] and result["origin"] == source["url"] and result["detached"] and result["worktree_populated"] and result["worktree_matches_head"])
        result["submodules_completed"] = all(item["matches_pin"] for item in result["submodules"])
        result["completed"] = (result["actual_head"] == source["commit"] and
                               result["origin"] == source["url"] and result["detached"] and
                               result["worktree_populated"] and result["worktree_matches_head"] and
                               all(item["matches_pin"] for item in result["submodules"]))
        result["status"] = "complete" if result["completed"] else "incomplete"
        if source.get("postgresql_18_evidence"):
            result["postgresql_18_evidence"] = source["postgresql_18_evidence"]
        if manifest.exists():
            saved = json.loads(manifest.read_text(encoding="utf-8"))
            artifact = Path(saved.get("archive_path", "/nonexistent"))
            if artifact.is_file() and saved.get("locked_commit") == source["commit"] and sha256_file(artifact) == saved.get("archive_sha256"):
                for key in ("archive_path", "archive_sha256", "archive_members", "verified_checkout_before_archiving", "acquisition_type"):
                    if key in saved:
                        result[key] = saved[key]
                result["status"] = "complete-with-archive" if result["completed"] else "incomplete-with-archive"
    except (RuntimeError, subprocess.TimeoutExpired) as error:
        result["status"] = "error"
        result["error"] = str(error)
    return result


def write_report(path, lock_path, entries):
    with REPORT_LOCK, path.with_name(path.name + ".lock").open("a") as lock_handle:
        fcntl.flock(lock_handle, fcntl.LOCK_EX)
        previous = {}
        if path.exists():
            try:
                previous = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                pass
        by_name = {item["name"]: item for item in previous.get("sources", [])}
        by_name.update({item["name"]: item for item in entries})
        document = {"format_version": 2,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "lock_path": str(lock_path.resolve()),
                    "notes": "Acquisition evidence only; licenses and integration compatibility are not verified. No upstream code was executed.",
                    "summary": {
                        "recorded_sources": len(by_name),
                        "root_or_requested_components_acquired": sum(bool(item.get("root_checkout_complete") or item.get("completed") or item.get("verified_checkout_before_archiving")) for item in by_name.values()),
                        "strictly_complete_including_reported_submodules": sum(bool(item.get("completed")) for item in by_name.values()),
                        "incomplete_submodules": sorted(item["name"] for item in by_name.values() if any(not module["matches_pin"] for module in item.get("submodules", []))),
                        "persistent_source_archives": sum(bool(item.get("archive_path") and str(item["archive_path"]).startswith("/workspace/")) for item in by_name.values())},
                    "sources": sorted(by_name.values(), key=lambda item: item["name"])}
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)


def acquire(source, options):
    directory = options.destination / source["name"]
    try:
        if not re.fullmatch(r"[a-z0-9-]+", source["name"]) or not re.fullmatch(r"[0-9a-f]{40}", source["commit"]):
            raise RuntimeError("invalid locked source identifier")
        if not PUBLIC_URL.fullmatch(source["url"]):
            raise RuntimeError("source acquisition requires an explicit public HTTPS repository")
        current = inspect(source, directory)
        if current.get("archive_path") and not options.restore_archives:
            return current
        if current.get("archive_path") and options.restore_archives and current.get("acquisition_type") == "verified-source-snapshot":
            from source_snapshot import restore_snapshot, MANIFEST_NAME
            if (directory / MANIFEST_NAME).exists():
                return current
            restore_snapshot(current["archive_path"], options.destination, current["archive_sha256"])
            return inspect(source, directory)
        if current.get("archive_path") and options.restore_archives:
            with tarfile.open(current["archive_path"], "r:gz") as archive:
                archive.extractall(options.destination, filter="data")
            current = inspect(source, directory)
        if current["completed"] or options.inspect_only:
            return current
        if shutil.disk_usage(options.destination).free < options.minimum_free_mib * 1024 * 1024:
            raise RuntimeError("source acquisition stopped at the free-space reserve")
        directory.mkdir(parents=True, exist_ok=True)
        if not (directory / ".git").exists():
            execute(["init", str(directory)])
            execute(["-C", str(directory), "remote", "add", "origin", source["url"]])
        if execute(["-C", str(directory), "remote", "get-url", "origin"]) != source["url"]:
            raise RuntimeError("existing source checkout has an unexpected origin")
        print(f"Fetching {source['name']} {source['commit']}", flush=True)
        execute(["-C", str(directory), "fetch", "--depth=1", "--no-tags", "origin", source["commit"]])
        commit = execute(["-C", str(directory), "rev-parse", "FETCH_HEAD"])
        if commit != source["commit"]:
            raise RuntimeError("fetched source does not match its immutable pin")
        # Refuse to discard user edits in an existing populated worktree.
        if current["worktree_populated"] and execute(["-C", str(directory), "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=all"]):
            raise RuntimeError("existing source checkout has local changes")
        execute(["-C", str(directory), "checkout", "--detach", commit])
        execute(["-C", str(directory), "update-ref", "refs/dugres/locked", commit])
        if (directory / ".gitmodules").exists() and options.submodules:
            execute(["-C", str(directory), "submodule", "update", "--init", "--recursive", "--depth=1", "--jobs=1"], timeout=3600)
        current = inspect(source, directory)
        print(f"{source['name']}: {current['status']}; populated={current['worktree_populated']}; submodules={len(current['submodules'])}", flush=True)
        return current
    except (RuntimeError, OSError, ValueError, tarfile.TarError, subprocess.TimeoutExpired) as error:
        current = inspect(source, directory)
        current["status"] = "error"
        current["completed"] = False
        current["error"] = str(error)
        print(f"{source['name']}: ERROR {str(error)[:300]}", flush=True)
        return current


def archive_checkout(entry, options):
    """Retain actual acquired Git sources in a validated archive to save disk."""
    if not entry.get("worktree_populated") or not (entry.get("completed") or (options.archive_root_completed and entry.get("root_checkout_complete"))):
        return entry
    original_directory = Path(entry["path"])
    directory = original_directory.resolve()
    final = options.destination / (entry["name"] + ".source.tar.gz")
    scratch = Path(tempfile.mkdtemp(prefix="dugres-source-", dir=options.archive_staging))
    temporary = scratch / final.name
    try:
        with tarfile.open(temporary, "w:gz", compresslevel=3) as archive:
            archive.add(directory, arcname=entry["name"])
        with tarfile.open(temporary, "r:gz") as archive:
            members = archive.getmembers()
            if not any(item.name == entry["name"] + "/.git/HEAD" for item in members):
                raise RuntimeError("source archive omitted Git acquisition evidence")
        digest = sha256_file(temporary)
        if options.keep_worktree and shutil.disk_usage(options.destination).free < temporary.stat().st_size + MINIMUM_FREE_BYTES:
            raise RuntimeError("insufficient disk reserve to retain worktree plus archive")
        if not options.keep_worktree:
            shutil.rmtree(directory)
            if original_directory.is_symlink():
                original_directory.unlink()
        if temporary.stat().st_dev == final.parent.stat().st_dev:
            temporary.replace(final)
        else:
            if shutil.disk_usage(options.destination).free < temporary.stat().st_size + MINIMUM_FREE_BYTES:
                raise RuntimeError("insufficient free-space reserve for source archive copy")
            partial = final.with_name(final.name + ".copying")
            shutil.copyfile(temporary, partial)
            if sha256_file(partial) != digest:
                raise RuntimeError("copied source archive checksum mismatch")
            partial.replace(final)
            temporary.unlink()
    except (OSError, RuntimeError, tarfile.TarError) as error:
        # Keep the validated staged source if persistent storage becomes unavailable.
        # In particular, never remove the sole surviving source artifact on failure.
        entry["staged_archive_path"] = str(temporary)
        raise RuntimeError(f"{error}; source archive retained at {temporary}") from error
    else:
        shutil.rmtree(scratch)
    entry.update(acquisition_type="verified-git-checkout-archive", archive_path=str(final),
                 archive_sha256=digest, archive_members=len(members), path=None,
                 worktree_populated=options.keep_worktree, verified_checkout_before_archiving=True,
                 status="archived" if entry["completed"] else "archived-incomplete-submodules")
    if options.keep_worktree:
        entry["path"] = str(original_directory)
        entry["status"] = "complete-with-archive" if entry["completed"] else "incomplete-with-archive"
    manifest = final.with_name(entry["name"] + ".source.json")
    manifest.write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")
    return entry


def acquire_tarball(source, options):
    """Acquire an independently checksum-locked authoritative source archive."""
    directory = options.destination / source["name"]
    archive_path = options.destination / Path(urlsplit(source["url"]).path).name
    entry = {"name": source["name"], "url": source["url"], "requested_ref": archive_path.name,
             "locked_sha256": source["sha256"], "actual_head": None, "path": str(directory),
             "archive_path": str(archive_path), "acquisition_type": "verified-source-archive",
             "worktree_populated": False, "submodules": [], "completed": False}
    try:
        if not re.fullmatch(r"[a-z0-9-]+", source["name"]) or not re.fullmatch(r"[0-9a-f]{64}", source["sha256"]):
            raise RuntimeError("invalid source archive pin")
        if not source["url"].startswith("https://www.thrysoee.dk/editline/libedit-"):
            raise RuntimeError("unapproved authoritative source archive URL")
        if not archive_path.exists() and not options.inspect_only:
            temporary = archive_path.with_name(archive_path.name + ".download")
            with urlopen(source["url"], timeout=90) as response, temporary.open("wb") as output:
                while block := response.read(1024 * 1024):
                    if shutil.disk_usage(options.destination).free < MINIMUM_FREE_BYTES:
                        raise RuntimeError("source archive download stopped at free-space reserve")
                    output.write(block)
            temporary.replace(archive_path)
        digest = sha256_file(archive_path)
        if digest != source["sha256"]:
            raise RuntimeError("source archive checksum does not match immutable lock")
        entry["actual_sha256"] = digest
        with tarfile.open(archive_path, "r:gz") as archive:
            members = []
            for item in archive.getmembers():
                parts = Path(item.name).parts[1:]
                if not parts:
                    continue
                item = copy.copy(item)
                item.name = str(Path(*parts))
                members.append(item)
            if not options.inspect_only:
                directory.mkdir(parents=True, exist_ok=True)
                for item in members:
                    if os.path.lexists(directory / item.name):
                        continue
                    if shutil.disk_usage(options.destination).free < MINIMUM_FREE_BYTES:
                        raise RuntimeError("source archive extraction stopped at free-space reserve")
                    archive.extract(item, directory, filter="data")
        expected = [item for item in members if item.isfile() or item.issym()]
        entry["source_files"] = len(expected)
        entry["worktree_populated"] = bool(expected) and all(os.path.lexists(directory / item.name) for item in expected)
        entry["completed"] = entry["worktree_populated"]
        entry["status"] = "complete" if entry["completed"] else "incomplete"
    except (OSError, RuntimeError, ValueError) as error:
        entry["status"] = "error"
        entry["error"] = str(error)
    return entry


def acquire_and_archive(source, options):
    if "sha256" in source:
        return acquire_tarball(source, options)
    result = acquire(source, options)
    if options.source_snapshot:
        try:
            return snapshot_cached_archive(result, options)
        except (OSError, RuntimeError, ValueError, tarfile.TarError) as error:
            result["snapshot_error"] = str(error)
            print(f"{source['name']}: snapshot conversion failed: {error}", flush=True)
            return result
    if options.archive_completed:
        try:
            return archive_checkout(result, options)
        except (OSError, RuntimeError) as error:
            result["archive_error"] = str(error)
    return result


def atomic_entry_manifest(entry, destination):
    manifest = destination / (entry["name"] + ".source.json")
    temporary = manifest.with_name(manifest.name + ".tmp")
    temporary.write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")
    temporary.replace(manifest)


def publish_source_snapshot(prior, snapshot, staged, options):
    """Atomically reference a validated snapshot before dropping its old Git cache."""
    staged = Path(staged)
    original = Path(prior["archive_path"])
    final = options.destination / (prior["name"] + ".source.snapshot.tar.gz")
    digest = sha256_file(staged)
    if shutil.disk_usage(options.destination).free + original.stat().st_size < staged.stat().st_size + MINIMUM_FREE_BYTES:
        raise RuntimeError("insufficient persistent reserve even after replacing redundant Git archive")
    entry = dict(prior)
    entry.update(acquisition_type="verified-source-snapshot", is_git_checkout=False,
                 actual_head=None, acquired_git_head=snapshot["acquired_git_head"],
                 acquired_git_detached=prior.get("detached", True), detached=False,
                 path=None, worktree_populated=False, source_files_populated=False,
                 archive_path=str(staged), archive_sha256=digest, persistent=False,
                 original_git_archive_sha256=snapshot["source_git_archive_sha256"],
                 source_snapshot_manifest=prior["name"] + "/.dugres-source-manifest.json",
                 snapshot_file_count=len(snapshot["files"]),
                 root_source_complete=snapshot["source_files_complete"],
                 submodules_completed=snapshot["submodules_completed"],
                 submodules=[dict(item, commit=item["actual_head"] or item["expected_commit"])
                             for item in snapshot["gitlinks"]],
                 completed=snapshot["completed"],
                 status="source-snapshot" if snapshot["completed"] else "source-snapshot-incomplete-submodules")
    entry.pop("root_checkout_complete", None)
    entry.pop("origin", None)
    entry["notes"] = "Source snapshot contains actual acquired files and their full mode/Git-blob/SHA256 manifest. acquired_git_head is historical verified Git evidence; this artifact is not a Git checkout."
    # Both the old archive and the verified staged snapshot exist for this swap.
    atomic_entry_manifest(entry, options.destination)
    write_report(options.report, options.lock, [entry])
    # The report now points to the fully validated surviving source artifact.
    original.unlink()
    if shutil.disk_usage(options.destination).free < staged.stat().st_size + MINIMUM_FREE_BYTES:
        raise RuntimeError("persistent space changed; validated staged snapshot is retained and reported")
    copying = final.with_name(final.name + ".copying")
    shutil.copyfile(staged, copying)
    if sha256_file(copying) != digest:
        raise RuntimeError("persisted source snapshot checksum mismatch; staged snapshot retained")
    copying.replace(final)
    entry.update(archive_path=str(final), persistent=True)
    atomic_entry_manifest(entry, options.destination)
    write_report(options.report, options.lock, [entry])
    staged.unlink()
    sidecar = staged.with_name(staged.name + ".json")
    if sidecar.exists():
        sidecar.unlink()
    print(f"{entry['name']}: verified source snapshot {final.stat().st_size} bytes; free={shutil.disk_usage(options.destination).free}", flush=True)
    return entry


def snapshot_cached_archive(entry, options):
    if entry.get("acquisition_type") == "verified-source-snapshot":
        return entry
    if not entry.get("archive_path"):
        raise RuntimeError("source snapshot conversion requires an existing verified Git source archive")
    from source_snapshot import convert_git_archive
    original = Path(entry["archive_path"])
    if shutil.disk_usage(options.archive_staging).free - original.stat().st_size < 2 * 1024 * 1024 * 1024:
        raise RuntimeError("source snapshot conversion preserves a 2 GiB temporary-filesystem reserve")
    stage = options.archive_staging / (entry["name"] + ".source.snapshot.tar.gz")
    snapshot = convert_git_archive(original, entry, stage)
    return publish_source_snapshot(entry, snapshot, stage, options)


def main():
    global ACQUISITION_ROOT, MINIMUM_FREE_BYTES
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, default=Path("/workspace/dependencies"))
    parser.add_argument("--lock", type=Path, default=Path(__file__).with_name("sources.lock.json"))
    parser.add_argument("--report", type=Path)
    parser.add_argument("--archives-lock", type=Path, default=Path(__file__).with_name("source-archives.lock.json"))
    parser.add_argument("--restore-archives", action="store_true", help="Restore previously archived Git checkouts before completing them")
    parser.add_argument("--minimum-free-mib", type=int, default=256)
    parser.add_argument("--jobs", type=int, choices=(1, 2), default=2)
    parser.add_argument("--name", action="append", help="Acquire only named modules")
    parser.add_argument("--exclude", action="append", default=[])
    parser.add_argument("--submodules", action="store_true", help="Also initialize recursively pinned submodules")
    parser.add_argument("--inspect-only", action="store_true")
    parser.add_argument("--source-snapshot", action="store_true", help="Replace an acquired Git archive with a fully verified source snapshot that omits Git object databases")
    parser.add_argument("--archive-completed", action="store_true", help="Preserve verified sources as compressed Git checkout archives")
    parser.add_argument("--keep-worktree", action="store_true", help="Retain populated files after making durable source archive")
    parser.add_argument("--archive-root-completed", action="store_true", help="Allow archiving a verified root checkout while reporting missing optional submodules")
    parser.add_argument("--archive-staging", type=Path, default=Path("/dev/shm"))
    options = parser.parse_args()
    options.destination.mkdir(parents=True, exist_ok=True)
    ACQUISITION_ROOT = options.destination
    MINIMUM_FREE_BYTES = options.minimum_free_mib * 1024 * 1024
    options.report = options.report or options.destination / "acquisition.json"
    sources = json.loads(options.lock.read_text(encoding="utf-8"))["sources"]
    if options.archives_lock.exists():
        sources += json.loads(options.archives_lock.read_text(encoding="utf-8"))["archives"]
    unknown_names = set(options.name or []) - {source["name"] for source in sources}
    if unknown_names:
        parser.error("unknown locked source names: " + ", ".join(sorted(unknown_names)))
    selected = [source for source in sources if (not options.name or source["name"] in options.name) and source["name"] not in options.exclude]
    entries = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=options.jobs) as workers:
        futures = {workers.submit(acquire_and_archive, source, options): source for source in selected}
        for future in concurrent.futures.as_completed(futures):
            result = future.result()
            entries.append(result)
            write_report(options.report, options.lock, entries)
    complete = sum(item["completed"] for item in entries)
    print(f"Acquired {complete}/{len(entries)} complete source checkouts; report: {options.report}", flush=True)
    return 0 if complete == len(entries) else 1


if __name__ == "__main__":
    raise SystemExit(main())
