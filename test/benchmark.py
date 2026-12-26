#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Measure real PostgreSQL/colstore paths; keep incomplete review gates explicit."""
import argparse
import ctypes as c
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile
import time


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)]


class Connection:
    """Use the selected installation's real libpq, without a Python driver."""
    def __init__(self, prefix, socket, port, database):
        self.lib = c.CDLL(str(prefix / 'lib/libpq.so'))
        for name, arguments, result in (
            ('PQconnectdb', [c.c_char_p], c.c_void_p), ('PQstatus', [c.c_void_p], c.c_int),
            ('PQexec', [c.c_void_p, c.c_char_p], c.c_void_p),
            ('PQresultStatus', [c.c_void_p], c.c_int),
            ('PQntuples', [c.c_void_p], c.c_int), ('PQnfields', [c.c_void_p], c.c_int),
            ('PQgetvalue', [c.c_void_p, c.c_int, c.c_int], c.c_char_p),
            ('PQgetisnull', [c.c_void_p, c.c_int, c.c_int], c.c_int),
            ('PQresultErrorMessage', [c.c_void_p], c.c_char_p),
            ('PQerrorMessage', [c.c_void_p], c.c_char_p),
            ('PQbackendPID', [c.c_void_p], c.c_int),
            ('PQclear', [c.c_void_p], None), ('PQfinish', [c.c_void_p], None)):
            function = getattr(self.lib, name)
            function.argtypes, function.restype = arguments, result
        quote = lambda value: str(value).replace('\\', '\\\\').replace("'", "\\'")
        info = f"host='{quote(socket)}' port={port} user=postgres dbname={database} connect_timeout=5"
        self.handle = self.lib.PQconnectdb(info.encode())
        if not self.handle or self.lib.PQstatus(self.handle):
            error = self.lib.PQerrorMessage(self.handle).decode() if self.handle else 'libpq allocation failed'
            self.close()
            raise RuntimeError(error)
        self.pid = self.lib.PQbackendPID(self.handle)

    def query(self, statement):
        result = self.lib.PQexec(self.handle, statement.encode())
        if not result:
            raise RuntimeError(self.lib.PQerrorMessage(self.handle).decode())
        try:
            if self.lib.PQresultStatus(result) not in (1, 2):
                raise RuntimeError(self.lib.PQresultErrorMessage(result).decode())
            return [[None if self.lib.PQgetisnull(result, row, col) else
                     self.lib.PQgetvalue(result, row, col).decode()
                     for col in range(self.lib.PQnfields(result))]
                    for row in range(self.lib.PQntuples(result))]
        finally:
            self.lib.PQclear(result)

    def close(self):
        if getattr(self, 'handle', None):
            self.lib.PQfinish(self.handle)
            self.handle = None


def process_sample(pid):
    fields = (Path('/proc') / str(pid) / 'stat').read_text().split(') ', 1)[1].split()
    status = (Path('/proc') / str(pid) / 'status').read_text()
    high = re.search(r'^VmHWM:\s+(\d+) kB', status, re.MULTILINE)
    return {'cpu_ticks': int(fields[11]) + int(fields[12]),
            'rss_high_water_kib': int(high.group(1)) if high else None}


def main():
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pg-prefix', type=Path, default=Path('/workspace/scratch/dugres-package/artifacts/opt/pg'))
    parser.add_argument('--vexd', type=Path, default=Path('/dev/shm/dugres-velox-build/build/src/vexd/vexd'))
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dugres-benchmark'))
    parser.add_argument('--reports', type=Path, default=project / 'reports/benchmarks')
    parser.add_argument('--rows', type=int, nargs='+', default=[10000, 50000])
    parser.add_argument('--repetitions', type=int, default=7)
    parser.add_argument('--transactions', type=int, default=100)
    parser.add_argument('--load-method', choices=['copy', 'insert-select'], default='copy')
    parser.add_argument('--port', type=int, default=55461)
    parser.add_argument('--enforce-targets', action='store_true')
    args = parser.parse_args()
    if os.geteuid() == 0 or min(args.rows) < 1 or args.repetitions < 3 or args.transactions < 1:
        raise ValueError('Use an unprivileged OS user and positive bounded workloads with at least three repetitions')
    args.reports.mkdir(parents=True, exist_ok=True)
    args.work_root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='run.', dir=args.work_root))
    work.chmod(0o700)
    data, socket = work / 'data', work / 'socket'
    socket.mkdir(mode=0o700)
    environment = os.environ.copy()
    for name in tuple(environment):
        if name.startswith('PG'):
            environment.pop(name)
    environment.update(PGHOST=str(socket), PGPORT=str(args.port), PGUSER='postgres', PGDATABASE='postgres')
    library = args.pg_prefix / 'lib/postgresql/dugres.so'
    source_commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=project, text=True).strip()
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(), 'status': 'failed',
        'scope': 'native diagnostic microbenchmark; not TPC-H/SSB, pg_duckdb, complete review acceptance or a production performance claim',
        'source_commit': source_commit, 'harness_sha256': digest(__file__),
        'extension_sha256': digest(library), 'vexd_sha256': digest(args.vexd),
        'hardware': {'cpu_affinity_count': len(os.sched_getaffinity(0)), 'machine': platform.machine(),
                     'kernel': platform.release(), 'clock_ticks_per_second': os.sysconf('SC_CLK_TCK'),
                     'cpu_max': Path('/sys/fs/cgroup/cpu.max').read_text().strip() if Path('/sys/fs/cgroup/cpu.max').exists() else None,
                     'memory_max': Path('/sys/fs/cgroup/memory.max').read_text().strip() if Path('/sys/fs/cgroup/memory.max').exists() else None,
                     'data_filesystem_type': subprocess.check_output(['stat', '-f', '-c', '%T', str(work)], text=True).strip()},
        'configuration': {'rows': args.rows, 'repetitions': args.repetitions, 'transactions_per_script': args.transactions,
                          'clients': 1, 'pgbench_protocol': 'prepared', 'pgbench_seed': 194706,
                          'load_method': args.load_method},
        'measurements': [], 'missing_required_benchmark_paths': ['TPC-H SF1/SF10 or SSB', 'pg_duckdb external reference',
            '10-million-row acceptance', 'nightly full-matrix CI'],
        'review_benchmark_gate_passed': False, 'targets': {'aggregate_maximum_ratio_to_heap': 1.0,
            'aggregate_target_ratio_to_heap': 0.5, 'single_write_minimum_throughput_fraction_of_heap': 0.1},
        'measurement_notes': ['EXPLAIN execution time excludes client connection and network startup but includes instrumentation.',
            'Warm-up is excluded; timings are warm-cache measurements with a fixed serial executor.',
            'CPU ticks are actual query backend and daemon counters, with the reported clock resolution.',
            'RSS high-water values include shared mappings and are per-process, not additive unique memory.',
            'Memory-backed filesystem write timings do not establish physical-media durability or throughput.',
            'Percentiles use nearest rank; seven samples make p95 the largest observed sample.',
            'Small native runs are diagnostics; they cannot establish the requested production performance targets.']}
    engine = None
    engine_log = None
    started = False
    connections = []

    def command(arguments, name, env=None, timeout=180):
        result = subprocess.run([str(value) for value in arguments], env=env or environment,
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        (args.reports / (name + '.log')).write_text(result.stdout)
        if result.returncode:
            raise RuntimeError(name + ' failed; see retained log')
        return result.stdout

    def connect(database):
        connection = Connection(args.pg_prefix, socket, args.port, database)
        connections.append(connection)
        connection.query("SET statement_timeout='30s'; SET max_parallel_workers_per_gather=0; SET jit=off;")
        return connection

    def footprint(connection):
        oid = connection.query('SELECT oid FROM pg_database WHERE datname=current_database()')[0][0]
        counts = {}
        for name, directory in [('local', data / 'dugres_segments' / oid), ('archive', data / 'dugres_archive' / oid)]:
            files = list(directory.glob('*.dcol'))
            counts[name + '_file_count'] = len(files)
            counts[name + '_file_bytes'] = sum(path.stat().st_size for path in files)
        counts['database_bytes'] = int(connection.query('SELECT pg_database_size(current_database())')[0][0])
        counts['catalog_anchors'] = int(connection.query('SELECT count(*) FROM dugres_internal.segments')[0][0])
        counts['catalog_relation_bytes'] = int(connection.query("SELECT pg_total_relation_size('dugres_internal.segments')")[0][0])
        counts['wal_lsn'] = connection.query('SELECT pg_current_wal_insert_lsn()')[0][0]
        return counts

    def explain(connection, query):
        return json.loads(connection.query('EXPLAIN (ANALYZE,BUFFERS,TIMING OFF,FORMAT JSON) ' + query)[0][0])[0]

    try:
        command([args.pg_prefix / 'bin/initdb', '-D', data, '--username=postgres', '--auth-local=trust',
                 '--auth-host=reject', '--no-locale', '--encoding=UTF8'], 'initdb')
        engine_log = (args.reports / 'vexd.log').open('w')
        engine = subprocess.Popen([str(args.vexd), '--socket', str(work / 'vexd.sock'), '--memory-limit', '268435456'],
                                  env=environment, stdout=engine_log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 30
        while not (work / 'vexd.sock').is_socket():
            if engine.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError('The actual Velox daemon did not start')
            time.sleep(0.05)
        command([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-l', args.reports / 'postgres.log', '-w', 'start', '-o',
                 f"-k {socket} -p {args.port} -c listen_addresses='' -c shared_preload_libraries=dugres "
                 f"-c dugres.socket_path={work / 'vexd.sock'} -c shared_buffers=64MB -c autovacuum=off"], 'postgres-start')
        started = True
        admin = connect('postgres')
        report['postgres_version'] = admin.query('SELECT version()')[0][0]
        report['postgres_settings'] = dict(admin.query("SELECT name,setting FROM pg_settings WHERE name IN "
            "('shared_buffers','work_mem','max_parallel_workers_per_gather','jit','fsync','synchronous_commit','full_page_writes','autovacuum') ORDER BY name"))
        heap_results = {}
        for mode, method, enabled in [('heap', 'heap', 'off'), ('colstore_native', 'colstore', 'off'), ('colstore_offload', 'colstore', 'on')]:
            database = 'bench_' + mode
            admin.query('CREATE DATABASE ' + database)
            connection = connect(database)
            connection.query('CREATE EXTENSION dugres; SET dugres.enabled=' + enabled)
            measurement = {'mode': mode, 'analytics': [], 'transactions': {}}
            report['measurements'].append(measurement)
            for rows in args.rows:
                table = 'fact_' + str(rows)
                connection.query(f'CREATE TABLE {table}(id bigint PRIMARY KEY,g bigint,v bigint) USING {method}')
                if args.load_method == 'copy':
                    fixture = work / ('fixture-' + str(rows) + '.tsv')
                    if not fixture.exists():
                        with fixture.open('w') as stream:
                            for i in range(1, rows + 1):
                                stream.write(f'{i}\t{i % 100}\t{(i % 2001) - 1000}\n')
                    filename = str(fixture).replace("'", "''")
                    connection.query(f"COPY {table} FROM '{filename}'")
                else:
                    connection.query(f'INSERT INTO {table} SELECT i,i%100,(i%2001)-1000 FROM generate_series(1,{rows}) i')
                connection.query('ANALYZE ' + table)
                for label, query in [('aggregate', f'SELECT count(*),sum(v),min(v),max(v) FROM {table}'),
                    ('range', f'SELECT count(*),sum(v) FROM {table} WHERE v>=990'),
                    ('grouped', f'SELECT g,count(*),sum(v) FROM {table} GROUP BY g ORDER BY g'),
                    ('index_alternation', f'SELECT sum((SELECT v FROM {table} WHERE id=1+(i*7919)%{rows})) FROM generate_series(1,500) i')]:
                    expected = connection.query('SET dugres.enabled=off; ' + query)
                    if mode == 'heap':
                        heap_results[rows, label] = expected
                    else:
                        assert expected == heap_results[rows, label], 'Logical colstore result differs from heap baseline'
                    connection.query('SET dugres.enabled=' + enabled)
                    assert connection.query(query) == expected, 'Offload/native result disagreement'
                    explain(connection, query)
                    before = [process_sample(connection.pid), process_sample(engine.pid)]
                    plans = [explain(connection, query) for _ in range(args.repetitions)]
                    after = [process_sample(connection.pid), process_sample(engine.pid)]
                    times = [plan['Execution Time'] for plan in plans]
                    measurement['analytics'].append({'rows': rows, 'query': label,
                        'logical_result_sha256': hashlib.sha256(json.dumps(expected, separators=(',', ':')).encode()).hexdigest(),
                        'execution_ms': times, 'p50_ms': percentile(times, .50), 'p95_ms': percentile(times, .95),
                        'backend_cpu_ticks': after[0]['cpu_ticks'] - before[0]['cpu_ticks'],
                        'vexd_cpu_ticks': after[1]['cpu_ticks'] - before[1]['cpu_ticks'],
                        'backend_rss_high_water_kib': after[0]['rss_high_water_kib'],
                        'vexd_rss_high_water_kib': after[1]['rss_high_water_kib'], 'last_plan': plans[-1]})
            connection.query(f'CREATE TABLE writes(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,v bigint) USING {method}; '
                             f'CREATE TABLE updates(id bigint PRIMARY KEY,v bigint) USING {method}; '
                             'INSERT INTO updates SELECT i,0 FROM generate_series(1,1000) i;')
            for label, text in [('single_insert', 'INSERT INTO writes(v) VALUES(1);\n'),
                                ('single_update', '\\set key random(1,1000)\nUPDATE updates SET v=v+1 WHERE id=:key;\n')]:
                script = work / (label + '.sql')
                script.write_text(text)
                prefix = args.reports / (mode + '-' + label)
                before = footprint(connection)
                pg_env = environment.copy()
                pg_env.update(PGDATABASE=database, PGOPTIONS='-c dugres.enabled=' + enabled)
                output = command([args.pg_prefix / 'bin/pgbench', '-n', '-c', '1', '-j', '1', '-M', 'prepared',
                    '-t', args.transactions, '--random-seed=194706', '-l', '--log-prefix=' + str(prefix), '-f', script],
                    mode + '-' + label, env=pg_env)
                after = footprint(connection)
                latency = []
                for log in args.reports.glob(prefix.name + '.*'):
                    if log.suffix == '.log':
                        continue
                    for line in log.read_text().splitlines():
                        fields = line.split()
                        if len(fields) >= 6 and fields[2].isdigit():
                            latency.append(int(fields[2]) / 1000)
                assert len(latency) == args.transactions, 'Transaction log count differs from the requested workload'
                throughput = re.search(r'^tps = ([0-9.]+)', output, re.MULTILINE)
                assert throughput is not None
                measurement['transactions'][label] = {'p50_ms': percentile(latency, .50), 'p95_ms': percentile(latency, .95),
                    'tps': float(throughput.group(1)), 'completed_transactions': len(latency),
                    'before': before, 'after': after,
                    'wal_bytes': int(connection.query("SELECT pg_wal_lsn_diff('" + after['wal_lsn'] + "','" + before['wal_lsn'] + "')")[0][0])}
            measurement['storage'] = footprint(connection)
            connection.close()
        heap = report['measurements'][0]
        for measurement in report['measurements'][1:]:
            for item, base in zip(measurement['analytics'], heap['analytics']):
                item['p50_ratio_to_heap'] = item['p50_ms'] / base['p50_ms']
            for label, item in measurement['transactions'].items():
                item['throughput_fraction_of_heap'] = item['tps'] / heap['transactions'][label]['tps']
        assert digest(library) == report['extension_sha256'], 'Kernel changed during measurement'
        report['status'] = 'diagnostic-measurements-completed'
    except Exception as error:
        report['error'] = str(error)
        raise
    finally:
        for connection in connections:
            connection.close()
        stopped = not started
        if started:
            result = subprocess.run([args.pg_prefix / 'bin/pg_ctl', '-D', data, '-m', 'fast', '-w', 'stop'],
                                    env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
            stopped = result.returncode == 0 and not (data / 'postmaster.pid').exists()
        if engine:
            engine.terminate()
            try:
                engine.wait(timeout=10)
            except subprocess.TimeoutExpired:
                engine.kill(); engine.wait()
        if engine_log:
            engine_log.close()
        report['disposable_processes_stopped'] = stopped
        if stopped:
            shutil.rmtree(work)
        else:
            report['status'] = 'failed'
            report['cleanup_error'] = 'Private database did not stop; directory retained'
        (args.reports / 'benchmark.json').write_text(json.dumps(report, indent=2) + '\n')
        if report.get('cleanup_error'):
            raise RuntimeError(report['cleanup_error'])
    if args.enforce_targets:
        raise SystemExit('Full benchmark gate is open: TPC-H/SSB, pg_duckdb and target acceptance remain required')
    print('Measured real heap/colstore off/on diagnostics; full review benchmark gate remains open')


if __name__ == '__main__':
    main()
