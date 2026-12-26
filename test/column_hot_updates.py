#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise real directory HOT chains, index roots and snapshot protection."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import uuid

from column_concurrency import Session


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wal-restart', action='store_true', help='Immediately stop and restart the caller-owned disposable database')
    args = parser.parse_args()
    sessions = [Session() for _ in range(4)]
    observer, old, writer, dropper = sessions
    prefix = 'de_hot_' + uuid.uuid4().hex
    tables = []
    checks = {}
    project = Path(__file__).resolve().parents[1]
    reports = Path(os.environ.get('DUGRES_REPORT_DIR', project / 'reports'))
    reports.mkdir(parents=True, exist_ok=True)
    library = Path(subprocess.check_output(['pg_config', '--pkglibdir'], text=True).strip()) / 'dugres.so'
    library_sha = hashlib.sha256(library.read_bytes()).hexdigest()
    report = {'status': 'failed', 'scope': 'native PostgreSQL directory HOT and serial index acceptance; no hot-row tier or complete Docker claim',
              'extension_sha256': library_sha, 'wal_restart_requested': args.wal_restart, 'checks': checks}

    def table(suffix):
        name = prefix + suffix
        observer.run(f'CREATE TABLE {name}(id bigint,value bigint,day date,note text) USING colstore;')
        tables.append(name)
        return name

    try:
        for session in sessions:
            session.run('SET dugres.enabled=off; SET max_parallel_maintenance_workers=0;')
        name = table('_snapshot')
        observer.run(f"INSERT INTO {name} VALUES(1,10,'2000-01-01','old');")
        assert old.run('BEGIN ISOLATION LEVEL REPEATABLE READ;'
                       f"SELECT value||':'||day::text||':'||note FROM {name};") == '10:2000-01-01:old'
        writer.run(f"BEGIN; UPDATE {name} SET value=20,day='2050-01-01',note='new' WHERE id=1;")
        assert writer.run(f"SELECT pg_stat_get_xact_tuples_hot_updated('{name}'::regclass)>0;") == 't'
        writer.run('COMMIT;')
        partial, full = name + '_partial', name + '_value'
        observer.run(f'CREATE INDEX {partial} ON {name}(value) WHERE value<15; CREATE INDEX {full} ON {name}(value);')
        assert observer.run("SELECT bool_and(indcheckxmin) FROM pg_index WHERE indexrelid IN "
                            f"('{partial}'::regclass,'{full}'::regclass);") == 't'
        plan = old.run(f'SET LOCAL enable_seqscan=off; EXPLAIN (COSTS OFF) SELECT id FROM {name} WHERE value=10;')
        assert partial not in plan and full not in plan, 'An old snapshot used a new index with an incomplete HOT history'
        assert old.run(f'SELECT id FROM {name} WHERE value=10;') == '1'
        assert old.run(f'SELECT count(*) FROM {name} WHERE value=20;') == '0'
        old.run('COMMIT;')
        observer.run('SET enable_seqscan=off; SET enable_bitmapscan=off;')
        assert full in observer.run(f'EXPLAIN (COSTS OFF) SELECT id FROM {name} WHERE value=20;')
        assert observer.run(f"SELECT id||':'||day::text||':'||note FROM {name} WHERE value=20;") == '1:2050-01-01:new'
        assert observer.run(f'SELECT count(*) FROM {name} WHERE value=10;') == '0'
        checks['actual_indexless_hot_updates_and_old_snapshot_index_exclusion'] = True
        checks['partial_index_and_live_hot_leaf_root_tid_lookup'] = True

        identity = name + '_id'
        observer.run(f'CREATE UNIQUE INDEX {identity} ON {name}(id);')
        assert old.run('BEGIN ISOLATION LEVEL REPEATABLE READ; SET LOCAL enable_seqscan=off;'
                       f'SELECT value FROM {name} WHERE id=1;') == '20'
        writer.run('BEGIN;')
        hot_before = int(writer.run(f"SELECT pg_stat_get_xact_tuples_hot_updated('{name}'::regclass);"))
        writer.run(f"UPDATE {name} SET id=2,value=30,day='2400-01-01',note='indexed' WHERE id=1;")
        # PostgreSQL's backend-local HOT counter can survive a COMMIT until
        # statistics are flushed. Compare the delta within this transaction.
        assert int(writer.run(f"SELECT pg_stat_get_xact_tuples_hot_updated('{name}'::regclass);")) == hot_before, 'Indexed update added HOT activity'
        writer.run('COMMIT;')
        assert old.run(f'SELECT value FROM {name} WHERE id=1;') == '20'
        old.run('COMMIT;')
        assert observer.run(f"SELECT value||':'||day::text FROM {name} WHERE id=2;") == '30:2400-01-01'
        assert observer.run(f'SELECT count(*) FROM {name} WHERE id=1 OR value=20;') == '0'
        observer.run(f'VACUUM (FREEZE) {name};')
        assert observer.run(f'SELECT value FROM {name} WHERE id=2;') == '30'
        checks['indexed_updates_remain_non_hot_and_preserve_snapshot_keys'] = True

        aborted = table('_aborted')
        observer.run(f"INSERT INTO {aborted} VALUES(1,10,'2000-01-01','base');")
        writer.run(f"BEGIN; UPDATE {aborted} SET value=99; ROLLBACK;")
        observer.run(f'CREATE UNIQUE INDEX {aborted}_id ON {aborted}(id); CREATE INDEX {aborted}_value ON {aborted}(value);')
        assert observer.run(f'SELECT value FROM {aborted} WHERE id=1;') == '10'
        assert observer.run(f'SELECT count(*) FROM {aborted} WHERE value=99;') == '0'
        checks['aborted_hot_member_does_not_break_index_build'] = True

        own = table('_own')
        writer.run(f"BEGIN; INSERT INTO {own} VALUES(1,10,'2000-01-01','own'); UPDATE {own} SET value=11; UPDATE {own} SET value=12; "
                   f'CREATE UNIQUE INDEX {own}_id ON {own}(id); COMMIT;')
        assert observer.run(f'SELECT value FROM {own} WHERE id=1;') == '12'
        checks['own_transaction_hot_predecessors_and_unique_build'] = True
        own_delete = table('_own_delete')
        writer.run(f"BEGIN; INSERT INTO {own_delete} VALUES(1,10,'2000-01-01','gone'),(2,20,'2050-01-01','kept'); "
                   f'UPDATE {own_delete} SET value=value+1; DELETE FROM {own_delete} WHERE id=1; '
                   f'CREATE UNIQUE INDEX {own_delete}_id ON {own_delete}(id); COMMIT;')
        assert observer.run(f'SELECT id||\':\'||value FROM {own_delete};') == '2:21'
        checks['own_deleted_hot_leaf_does_not_fail_unique_build'] = True

        pruned = table('_pruned')
        observer.run('CREATE EXTENSION IF NOT EXISTS pageinspect;')
        observer.run(f"INSERT INTO {pruned} VALUES(1,10,'2050-01-01','pruned');")
        writer.run(f'BEGIN; UPDATE {pruned} SET value=11; UPDATE {pruned} SET value=12; COMMIT;')
        observer.run(f'VACUUM (FREEZE) {pruned};')
        assert observer.run(f"SELECT count(*)>0 FROM heap_page_items(get_raw_page('{pruned}',0)) WHERE lp_flags=2;") == 't'
        observer.run(f'CREATE INDEX {pruned}_expression ON {pruned}((value+id)) WHERE day>=DATE \'2000-01-01\';')
        assert pruned + '_expression' in observer.run(f"EXPLAIN (COSTS OFF) SELECT id FROM {pruned} WHERE value+id=13 AND day>=DATE '2000-01-01';")
        assert observer.run(f"SELECT id FROM {pruned} WHERE value+id=13 AND day>=DATE '2000-01-01';") == '1'
        checks['vacuum_redirect_roots_and_partial_expression_index'] = True

        duplicate = table('_duplicates')
        observer.run(f"INSERT INTO {duplicate} VALUES(1,10,'2000-01-01','a'),(2,20,'2000-01-01','b');")
        writer.run(f'UPDATE {duplicate} SET value=30;')
        observer.run(f"DO $$ DECLARE rejected boolean:=false; BEGIN BEGIN CREATE UNIQUE INDEX {duplicate}_unique ON {duplicate}(value); "
                     "EXCEPTION WHEN unique_violation THEN rejected:=true; END; IF NOT rejected THEN RAISE EXCEPTION 'Duplicate live HOT values passed uniqueness'; END IF; END $$;")
        checks['unique_index_detects_duplicate_live_hot_values'] = True

        brin = table('_brin')
        observer.run(f"INSERT INTO {brin} VALUES(1,10,'2000-01-01','brin');")
        writer.run(f'UPDATE {brin} SET value=20;')
        observer.run(f'CREATE INDEX {brin}_range ON {brin} USING brin(value) WITH(pages_per_range=1); SET enable_bitmapscan=on; SET enable_indexscan=off;')
        assert brin + '_range' in observer.run(f'EXPLAIN (COSTS OFF) SELECT id FROM {brin} WHERE value=20;')
        assert observer.run(f'SELECT id FROM {brin} WHERE value=20;') == '1'
        writer.run(f'UPDATE {brin} SET value=40;')
        assert observer.run(f'SELECT id FROM {brin} WHERE value=40;') == '1'
        assert observer.run(f'SELECT count(*) FROM {brin} WHERE value=20;') == '0'
        checks['brin_build_and_bitmap_recheck_after_hot_history'] = True
        dropped = table('_drop')
        index = dropped + '_value'
        observer.run(f"INSERT INTO {dropped} VALUES(1,10,'2000-01-01','drop'); CREATE INDEX {index} ON {dropped}(value);")
        old.run(f'BEGIN; UPDATE {dropped} SET value=20 WHERE id=1;')
        writer_pid = writer.run('SELECT pg_backend_pid();')
        waiting_update = writer.send(f'BEGIN; UPDATE {dropped} SET value=value+10 WHERE id=1 RETURNING value;')
        deadline = time.monotonic() + 10
        while observer.run(f"SELECT coalesce(wait_event_type,'') FROM pg_stat_activity WHERE pid={writer_pid};") != 'Lock':
            assert time.monotonic() < deadline, 'Updater did not wait for its row lock'
            time.sleep(0.02)
        waiting_drop = dropper.send(f'DROP INDEX CONCURRENTLY {index};')
        deadline = time.monotonic() + 10
        while observer.run(f"SELECT NOT indisvalid FROM pg_index WHERE indexrelid='{index}'::regclass;") != 't':
            assert time.monotonic() < deadline, 'Concurrent index drop did not publish invalidation'
            time.sleep(0.02)
        old.run('COMMIT;')
        assert writer.finish(waiting_update) == '30'
        writer.run('COMMIT;')
        dropper.finish(waiting_drop)
        writer.run(f'UPDATE {dropped} SET value=40 WHERE id=1;')
        observer.run(f'CREATE INDEX {index} ON {dropped}(value); SET enable_indexscan=on; SET enable_bitmapscan=off;')
        assert observer.run(f'SELECT id FROM {dropped} WHERE value=40;') == '1'
        assert observer.run(f'SELECT count(*) FROM {dropped} WHERE value=20 OR value=30;') == '0'
        checks['concurrent_last_index_drop_during_tuple_lock_wait'] = True
        if args.wal_restart:
            data = Path(observer.run('SHOW data_directory;')).resolve()
            assert data.is_dir() and data.stat().st_uid == os.geteuid(), 'Restart requires an OS-owned disposable cluster'
            for session in sessions:
                session.close()
            log = reports / 'column-hot-wal-replay.log'
            log.write_text('')
            # restart preserves postmaster.opts, including private sockets,
            # preloaded modules and mounted-key settings supplied with -c.
            subprocess.run(['pg_ctl', '-D', str(data), '-m', 'immediate', '-l', str(log), '-w', 'restart'],
                           capture_output=True, check=True, timeout=60)
            sessions = [Session() for _ in range(4)]
            observer, old, writer, dropper = sessions
            observer.run('SET dugres.enabled=off; SET enable_seqscan=off; SET enable_bitmapscan=off;')
            assert observer.run(f'SELECT value FROM {name} WHERE id=2;') == '30'
            assert observer.run(f'SELECT id FROM {dropped} WHERE value=40;') == '1'
            assert observer.run(f"SELECT id FROM {pruned} WHERE value+id=13 AND day>=DATE '2000-01-01';") == '1'
            assert observer.run('SELECT pg_is_in_recovery();') == 'f'
            assert 'redo starts at' in log.read_text(), 'The test did not observe actual WAL redo'
            checks['immediate_shutdown_wal_replay_preserves_hot_indexes'] = True
        assert hashlib.sha256(library.read_bytes()).hexdigest() == library_sha, 'The installed kernel changed during acceptance'
        report['am_source_sha256'] = hashlib.sha256((project / 'src/colstore/am_handler.c').read_bytes()).hexdigest()
        report['status'] = 'passed'
        print('PASS: indexless HOT, old snapshots, root TIDs, aborted/own versions, pruning, uniqueness and BRIN')
    except Exception as error:
        report['error'] = str(error)
        raise
    finally:
        for session in sessions:
            try:
                session.run('ROLLBACK;')
            except Exception:
                pass
        cleanup_error = None
        for name in reversed(tables):
            try:
                observer.run(f'DROP TABLE IF EXISTS {name};')
            except Exception as error:
                cleanup_error = str(error)
        for session in sessions:
            try:
                session.close()
            except Exception as error:
                cleanup_error = str(error)
        if cleanup_error is not None:
            report['status'] = 'failed'
            report['cleanup_error'] = cleanup_error
        (reports / 'column-hot-updates.json').write_text(json.dumps(report, indent=2) + '\n')
        if cleanup_error is not None and 'error' not in report:
            raise RuntimeError('Column HOT acceptance cleanup failed: ' + cleanup_error)


if __name__ == '__main__':
    main()
