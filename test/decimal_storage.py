#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Verify exact decimal blocks in an OS-owned disposable PostgreSQL cluster."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import uuid

from date_storage import checksum


KEY = None


def literal(value):
    return "'" + value.replace("'", "''") + "'"


def sql(statement, success=True):
    # Produce immutable files explicitly for byte/codec/recovery fault tests.
    settings = 'SET dugres.delta_store=off; SET dugres.enabled=off; SET dugres.segment_key_file=' + literal(str(KEY) if KEY else '') + ';\n'
    result = subprocess.run(['psql', '-X', '-qAt', '-v', 'ON_ERROR_STOP=1'],
                            input='\\set VERBOSITY verbose\n' + settings + statement,
                            text=True, capture_output=True, timeout=60)
    if success and result.returncode:
        raise RuntimeError(result.stderr.strip())
    if not success:
        assert result.returncode, 'Invalid decimal storage or constraint was accepted'
        return result.stderr
    return result.stdout.strip()


def metadata(table):
    return json.loads(sql("SELECT json_agg(dugres_segment_info(anchor)) FROM dugres_internal.segments "
                          'WHERE table_oid=' + literal(table) + '::regclass;'))


def compare(table):
    # PostgreSQL's wire representation includes the display scale. Comparing
    # both text and binary catches rounding and scale loss hidden by numeric =.
    expression = "SELECT jsonb_agg(jsonb_build_array(id,n::text,encode(numeric_send(n),'hex')) ORDER BY id)::text FROM "
    assert sql(expression + table) == sql(expression + table + '_heap'), table
    assert sql('SELECT sum(n)::text FROM ' + table) == sql('SELECT sum(n)::text FROM ' + table + '_heap'), table


def install_anchor(table, anchor, settings):
    database_oid = sql('SELECT oid FROM pg_database WHERE datname=current_database();')
    identifier = anchor[96:112].hex()
    sql('UPDATE dugres_internal.segments SET anchor=decode(' + literal(anchor.hex()) + ",'hex') WHERE table_oid=" + literal(table) + '::regclass;')
    data = Path(settings['data'])
    archive = Path(settings['archive']) if settings['archive'] else data / 'dugres_archive'
    if not archive.is_absolute():
        archive = data / archive
    for directory in (data / 'dugres_segments' / database_oid, archive / database_oid):
        path = directory / (identifier + '.dcol')
        path.chmod(0o600)
        with path.open('wb') as output:
            output.write(anchor)
            output.flush()
            os.fsync(output.fileno())
        path.chmod(0o400)


def main():
    global KEY
    project = Path(__file__).resolve().parents[1]
    reports = Path(os.environ.get('DUGRES_REPORT_DIR', project / 'reports'))
    reports.mkdir(parents=True, exist_ok=True)
    settings = json.loads(sql("SELECT json_build_object('data',current_setting('data_directory'),"
        "'archive',current_setting('dugres.archive_dir'),'encoding',pg_char_to_encoding(current_setting('server_encoding')));"))
    data = Path(settings['data']).resolve()
    assert data.is_dir() and data.stat().st_uid == os.geteuid(), 'An OS-owned disposable database is required'
    prefix = 'de_numeric_' + uuid.uuid4().hex[:10]
    tables, checks = [], {}
    library = Path(subprocess.check_output(['pg_config', '--pkglibdir'], text=True).strip()) / 'dugres.so'
    library_hash = hashlib.sha256(library.read_bytes()).hexdigest()
    report = {'status': 'failed', 'scope': 'native exact bounded NUMERIC storage and old binary compatibility; no complete Docker or F06 claim',
              'extension_sha256': library_hash, 'harness_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), 'checks': checks}
    key_directory = tempfile.TemporaryDirectory(prefix='dugres-numeric-key-')

    def create(suffix, type_, values):
        table = prefix + '_' + suffix
        tables.append(table)
        sql('CREATE TABLE ' + table + '(id bigint,n ' + type_ + ') USING colstore; '
            'CREATE TABLE ' + table + '_heap(id bigint,n ' + type_ + ');')
        rows = '\n'.join(str(index) + '\t' + (value if value is not None else '\\N') for index, value in enumerate(values, 1))
        for destination in (table, table + '_heap'):
            sql('COPY ' + destination + ' FROM STDIN;\n' + rows + '\n\\.\n')
        compare(table)
        return table

    try:
        cases = [
            ('byte', 'numeric(18,2)', ['-1.28', '-0.01', '0.00', '1.27'], 1),
            ('short', 'numeric(18,2)', ['-1.29', '1.28', '-327.68', '327.67'], 2),
            ('word', 'numeric(18,2)', ['-327.69', '327.68', '-21474836.48', '21474836.47'], 4),
            ('long', 'numeric(18,2)', ['-21474836.49', '21474836.48', '-9999999999999999.99', '9999999999999999.99'], 8),
            ('negative_scale', 'numeric(6,-3)', ['-128000', '127000', '0'], 1),
            ('fraction_scale', 'numeric(3,5)', ['-0.00128', '0.00127', '0.00000'], 1),
            ('maximum_scale', 'numeric(18,1000)', ['1e-1000', '-999999999999999999e-1000', '0'], 8),
            ('minimum_scale', 'numeric(18,-1000)', ['127e1000', '-128e1000', '0'], 1),
            ('small_precision', 'numeric(1,0)', ['-9', '9', '0'], 1),
            ('round_positive', 'numeric(3,2)', ['1.235', '-1.235', '9.994'], 2),
            ('round_negative', 'numeric(2,-3)', ['12500', '-12500', '99499'], 1),
            ('round_fraction', 'numeric(2,4)', ['0.009949', '-0.009949', '0.00005'], 1),
            ('runs', 'numeric(18,2)', ['1.25'] * 64, 1),
            ('nulls', 'numeric(18,2)', [None] * 64, 1),
            ('mixed_nulls', 'numeric(18,2)', [None, '-1.28', None, '1.27', None], 1),
        ]
        by_suffix = {}
        for suffix, type_, values, width in cases:
            table = create(suffix, type_, values)
            by_suffix[suffix] = table
            blocks = [entry['column_blocks'][1] for entry in metadata(table)]
            assert all(block['type_oid'] == 1700 and block['width'] == width and block['encoding'] in (3, 4)
                       for block in blocks), (suffix, blocks)
            if suffix in ('runs', 'nulls'):
                assert all(block['encoding'] == 4 for block in blocks), blocks
            if suffix == 'nulls':
                assert all(block['minimum'] is None and block['maximum'] is None for block in blocks), blocks
            sql('CREATE INDEX ON ' + table + '(n);')
        checks['exact_signed_widths_copy_nulls_and_rle'] = True
        checks['negative_high_and_extreme_scales_preserve_text_and_binary'] = True
        expected_rounding = {
            'round_positive': ['1.24', '-1.24', '9.99'],
            'round_negative': ['13000', '-13000', '99000'],
            'round_fraction': ['0.0099', '-0.0099', '0.0001'],
        }
        for suffix, expected in expected_rounding.items():
            assert json.loads(sql('SELECT json_agg(n::text ORDER BY id) FROM ' + by_suffix[suffix])) == expected
        for suffix, value in [('round_positive', '9.995'), ('round_negative', '99500'), ('round_fraction', '0.00995')]:
            assert '22003' in sql('INSERT INTO ' + by_suffix[suffix] + ' VALUES(4,' + value + ');', success=False)
            compare(by_suffix[suffix])
        checks['postgres_typmod_rounding_and_precision_carry_rejection'] = True

        for table in by_suffix.values():
            sql('BEGIN; UPDATE ' + table + ' SET n=NULL; ROLLBACK;')
            compare(table)
        byte = by_suffix['byte']
        for table in (byte, byte + '_heap'):
            sql('UPDATE ' + table + " SET n=999.99 WHERE id=1; DELETE FROM " + table + ' WHERE id=2;')
        compare(byte)
        assert sql('SET enable_seqscan=off; SET enable_bitmapscan=off; SELECT id FROM ' + byte + ' WHERE n=999.99;') == '1'
        assert {entry['column_blocks'][1]['width'] for entry in metadata(byte)} == {1, 4}
        checks['indexed_dml_width_transitions_rollback_and_exact_aggregates'] = True

        generic = [
            ('unconstrained', 'numeric', ['123456789012345678901234567890.123456789', 'Infinity', '-Infinity', 'NaN', None]),
            ('wide', 'numeric(20,4)', ['1234567890123456.7890', '-0.0001', None]),
            ('nan', 'numeric(18,2)', ['1.25', 'NaN', None]),
        ]
        for suffix, type_, values in generic:
            table = create(suffix, type_, values)
            assert all(entry['column_blocks'][1]['encoding'] == 0 for entry in metadata(table)), suffix
        domain = prefix + '_domain'
        sql('CREATE DOMAIN ' + domain + ' AS numeric(12,2) CHECK(VALUE>=0);')
        table = create('domain_values', domain, ['12.34', None])
        assert all(entry['column_blocks'][1]['encoding'] == 0 for entry in metadata(table))
        assert '23514' in sql('INSERT INTO ' + table + ' VALUES(3,-1);', success=False)
        assert '22003' in sql('INSERT INTO ' + by_suffix['small_precision'] + ' VALUES(4,10);', success=False)
        checks['wide_unconstrained_special_and_domain_binary_fallback'] = True

        protected = create('typmod', 'numeric(10,2)', ['12.34', '-0.01'])
        assert all(entry['column_blocks'][1]['encoding'] in (3, 4) for entry in metadata(protected))
        for type_ in ('numeric(18,2)', 'numeric(10,3)', 'numeric(10,-2)', 'numeric'):
            error = sql('ALTER TABLE ' + protected + ' ALTER COLUMN n TYPE ' + type_ + ';', success=False)
            assert '0A000' in error, (type_, error)
            assert sql("SELECT format_type(atttypid,atttypmod) FROM pg_attribute WHERE attrelid=" +
                       literal(protected) + "::regclass AND attname='n';") == 'numeric(10,2)'
            compare(protected)
        # Harmless no-op type declarations and unrelated attribute changes
        # remain valid; the guard must protect payload interpretation precisely.
        sql('ALTER TABLE ' + protected + ' ALTER COLUMN n TYPE numeric(10,2); '
            'ALTER TABLE ' + protected + ' ALTER COLUMN n SET DEFAULT 1.25; '
            'ALTER TABLE ' + protected + ' ALTER COLUMN n SET STATISTICS 100;')
        compare(protected)
        checks['typmod_alter_rejection_preserves_catalog_and_packed_values'] = True

        fixture_path = project / 'test/fixtures/legacy-numeric-segments.json'
        fixture = json.loads(fixture_path.read_text())
        for entry in fixture['segments']:
            table = create('legacy_' + str(entry['id']), entry['type'], [entry['numeric']])
            actual = bytearray.fromhex(sql("SELECT encode(anchor,'hex') FROM dugres_internal.segments WHERE table_oid=" + literal(table) + '::regclass;'))
            legacy = bytearray.fromhex(entry['anchor'])
            # Only the envelope identity and UTF8 database encoding are rebound;
            # both original encoded column blocks remain byte-for-byte intact.
            legacy[96:112] = actual[96:112]
            legacy[88:92] = int(settings['encoding']).to_bytes(4, 'little')
            install_anchor(table, checksum(legacy), settings)
            assert json.loads(sql("SELECT json_build_object('id',id,'n',n::text) FROM " + table)) == {'id': entry['id'], 'n': entry['numeric']}, entry['id']
        checks['genuine_old_binary_numeric_anchors_remain_readable'] = True

        malformed = prefix + '_malformed'
        tables.append(malformed)
        sql('CREATE TABLE ' + malformed + '(n numeric(3,0)) USING colstore; INSERT INTO ' + malformed + ' VALUES(999);')
        original = bytearray.fromhex(sql("SELECT encode(anchor,'hex') FROM dugres_internal.segments WHERE table_oid=" + literal(malformed) + '::regclass;'))
        assert original[140:143] == bytes([3, 2, 0]), 'The corruption fixture requires a plain, uncompressed decimal'
        offset = int.from_bytes(original[160:168], 'little')
        invalid = bytearray(original)
        invalid[128 + offset + 1:128 + offset + 3] = (1000).to_bytes(2, 'little', signed=True)
        invalid[168:176] = (1000).to_bytes(8, 'little', signed=True)
        invalid[176:184] = (1000).to_bytes(8, 'little', signed=True)
        error = sql("SELECT dugres_segment_info(decode(" + literal(checksum(invalid).hex()) + ",'hex'));", success=False)
        assert 'XX001' in error and 'decimal coefficient exceeds declared precision' in error, error
        invalid = bytearray(original)
        invalid[132:136] = (-1).to_bytes(4, 'little', signed=True)
        error = sql("SELECT dugres_segment_info(decode(" + literal(checksum(invalid).hex()) + ",'hex'));", success=False)
        assert 'XX001' in error and 'invalid narrowed integer layout' in error, error
        invalid = bytearray(original)
        invalid[132:136] = ((4 << 16) + 4).to_bytes(4, 'little')
        try:
            install_anchor(malformed, checksum(invalid), settings)
            error = sql('SELECT n FROM ' + malformed, success=False)
            assert 'XX001' in error and 'stored column type does not match relation schema' in error, error
        finally:
            install_anchor(malformed, original, settings)
        checks['crc_correct_coefficient_typmod_and_schema_corruption_rejected'] = True

        KEY = Path(key_directory.name) / 'segment.key'
        KEY.write_bytes(secrets.token_bytes(32))
        KEY.chmod(0o600)
        encrypted = create('encrypted', 'numeric(18,2)', ['-9999999999999999.99', '0.00', '1.25', None])
        assert all(entry['encrypted'] and entry['column_blocks'][1]['encoding'] in (3, 4) for entry in metadata(encrypted))
        subprocess.run(['pg_ctl', '-D', str(data), '-m', 'fast', '-w', '-l', str(reports / 'decimal-storage-restart.log'), 'restart'],
                       check=True, capture_output=True, timeout=60)
        compare(encrypted)
        compare(by_suffix['long'])
        assert hashlib.sha256(library.read_bytes()).hexdigest() == library_hash, 'The installed kernel changed during acceptance'
        checks['encrypted_decimal_restart_and_old_plaintext_coexistence'] = True
        report.update(status='passed', storage_source_sha256=hashlib.sha256((project / 'src/colstore/storage.c').read_bytes()).hexdigest(),
                      am_source_sha256=hashlib.sha256((project / 'src/colstore/am_handler.c').read_bytes()).hexdigest(),
                      legacy_fixture_sha256=hashlib.sha256(fixture_path.read_bytes()).hexdigest())
        print('PASS: exact decimal coefficients, all signed widths, extreme scales, old binary, corruption, DML and encrypted restart')
    except Exception as error:
        report['error'] = str(error)
        raise
    finally:
        cleanup_errors = []
        for table in reversed(tables):
            try:
                sql('DROP TABLE IF EXISTS ' + table + ' CASCADE; DROP TABLE IF EXISTS ' + table + '_heap CASCADE;')
            except Exception as error:
                cleanup_errors.append(str(error))
        try:
            sql('DROP DOMAIN IF EXISTS ' + prefix + '_domain;')
        except Exception as error:
            cleanup_errors.append(str(error))
        KEY = None
        try:
            key_directory.cleanup()
        except Exception as error:
            cleanup_errors.append(str(error))
        if cleanup_errors:
            report.update(status='failed', cleanup_errors=cleanup_errors)
        (reports / 'decimal-storage-test.json').write_text(json.dumps(report, indent=2) + '\n')
        if cleanup_errors and 'error' not in report:
            raise RuntimeError('Decimal acceptance cleanup failed: ' + '; '.join(cleanup_errors))


if __name__ == '__main__':
    main()
