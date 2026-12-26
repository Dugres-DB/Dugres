#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Prove cached builtin reads and generic fallbacks in an actual private cluster."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import uuid

from column_concurrency import Session


def main():
    reports = Path(os.environ.get('DUGRES_REPORT_DIR', 'reports'))
    reports.mkdir(parents=True, exist_ok=True)
    session, old = Session(), Session()
    token = uuid.uuid4().hex[:10]
    column, heap, changed, mixed, domain_table, boundary = [prefix + token for prefix in
        ('de_cached_', 'de_cached_heap_', 'de_cached_ddl_', 'de_cached_mixed_', 'de_cached_domain_', 'de_cached_boundary_')]
    domain = 'de_cached_type_' + token
    checks, measurements = {}, {}
    library = Path(subprocess.check_output([os.environ.get('PG_CONFIG', 'pg_config'), '--pkglibdir'], text=True).strip()) / 'dugres.so'
    report = {'status': 'failed', 'extension_sha256': hashlib.sha256(library.read_bytes()).hexdigest(),
        'scope': 'Real cached INT2/INT4/INT8/DATE materialization and generic fallback counters per backend; not lazy decoding, column masks or direct vectors',
        'checks': checks, 'measurements': measurements}

    def sql(statement, connection=session):
        statement = statement.rstrip()
        return connection.run(statement if statement.endswith((';', '\\.')) else statement + ';')

    def counters():
        status = json.loads(sql('SELECT dugres_status()'))
        return {name: status[name] for name in ('column_cached_builtin_rows', 'column_context_rows')}

    def measure(name, query, rows, fast):
        before = counters()
        value = sql(query)
        after = counters()
        delta = {key: after[key] - before[key] for key in before}
        assert sum(delta.values()) == rows, (name, delta, rows)
        if fast is True:
            assert delta['column_cached_builtin_rows'] == rows and delta['column_context_rows'] == 0, (name, delta)
        elif fast is False:
            assert delta['column_cached_builtin_rows'] == 0 and delta['column_context_rows'] == rows, (name, delta)
        else:
            assert delta['column_context_rows'] > 0, (name, delta)
        measurements[name] = delta
        return value

    def equal():
        assert sql(f'SELECT count(*) FROM ((TABLE {column} EXCEPT ALL TABLE {heap}) '
                   f'UNION ALL (TABLE {heap} EXCEPT ALL TABLE {column})) d') == '0'

    try:
        report['write_producer'] = 'direct immutable segments; pending reads tested separately'
        sql('SET dugres.delta_store=off; SET dugres.enabled=off; SET max_parallel_workers_per_gather=0; SET max_parallel_maintenance_workers=0; '
            'SET enable_indexscan=off; SET enable_indexonlyscan=off; SET enable_bitmapscan=off; '
            'SET dugres.segment_cache_mb=63; SET dugres.segment_cache_mb=64; '
            f'CREATE TABLE {column}(id integer PRIMARY KEY,s smallint,b bigint,d date,repeated integer) USING colstore; '
            f'CREATE TABLE {heap}(LIKE {column} INCLUDING ALL) USING heap')
        small = ['-32768', '32767', '0', '\\N']
        big = ['-9223372036854775808', '9223372036854775807', '0', '\\N']
        dates = ['-infinity', 'infinity', '0001-01-01 BC', '2000-01-01', '2026-12-13', '\\N']
        count = 4096
        rows = '\n'.join(f'{i}\t{small[i % len(small)]}\t{big[i % len(big)]}\t{dates[i % len(dates)]}\t7' for i in range(1, count + 1))
        for table in (column, heap):
            sql(f'COPY {table} FROM STDIN;\n' + rows + '\n\\.\n')
        encodings = json.loads(sql("SELECT json_agg(DISTINCT (block->>'encoding')::integer) FROM dugres_internal.segments s, "
            "LATERAL jsonb_array_elements((dugres_segment_info(s.anchor)::jsonb)->'column_blocks') block "
            f"WHERE table_oid='{column}'::regclass"))
        assert {1, 2} <= set(encodings), encodings
        query = f'SELECT count(*),sum(id),min(s),max(s),min(b),max(b),min(d),max(d),sum(repeated) FROM {column}'
        expected = sql(query.replace(column, heap))
        assert measure('cold_native_scan', query, count, None) == expected
        assert measure('warm_native_scan', query, count, True) == expected
        plan = json.loads(sql('EXPLAIN (FORMAT JSON) ' + query))
        assert plan[0]['Plan']['Plans'][0]['Node Type'] == 'Seq Scan', plan
        equal()
        checks['plain_and_rle_boundaries_nulls_dates_and_exact_warm_path'] = True
        sql('SET dugres.segment_decode_mb=63; SET dugres.segment_decode_mb=64')
        assert measure('after_decode_policy_reset', query, count, None) == expected
        assert measure('warm_after_decode_policy_reset', query, count, True) == expected
        checks['decode_policy_change_invalidates_fast_path_cache'] = True

        sql('SET dugres.enabled=off; SET max_parallel_workers_per_gather=0; '
            'BEGIN ISOLATION LEVEL REPEATABLE READ', old)
        assert sql(f'SELECT b FROM {column} WHERE id=1', old) == '9223372036854775807'
        assert sql(f'SELECT b FROM {column} WHERE id=1', old) == '9223372036854775807'
        for table in (column, heap):
            sql(f'UPDATE {table} SET b=123,repeated=8 WHERE id=1; DELETE FROM {table} WHERE id=2; '
                f'INSERT INTO {table} VALUES(5000,-9,-10,DATE \'1900-01-01\',11)')
        assert sql(f'SELECT b FROM {column} WHERE id=1', old) == '9223372036854775807'
        assert sql(f'SELECT count(*) FROM {column} WHERE id=2', old) == '1'
        sql('COMMIT', old)
        sql('SET enable_seqscan=off; SET enable_indexscan=on; SET enable_indexonlyscan=on')
        assert sql(f'SELECT b FROM {column} WHERE id=1') == '123'
        assert measure('warm_index_point', f'SELECT b FROM {column} WHERE id=1', 1, True) == '123'
        equal()
        sql('SET enable_seqscan=on; SET enable_indexscan=off; SET enable_indexonlyscan=off')
        checks['old_snapshot_indexed_update_delete_and_insert_match_heap'] = True

        sql(f'CREATE TABLE {changed}(id integer,obsolete text) USING colstore; '
            f"INSERT INTO {changed} VALUES(1,'old'),(2,'value'); ALTER TABLE {changed} DROP COLUMN obsolete; "
            f'ALTER TABLE {changed} ADD COLUMN added bigint DEFAULT 42; '
            f'ALTER TABLE {changed} ADD COLUMN absent integer')
        assert sql(f'SELECT sum(id),sum(added),count(absent) FROM {changed}') == '3|84|0'
        assert measure('dropped_and_missing_columns', f'SELECT sum(id),sum(added),count(absent) FROM {changed}', 2, True) == '3|84|0'
        checks['dropped_binary_column_and_added_builtin_defaults_are_safe'] = True

        sql(f'CREATE TABLE {mixed}(i integer,v text,n numeric(18,2)) USING colstore; '
            f"INSERT INTO {mixed} VALUES(1,'payload',123.45),(2,NULL,NULL); "
            f'CREATE DOMAIN {domain} AS bigint CHECK(VALUE>=0); '
            f'CREATE TABLE {domain_table}(i {domain}) USING colstore; INSERT INTO {domain_table} VALUES(1),(NULL)')
        for name, table, query_text in [('binary_and_decimal', mixed, f'SELECT count(*),sum(n),max(v) FROM {mixed}'),
                                      ('domain', domain_table, f'SELECT count(*),sum(i) FROM {domain_table}')]:
            sql(query_text)
            measure(name, query_text, 2, False)
        checks['binary_decimal_and_domain_types_retain_generic_context_path'] = True

        sql(f'CREATE TABLE {boundary}(' + ','.join(f'c{i} integer' for i in range(64)) + ') USING colstore; '
            f'INSERT INTO {boundary} VALUES(' + ','.join(map(str, range(64))) + ')')
        sql(f'SELECT c0+c63 FROM {boundary}')
        assert measure('64_attribute_boundary', f'SELECT c0+c63 FROM {boundary}', 1, True) == '63'
        sql(f'ALTER TABLE {boundary} ADD COLUMN c64 integer DEFAULT 64')
        assert measure('65_attribute_fallback', f'SELECT c0+c63+c64 FROM {boundary}', 1, False) == '127'
        checks['bounded_stack_descriptor_boundary_and_wider_fallback'] = True
        assert hashlib.sha256(library.read_bytes()).hexdigest() == report['extension_sha256']
        report['status'] = 'passed'
        print('PASS: cached builtin counters, typed heap equality, schema changes, MVCC/indexed DML and generic fallbacks')
    except Exception as error:
        report['error'] = str(error)
        raise
    finally:
        try:
            sql('ROLLBACK', old)
            sql('ROLLBACK; ' + f'DROP TABLE IF EXISTS {column},{heap},{changed},{mixed},{domain_table},{boundary}; DROP DOMAIN IF EXISTS {domain}')
        except Exception as error:
            report.update(status='failed', cleanup_error=str(error))
        session.close()
        old.close()
        (reports / 'cached-builtin-rows-test.json').write_text(json.dumps(report, indent=2) + '\n')
        if 'cleanup_error' in report and 'error' not in report:
            raise RuntimeError('Cached builtin fixture cleanup failed')


if __name__ == '__main__':
    main()
