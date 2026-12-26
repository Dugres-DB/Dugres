#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise configured segment budgets in a caller-owned disposable cluster."""
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import uuid

from column_concurrency import Session
from storage_recovery import crc32c, literal, replace_bytes


def main():
    report_dir = Path(os.environ.get('DUGRES_REPORT_DIR', 'reports'))
    report_dir.mkdir(parents=True, exist_ok=True)
    session = Session()

    def sql(statement):
        statement = statement.rstrip()
        if not statement.endswith((';', '\\.')):
            statement += ';'
        return session.run(statement)

    def limited(statement, name):
        sql('DO $$ DECLARE message text; BEGIN BEGIN EXECUTE ' + literal(statement) +
            "; RAISE EXCEPTION 'Configured limit unexpectedly succeeded'; EXCEPTION WHEN program_limit_exceeded THEN "
            'GET STACKED DIAGNOSTICS message=MESSAGE_TEXT; IF position(' + literal(name) +
            " IN message)=0 THEN RAISE EXCEPTION 'Wrong limit error: %',message; END IF; END; END $$;")

    token = uuid.uuid4().hex[:10]
    column, heap, single, large, wide, packed, atomic = [prefix + token for prefix in
        ('de_limits_col_', 'de_limits_heap_', 'de_limits_one_', 'de_limits_large_', 'de_limits_wide_', 'de_limits_rle_', 'de_limits_atomic_')]
    role = 'de_limits_role_' + token
    checks = {}
    library = Path(subprocess.check_output([os.environ.get('PG_CONFIG', 'pg_config'), '--pkglibdir'], text=True).strip()) / 'dugres.so'
    report = {'status': 'failed', 'extension_sha256': hashlib.sha256(library.read_bytes()).hexdigest(), 'checks': checks,
        'scope': 'Actual configured COPY batching, indexed differential results, wide writer failures and valid decode-budget boundary fixtures; not pending buffers, compaction or a process RSS limit'}
    try:
        report['write_producer'] = 'direct immutable segments and COPY; pending byte admission tested separately'
        sql('SET dugres.delta_store=off; SET dugres.enabled=off; SET max_parallel_workers_per_gather=0; SET max_parallel_maintenance_workers=0; '
            'SET dugres.segment_max_rows=17; SET dugres.segment_write_mb=64; SET dugres.segment_decode_mb=64; '
            f'CREATE TABLE {column}(id integer PRIMARY KEY,v bigint,d date,n numeric(18,2),payload text) USING colstore; '
            f'CREATE TABLE {heap}(LIKE {column} INCLUDING ALL) USING heap;')
        rows = '\n'.join(f'{i}\t{i * -7}\t2000-01-{i % 28 + 1:02d}\t{i}.25\trow-{i}' for i in range(1, 1001))
        for table in (column, heap):
            sql(f'COPY {table} FROM STDIN;\n' + rows + '\n\\.\n')
        stats = json.loads(sql("SELECT json_build_object('segments',count(*),'maximum_rows',max(nrows),'minimum_rows',min(nrows)) "
            f"FROM dugres_internal.segments WHERE table_oid='{column}'::regclass;"))
        assert stats['maximum_rows'] <= 17 and stats['segments'] >= 59
        compare = f'SELECT count(*) FROM ((TABLE {column} EXCEPT ALL TABLE {heap}) UNION ALL (TABLE {heap} EXCEPT ALL TABLE {column})) d'
        assert sql(compare) == '0'
        for table in (column, heap):
            sql(f'UPDATE {table} SET v=v+1 WHERE id%17=0; DELETE FROM {table} WHERE id%11=0;')
        sql('SET enable_seqscan=off; SET enable_bitmapscan=off;')
        assert sql(compare) == '0'
        assert sql(f'SELECT n FROM {column} WHERE id=17;') == '17.25'
        report['copy_batching'] = stats
        checks['configured_copy_chunks_preserve_rows_types_and_index_tids'] = True
        sql(f'CREATE TABLE {atomic}(id integer PRIMARY KEY) USING colstore;')
        failed_copy = subprocess.run(['psql', '-X', '-qAt', '-v', 'ON_ERROR_STOP=1'],
            input=f'SET dugres.segment_max_rows=17; COPY {atomic} FROM STDIN;\n' +
                '\n'.join(map(str, [*range(1, 101), 1])) + '\n\\.\n',
            text=True, capture_output=True, timeout=30)
        assert failed_copy.returncode and 'duplicate key value' in failed_copy.stderr
        assert sql(f'SELECT count(*) FROM {atomic};') == '0'
        assert sql(f"SELECT count(*) FROM dugres_internal.segments WHERE table_oid='{atomic}'::regclass;") == '0'
        checks['multi_segment_copy_failure_rolls_back_visible_rows_and_anchors'] = True
        sql(f'SET dugres.segment_max_rows=1; CREATE TABLE {single}(v integer) USING colstore;')
        sql(f'COPY {single} FROM STDIN;\n' + '\n'.join(map(str, range(20))) + '\n\\.\n')
        assert sql(f"SELECT count(*)=20 AND max(nrows)=1 FROM dugres_internal.segments WHERE table_oid='{single}'::regclass;") == 't'
        assert sql(compare) == '0'
        checks['row_limit_one_batches_copy_and_does_not_restrict_old_segments'] = True

        sql(f'SET dugres.segment_write_mb=1; CREATE TABLE {large}(v text) USING colstore;')
        limited(f"INSERT INTO {large} VALUES(repeat('x',2097152))", 'dugres.segment_write_mb')
        assert sql(f'SELECT count(*) FROM {large};') == '0'
        definitions = ','.join(f'c{i} text' for i in range(512))
        sql(f'CREATE TABLE {wide}({definitions}) USING colstore;')
        limited(f'INSERT INTO {wide} VALUES(' + ','.join("repeat('w',3000)" for _ in range(512)) + ')', 'dugres.segment_write_mb')
        assert sql(f'SELECT count(*) FROM {wide};') == '0'
        sql(f'INSERT INTO {wide} VALUES(' + ','.join("'z'" for _ in range(512)) + ');')
        assert sql(f'SELECT length(c0)+length(c511) FROM {wide};') == '2'
        checks['single_value_and_512_column_write_limits_fail_atomically_and_backend_recovers'] = True
        sql(f"SET dugres.segment_write_mb=64; INSERT INTO {large} VALUES(repeat('x',2097152));")
        assert sql(f'SELECT length(v) FROM {large};') == '2097152'
        settings = json.loads(sql("SELECT json_build_object('data',current_setting('data_directory'),"
            "'archive',current_setting('dugres.archive_dir'),'db',(SELECT oid FROM pg_database WHERE datname=current_database()));"))
        data = Path(settings['data']).resolve()
        assert data.stat().st_uid == os.geteuid()
        local = data / 'dugres_segments' / str(settings['db'])
        archive = Path(settings['archive']) if settings['archive'] else data / 'dugres_archive'
        if not archive.is_absolute():
            archive = data / archive
        archive = archive / str(settings['db'])
        before = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for directory in (local, archive) for path in directory.iterdir() if path.is_file()}
        sql('SET dugres.segment_decode_mb=1;')
        limited(f'SELECT length(v) FROM {large}', 'dugres.segment_decode_mb')
        after = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for directory in (local, archive) for path in directory.iterdir() if path.is_file()}
        assert before == after, 'A policy error changed or quarantined healthy stored files'
        sql('SET dugres.segment_decode_mb=64;')
        assert sql(f'SELECT md5(v) FROM {large};') == hashlib.md5(b'x' * 2097152).hexdigest()
        checks['lower_decode_budget_invalidates_warm_cache_without_corrupting_files'] = True

        # COPY's native byte budget prevents this wide source from entering one
        # large producer batch. Construct a valid format boundary fixture from
        # an actual unencrypted header to test RLE expansion independently.
        sql(f'CREATE TABLE {packed}(' + ','.join(f'c{i} integer' for i in range(512)) + ') USING colstore;')
        sql(f'INSERT INTO {packed} VALUES(' + ','.join('1' for _ in range(512)) + ');')
        entry = json.loads(sql("SELECT json_build_object('id',segment_id,'anchor',encode(anchor,'hex')) "
            f"FROM dugres_internal.segments WHERE table_oid='{packed}'::regclass;"))
        original = bytes.fromhex(entry['anchor'])
        assert int.from_bytes(original[28:32], 'little') == 0
        count, columns = 8192, 512
        block = bytes(count // 8) + struct.pack('<I', count) + b'\x01'
        directory = bytearray(columns * 56)
        for i in range(columns):
            header = struct.pack('<IiIBBBBIIIIQqq', 23, -1, 2, 2, 1, 0, 0, count // 8, 0,
                len(block), len(block), len(directory) + i * len(block), 1, 1)
            assert len(header) == 56
            directory[i * 56:(i + 1) * 56] = header
        body = bytes(directory) + block * columns
        fixture = bytearray(original[:128] + body)
        struct.pack_into('<IIII', fixture, 16, count, columns, len(directory), 0)
        struct.pack_into('<QQ', fixture, 32, len(body), len(body))
        fixture[48:52] = bytes(4)
        struct.pack_into('<I', fixture, 48, crc32c(fixture))
        assert len(body) < 1048576 and count * columns * 8 > 1048576
        sql('BEGIN; UPDATE dugres_internal.segments SET nrows=8192,anchor=decode(' + literal(fixture.hex()) + ",'hex') "
            f"WHERE table_oid='{packed}'::regclass;")
        for directory_path in (local, archive):
            replace_bytes(directory_path / (entry['id'] + '.dcol'), fixture)
        sql('SET dugres.segment_decode_mb=1;')
        limited(f'SELECT c0+c511 FROM {packed}', 'dugres.segment_decode_mb')
        sql('SET dugres.segment_decode_mb=64;')
        assert sql(f'SELECT c0+c511 FROM {packed};') == '2'
        sql('ROLLBACK;')
        for directory_path in (local, archive):
            replace_bytes(directory_path / (entry['id'] + '.dcol'), original)
        sql('SET dugres.segment_decode_mb=63; SET dugres.segment_decode_mb=64;')
        assert sql(f'SELECT c0+c511 FROM {packed};') == '2'
        report['rle_boundary_fixture'] = {'rows': count, 'columns': columns, 'raw_body_bytes': len(body),
            'expanded_integer_bytes': count * columns * 8, 'scope': 'valid decoder fixture derived from an actual header; not an acquired producer batch'}
        checks['decoded_budget_counts_expanded_rle_arrays_not_only_raw_bytes'] = True
        for setting, value in [('segment_max_rows', 0), ('segment_max_rows', 65537), ('segment_write_mb', 65), ('segment_decode_mb', 0), ('segment_decode_mb', 1025)]:
            sql("DO $$ BEGIN BEGIN EXECUTE 'SET dugres." + setting + '=' + str(value) +
                "'; RAISE EXCEPTION 'Invalid budget accepted'; EXCEPTION WHEN invalid_parameter_value THEN NULL; END; END $$;")
        sql(f'CREATE ROLE {role}; SET ROLE {role};')
        for setting in ('segment_max_rows', 'segment_write_mb', 'segment_decode_mb'):
            sql("DO $$ BEGIN BEGIN EXECUTE 'SET dugres." + setting +
                "=1'; RAISE EXCEPTION 'Ordinary role changed protected budget'; EXCEPTION WHEN insufficient_privilege THEN NULL; END; END $$;")
        sql('RESET ROLE;')
        checks['invalid_bounds_and_ordinary_role_budget_changes_are_rejected'] = True
        assert hashlib.sha256(library.read_bytes()).hexdigest() == report['extension_sha256']
        report['status'] = 'passed'
        print('PASS: configured COPY rows, write budgets, wide tables, warm-cache invalidation and expanded RLE admission')
    except Exception as error:
        report['error'] = str(error)
        raise
    finally:
        try:
            sql('ROLLBACK; RESET ROLE; ' + f'DROP TABLE IF EXISTS {column},{heap},{single},{large},{wide},{packed},{atomic}; DROP ROLE IF EXISTS {role};')
        except Exception as error:
            report.update(status='failed', cleanup_error=str(error))
        session.close()
        (report_dir / 'segment-limits-test.json').write_text(json.dumps(report, indent=2) + '\n')
        if 'cleanup_error' in report and 'error' not in report:
            raise RuntimeError('Segment limit fixture cleanup failed')


if __name__ == '__main__':
    main()
