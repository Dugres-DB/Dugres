#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Check real projected scans, conservative zone proofs and native AM callbacks.

Requires an OS-owned disposable cluster. Corruption fixtures change only the
test's own segment files and restore every byte before dropping its tables.
Segment bodies remain eagerly decoded and authenticated in this implementation.
"""
import hashlib
import json
import os
from pathlib import Path
import secrets
import struct
import subprocess
import uuid

from column_concurrency import Session
from storage_recovery import crc32c, literal, replace_bytes


def main():
    project = Path(__file__).resolve().parents[1]
    reports = Path(os.environ.get('DUGRES_REPORT_DIR', project / 'reports'))
    reports.mkdir(parents=True, exist_ok=True)
    config = os.environ.get('PG_CONFIG', 'pg_config')
    library = Path(subprocess.check_output([config, '--pkglibdir'], text=True).strip()) / 'dugres.so'
    inputs = ['src/colstore/am_handler.c', 'src/colstore/storage.c',
        'src/pvbridge/planner.c', 'include/dugres/column_scan.h', 'include/dugres/column_storage.h']
    digest = lambda path: hashlib.sha256(Path(path).read_bytes()).hexdigest()
    report = {'status': 'failed', 'scope': 'Actual serial projected row materialization and validated integer zone proofs; eager block decoding, no cold I/O skipping or benchmark claim',
        'extension_sha256': digest(library), 'harness_sha256': digest(__file__),
        'source_sha256': {name: digest(project / name) for name in inputs}, 'checks': {}, 'cases': []}
    checks = report['checks']
    session, writer = Session(), Session()
    token = uuid.uuid4().hex[:10]
    column, heap, evolved, encrypted, damaged = ['de_zone_' + name + token for name in ('col_', 'heap_', 'evolved_', 'encrypted_', 'damaged_')]
    files, keys = [], []

    def sql(statement, connection=session):
        statement = statement.rstrip()
        return connection.run(statement if statement.endswith((';', '\\.')) else statement + ';')

    def node(plan, kind=None):
        if (kind is None and plan.get('Custom Plan Provider') == 'DugresAggregate') or plan.get('Node Type') == kind:
            return plan
        for child in plan.get('Plans', []):
            found = node(child, kind)
            if found is not None:
                return found
        return None

    def explain(query):
        return json.loads(sql('EXPLAIN (ANALYZE,FORMAT JSON) ' + query))[0]['Plan']

    def compare(predicate, name, *, selected=None, prune=False, custom=True, aggregate='count(*),sum(b),avg(b),min(b),max(b)'):
        query = f'SELECT {aggregate} FROM {{table}} WHERE {predicate}'
        sql('SET dugres.enabled=off')
        expected = sql(query.format(table=heap))
        native = sql(query.format(table=column))
        sql('SET dugres.enabled=on')
        actual = sql(query.format(table=column))
        plan = explain(query.format(table=column))
        accelerated = node(plan)
        case = {'name': name, 'predicate': predicate, 'expected': expected, 'native': native, 'actual': actual, 'plan': plan}
        report['cases'].append(case)
        assert expected == native == actual, case
        assert bool(accelerated) == custom, case
        if accelerated:
            assert accelerated['DUGRES Path'].startswith('engine:'), case
            assert accelerated['DUGRES Column Access'] == 'projected rows; eager block decoding', case
            assert accelerated['DUGRES Directory Rows'] == 8192, case
            if selected is not None:
                assert accelerated['DUGRES Selected Attributes'] == selected, case
            if prune:
                assert accelerated['DUGRES Zone Rows Pruned'] > 0, case
                assert accelerated['DUGRES Rows Materialized'] < 8192, case
        return case, accelerated

    def expected_error(statement, state, message):
        sql('DO $$ DECLARE detail text; BEGIN BEGIN EXECUTE ' + literal(statement) +
            "; RAISE EXCEPTION 'Expected failure did not occur'; EXCEPTION WHEN SQLSTATE '" + state +
            "' THEN GET STACKED DIAGNOSTICS detail=MESSAGE_TEXT; IF position(" + literal(message) +
            " IN detail)=0 THEN RAISE EXCEPTION 'Unexpected error: %',detail; END IF; END; END $$")

    try:
        settings = json.loads(sql("SELECT json_build_object('data',current_setting('data_directory'),'archive',current_setting('dugres.archive_dir'),"
            "'db',(SELECT oid FROM pg_database WHERE datname=current_database()))"))
        data = Path(settings['data']).resolve()
        assert data.is_dir() and data.stat().st_uid == os.geteuid(), 'Use an OS-owned disposable cluster'
        local = data / 'dugres_segments' / str(settings['db'])
        archive = Path(settings['archive']) if settings['archive'] else data / 'dugres_archive'
        archive = (archive if archive.is_absolute() else data / archive) / str(settings['db'])
        sql('SET dugres.enabled=off; SET max_parallel_workers_per_gather=0; SET max_parallel_maintenance_workers=0; '
            'SET enable_indexscan=off; SET enable_indexonlyscan=off; SET enable_bitmapscan=off; SET jit=off; '
            'SET dugres.segment_max_rows=64; SET dugres.segment_cache_mb=64; '
            f'CREATE TABLE {column}(id integer,s smallint,b bigint,n bigint,payload text) USING colstore; '
            f'CREATE TABLE {heap}(LIKE {column}) USING heap')
        rows = []
        for i in range(1, 8193):
            b = -9223372036854775808 if i == 1 else 9223372036854775807 if i == 2 else i * 3
            n = '\\N' if i <= 1024 or (i > 2048 and i % 3 == 0) else str(i)
            rows.append(f'{i}\t{i - 4096}\t{b}\t{n}\t' + 'unused-payload-' * 16)
        for table in (column, heap):
            sql(f'COPY {table} FROM STDIN;\n' + '\n'.join(rows) + '\n\\.\n')
        for field, value in [('id', '8000'), ('s', '3904::smallint'), ('b', '24000::bigint')]:
            for op in ('=', '<>', '<', '<=', '>', '>='):
                compare(f'{field}{op}{value}', field + '_' + op, selected=1 if field == 'b' else 2, prune=op != '<>')
                compare(f'{value}{op}{field}', 'constant_left_' + field + '_' + op,
                    selected=1 if field == 'b' else 2, prune=op != '<>')
        for boundary in ('-9223372036854775808', '9223372036854775807'):
            for op in ('=', '<>', '<', '<=', '>', '>='):
                compare(f'b{op}({boundary})::bigint', 'int64_boundary_' + boundary + op, selected=1)
        checks['all_six_integer_comparisons_cross_width_constant_reversal_and_int64_extrema'] = True
        for predicate in ('n IS NULL', 'n IS NOT NULL', 'n>8100', 'n<>1500', 'n=1500',
                          'id>=8000 AND (n IS NULL OR n>8100)', 'id>9000 OR id<100'):
            case, accelerated = compare(predicate, predicate, prune=' OR ' not in predicate or predicate.startswith('id>=8000'))
            if predicate == 'id>9000 OR id<100':
                assert accelerated['DUGRES Zone Checks'] == accelerated['DUGRES Zone Rows Pruned'] == 0
        checks['nullable_zones_and_or_arms_remain_conservative'] = True
        _, accelerated = compare('true', 'count_star_empty_mask', selected=0, aggregate='count(*)')
        assert accelerated['DUGRES Rows Materialized'] == 0
        compare('id>=8000', 'sparse_projection_omits_unused_text', selected=2, prune=True)
        compare('id+1>8000', 'unsupported_arithmetic_keeps_native_plan', custom=False)
        checks['empty_and_sparse_masks_and_unsupported_native_qual'] = True

        # Old segments have a dropped physical hole and two missing attributes.
        sql(f'CREATE TABLE {evolved}(id int,hole text,b bigint) USING colstore; '
            f'INSERT INTO {evolved} VALUES(1,\'old\',10),(2,\'old\',20); '
            f'ALTER TABLE {evolved} DROP COLUMN hole; ALTER TABLE {evolved} ADD COLUMN d int DEFAULT 42; '
            f'ALTER TABLE {evolved} ADD COLUMN u int; ALTER TABLE {evolved} ALTER COLUMN d SET DEFAULT 99; '
            f'INSERT INTO {evolved}(id,b,u) VALUES(3,30,8)')
        for predicate in ('d=42', 'd<>42', 'd=99', 'd>100', 'u IS NULL', 'u IS NOT NULL', 'u=8'):
            sql('SET dugres.enabled=off')
            expected = sql(f'SELECT count(*),sum(b),avg(b) FROM {evolved} WHERE {predicate}')
            sql('SET dugres.enabled=on')
            assert sql(f'SELECT count(*),sum(b),avg(b) FROM {evolved} WHERE {predicate}') == expected
            assert node(explain(f'SELECT count(*),sum(b),avg(b) FROM {evolved} WHERE {predicate}'))
        checks['dropped_physical_holes_and_old_segment_missing_defaults'] = True

        query = f'SELECT count(*),sum(b),avg(b) FROM {column} WHERE id>=8000'
        sql('BEGIN ISOLATION LEVEL REPEATABLE READ')
        old = sql(query)
        sql(f'UPDATE {column} SET b=b+5 WHERE id=8192; DELETE FROM {column} WHERE id=8191; '
            f'INSERT INTO {column} VALUES(9000,1,99,NULL,\'new\')', writer)
        assert sql(query) == old
        sql(f'UPDATE {column} SET b=b+1 WHERE id=8000')
        sql('SET LOCAL dugres.enabled=off')
        own = sql(query)
        sql('SET LOCAL dugres.enabled=on')
        assert sql(query) == own
        sql('COMMIT; SET dugres.enabled=off')
        current = sql(query)
        sql('SET dugres.enabled=on')
        assert sql(query) == current and current != old
        checks['old_snapshot_own_write_and_committed_versions'] = True

        # Exercise callbacks that must unwrap the native heap descriptor and
        # reconstruct every logical column, outside projected CustomScan use.
        sql(f'CREATE INDEX {column}_id ON {column}(id); SET dugres.enabled=off; '
            'SET enable_seqscan=off; SET enable_bitmapscan=on; SET enable_indexscan=off')
        bitmap_query = f'SELECT id,length(payload) FROM {column} WHERE id BETWEEN 8100 AND 8110 ORDER BY id'
        bitmap_result = sql(bitmap_query)
        assert node(explain(bitmap_query), 'Bitmap Heap Scan') is not None
        sql('SET enable_seqscan=on; SET enable_bitmapscan=off')
        assert sql(bitmap_query) == bitmap_result
        tid_query = f"SELECT id,b,length(payload),ctid FROM {column} WHERE ctid>='(0,2)'::tid AND ctid<'(2,1)'::tid ORDER BY ctid"
        sql('SET enable_tidscan=off')
        tids = sql(tid_query)
        sql('SET enable_tidscan=on; SET enable_seqscan=off')
        assert node(explain(tid_query), 'Tid Range Scan') is not None
        assert sql(tid_query) == tids
        sql('SET enable_seqscan=on')
        total = sql(f'SELECT count(*),sum(b),sum(length(payload)) FROM {column}')
        for method in ('BERNOULLI', 'SYSTEM'):
            sample_query = f'SELECT count(*),sum(b),sum(length(payload)) FROM {column} TABLESAMPLE {method}(100)'
            assert sql(sample_query) == total
            assert node(explain(sample_query), 'Sample Scan') is not None
        sql(f'ANALYZE {column}')
        assert sql(f"SELECT count(*)=5 FROM pg_stats WHERE tablename='{column}'") == 't'
        cursor_query = f'SELECT id,b,length(payload) FROM {column}'
        assert explain(cursor_query)['Node Type'] == 'Seq Scan'
        sql(f'BEGIN; DECLARE de_zone_cursor SCROLL CURSOR FOR {cursor_query}')
        forward = sql('FETCH FORWARD 10 FROM de_zone_cursor').splitlines()
        backward = sql('FETCH BACKWARD 5 FROM de_zone_cursor').splitlines()
        assert backward == list(reversed(forward[4:9])), (forward, backward)
        sql('CLOSE de_zone_cursor; COMMIT; SET dugres.enabled=on')
        checks['bitmap_tid_range_sample_analyze_and_backward_cursor_callbacks'] = True
        sql('SET dugres.enabled=off; SET max_parallel_workers_per_gather=2; '
            'SET min_parallel_table_scan_size=0; SET parallel_setup_cost=0; SET parallel_tuple_cost=0')
        parallel_query = f'SELECT count(*),sum(b),min(b),max(b) FROM {column}'
        parallel_result = sql(parallel_query)
        parallel_plan = explain(parallel_query)
        gather = node(parallel_plan, 'Gather')
        assert gather and gather['Workers Launched'] > 0, parallel_plan
        sql('SET max_parallel_workers_per_gather=0; SET dugres.enabled=on')
        assert sql(parallel_query) == parallel_result
        report['parallel_callback_plan'] = parallel_plan
        checks['parallel_native_heap_descriptor_and_logical_rows'] = True

        # Even an all-rejected segment must authenticate/decode. Changing the
        # key or a decode budget invalidates an earlier warm negative proof.
        sql('SET dugres.delta_store=off')
        for name in ('valid', 'wrong'):
            path = data / ('.zone-test-' + name + '-' + token)
            with path.open('xb') as output:
                os.fchmod(output.fileno(), 0o600)
                output.write(secrets.token_bytes(32))
            keys.append(path)
        sql('SET dugres.segment_key_file=' + literal(str(keys[0])) + '; '
            f'CREATE TABLE {encrypted}(id int,payload text) USING colstore; '
            f"INSERT INTO {encrypted} VALUES(1,repeat('x',2097152)); PREPARE de_zone_negative AS SELECT count(*) FROM {encrypted} WHERE id>100")
        assert sql('EXECUTE de_zone_negative') == '0'
        before = {str(path): digest(path) for directory in (local, archive) for path in directory.glob('*.dcol')}
        sql('SET dugres.segment_decode_mb=1')
        expected_error('EXECUTE de_zone_negative', '54000', 'dugres.segment_decode_mb')
        sql('SET dugres.segment_decode_mb=64; SET dugres.segment_key_file=' + literal(str(keys[1])))
        expected_error('EXECUTE de_zone_negative', 'XX001', 'authentication')
        assert before == {str(path): digest(path) for directory in (local, archive) for path in directory.glob('*.dcol')}
        sql('SET dugres.segment_key_file=' + literal(str(keys[0])))
        assert sql('EXECUTE de_zone_negative') == '0'
        sql('DEALLOCATE de_zone_negative; RESET dugres.segment_key_file')
        checks['negative_proofs_respect_key_and_decode_budget_changes_without_file_damage'] = True

        sql(f'CREATE TABLE {damaged}(id int,b bigint) USING colstore; INSERT INTO {damaged} VALUES(1,10)')
        entry = json.loads(sql("SELECT json_build_object('id',segment_id,'anchor',encode(anchor,'hex')) "
            f"FROM dugres_internal.segments WHERE table_oid='{damaged}'::regclass"))
        original = bytes.fromhex(entry['anchor'])
        changed = bytearray(original)
        # A valid CRC is insufficient: authenticated unencrypted column
        # metadata must still agree with decoded values before rejecting rows.
        struct.pack_into('<qq', changed, 128 + 40, 1000, 1000)
        changed[48:52] = bytes(4)
        struct.pack_into('<I', changed, 48, crc32c(changed))
        for directory in (local, archive):
            path = directory / (entry['id'] + '.dcol')
            files.append((path, original))
            replace_bytes(path, changed)
        sql('BEGIN; UPDATE dugres_internal.segments SET anchor=decode(' + literal(changed.hex()) + ",'hex') WHERE segment_id=" + literal(entry['id']))
        sql('SET dugres.segment_cache_mb=63; SET dugres.segment_cache_mb=64')
        expected_error(f'SELECT count(*) FROM {damaged} WHERE id<100', 'XX001', 'zone map does not match')
        sql('ROLLBACK')
        for path, raw in files:
            replace_bytes(path, raw)
        files.clear()
        sql('SET dugres.segment_cache_mb=63; SET dugres.segment_cache_mb=64')
        assert sql(f'SELECT count(*) FROM {damaged} WHERE id<100') == '1'
        checks['crc_correct_false_bounds_cannot_hide_matching_rows'] = True
        assert digest(library) == report['extension_sha256']
        assert all(digest(project / name) == value for name, value in report['source_sha256'].items())
        report['status'] = 'passed'
        print(f"PASS: {len(report['cases'])} projection/zone cases and {len(checks)} callback, snapshot and corruption check groups")
    except Exception as error:
        report['error'] = repr(error)
        raise
    finally:
        cleanup_errors = []
        for path, raw in files:
            try:
                replace_bytes(path, raw)
            except Exception as error:
                cleanup_errors.append(repr(error))
        try:
            sql('ROLLBACK; RESET dugres.segment_key_file; RESET dugres.segment_decode_mb; '
                f'DROP TABLE IF EXISTS {column},{heap},{evolved},{encrypted},{damaged}')
        except Exception as error:
            cleanup_errors.append(repr(error))
        session.close()
        writer.close()
        for path in keys:
            try:
                path.unlink(missing_ok=True)
            except Exception as error:
                cleanup_errors.append(repr(error))
        if cleanup_errors:
            report.update(status='failed', cleanup_errors=cleanup_errors)
        (reports / 'zone-scan-acceptance.json').write_text(json.dumps(report, indent=2) + '\n')
        if cleanup_errors and 'error' not in report:
            raise RuntimeError('Zone scan fixture cleanup failed')


if __name__ == '__main__':
    main()
