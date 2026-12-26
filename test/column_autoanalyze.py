#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Verify real autovacuum-triggered logical colstore statistics in a private cluster."""
import argparse
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
import uuid


def literal(value):
    return "'" + value.replace("'", "''") + "'"


def main():
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pg-prefix', type=Path, default=Path('/workspace/scratch/dugres-package/artifacts/opt/pg'))
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-column-autoanalyze'))
    parser.add_argument('--reports', type=Path, default=project / 'reports/components')
    parser.add_argument('--port', type=int, default=55460)
    args = parser.parse_args()
    args.reports.mkdir(parents=True, exist_ok=True)
    args.work_root.mkdir(mode=0o700)
    assert args.work_root.stat().st_uid == os.geteuid(), 'A private OS-owned work directory is required'
    data = args.work_root / 'data'
    pgbin = args.pg_prefix / 'bin'
    library = args.pg_prefix / 'lib/postgresql/dugres.so'
    server_log = args.reports / 'column-autoanalyze-server.log'
    server_log.write_text('')
    table = 'de_auto_stats_' + uuid.uuid4().hex[:12]
    env = os.environ.copy()
    for name in ('PGPASSWORD', 'PGPASSFILE', 'PGSERVICE', 'PGSERVICEFILE', 'PGOPTIONS'):
        env.pop(name, None)
    env.update(PGHOST=str(args.work_root), PGPORT=str(args.port), PGUSER='postgres', PGDATABASE='postgres')
    source_paths = [project / 'src/colstore/am_handler.c', project / 'src/colstore/storage.c']
    source_hashes = {str(path.relative_to(project)): hashlib.sha256(path.read_bytes()).hexdigest() for path in source_paths}
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'failed',
              'scope': 'native real autovacuum ANALYZE over logical colstore rows; no column cost model, segment reclamation or complete Docker claim',
              'extension_sha256': hashlib.sha256(library.read_bytes()).hexdigest(), 'source_sha256': source_hashes,
              'harness_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'checks': {}, 'automatic_phases': [], 'disposable_postgresql_stopped': False,
              'disposable_postgresql_removed': False}
    started = False

    def sql(statement):
        result = subprocess.run([pgbin / 'psql', '-X', '-qAt', '-v', 'ON_ERROR_STOP=1'],
                                input='SET dugres.enabled=off; SET DateStyle=\'ISO,YMD\';\n' + statement,
                                env=env, text=True, capture_output=True, timeout=15)
        if result.returncode:
            raise RuntimeError(result.stderr.strip())
        return result.stdout.strip()

    def auto_state():
        return json.loads(sql("SELECT json_build_object('analyze_count',analyze_count,'autoanalyze_count',autoanalyze_count,"
                              "'last_autoanalyze',last_autoanalyze,'n_live_tup',n_live_tup) FROM pg_stat_all_tables "
                              'WHERE relid=' + literal(table) + '::regclass;'))

    def await_auto(previous):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            state = auto_state()
            assert state['analyze_count'] == 0, 'Manual ANALYZE is not automatic acceptance evidence'
            if state['autoanalyze_count'] > previous:
                assert state['last_autoanalyze'] is not None
                return state
            time.sleep(0.25)
        raise AssertionError('No automatic ANALYZE completed within the bounded 45-second phase')

    def check_statistics(phase, state):
        observed = json.loads(sql("SELECT json_object_agg(attname,json_build_object('null_frac',null_frac,'n_distinct',n_distinct,"
            "'histogram',array_to_json(histogram_bounds),'common_values',array_to_json(most_common_vals),"
            "'common_frequencies',array_to_json(most_common_freqs),'correlation',correlation)) FROM pg_stats "
            "WHERE schemaname='public' AND tablename=" + literal(table) + ';'), parse_float=Decimal)
        expected = {}
        updated = phase == 'committed_update_refresh'
        day_shift = 100000 if updated else 0
        amount_shift = Decimal('1000000.00') if updated else Decimal('0.00')
        # These bounds come from the independent Python input specification,
        # not a second SQL read through the same decoder under test.
        known_bounds = {
            'id': (Decimal(1), Decimal(1000)),
            'day': (str(date(2000, 1, 1) + timedelta(days=day_shift)),
                    str(date(2000, 1, 1) + timedelta(days=day_shift + 998))),
            'amount': (amount_shift + Decimal('0.01'), amount_shift + Decimal('9.99')),
        }
        for column in ('id', 'grp', 'day', 'amount', 'empty'):
            target = '"' + column + '"'
            expected[column] = json.loads(sql('SELECT json_build_object(\'rows\',count(*),\'nulls\',count(*)-count(' + target + '),'
                "'distinct',count(DISTINCT " + target + "),'minimum',min(" + target + ")::text,'maximum',max(" + target + ')::text) FROM ' + table + ';'))
            item = expected[column]
            stats = observed[column]
            assert abs(float(stats['null_frac']) - item['nulls'] / item['rows']) < 0.000001, (column, stats, item)
            distinct = float(stats['n_distinct'])
            estimated = -distinct * item['rows'] if distinct < 0 else distinct
            assert abs(estimated - item['distinct']) < 0.001, (column, stats, item)
            histogram = stats['histogram']
            if column in ('id', 'day', 'amount'):
                assert histogram is not None and len(histogram) >= 2, (column, stats)
                convert = Decimal if column in ('id', 'amount') else str
                values = [convert(str(value)) for value in histogram]
                assert values == sorted(values), (column, histogram)
                lower, upper = known_bounds[column]
                assert convert(item['minimum']) == lower and convert(item['maximum']) == upper, (column, item, known_bounds[column])
                assert values[0] == lower and values[-1] == upper, (column, histogram, known_bounds[column])
            if column == 'empty':
                assert stats['histogram'] is None and stats['common_values'] is None and distinct == 0
        distributions = {'id': (0, 1000), 'grp': (250, 5) if phase == 'initial_insert_and_logical_values' else (500, 1),
                         'day': (200, 800), 'amount': (100, 900), 'empty': (1000, 0)}
        assert all((expected[name]['nulls'], expected[name]['distinct']) == distribution
                   for name, distribution in distributions.items()), expected
        common = json.loads(sql("SELECT json_object_agg(coalesce(grp::text,'NULL'),n) FROM (SELECT grp,count(*) n FROM " +
                                table + ' GROUP BY grp) q;'))
        stats = observed['grp']
        actual = {str(value): float(frequency) for value, frequency in zip(stats['common_values'], stats['common_frequencies'])}
        expected_common = {key: count / 1000 for key, count in common.items() if key != 'NULL'}
        known_common = {'42': 0.5} if updated else {str(key): 0.15 for key in range(5)}
        assert expected_common == known_common, (expected_common, known_common)
        assert actual.keys() == expected_common.keys(), (actual, expected_common)
        assert all(abs(actual[key] - value) < 0.000001 for key, value in expected_common.items())
        report['automatic_phases'].append({'phase': phase, 'worker_statistics': state,
            'logical_expectation': expected, 'independent_input_bounds': known_bounds, 'pg_stats': observed})

    try:
        with (args.reports / 'column-autoanalyze-initdb.log').open('w') as log:
            subprocess.run([pgbin / 'initdb', '-D', data, '--username=postgres', '--auth-local=trust', '--auth-host=reject',
                            '--no-locale', '--encoding=UTF8'], check=True, stdout=log, stderr=subprocess.STDOUT)
        options = (f"-k {args.work_root} -p {args.port} -c listen_addresses='' -c shared_preload_libraries=dugres "
                   '-c autovacuum=on -c autovacuum_naptime=1s -c log_autovacuum_min_duration=0')
        subprocess.run([pgbin / 'pg_ctl', '-D', data, '-l', server_log, '-w', 'start', '-o', options],
                       check=True, capture_output=True, timeout=60)
        started = True
        sql('CREATE EXTENSION dugres; CREATE TABLE ' + table + '(id bigint,grp integer,day date,amount numeric(12,2),empty text) '
            'USING colstore WITH(autovacuum_enabled=true,autovacuum_analyze_threshold=10,autovacuum_analyze_scale_factor=0,'
            'autovacuum_vacuum_threshold=1000000,autovacuum_vacuum_scale_factor=0,autovacuum_vacuum_insert_threshold=-1);')
        for column in ('id', 'grp', 'day', 'amount', 'empty'):
            sql('ALTER TABLE ' + table + ' ALTER COLUMN "' + column + '" SET STATISTICS 1000;')
        sql('COPY ' + table + ' FROM STDIN;\n' + '\n'.join(str(i) + '\t' + ('\\N' if i % 4 == 0 else str(i % 5)) + '\t' +
            ('\\N' if i % 5 == 0 else str(date(2000, 1, 1) + timedelta(days=i - 1))) + '\t' +
            ('\\N' if i % 10 == 0 else format(Decimal(i) / 100, 'f')) + '\t\\N'
            for i in range(1, 1001)) + '\n\\.\n')
        first = await_auto(0)
        check_statistics('initial_insert_and_logical_values', first)
        report['checks']['actual_worker_count_and_timestamp_without_manual_analyze'] = True
        report['checks']['logical_null_distinct_histogram_and_mcv_statistics'] = True
        blocks = json.loads(sql('SELECT json_agg(dugres_segment_info(anchor)) FROM dugres_internal.segments WHERE table_oid=' + literal(table) + '::regclass;'))
        assert all(entry['column_blocks'][2]['encoding'] in (1, 2) and entry['column_blocks'][3]['encoding'] in (3, 4) for entry in blocks)
        report['checks']['real_compact_date_and_decimal_columns_sampled'] = True
        sql('UPDATE ' + table + ' SET grp=CASE WHEN id%2=0 THEN NULL ELSE 42 END,day=day+100000,amount=amount+1000000.00;')
        second = await_auto(first['autoanalyze_count'])
        assert second['last_autoanalyze'] > first['last_autoanalyze']
        check_statistics('committed_update_refresh', second)
        report['checks']['automatic_update_refreshes_changed_values_and_distribution'] = True
        log = server_log.read_text()
        assert log.count('automatic analyze of table "postgres.public.' + table + '"') >= 2, 'Both actual worker phases must appear in the server log'
        report['checks']['real_automatic_worker_logs_retained'] = True
        assert hashlib.sha256(library.read_bytes()).hexdigest() == report['extension_sha256'], 'Installed kernel changed during acceptance'
        assert source_hashes == {str(path.relative_to(project)): hashlib.sha256(path.read_bytes()).hexdigest() for path in source_paths}, 'Source changed during acceptance'
        report['checks']['stable_kernel_and_source_hashes'] = True
        report['status'] = 'passed'
        print('PASS: actual autovacuum ANALYZE, logical compact values, exact statistics and automatic update refresh')
    except Exception as error:
        report['error'] = str(error)
        raise
    finally:
        if started:
            stopped = subprocess.run([pgbin / 'pg_ctl', '-D', data, '-m', 'fast', '-w', 'stop'], capture_output=True, timeout=60)
            report['disposable_postgresql_stopped'] = stopped.returncode == 0 and not (data / 'postmaster.pid').exists()
            if not report['disposable_postgresql_stopped']:
                report.update(status='failed', cleanup_error='The private database could not be stopped; directory retained')
        if report['disposable_postgresql_stopped']:
            shutil.rmtree(args.work_root)
            report['disposable_postgresql_removed'] = True
        report['server_log_sha256'] = hashlib.sha256(server_log.read_bytes()).hexdigest()
        (args.reports / 'column-autoanalyze-test.json').write_text(json.dumps(report, indent=2, default=str) + '\n')
        if report.get('cleanup_error') and 'error' not in report:
            raise RuntimeError(report['cleanup_error'])


if __name__ == '__main__':
    main()
