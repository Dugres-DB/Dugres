#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Measure selective aggregates on an owned disposable PostgreSQL cluster.

Diagnostic only. Uses the same fixture for heap/native colstore/engine paths,
retains every measured plan, and never labels this as TPC-H/SSB acceptance.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import uuid

from benchmark import percentile, process_sample
from column_concurrency import Session


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rows', type=int, default=50000)
    parser.add_argument('--payload-bytes', type=int, default=256)
    parser.add_argument('--repetitions', type=int, default=7)
    parser.add_argument('--engine-pid', type=int, required=True)
    args = parser.parse_args()
    if args.rows < 1000 or not 0 <= args.payload_bytes <= 4096 or args.repetitions < 3:
        raise ValueError('Use a bounded positive fixture and at least three repetitions')
    project = Path(__file__).resolve().parents[1]
    reports = Path(os.environ.get('DUGRES_REPORT_DIR', project / 'reports'))
    reports.mkdir(parents=True, exist_ok=True)
    config = os.environ.get('PG_CONFIG', 'pg_config')
    library = Path(subprocess.check_output([config, '--pkglibdir'], text=True).strip()) / 'dugres.so'
    digest = lambda path: hashlib.sha256(Path(path).read_bytes()).hexdigest()
    session = Session()
    token = uuid.uuid4().hex[:12]
    heap, column = 'de_zone_bench_heap_' + token, 'de_zone_bench_col_' + token
    report = {'status': 'failed', 'scope': 'Serial warm-cache scan aggregate diagnostic; not TPC-H/SSB, cold I/O skipping or a production performance claim',
        'extension_sha256': digest(library), 'harness_sha256': digest(__file__),
        'fixture': vars(args) | {'engine_pid': None, 'cache_state': 'same-session warmup excluded', 'clients': 1},
        'measurements': [], 'review_benchmark_gate_passed': False,
        'limitations': ['Segment bodies are eagerly decoded before a zone proof is trusted.',
            'Native PostgreSQL remains the result oracle; source extension identity is its actual installed SHA256.',
            'tmpfs storage does not establish physical-media durability or throughput.',
            'Seven repetitions have limited statistical power; all sample plans are retained.']}

    def sql(statement):
        statement = statement.rstrip()
        return session.run(statement if statement.endswith((';', '\\.')) else statement + ';')

    def explain(query):
        return json.loads(sql('EXPLAIN (ANALYZE,BUFFERS,TIMING OFF,FORMAT JSON) ' + query))[0]

    try:
        data = Path(sql('SHOW data_directory')).resolve()
        assert data.stat().st_uid == os.geteuid(), 'Use an OS-owned disposable cluster'
        report['data_filesystem'] = subprocess.check_output(['stat', '-f', '-c', '%T', str(data)], text=True).strip()
        report['settings'] = dict(line.split('|', 1) for line in sql("SELECT name,setting FROM pg_settings WHERE name IN "
            "('shared_buffers','fsync','synchronous_commit','full_page_writes','autovacuum','work_mem','dugres.segment_cache_mb') ORDER BY name").splitlines())
        sql('SET dugres.enabled=off; SET max_parallel_workers_per_gather=0; SET max_parallel_maintenance_workers=0; SET jit=off; '
            'SET enable_indexscan=off; SET enable_indexonlyscan=off; SET enable_bitmapscan=off; SET dugres.segment_max_rows=8192; '
            f'CREATE TABLE {heap}(id integer,b bigint,payload text) USING heap; '
            f'CREATE TABLE {column}(LIKE {heap}) USING colstore')
        payload = ('scan-payload-' * ((args.payload_bytes + 12) // 13))[:args.payload_bytes]
        rows = '\n'.join(f'{i}\t{(i % 2001) - 1000}\t{payload}' for i in range(1, args.rows + 1))
        report['fixture']['copy_sha256'] = hashlib.sha256(rows.encode()).hexdigest()
        for table in (heap, column):
            sql(f'COPY {table} FROM STDIN;\n' + rows + '\n\\.\n')
            sql('ANALYZE ' + table)
        report['storage'] = json.loads(sql("SELECT json_build_object('heap_bytes',pg_total_relation_size('" + heap +
            "'),'column_directory_bytes',pg_total_relation_size('" + column +
            "'),'segments',count(*),'segment_rows',sum(nrows),'anchor_bytes',sum(octet_length(anchor))) "
            f"FROM dugres_internal.segments WHERE table_oid='{column}'::regclass"))
        backend_pid = int(sql('SELECT pg_backend_pid()'))
        for label, predicate in [('global', 'true'), ('selective', f'id>={args.rows - 99}')]:
            query = f'SELECT count(*),sum(b),avg(b),min(b),max(b) FROM {{table}} WHERE {predicate}'
            sql('SET dugres.enabled=off')
            expected = sql(query.format(table=heap))
            plans = {name: [] for name in ('heap', 'colstore_native', 'colstore_engine')}
            counters = {name: {'backend_cpu_ticks': 0, 'engine_cpu_ticks': 0} for name in plans}
            # Rotate the order between rounds to reduce systematic warmup/order bias.
            modes = [('heap', heap, 'off'), ('colstore_native', column, 'off'), ('colstore_engine', column, 'on')]
            for name, table, enabled in modes:
                sql('SET dugres.enabled=' + enabled)
                assert sql(query.format(table=table)) == expected
                explain(query.format(table=table))
            for repetition in range(args.repetitions):
                ordered = modes[repetition % 3:] + modes[:repetition % 3]
                for name, table, enabled in ordered:
                    sql('SET dugres.enabled=' + enabled)
                    before = [process_sample(backend_pid), process_sample(args.engine_pid)]
                    plans[name].append(explain(query.format(table=table)))
                    after = [process_sample(backend_pid), process_sample(args.engine_pid)]
                    counters[name]['backend_cpu_ticks'] += after[0]['cpu_ticks'] - before[0]['cpu_ticks']
                    counters[name]['engine_cpu_ticks'] += after[1]['cpu_ticks'] - before[1]['cpu_ticks']
            result = {'name': label, 'predicate': predicate,
                'result_sha256': hashlib.sha256(expected.encode()).hexdigest(), 'modes': {}}
            report['measurements'].append(result)
            for name in plans:
                times = [plan['Execution Time'] for plan in plans[name]]
                result['modes'][name] = {'execution_ms': times, 'p50_ms': percentile(times, .5),
                    'p95_ms': percentile(times, .95), 'plans': plans[name], **counters[name]}
            result['engine_p50_ratio_to_heap'] = result['modes']['colstore_engine']['p50_ms'] / result['modes']['heap']['p50_ms']
            result['native_column_p50_ratio_to_heap'] = result['modes']['colstore_native']['p50_ms'] / result['modes']['heap']['p50_ms']
        assert digest(library) == report['extension_sha256']
        report['status'] = 'passed'
        print(json.dumps([{k: v for k, v in result.items() if k not in ('modes', 'result_sha256')}
            for result in report['measurements']], indent=2))
    except Exception as error:
        report['error'] = repr(error)
        raise
    finally:
        try:
            sql(f'DROP TABLE IF EXISTS {heap},{column}')
        except Exception as error:
            report.update(status='failed', cleanup_error=repr(error))
        session.close()
        (reports / 'zone-scan-benchmark.json').write_text(json.dumps(report, indent=2) + '\n')
        if 'cleanup_error' in report and 'error' not in report:
            raise RuntimeError('Benchmark fixture cleanup failed')


if __name__ == '__main__':
    main()
