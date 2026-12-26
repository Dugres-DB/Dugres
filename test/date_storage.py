#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Verify DATE storage in the caller's disposable, OS-owned PostgreSQL cluster."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile


KEY = None


def literal(value):
    return "'" + value.replace("'", "''") + "'"


def sql(statement, success=True):
    # This codec fixture inspects actual immutable segment bytes. Default WAL
    # pending writes have separate mixed-path and client acceptance.
    settings = "SET dugres.delta_store=off; SET dugres.enabled=off; SET DateStyle='ISO,YMD';\n"
    if KEY is not None:
        settings += 'SET dugres.segment_key_file=' + literal(str(KEY)) + ';\n'
    result = subprocess.run(['psql', '-X', '-qAt', '-v', 'ON_ERROR_STOP=1'],
                            input='\\set VERBOSITY verbose\n' + settings + statement,
                            text=True, capture_output=True, timeout=60)
    if success and result.returncode:
        raise RuntimeError(result.stderr.strip())
    if not success:
        assert result.returncode, 'Malformed DATE storage was accepted'
        return result.stderr
    return result.stdout.strip()


def crc32c(data):
    value = 0xFFFFFFFF
    for byte in data:
        value ^= byte
        for _ in range(8):
            value = (value >> 1) ^ (0x82F63B78 if value & 1 else 0)
    return value ^ 0xFFFFFFFF


def checksum(data):
    data[48:52] = bytes(4)
    data[48:52] = crc32c(data).to_bytes(4, 'little')
    return data


def metadata(table):
    return json.loads(sql("SELECT json_agg(dugres_segment_info(anchor)) FROM dugres_internal.segments "
                          "WHERE table_oid=" + literal(table) + '::regclass'))


def compare(table):
    expression = "coalesce(array_agg(d::text ORDER BY d NULLS FIRST)::text,'{}')"
    assert sql('SELECT ' + expression + ' FROM ' + table) == sql('SELECT ' + expression + ' FROM ' + table + '_heap')


def main():
    global KEY
    project = Path(__file__).resolve().parents[1]
    report_root = Path(os.environ.get('DUGRES_REPORT_DIR', project / 'reports'))
    report_root.mkdir(parents=True, exist_ok=True)
    settings = json.loads(sql("SELECT json_build_object('data',current_setting('data_directory'),"
        "'archive',current_setting('dugres.archive_dir'),'encoding',pg_char_to_encoding(current_setting('server_encoding')));"))
    data = Path(settings['data']).resolve()
    assert data.is_dir() and data.stat().st_uid == os.geteuid(), 'An OS-owned disposable database is required'
    tables, checks = [], {}
    key_directory = tempfile.TemporaryDirectory(prefix='dugres-date-key-')
    try:
        cases = [('byte', [-128, -1, 0, 127], 1), ('short', [-129, 128, -32768, 32767], 2),
                 ('wide', [-32769, 32768, -2451545, 2145031948], 4),
                 ('runs', [0] * 64, 1), ('nulls', [None] * 64, 1),
                 ('mixed_nulls', [None, -128, None, 127, None], 1)]
        for name, days, width in cases:
            table = 'de_date_' + name
            tables.append(table)
            sql('CREATE TABLE ' + table + '(d date) USING colstore; CREATE TABLE ' + table + '_heap(d date);')
            expression = ','.join('NULL' if day is None else str(day) for day in days)
            values = sql("SELECT coalesce((DATE '2000-01-01'+d)::text,'\\N') FROM unnest(ARRAY[" + expression + ']::integer[]) d;')
            for destination in (table, table + '_heap'):
                sql('COPY ' + destination + ' FROM STDIN;\n' + values + '\n\\.\n')
            compare(table)
            blocks = [entry['column_blocks'][0] for entry in metadata(table)]
            assert all(block['type_oid'] == 1082 and block['width'] == width and block['encoding'] in (1, 2)
                       for block in blocks), (name, blocks)
            if name in ('runs', 'nulls'):
                assert all(block['encoding'] == 2 for block in blocks), blocks
            if name == 'nulls':
                assert all(block['minimum'] is None and block['maximum'] is None for block in blocks)
            sql('CREATE INDEX ON ' + table + '(d); SET enable_seqscan=off; SELECT count(*) FROM ' + table + " WHERE d=DATE '2000-01-01';")
        checks['signed_width_boundaries_nulls_rle_and_copy'] = True
        for table in tables:
            sql('BEGIN; UPDATE ' + table + " SET d=DATE '2500-01-01'; ROLLBACK;")
            compare(table)
        sql("INSERT INTO de_date_byte VALUES ('2050-01-01'),('infinity'),('-infinity'); "
            "INSERT INTO de_date_byte_heap VALUES ('2050-01-01'),('infinity'),('-infinity');")
        compare('de_date_byte')
        assert {entry['column_blocks'][0]['width'] for entry in metadata('de_date_byte')} == {1, 2, 4}
        checks['width_transition_infinities_index_updates_and_rollback'] = True
        for table in ('de_date_short', 'de_date_short_heap'):
            sql('UPDATE ' + table + " SET d=DATE '2400-01-01' WHERE d=DATE '2000-01-01'+128; "
                'DELETE FROM ' + table + " WHERE d=DATE '2000-01-01'-129;")
        compare('de_date_short')
        assert sql("SET enable_seqscan=off; SET enable_bitmapscan=off; SELECT d::text FROM de_date_short WHERE d=DATE '2400-01-01';") == '2400-01-01'
        checks['committed_update_delete_and_date_index_lookup'] = True

        fixture = json.loads((project / 'test/fixtures/legacy-date-segments.json').read_text())
        for segment in fixture['segments']:
            table = 'de_date_legacy_' + str(segment['id'])
            tables.append(table)
            value = 'NULL' if segment['date'] is None else literal(segment['date'])
            sql('CREATE TABLE ' + table + '(id bigint,d date) USING colstore; INSERT INTO ' + table +
                ' VALUES (' + str(segment['id']) + ',' + value + ');')
            actual = bytes.fromhex(sql("SELECT encode(anchor,'hex') FROM dugres_internal.segments WHERE table_oid=" + literal(table) + '::regclass;'))
            legacy = bytearray.fromhex(segment['anchor'])
            # Rebind only the test envelope identity and database encoding.
            # Both payload types are locale-independent; old column bytes stay exact.
            legacy[96:112] = actual[96:112]
            legacy[88:92] = int(settings['encoding']).to_bytes(4, 'little')
            checksum(legacy)
            identifier = actual[96:112].hex()
            sql("UPDATE dugres_internal.segments SET anchor=decode(" + literal(legacy.hex()) + ",'hex') WHERE table_oid=" + literal(table) + '::regclass;')
            database_oid = sql('SELECT oid FROM pg_database WHERE datname=current_database();')
            archive = Path(settings['archive']) if settings['archive'] else data / 'dugres_archive'
            if not archive.is_absolute():
                archive = data / archive
            for directory in (data / 'dugres_segments' / database_oid, archive / database_oid):
                path = directory / (identifier + '.dcol')
                path.chmod(0o600)
                with path.open('wb') as output:
                    output.write(legacy)
                    output.flush()
                    os.fsync(output.fileno())
                path.chmod(0o400)
            assert json.loads(sql('SELECT row_to_json(t) FROM ' + table + ' t;')) == {'id': segment['id'], 'd': segment['date']}
        checks['genuine_legacy_binary_date_payloads_remain_readable'] = True

        sql("CREATE TABLE de_date_malformed(d date) USING colstore; INSERT INTO de_date_malformed VALUES ('infinity');")
        tables.append('de_date_malformed')
        raw = bytearray.fromhex(sql("SELECT encode(anchor,'hex') FROM dugres_internal.segments WHERE table_oid='de_date_malformed'::regclass;"))
        assert raw[140:143] == bytes([1, 4, 0])
        offset = int.from_bytes(raw[160:168], 'little')
        invalid = 2147483646
        raw[128 + offset + 1:128 + offset + 5] = invalid.to_bytes(4, 'little', signed=True)
        raw[168:176] = invalid.to_bytes(8, 'little', signed=True)
        raw[176:184] = invalid.to_bytes(8, 'little', signed=True)
        error = sql("SELECT dugres_segment_info(decode(" + literal(checksum(raw).hex()) + ",'hex'));", success=False)
        assert 'XX001' in error and 'date value out of bounds' in error, error
        checks['crc_correct_invalid_finite_date_rejected'] = True

        sql('CREATE DOMAIN de_date_domain AS date CHECK(VALUE>=DATE \'1900-01-01\'); '
            'CREATE TABLE de_date_domain_table(d de_date_domain) USING colstore; '
            "INSERT INTO de_date_domain_table VALUES ('2000-01-01'),(NULL);")
        tables.append('de_date_domain_table')
        assert all(entry['column_blocks'][0]['encoding'] == 0 for entry in metadata('de_date_domain_table'))
        sql("INSERT INTO de_date_domain_table VALUES ('1800-01-01');", success=False)
        checks['date_domain_constraints_and_generic_fallback'] = True

        KEY = Path(key_directory.name) / 'segment.key'
        KEY.write_bytes(secrets.token_bytes(32))
        KEY.chmod(0o600)
        sql("CREATE TABLE de_date_encrypted(d date) USING colstore; INSERT INTO de_date_encrypted VALUES ('2000-01-01'),('infinity'),(NULL);")
        tables.append('de_date_encrypted')
        assert all(entry['encrypted'] for entry in metadata('de_date_encrypted'))
        expected = sql('SELECT array_agg(d::text ORDER BY d NULLS FIRST) FROM de_date_encrypted;')
        subprocess.run(['pg_ctl', '-D', str(data), '-m', 'fast', '-w', '-l',
                        str(report_root / 'date-storage-restart.log'), 'restart'], check=True, capture_output=True, timeout=60)
        assert sql('SELECT array_agg(d::text ORDER BY d NULLS FIRST) FROM de_date_encrypted;') == expected
        compare('de_date_byte')
        checks['encrypted_date_payloads_and_restart_persistence'] = True
        report = {'status': 'passed', 'scope': 'native DATE physical codec and compatibility; no complete F06 or Docker claim',
                  'storage_source_sha256': hashlib.sha256((project / 'src/colstore/storage.c').read_bytes()).hexdigest(),
                  'extension_sha256': hashlib.sha256((Path(subprocess.check_output(['pg_config', '--pkglibdir'], text=True).strip()) / 'dugres.so').read_bytes()).hexdigest(),
                  'legacy_fixture_sha256': hashlib.sha256((project / 'test/fixtures/legacy-date-segments.json').read_bytes()).hexdigest(),
                  'checks': checks}
        (report_root / 'date-storage-test.json').write_text(json.dumps(report, indent=2) + '\n')
        print('PASS: packed DATE widths, legacy payloads, NULLs, infinities, bounds, indexes, rollback and encrypted restart')
    finally:
        for table in reversed(tables):
            sql('DROP TABLE IF EXISTS ' + table + ' CASCADE; DROP TABLE IF EXISTS ' + table + '_heap CASCADE;')
        sql('DROP DOMAIN IF EXISTS de_date_domain;')
        KEY = None
        key_directory.cleanup()


if __name__ == '__main__':
    main()
