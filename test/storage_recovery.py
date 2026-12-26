#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise segment repair and encryption in a disposable local PostgreSQL.

Uses the caller's PGHOST/PGPORT/PGUSER/PGDATABASE and requires a superuser and
filesystem access as the server's OS owner. Never run against a live service.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import subprocess
import uuid


def sql(statement: str, *, succeeds: bool = True) -> str:
    result = subprocess.run(
        ["psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1"],
        input="SET dugres.delta_store=off;\n" + statement,
        text=True, capture_output=True, timeout=30, check=False,
    )
    if succeeds and result.returncode:
        raise AssertionError(result.stderr.strip())
    if not succeeds:
        assert result.returncode, "a damaged or unauthenticated segment was accepted"
        return result.stderr
    return result.stdout.strip()


def literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def crc32c(data: bytes) -> int:
    checksum = 0xFFFFFFFF
    for value in data:
        checksum ^= value
        for _ in range(8):
            checksum = (checksum >> 1) ^ (0x82F63B78 if checksum & 1 else 0)
    return checksum ^ 0xFFFFFFFF


def changed_ciphertext(anchor: bytes, offset: int) -> bytes:
    changed = bytearray(anchor)
    changed[offset] ^= 1
    changed[48:52] = bytes(4)
    changed[48:52] = crc32c(changed).to_bytes(4, "little")
    return bytes(changed)


def replace_bytes(path: Path, contents: bytes) -> None:
    path.chmod(0o600)
    with path.open("wb") as output:
        output.write(contents)
        output.flush()
        os.fsync(output.fileno())


def main() -> None:
    settings = json.loads(sql("SELECT json_build_object('data',current_setting('data_directory'),"
                              "'archive',current_setting('dugres.archive_dir'),"
                              "'db',(SELECT oid FROM pg_database WHERE datname=current_database()));"))
    data = Path(settings["data"]).resolve()
    assert data.is_dir() and data.stat().st_uid == os.geteuid(), "test requires server OS ownership"
    local = data / "dugres_segments" / str(settings["db"])
    archive_root = Path(settings["archive"]) if settings["archive"] else data / "dugres_archive"
    if not archive_root.is_absolute():
        archive_root = data / archive_root
    archive = archive_root / str(settings["db"])
    token = uuid.uuid4().hex
    table = "de_storage_recovery_" + token
    encrypted = "de_storage_encrypted_" + token
    key = data / (".storage-test-key-" + token)
    wrong_key = data / (".storage-test-wrong-key-" + token)
    for path in (key, wrong_key):
        with path.open("xb") as output:
            os.fchmod(output.fileno(), 0o600)
            output.write(secrets.token_bytes(32))
    key_setting = "SET dugres.segment_key_file=" + literal(str(key)) + ";"
    try:
        sql(f"CREATE TABLE {table}(id bigint, payload text) USING colstore;"
            f"INSERT INTO {table} VALUES (7,repeat('repair payload ',2000));")
        segment = json.loads(sql("SELECT json_build_object('id',segment_id,'anchor',encode(anchor,'hex')) "
                                 f"FROM dugres_internal.segments WHERE table_oid='{table}'::regclass;"))
        segment_id = segment["id"]
        anchor = bytes.fromhex(segment["anchor"])
        local_file, archive_file = (directory / (segment_id + ".dcol") for directory in (local, archive))
        expected = "7|30000"
        assert sql(f"SELECT id,length(payload) FROM {table};") == expected
        assert local_file.read_bytes() == archive_file.read_bytes() == anchor

        # A CRC failure triggers archive validation and atomic replacement.
        damaged = bytearray(anchor)
        damaged[-1] ^= 1
        replace_bytes(local_file, damaged)
        assert sql(f"SELECT id,length(payload) FROM {table};") == expected
        assert local_file.read_bytes() == anchor
        assert list(local.glob("." + segment_id + ".corrupt.*")), "corrupt copy was not quarantined"

        # Loss of both external files is repaired from the committed WAL anchor.
        local_file.unlink()
        archive_file.unlink()
        assert sql(f"SELECT id,length(payload) FROM {table};") == expected
        assert local_file.read_bytes() == archive_file.read_bytes() == anchor

        sql(key_setting + f"CREATE TABLE {encrypted}(id integer,payload text) USING colstore;"
            f"INSERT INTO {encrypted} VALUES (42,repeat('authenticated payload ',2000));")
        encrypted_segment = json.loads(sql("SELECT json_build_object('id',segment_id,'anchor',encode(anchor,'hex')) "
                                           f"FROM dugres_internal.segments WHERE table_oid='{encrypted}'::regclass;"))
        ciphertext = bytes.fromhex(encrypted_segment["anchor"])
        assert sql(key_setting + "SELECT dugres_segment_info(anchor)->>'encrypted' "
                   f"FROM dugres_internal.segments WHERE table_oid='{encrypted}'::regclass;") == "true"
        # The same backend must discard cached plaintext when its key changes.
        sql(f"""DO $$ BEGIN
            PERFORM set_config('dugres.segment_key_file',{literal(str(key))},false);
            PERFORM payload FROM {encrypted};
            PERFORM set_config('dugres.segment_key_file',{literal(str(wrong_key))},false);
            BEGIN
                PERFORM payload FROM {encrypted};
                RAISE EXCEPTION 'wrong key reused cached plaintext';
            EXCEPTION WHEN data_corrupted THEN NULL;
            END;
            PERFORM set_config('dugres.segment_key_file',{literal(str(key))},false);
            IF (SELECT length(payload) FROM {encrypted}) <> 44000 THEN
                RAISE EXCEPTION 'valid key did not restore the row';
            END IF;
        END $$;""")
        # Rebuild CRC after tampering so GCM, rather than the checksum, rejects it.
        # Cover ciphertext, nonce, and authenticated segment identity metadata.
        for offset in (len(ciphertext) - 1, 56, 96):
            changed = changed_ciphertext(ciphertext, offset)
            error = sql(key_setting + "SELECT dugres_segment_info(decode(" + literal(changed.hex()) + ",'hex'));",
                        succeeds=False)
            assert "authentication failed" in error, error
        encrypted_id = encrypted_segment["id"]
        (local / (encrypted_id + ".dcol")).unlink()
        (archive / (encrypted_id + ".dcol")).unlink()
        assert sql(key_setting + f"SELECT id,length(payload) FROM {encrypted};") == "42|44000"
        assert (local / (encrypted_id + ".dcol")).read_bytes() == ciphertext
        print("PASS: CRC corruption, archive/WAL repair, AES-256-GCM authentication and key cache invalidation")
    finally:
        sql(f"DROP TABLE IF EXISTS {table},{encrypted};")
        key.unlink(missing_ok=True)
        wrong_key.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
