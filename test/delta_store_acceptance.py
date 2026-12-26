#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise actual WAL-backed pending rows and bounded automatic sealing.

Requires an OS-owned disposable cluster. The optional restart deliberately
crashes that cluster and removes only this fixture's recoverable segment files.
This is not compaction/GC or sustained storage-growth acceptance.
"""
import argparse
import hashlib
import json
import math
import os
import shlex
from pathlib import Path
import subprocess
import time
import uuid

from column_concurrency import Session


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rows', type=int, default=100000)
    parser.add_argument('--wal-restart', action='store_true')
    args = parser.parse_args()
    if not 1024 <= args.rows <= 1000000:
        raise ValueError('Use a bounded fixture from 1,024 to 1,000,000 single inserts')
    project = Path(__file__).resolve().parents[1]
    reports = Path(os.environ.get('DUGRES_REPORT_DIR', project / 'reports'))
    reports.mkdir(parents=True, exist_ok=True)
    config = os.environ.get('PG_CONFIG', 'pg_config')
    library = Path(subprocess.check_output([config, '--pkglibdir'], text=True).strip()) / 'dugres.so'
    digest = lambda path: hashlib.sha256(Path(path).read_bytes()).hexdigest()
    sessions = [Session() for _ in range(3)]
    token = uuid.uuid4().hex[:10]
    column, heap, small, custom, single_command = ['de_delta_' + name + token for name in ('col_', 'heap_', 'small_', 'custom_', 'command_')]
    domain, role = 'de_delta_domain_' + token, 'de_delta_reader_' + token
    alternating = ['de_delta_alt_a_' + token, 'de_delta_alt_b_' + token]
    wide, competing, fallback = ['de_delta_' + name + token for name in ('wide_', 'competing_', 'fallback_')]
    report = {'status': 'failed', 'scope': 'Actual pending-row WAL/MVCC and bounded segment production; no delete-vector, background compaction, GC or whole-product claim',
        'extension_sha256': digest(library), 'harness_sha256': digest(__file__), 'checks': {}, 'rows': args.rows}
    checks = report['checks']

    def sql(statement, index=0, timeout=120):
        statement = statement.rstrip()
        if not statement.endswith((';', '\\.')):
            statement += ';'
        return sessions[index].finish(sessions[index].send(statement), timeout=timeout)

    def stats(table):
        return json.loads(sql("SELECT json_build_object('pending',(SELECT count(*) FROM dugres_internal.delta_rows "
            f"WHERE table_oid='{table}'::regclass AND payload IS NOT NULL),'redirected',(SELECT count(*) FROM dugres_internal.delta_rows "
            f"WHERE table_oid='{table}'::regclass AND payload IS NULL),'segments',count(*),'segment_rows',coalesce(sum(nrows),0)) "
            f"FROM dugres_internal.segments WHERE table_oid='{table}'::regclass"))

    def equivalent():
        sql('SET dugres.enabled=off')
        expected = sql(f'SELECT count(*),sum(v),avg(v),min(v),max(v) FROM {heap}')
        assert sql(f'SELECT count(*),sum(v),avg(v),min(v),max(v) FROM {column}') == expected
        sql('SET dugres.enabled=on')
        assert sql(f'SELECT count(*),sum(v),avg(v),min(v),max(v) FROM {column}') == expected
        assert sql(f'SELECT count(*) FROM ((TABLE {column} EXCEPT ALL TABLE {heap}) UNION ALL '
            f'(TABLE {heap} EXCEPT ALL TABLE {column})) mismatch') == '0'
        return expected

    try:
        settings = json.loads(sql("SELECT json_build_object('data',current_setting('data_directory'),'archive',current_setting('dugres.archive_dir'),"
            "'db',(SELECT oid FROM pg_database WHERE datname=current_database()))"))
        data = Path(settings['data']).resolve()
        assert data.is_dir() and data.stat().st_uid == os.geteuid(), 'Use an OS-owned disposable cluster'
        assert sql('SHOW dugres.delta_store') == 'on', 'Acceptance requires the product default pending path'
        for i in range(3):
            sql('SET dugres.enabled=off; SET max_parallel_workers_per_gather=0; SET max_parallel_maintenance_workers=0', i)
        sql(f'CREATE TABLE {column}(id int PRIMARY KEY,v bigint,d numeric(18,2),day date,payload text) USING colstore; '
            f'CREATE TABLE {heap}(LIKE {column} INCLUDING ALL) USING heap')
        timings = {}
        for table, name in ((heap, 'heap'), (column, 'colstore')):
            started = time.monotonic()
            sql('DO $$ BEGIN FOR i IN 1..' + str(args.rows) + f" LOOP INSERT INTO {table} VALUES(i,i*7,i/100.0,DATE '2000-01-01'+i%365,"
                "repeat('pending row ',5)); END LOOP; END $$", timeout=300)
            timings[name] = time.monotonic() - started
        report['single_insert_seconds'] = timings
        report['colstore_to_heap_elapsed_ratio'] = timings['colstore'] / timings['heap']
        before = stats(column)
        report['single_insert_storage'] = before
        assert before['segments'] <= math.ceil(args.rows / 4096) + 2, before
        assert before['pending'] < 4096, before
        assert before['redirected'] + before['pending'] == args.rows, before
        equivalent()
        checks['single_row_loop_batches_real_files_and_matches_heap'] = True

        # A PL/pgSQL/SPI loop can advance CIDs between iterations. One genuine
        # INSERT..SELECT must defer same-command private updates until commit.
        sql(f'CREATE TABLE {single_command}(id int,v bigint) USING colstore; '
            f'INSERT INTO {single_command} SELECT i,i*3 FROM generate_series(1,8192) i')
        command_stats = stats(single_command)
        report['single_command_storage'] = command_stats
        assert command_stats == {'pending': 0, 'redirected': 8192, 'segments': 2, 'segment_rows': 8192}, command_stats
        assert sql(f'SELECT count(*),sum(v) FROM {single_command}') == '8192|100675584'
        checks['single_insert_select_uses_poststatement_wal_batch_sealing'] = True
        # Remove the competing primary index only in this rolled-back fixture
        # transaction so cost estimates cannot select it instead of the exact
        # partial predicate whose maintenance this regression must exercise.
        sql('BEGIN; ALTER TABLE dugres_internal.delta_rows DROP CONSTRAINT delta_rows_pkey; '
            'SET LOCAL enable_seqscan=off; SET LOCAL enable_bitmapscan=off; SET LOCAL enable_indexonlyscan=off')
        pending_query = f"SELECT count(*) FROM dugres_internal.delta_rows WHERE table_oid='{single_command}'::regclass AND payload IS NOT NULL"
        assert sql(pending_query) == '0'
        partial_plan = json.loads(sql('EXPLAIN (ANALYZE,FORMAT JSON) ' + pending_query))[0]['Plan']
        report['pending_partial_index_plan'] = partial_plan
        assert 'delta_rows_pending' in json.dumps(partial_plan), partial_plan
        sql('ROLLBACK')
        checks['ordinary_sql_partial_index_excludes_redirected_rows'] = True

        sql('SET dugres.delta_flush_rows=65536; ' + f'CREATE TABLE {fallback}(id int,v bigint) USING colstore; '
            f'INSERT INTO {fallback} SELECT i,i*7 FROM generate_series(1,512) i')
        sql("BEGIN; UPDATE pg_index SET indisvalid=false WHERE indexrelid='dugres_internal.delta_rows_pending'::regclass")
        fallback_attempts = []
        for _ in range(2048):
            if stats(fallback)['pending'] == 0:
                break
            fallback_attempts.append(int(sql(f"SELECT dugres_flush('{fallback}'::regclass,64)")))
        assert stats(fallback)['pending'] == 0 and sum(fallback_attempts) == 512, fallback_attempts
        assert sql(f'SELECT count(*),sum(v) FROM {fallback}') == '512|919296'
        report['fallback_flush_attempts'] = fallback_attempts
        assert any(value == 0 for value in fallback_attempts), 'Fixture did not traverse an unproductive catalog prefix'
        sql('ROLLBACK; SET dugres.delta_flush_rows=4096')
        assert stats(fallback)['pending'] == 512
        assert sql(f'SELECT count(*),sum(v) FROM {fallback}') == '512|919296'
        checks['bounded_heap_fallback_advances_past_redirected_rows_and_rolls_back'] = True

        sql('SET dugres.delta_flush_rows=64; ' + '; '.join(f'CREATE TABLE {table}(id int) USING colstore' for table in alternating))
        sql('DO $$ BEGIN FOR i IN 1..192 LOOP ' + '; '.join(f'INSERT INTO {table} VALUES(i)' for table in alternating) + '; END LOOP; END $$')
        report['alternating_table_storage'] = {table: stats(table) for table in alternating}
        for table in alternating:
            observed = stats(table)
            assert observed['pending'] == 0 and observed['redirected'] == observed['segment_rows'] == 192, observed
            assert 3 <= observed['segments'] <= 4, observed
            assert sql(f'SELECT count(*),sum(id) FROM {table}') == '192|18528'
        sql('SET dugres.delta_flush_rows=4096')
        checks['alternating_tables_each_reach_their_own_batch_threshold'] = True

        sql('SET dugres.delta_flush_rows=65536; SET dugres.segment_write_mb=1; '
            f"CREATE TABLE {wide}(id int,payload text) USING colstore; INSERT INTO {wide} SELECT i,repeat('x',5000) FROM generate_series(1,512) i")
        flushed = []
        for _ in range(512):
            count = int(sql(f"SELECT dugres_flush('{wide}'::regclass,4096)"))
            if not count:
                break
            flushed.append(count)
        assert sum(flushed) == 512 and len(flushed) > 1, flushed
        assert sql(f'SELECT count(*),sum(length(payload)) FROM {wide}') == '512|2560000'
        report['one_mib_writer_batches'] = flushed
        sql('SET dugres.segment_write_mb=64; SET dugres.delta_flush_rows=4096')
        checks['batch_selection_respects_lower_writer_byte_budget'] = True

        sql('SET dugres.delta_flush_rows=65536; ' + f'CREATE TABLE {competing}(id int,v bigint) USING colstore; '
            f'INSERT INTO {competing} SELECT i,i*7 FROM generate_series(1,256) i')
        first = sql('BEGIN; ' + f"SELECT dugres_flush('{competing}'::regclass,64)", 1)
        second = sql('BEGIN; ' + f"SELECT dugres_flush('{competing}'::regclass,64)", 2)
        assert first == second == '64', (first, second)
        assert sql(f'SELECT count(*),sum(v) FROM {competing}') == '256|230272'
        sql('ROLLBACK', 1)
        sql('COMMIT', 2)
        assert sql(f'SELECT count(*),sum(v) FROM {competing}') == '256|230272'
        assert stats(competing)['pending'] == 192
        sql('SET dugres.delta_flush_rows=4096')
        checks['competing_flushers_skip_locks_and_rollback_atomically'] = True

        # Small committed writes must be durable before a full batch exists.
        sql(f'CREATE TABLE {small}(id int PRIMARY KEY,v bigint,payload text) USING colstore')
        for i in range(1, 17):
            sql(f"INSERT INTO {small} VALUES({i},{i * 3},repeat('wide pending ',500))", 1)
        assert stats(small) == {'pending': 16, 'redirected': 0, 'segments': 0, 'segment_rows': 0}
        assert sql(f'SELECT sum(v),sum(length(payload)) FROM {small}') == '408|104000'
        checks['small_commits_are_visible_without_external_segments'] = True

        old = sql('BEGIN ISOLATION LEVEL REPEATABLE READ; ' + f'SELECT sum(v) FROM {small}', 2)
        sql('BEGIN; ' + f'UPDATE {small} SET id=id+100,v=v+1 WHERE id<=8; DELETE FROM {small} WHERE id=16; '
            f"INSERT INTO {small} VALUES(200,99,'own write')", 1)
        own = sql(f'SELECT count(*),sum(v) FROM {small}', 1)
        sql(f'SELECT dugres_flush(\'{small}\'::regclass,4096)', 1)
        assert sql(f'SELECT count(*),sum(v) FROM {small}', 1) == own
        assert sql(f'SELECT sum(v) FROM {small}', 2) == old
        sql('COMMIT', 1)
        assert sql(f'SELECT sum(v) FROM {small}', 2) == old
        sql('COMMIT', 2)
        assert sql(f'SELECT count(*),sum(v) FROM {small}') == own
        sql('SET enable_seqscan=off; SET enable_bitmapscan=off')
        assert sql(f'SELECT v FROM {small} WHERE id=101') == '4'
        assert sql(f'SELECT count(*) FROM {small} WHERE id=1 OR id=16') == '0'
        sql('SET enable_seqscan=on')
        checks['own_writes_old_snapshots_and_index_keys_survive_sealing'] = True

        baseline = sql(f'SELECT id,v,md5(payload) FROM {small} ORDER BY id')
        sql('BEGIN; SAVEPOINT before_delta; ' + f"INSERT INTO {small} VALUES(999,999,'rollback'); "
            f'UPDATE {small} SET v=999 WHERE id=101; SELECT dugres_flush(\'{small}\'::regclass,4096); '
            'ROLLBACK TO before_delta; COMMIT', 1)
        assert sql(f'SELECT id,v,md5(payload) FROM {small} ORDER BY id') == baseline
        sql('BEGIN; ' + f"INSERT INTO {small} VALUES(998,998,'abort'); ROLLBACK", 1)
        assert sql(f'SELECT id,v,md5(payload) FROM {small} ORDER BY id') == baseline
        checks['savepoint_and_transaction_rollback_preserve_rows_and_locations'] = True

        sql(f"INSERT INTO {small} VALUES(101,777,'conflict') ON CONFLICT(id) DO NOTHING; "
            f"INSERT INTO {small} VALUES(101,8,'updated') ON CONFLICT(id) DO UPDATE SET v=excluded.v,payload=excluded.payload")
        assert sql(f"SELECT v||':'||payload FROM {small} WHERE id=101") == '8:updated'
        checks['speculative_conflict_and_update_return_correct_logical_values'] = True

        # COPY retains direct multirow segments and scans mix both locators.
        extra = '\n'.join(f'{args.rows+i}\t{-i}\t1.25\t2026-01-01\tcopy row' for i in range(1, 258))
        for table in (column, heap):
            sql(f'COPY {table} FROM STDIN;\n' + extra + '\n\\.\n')
        equivalent()
        checks['copy_segments_and_pending_locators_share_one_scan'] = True

        sql(f'CREATE DOMAIN {domain} AS int CHECK(VALUE>0); CREATE TABLE {custom}(id int,v {domain}) USING colstore; '
            f'INSERT INTO {custom} SELECT i,i FROM generate_series(1,100) i')
        assert sql(f'SELECT count(*),sum(v) FROM {custom}') == '100|5050'
        assert stats(custom)['pending'] == 100
        sql('DO $$ BEGIN BEGIN PERFORM dugres_flush(\'' + custom + "'::regclass,4096); "
            "RAISE EXCEPTION 'Unsupported custom/domain sealing unexpectedly passed'; EXCEPTION WHEN feature_not_supported THEN NULL; END; END $$")
        checks['custom_domain_values_remain_readable_without_unsafe_recoding'] = True

        sql(f'CREATE ROLE {role}; GRANT SELECT,INSERT,UPDATE,DELETE ON {small} TO {role}; SET ROLE {role}; '
            f"INSERT INTO {small} VALUES(300,300,'ordinary role')")
        assert sql(f'SELECT v FROM {small} WHERE id=300') == '300'
        sql("DO $$ BEGIN BEGIN PERFORM count(*) FROM dugres_internal.delta_rows; "
            "RAISE EXCEPTION 'Private delta catalog became public'; EXCEPTION WHEN insufficient_privilege THEN NULL; END; END $$; RESET ROLE")
        checks['ordinary_table_roles_work_without_private_catalog_access'] = True

        if args.wal_restart:
            expected = equivalent()
            identities = sql(f"SELECT segment_id FROM dugres_internal.segments WHERE table_oid='{column}'::regclass").splitlines()
            for session in sessions:
                session.close()
            options = shlex.split((data / 'postmaster.opts').read_text())
            assert options[1:3] == ['-D', str(data)], options
            postgres_options = shlex.join(options[3:])
            stopped = subprocess.run(['pg_ctl', '-D', str(data), '-m', 'immediate', '-w', 'stop'], capture_output=True, text=True, timeout=30)
            assert stopped.returncode == 0, stopped.stdout + stopped.stderr
            archive = Path(settings['archive']) if settings['archive'] else data / 'dugres_archive'
            archive = archive if archive.is_absolute() else data / archive
            removed = 0
            for directory in (data / 'dugres_segments' / str(settings['db']), archive / str(settings['db'])):
                for identity in identities:
                    path = directory / (identity + '.dcol')
                    if path.exists():
                        path.unlink()
                        removed += 1
            started = subprocess.run(['pg_ctl', '-D', str(data), '-l', str(reports / 'delta-wal-restart.log'), '-w', 'start', '-o', postgres_options], capture_output=True, text=True, timeout=30)
            assert started.returncode == 0, started.stdout + started.stderr
            sessions = [Session() for _ in range(3)]
            assert equivalent() == expected
            assert sql(f'SELECT v FROM {small} WHERE id=300') == '300'
            report['restart_segment_copies_removed'] = removed
            assert removed > 0
            checks['actual_immediate_restart_and_wal_anchor_hydration'] = True
        assert digest(library) == report['extension_sha256']
        report['status'] = 'passed'
        print(f"PASS: {len(checks)} WAL pending-row groups; {args.rows} single inserts; {before['segments']} sealed segments")
    except Exception as error:
        report['error'] = repr(error)
        raise
    finally:
        try:
            sql(f'ROLLBACK; RESET ROLE; DROP TABLE IF EXISTS {column},{heap},{small},{custom},{single_command},{wide},{competing},{fallback},' +
                ','.join(alternating) + f'; DROP DOMAIN IF EXISTS {domain}; DROP ROLE IF EXISTS {role}')
        except Exception as error:
            report.update(status='failed', cleanup_error=repr(error))
        for session in sessions:
            session.close()
        (reports / 'delta-store-acceptance.json').write_text(json.dumps(report, indent=2) + '\n')
        if 'cleanup_error' in report and 'error' not in report:
            raise RuntimeError('Pending-row fixture cleanup failed')


if __name__ == '__main__':
    main()
