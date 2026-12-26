#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Verify retained multi-segment hits, LRU eviction and invalidation with real I/O loss."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import uuid

from column_concurrency import Session


def main():
    project = Path(__file__).resolve().parents[1]
    reports = Path(os.environ.get('DUGRES_REPORT_DIR', project / 'reports'))
    reports.mkdir(parents=True, exist_ok=True)
    connection = Session()
    table = 'de_lru_' + uuid.uuid4().hex[:12]
    anchors = {}
    removed = []
    checks = {}
    report = {'status': 'failed', 'scope': 'native bounded decoded-segment LRU; full decoding and no column-mask claim', 'checks': checks}
    library = Path(subprocess.check_output(['pg_config', '--pkglibdir'], text=True).strip()) / 'dugres.so'
    report['extension_sha256'] = hashlib.sha256(library.read_bytes()).hexdigest()
    try:
        settings = json.loads(connection.run("SELECT json_build_object('data',current_setting('data_directory'),"
            "'archive',current_setting('dugres.archive_dir'),'db',(SELECT oid FROM pg_database WHERE datname=current_database()));"))
        data = Path(settings['data']).resolve()
        assert data.stat().st_uid == os.geteuid(), 'Only an OS-owned disposable cluster may be used'
        archive = Path(settings['archive']) if settings['archive'] else data / 'dugres_archive'
        if not archive.is_absolute():
            archive = data / archive
        report['write_producer'] = 'direct immutable segments for exact segment-cache eviction'
        connection.run(f'SET dugres.delta_store=off; SET dugres.enabled=off; SET dugres.segment_cache_mb=64; CREATE TABLE {table}(id integer PRIMARY KEY) USING colstore;')
        mapping = {}
        known = set()
        for row in range(1, 301):
            identifiers = set(connection.run(f"INSERT INTO {table} VALUES({row}); SELECT segment_id FROM dugres_internal.segments WHERE table_oid='{table}'::regclass;").splitlines())
            new = identifiers - known
            assert len(new) == 1
            mapping[row] = new.pop()
            known = identifiers
        # Explicit point fetches establish the same recency order independently
        # of heap page order, physical TIDs or the query planner's scan choice.
        for row in range(1, 301):
            assert connection.run(f'SET enable_seqscan=off; SELECT id FROM {table} WHERE id={row};') == str(row)
        # At capacity, row 45 is the oldest survivor. A cached builtin hit must
        # make it recent before loading one more segment and evicting row 46.
        assert connection.run(f'SELECT id FROM {table} WHERE id=45;') == '45'
        connection.run(f'INSERT INTO {table} VALUES(301);')
        assert connection.run(f'SELECT id FROM {table} WHERE id=301;') == '301'
        for row in (1, 45, 46, 250, 275, 300):
            identity = mapping[row]
            anchors[identity] = bytes.fromhex(connection.run("SELECT encode(anchor,'hex') FROM dugres_internal.segments WHERE segment_id='" + identity + "';"))
            for directory in (data / 'dugres_segments' / str(settings['db']), archive / str(settings['db'])):
                path = directory / (identity + '.dcol')
                removed.append((path, path.read_bytes()))
                path.unlink()
            connection.run("DELETE FROM dugres_internal.segments WHERE segment_id='" + identity + "';")
        for row in (45, 250, 275, 300, 250):
            assert connection.run(f'SELECT id FROM {table} WHERE id={row};') == str(row)
        checks['multiple_recent_segments_survive_loss_of_all_recovery_copies'] = True
        connection.run(f"DO $$ BEGIN BEGIN PERFORM id FROM {table} WHERE id=46; RAISE EXCEPTION 'Untouched oldest entry was not evicted'; "
                       "EXCEPTION WHEN data_corrupted THEN NULL; END; END $$;")
        checks['cached_builtin_hit_updates_lru_recency_before_eviction'] = True
        connection.run(f"DO $$ BEGIN BEGIN PERFORM id FROM {table} WHERE id=1; RAISE EXCEPTION 'Old LRU entry was not evicted'; "
                       "EXCEPTION WHEN data_corrupted THEN NULL; END; END $$;")
        assert connection.run(f'SELECT id FROM {table} WHERE id=275;') == '275'
        checks['oldest_entry_evicted_and_failed_load_preserves_other_entries'] = True
        connection.run('SET dugres.segment_cache_mb=1;')
        connection.run(f"DO $$ BEGIN BEGIN PERFORM id FROM {table} WHERE id=300; RAISE EXCEPTION 'Cache reset reused an old entry'; "
                       "EXCEPTION WHEN data_corrupted THEN NULL; END; END $$;")
        checks['cache_limit_change_invalidates_all_slots'] = True
        assert hashlib.sha256(library.read_bytes()).hexdigest() == report['extension_sha256']
        report.update(status='passed', storage_source_sha256=hashlib.sha256((project / 'src/colstore/storage.c').read_bytes()).hexdigest())
        print('PASS: multiple retained segments, cached-hit recency, LRU eviction, failed-load isolation and whole-cache invalidation')
    except Exception as error:
        report['error'] = str(error)
        raise
    finally:
        cleanup_errors = []
        for path, raw in removed:
            try:
                with path.open('wb') as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                path.chmod(0o400)
            except Exception as error:
                cleanup_errors.append(str(error))
        try:
            connection.run(f'DROP TABLE IF EXISTS {table}; RESET dugres.segment_cache_mb;')
        except Exception as error:
            cleanup_errors.append(str(error))
        connection.close()
        if cleanup_errors:
            report.update(status='failed', cleanup_errors=cleanup_errors)
        (reports / 'cache-lru-test.json').write_text(json.dumps(report, indent=2) + '\n')
        if cleanup_errors and 'error' not in report:
            raise RuntimeError('LRU fixture cleanup failed')


if __name__ == '__main__':
    main()
