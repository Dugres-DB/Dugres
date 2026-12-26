#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Read immutable Git index evidence from previously acquired source archives.

This module does not invoke Git, contact upstreams, extract files, or modify an
archive. Only the origin URL is retained from Git configuration; identity and
other local configuration fields are deliberately ignored.
"""

from __future__ import annotations

import configparser
import hashlib
from pathlib import Path, PurePosixPath
import posixpath
import re
import struct
import tarfile


class MetadataError(ValueError):
    """The archived Git evidence is malformed or unsupported."""


_OBJECT_ID = re.compile(r"[0-9a-fA-F]{40}\Z")
_MODES = {0o100644, 0o100755, 0o120000, 0o160000}


def _safe_path(value: str, *, allow_empty: bool = False) -> str:
    if allow_empty and not value:
        return value
    path = PurePosixPath(value)
    if not value or path.is_absolute() or any(part in {"", ".", ".."} for part in value.split("/")):
        raise MetadataError("unsafe path in archived Git metadata")
    return value


def parse_index(data: bytes) -> list[dict]:
    """Parse a complete SHA-1 Git index version 2 or 3, checking its checksum.

    Unsupported split/sparse-index required extensions are rejected rather than
    presenting an incomplete index as full source evidence. Full indexes whose
    individual entries have the skip-worktree flag remain supported.
    """
    if len(data) < 32:
        raise MetadataError("truncated Git index")
    signature, version, count = struct.unpack_from(">4sII", data)
    if signature != b"DIRC" or version not in (2, 3):
        raise MetadataError("only complete DIRC index versions 2 and 3 are supported")
    if hashlib.sha1(data[:-20]).digest() != data[-20:]:
        raise MetadataError("Git index trailing SHA-1 mismatch")

    limit = len(data) - 20
    offset = 12
    entries = []
    seen = set()
    for _ in range(count):
        start = offset
        if offset + 62 > limit:
            raise MetadataError("truncated Git index entry")
        mode = struct.unpack_from(">I", data, offset + 24)[0]
        object_id = data[offset + 40:offset + 60].hex()
        flags = struct.unpack_from(">H", data, offset + 60)[0]
        if flags & 0x3000:
            raise MetadataError("unmerged Git index stages are not source snapshot evidence")
        if mode not in _MODES:
            raise MetadataError("unsupported Git index file mode")
        offset += 62
        extended_flags = 0
        if flags & 0x4000:
            if version < 3 or offset + 2 > limit:
                raise MetadataError("invalid extended Git index flags")
            extended_flags = struct.unpack_from(">H", data, offset)[0]
            offset += 2
            if extended_flags & ~0x6000:
                raise MetadataError("unsupported extended Git index flags")
            if extended_flags & 0x2000:
                raise MetadataError("intent-to-add index entries are not immutable source evidence")
        end = data.find(b"\0", offset, limit)
        if end < 0:
            raise MetadataError("unterminated Git index path")
        raw_path = data[offset:end]
        length = flags & 0x0FFF
        if length != 0x0FFF and length != len(raw_path):
            raise MetadataError("Git index pathname length mismatch")
        if length == 0x0FFF and len(raw_path) < 0x0FFF:
            raise MetadataError("invalid long Git index pathname")
        path = _safe_path(raw_path.decode("utf-8", "surrogateescape"))
        if path in seen:
            raise MetadataError("duplicate Git index path")
        seen.add(path)
        padded_end = start + ((end + 1 - start + 7) // 8) * 8
        if padded_end > limit or any(data[end:padded_end]):
            raise MetadataError("invalid Git index entry padding")
        offset = padded_end
        entry = {"path": path, "mode": format(mode, "o"), "blob_sha1": object_id}
        if extended_flags & 0x4000:
            entry["skip_worktree"] = True
        entries.append(entry)

    while offset < limit:
        if offset + 8 > limit:
            raise MetadataError("truncated Git index extension")
        extension = data[offset:offset + 4]
        size = struct.unpack_from(">I", data, offset + 4)[0]
        offset += 8
        if not extension or not 65 <= extension[0] <= 90:
            raise MetadataError("unsupported required Git index extension")
        if size > limit - offset:
            raise MetadataError("truncated Git index extension payload")
        offset += size
    return entries


def _repository_file(archive_path: str, component_name: str) -> tuple[str, str] | None:
    prefix = component_name + "/.git/"
    if not archive_path.startswith(prefix):
        return None
    relative = archive_path[len(prefix):]
    _safe_path(relative)
    if relative.startswith("modules/"):
        # Every nested submodule Git directory adds another /modules/ segment.
        tail = relative[len("modules/"):]
        if "/refs/" in tail:
            repository, ref = tail.split("/refs/", 1)
            return _safe_path(repository), "refs/" + ref
        suffixes = ("/index", "/HEAD", "/config", "/packed-refs")
        for suffix in suffixes:
            if tail.endswith(suffix):
                return _safe_path(tail[:-len(suffix)]), suffix[1:]
        return None
    if relative in {"index", "HEAD", "config", "packed-refs"} or relative.startswith("refs/"):
        return "", relative
    return None


def _origin(config: bytes) -> str | None:
    parser = configparser.RawConfigParser(strict=False, allow_no_value=True)
    try:
        parser.read_string(config.decode("utf-8", "surrogateescape"))
        value = parser.get('remote "origin"', "url", fallback=None)
    except configparser.Error as error:
        raise MetadataError("cannot parse archived Git origin configuration") from error
    if value is not None:
        value = value.strip()
        if value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        if "\n" in value or "\r" in value:
            raise MetadataError("invalid multiline Git origin URL")
    return value


def _source_worktree(config: bytes, component_name: str, git_directory: str) -> str:
    """Resolve Git's relative core.worktree against its archived Git directory."""
    parser = configparser.RawConfigParser(strict=False, allow_no_value=True)
    try:
        parser.read_string(config.decode("utf-8", "surrogateescape"))
        value = parser.get("core", "worktree", fallback=None)
    except configparser.Error as error:
        raise MetadataError("cannot parse archived Git worktree mapping") from error
    if not value:
        raise MetadataError("nested Git repository has no worktree mapping")
    value = value.strip()
    if value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
    if value.startswith("/") or "\0" in value:
        raise MetadataError("nested Git worktree mapping is not relative")
    resolved = posixpath.normpath(posixpath.join(component_name, git_directory, value))
    prefix = component_name + "/"
    if not resolved.startswith(prefix):
        raise MetadataError("nested Git worktree mapping escapes component")
    source_path = _safe_path(resolved[len(prefix):])
    if ".git" in source_path.split("/"):
        raise MetadataError("nested Git worktree mapping points into Git metadata")
    return source_path


def _resolve_head(files: dict[str, bytes]) -> str | None:
    raw = files.get("HEAD")
    if raw is None:
        return None
    value = raw.decode("ascii", "strict").strip()
    if _OBJECT_ID.fullmatch(value):
        return value.lower()
    refs = {}
    for name, data in files.items():
        if name.startswith("refs/"):
            object_id = data.decode("ascii", "strict").strip()
            if _OBJECT_ID.fullmatch(object_id):
                refs[name] = object_id.lower()
    for line in files.get("packed-refs", b"").decode("ascii", "strict").splitlines():
        if not line or line.startswith(("#", "^")):
            continue
        parts = line.split()
        if len(parts) != 2 or not _OBJECT_ID.fullmatch(parts[0]):
            raise MetadataError("invalid packed Git reference")
        _safe_path(parts[1])
        refs.setdefault(parts[1], parts[0].lower())
    visited = set()
    while value.startswith("ref: "):
        reference = _safe_path(value[len("ref: "):])
        if not reference.startswith("refs/") or reference in visited:
            raise MetadataError("invalid symbolic Git HEAD")
        visited.add(reference)
        if reference in refs:
            return refs[reference]
        nested = files.get(reference)
        if nested is None:
            raise MetadataError("archived Git HEAD reference is missing")
        value = nested.decode("ascii", "strict").strip()
    if not _OBJECT_ID.fullmatch(value):
        raise MetadataError("invalid archived Git HEAD")
    return value.lower()


def collect_git_metadata(archive_path: Path, component_name: str) -> dict[str, dict]:
    """Read root/nested repository index evidence from a source Git archive.

    Repository keys are source-relative paths, with the empty key denoting the
    component root. Config fields other than origin URL are never returned.
    """
    _safe_path(component_name)
    if "/" in component_name:
        raise MetadataError("component name must be a single path segment")
    repositories = {}
    metadata = {}
    seen = set()
    with tarfile.open(archive_path, "r|gz") as archive:
        for member in archive:
            if member.isdir():
                continue
            located = _repository_file(member.name, component_name)
            if located is None:
                continue
            if not member.isfile():
                raise MetadataError("Git metadata must be archived as regular files")
            key, name = located
            if (key, name) in seen:
                raise MetadataError("duplicate archived Git metadata path")
            seen.add((key, name))
            maximum = 256 * 1024 * 1024 if name == "index" else 4 * 1024 * 1024
            if member.size > maximum:
                raise MetadataError("archived Git metadata exceeds supported size")
            stream = archive.extractfile(member)
            if stream is None:
                raise MetadataError("cannot read archived Git metadata")
            data = stream.read()
            if len(data) != member.size:
                raise MetadataError("truncated archived Git metadata")
            record = repositories.setdefault(key, {
                "path": key, "head": None, "origin": None, "index_sha256": None,
                "index_entries": [], "index_present": False,
            })
            if name == "index":
                entries = parse_index(data)
                record.update(index_sha256=hashlib.sha256(data).hexdigest(),
                              index_entries=entries, index_present=True,
                              index_version=struct.unpack_from(">I", data, 4)[0],
                              index_entry_count=len(entries))
            else:
                metadata.setdefault(key, {})[name] = data
    if "" not in repositories:
        raise MetadataError("archive has no root Git metadata")
    resolved_repositories = {}
    for key, record in repositories.items():
        files = metadata.get(key, {})
        if key and "config" not in files:
            # logs/HEAD and logs/refs/* resemble metadata filenames, but their
            # parent directory is not a repository Git directory.
            continue
        git_directory = ".git" if not key else ".git/modules/" + key
        record["archive_git_directory"] = component_name + "/" + git_directory
        resolved_key = key
        mapping_error = None
        if key:
            try:
                resolved_key = _source_worktree(files["config"], component_name, git_directory)
            except MetadataError as error:
                # Preserve evidence of an incomplete clone, without calling an
                # unproved metadata namespace a checked-out source path.
                resolved_key = key.replace("/modules/", "/")
                mapping_error = str(error)
        try:
            record["head"] = _resolve_head(files)
        except (UnicodeError, MetadataError) as error:
            if key == "":
                raise MetadataError("invalid root Git HEAD evidence") from error
            # An interrupted optional submodule clone can leave an empty or
            # unresolved HEAD. Retain its source bytes without claiming that
            # repository was checked out at its parent's immutable gitlink.
            record["head"] = None
            record["head_error"] = "invalid or incomplete archived Git HEAD"
        if "config" in files:
            try:
                record["origin"] = _origin(files["config"])
            except MetadataError:
                if key == "":
                    raise
                record["origin_error"] = "invalid or incomplete archived Git origin"
        if mapping_error:
            record["unmapped_git_head"] = record["head"]
            record["head"] = None
            record["worktree_mapping_error"] = mapping_error
        record["path"] = resolved_key
        record["source_path_verified"] = not mapping_error
        if resolved_key in resolved_repositories:
            raise MetadataError("duplicate archived repository source path")
        resolved_repositories[resolved_key] = record
    return resolved_repositories
