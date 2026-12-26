#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Recover actual missing segment files through indexed and fallback anchors.

Requires a caller-owned disposable PostgreSQL cluster and filesystem ownership.
The larger --segments 100000 profile creates real one-row segments; it does not
populate a synthetic catalog or install a test-only product lookup function.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import time
import uuid

from column_concurrency import Session


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--segments', type=int, default=64)
    parser.add_argument('--reports', type=Path, default=Path(os.environ.get('DUGRES_REPORT_DIR', 'reports')))
    args = parser.parse_args()
    if args.segments < 1 or args.segments > 1000000:
        parser.error('--segments must be between 1 and 1000000')
    args.reports.mkdir(parents=True, exist_ok=True)
    session, old = Session(), Session()

    def sql(statement, connection=session, timeout=30):
        return connection.finish(connection.send(statement.rstrip().rstrip(';') + ';'), timeout=timeout)

    token = uuid.uuid4().hex[:12]
    fill, probe, role = 'de_anchor_fill_' + token, 'de_anchor_probe_' + token, 'de_anchor_role_' + token
    checks = {}
    report = {'status': 'failed', 'scope': 'real local/archive file loss, indexed catalog recovery and safe sequential fallback; not PITR, reclamation or a production performance claim',
              'checks': checks, 'background_segments_requested': args.segments}
    library = Path(subprocess.check_output([os.environ.get('PG_CONFIG', 'pg_config'), '--pkglibdir'], text=True).strip()) / 'dugres.so'
    report['extension_sha256'] = hashlib.sha256(library.read_bytes()).hexdigest()
    try:
        settings = json.loads(sql("SELECT json_build_object('data',current_setting('data_directory'),"
            "'archive',current_setting('dugres.archive_dir'),'db',(SELECT oid FROM pg_database WHERE datname=current_database()),"
            "'library',current_setting('dynamic_library_path'));"))
        data = Path(settings['data']).resolve()
        assert data.is_dir() and data.stat().st_uid == os.geteuid(), 'Fixture requires server filesystem ownership'
        local = data / 'dugres_segments' / str(settings['db'])
        archive_root = Path(settings['archive']) if settings['archive'] else data / 'dugres_archive'
        if not archive_root.is_absolute():
            archive_root = data / archive_root
        archive = archive_root / str(settings['db'])
        # This fixture deliberately creates one immutable file per row.
        report['write_producer'] = 'direct immutable segments; pending writes tested separately'
        sql('SET dugres.delta_store=off; SET dugres.enabled=off; SET dugres.segment_cache_mb=1; SET max_parallel_workers_per_gather=0; '
            'SET max_parallel_maintenance_workers=0; SET jit=off; SET enable_bitmapscan=off; SET enable_seqscan=off; '
            f'CREATE TABLE {fill}(v bigint) USING colstore; CREATE TABLE {probe}(id integer PRIMARY KEY,v bigint) USING colstore;')
        started = time.monotonic()
        sql(f'INSERT INTO {fill} SELECT g FROM generate_series(1,{args.segments}) g;', timeout=600)
        report['background_load_seconds'] = round(time.monotonic() - started, 3)
        # Separate statements deliberately exercise today's one-seal-per-write
        # path and put the recovery targets after the large background catalog.
        sql(''.join(f'INSERT INTO {probe} VALUES({i},{i * 7});' for i in range(1, 9)))
        actual = int(sql(f"SELECT count(*) FROM dugres_internal.segments WHERE table_oid='{fill}'::regclass;"))
        assert actual == args.segments, (actual, args.segments)
        report['actual_background_segments'] = actual
        report['data_filesystem_type'] = subprocess.check_output(['stat', '-f', '-c', '%T', str(data)], text=True).strip()
        report['actual_local_files_after_load'] = sum(1 for _ in local.glob('*.dcol'))
        report['actual_archive_files_after_load'] = sum(1 for _ in archive.glob('*.dcol'))
        assert report['actual_local_files_after_load'] >= actual + 8
        assert report['actual_archive_files_after_load'] >= actual + 8
        anchors = json.loads(sql("SELECT json_agg(json_build_object('id',segment_id,'anchor',encode(anchor,'hex'))) "
            f"FROM dugres_internal.segments WHERE table_oid='{probe}'::regclass;"))
        assert len(anchors) == 8
        primary = sql("SELECT conname FROM pg_constraint WHERE conrelid='dugres_internal.segments'::regclass AND contype='p';")
        index_oid = int(sql("SELECT conindid FROM pg_constraint WHERE conrelid='dugres_internal.segments'::regclass AND contype='p';"))
        expected = str(sum(i * 7 for i in range(1, 9)))
        query = f'SELECT sum(v) FROM {probe} WHERE id BETWEEN 1 AND 8'

        def remove_external(items=anchors):
            for entry in items:
                for directory in (local, archive):
                    (directory / (entry['id'] + '.dcol')).unlink(missing_ok=True)

        def clear_cache(connection=session):
            sql('SET dugres.segment_cache_mb=2; SET dugres.segment_cache_mb=1;', connection)

        def verify_external(items=anchors):
            for entry in items:
                assert (local / (entry['id'] + '.dcol')).read_bytes() == bytes.fromhex(entry['anchor'])
                assert (archive / (entry['id'] + '.dcol')).read_bytes() == bytes.fromhex(entry['anchor'])

        def stats():
            sql('SELECT pg_stat_force_next_flush();')
            sql('SELECT pg_stat_clear_snapshot();', old)
            return json.loads(sql("SELECT json_build_object('index',(SELECT coalesce(idx_scan,0) FROM pg_stat_all_indexes "
                f"WHERE indexrelid={index_oid}),'sequential',(SELECT seq_scan FROM pg_stat_all_tables "
                "WHERE relid='dugres_internal.segments'::regclass));", old))

        def recover_samples():
            times = []
            for _ in range(7):
                remove_external()
                clear_cache()
                assert sql(query) == expected
                verify_external()
                remove_external()
                clear_cache()
                plan = json.loads(sql('EXPLAIN (ANALYZE,COSTS OFF,TIMING OFF,FORMAT JSON) ' + query))[0]
                verify_external()
                times.append(plan['Execution Time'])
            return {'execution_ms': times, 'p50_ms': statistics.median(times), 'p95_ms': max(times),
                    'segments_recovered_per_query': len(anchors), 'repetitions': len(times)}

        before = stats()
        report['indexed_recovery'] = recover_samples()
        after = stats()
        assert after['index'] >= before['index'] + 16 * 7, (before, after)
        checks['actual_recovery_uses_primary_index'] = True
        checks['exact_anchor_bytes_recreate_both_external_copies'] = True
        report['index_scan_delta'] = after['index'] - before['index']
        sql('BEGIN; ALTER TABLE dugres_internal.segments DROP CONSTRAINT ' + primary + ';')
        report['sequential_recovery_without_primary'] = recover_samples()
        sql('ROLLBACK;')
        sequential_after = stats()
        assert sequential_after['sequential'] >= after['sequential'] + 16 * 7, (after, sequential_after)
        checks['missing_primary_uses_correct_sequential_recovery'] = True
        report['sequential_scan_delta'] = sequential_after['sequential'] - after['sequential']
        sql('BEGIN; ALTER TABLE dugres_internal.segments DROP CONSTRAINT ' + primary + '; '
            'ALTER TABLE dugres_internal.segments ADD PRIMARY KEY(segment_id,table_oid);')
        remove_external()
        clear_cache()
        assert sql(query) == expected
        verify_external()
        sql('ROLLBACK;')
        checks['incompatible_primary_definition_falls_back_safely'] = True
        sql('REINDEX INDEX dugres_internal.' + primary + ';')
        remove_external()
        clear_cache()
        assert sql(query) == expected
        verify_external()
        checks['recovery_after_actual_primary_rebuild'] = True

        sql('SET dugres.enabled=off; SET dugres.segment_cache_mb=1; BEGIN ISOLATION LEVEL REPEATABLE READ;', old)
        assert sql(query, old) == expected
        sql(f'UPDATE {probe} SET v=999 WHERE id=1;')
        remove_external()
        clear_cache(old)
        assert sql(query, old) == expected
        verify_external()
        sql('ROLLBACK;', old)
        checks['old_snapshot_recovers_immutable_prior_anchor'] = True
        sql(f'BEGIN; INSERT INTO {probe} VALUES(9,63);')
        own = json.loads(sql("SELECT json_agg(json_build_object('id',segment_id,'anchor',encode(anchor,'hex'))) "
            f"FROM dugres_internal.segments WHERE table_oid='{probe}'::regclass AND xmin=pg_current_xact_id()::text::xid;"))
        assert len(own) == 1
        remove_external(own)
        clear_cache()
        assert sql(f'SELECT v FROM {probe} WHERE id=9;') == '63'
        verify_external(own)
        sql('ROLLBACK;')
        checks['own_uncommitted_anchor_recovers_with_snapshot_self'] = True
        sql(f'CREATE ROLE {role}; GRANT SELECT ON {probe} TO {role};')
        remove_external()
        clear_cache()
        sql(f'SET ROLE {role};')
        assert sql(query) == str(int(expected) - 7 + 999)
        sql("DO $$ BEGIN BEGIN PERFORM 1 FROM dugres_internal.segments; RAISE EXCEPTION 'Private catalog readable'; "
            'EXCEPTION WHEN insufficient_privilege THEN NULL; END; END $$; RESET ROLE;')
        checks['table_reader_recovers_without_private_catalog_acl'] = True
        assert hashlib.sha256(library.read_bytes()).hexdigest() == report['extension_sha256']
        report['status'] = 'passed'
        print('PASS: indexed anchor recovery, missing/incompatible index fallback, rebuild, snapshots and private ACL')
    except Exception as error:
        report['error'] = str(error)
        raise
    finally:
        for connection in (old, session):
            try:
                sql('ROLLBACK; RESET ROLE;', connection)
            except Exception:
                pass
        try:
            sql(f'DROP TABLE IF EXISTS {probe},{fill}; DROP ROLE IF EXISTS {role};')
        except Exception as error:
            report.update(status='failed', cleanup_error=str(error))
            if 'error' not in report:
                raise
        finally:
            old.close()
            session.close()
            report['catalog_source_sha256'] = hashlib.sha256((Path(__file__).resolve().parents[1] / 'src/colstore/catalog.c').read_bytes()).hexdigest()
            (args.reports / 'anchor-lookup-test.json').write_text(json.dumps(report, indent=2) + '\n')


if __name__ == '__main__':
    main()
