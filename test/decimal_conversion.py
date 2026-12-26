#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Compare compact decimals with real PostgreSQL wire values across every scale."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import random
import subprocess
import time
import uuid

from column_concurrency import Session


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--benchmark-rows', type=int, default=0)
    parser.add_argument('--repetitions', type=int, default=7)
    args = parser.parse_args()
    if args.benchmark_rows < 0 or args.repetitions < 3:
        raise ValueError('Use nonnegative benchmark rows and at least three repetitions')
    reports = Path(os.environ.get('DUGRES_REPORT_DIR', 'reports'))
    reports.mkdir(parents=True, exist_ok=True)
    session = Session()
    token = uuid.uuid4().hex[:10]
    tables, checks = [], {}
    library = Path(subprocess.check_output([os.environ.get('PG_CONFIG', 'pg_config'), '--pkglibdir'], text=True).strip()) / 'dugres.so'
    report = {'status': 'failed', 'extension_sha256': hashlib.sha256(library.read_bytes()).hexdigest(),
        'harness_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'scope': 'Actual compact decimal storage vs heap text and binary output for every supported scale; optional serial tmpfs diagnostics are not complete benchmark acceptance',
        'review_benchmark_gate_passed': False, 'checks': checks, 'corpus': [], 'benchmarks': []}

    def sql(statement):
        statement = statement.rstrip()
        return session.run(statement if statement.endswith((';', '\\.')) else statement + ';')

    def create(table, definition):
        tables.extend([table, table + '_heap'])
        sql(f'CREATE TABLE {table}({definition}) USING colstore; CREATE TABLE {table}_heap({definition}) USING heap')

    def compact(table):
        result = json.loads(sql("SELECT json_build_object('blocks',count(*),'compact',bool_and((b->>'encoding')::int IN (3,4))) "
            "FROM dugres_internal.segments s,LATERAL jsonb_array_elements(dugres_segment_info(anchor)::jsonb->'column_blocks') b "
            f"WHERE table_oid='{table}'::regclass AND (b->>'type_oid')::int=1700"))
        assert result['blocks'] > 0 and result['compact'] is True, (table, result)
        return result['blocks']

    def percentile(values, fraction):
        return sorted(values)[math.ceil(len(values) * fraction) - 1]

    try:
        report['write_producer'] = 'direct immutable segments for physical decimal-block verification'
        sql('SET dugres.delta_store=off; SET dugres.enabled=off; SET jit=off; SET max_parallel_workers_per_gather=0; '
            'SET enable_indexscan=off; SET enable_indexonlyscan=off; SET enable_bitmapscan=off')
        data = Path(sql('SHOW data_directory')).resolve()
        assert data.stat().st_uid == os.geteuid(), 'Use only a caller-owned disposable cluster'
        report['data_filesystem_type'] = subprocess.check_output(['stat', '-f', '-c', '%T', str(data)], text=True).strip()
        types = [(18, scale) for scale in range(-1000, 1001)]
        alignments = [-1000, -999, -998, -997, -20, -3, -2, -1, 0, 1, 2, 3, 4, 17, 18, 19, 20, 997, 998, 999, 1000]
        types += [(precision, scale) for precision in range(1, 18) for scale in alignments]
        generator = random.Random(492713)
        for start in range(0, len(types), 80):
            batch = types[start:start + 80]
            table = 'de_decimal_corpus_' + token + '_' + str(start)
            create(table, 'id integer,' + ','.join(f'c{i} numeric({p},{s})' for i, (p, s) in enumerate(batch)))
            coefficients = []
            for precision, scale in batch:
                maximum = 10 ** precision - 1
                coefficients.append([maximum, -maximum, 1, -1, 0, None, 10 ** (precision - 1),
                    -(10 ** (precision - 1)), maximum // 3, -(maximum // 3),
                    *[generator.randint(-maximum, maximum) for _ in range(6)]])
            expressions = []
            for i, (_, scale) in enumerate(batch):
                values = ','.join('NULL' if value is None else "'" + str(value) + 'e' + str(-scale) + "'" for value in coefficients[i])
                expressions.append(f'(ARRAY[{values}]::text[])[id]::numeric({batch[i][0]},{scale})')
            sql(f'INSERT INTO {table}_heap SELECT id,' + ','.join(expressions) + ' FROM generate_series(1,16) id; '
                f'INSERT INTO {table} SELECT * FROM {table}_heap')
            comparisons = []
            for i in range(len(batch)):
                comparisons += [f'numeric_send(c.c{i}) IS NOT DISTINCT FROM numeric_send(h.c{i})',
                                f'c.c{i}::text IS NOT DISTINCT FROM h.c{i}::text']
            assert sql('SELECT bool_and(' + ' AND '.join('(' + value + ')' for value in comparisons) +
                       f') FROM {table} c JOIN {table}_heap h USING(id)') == 't', start
            blocks = compact(table)
            report['corpus'].append({'types': batch, 'rows': 16, 'compact_blocks': blocks, 'text_and_wire_equal': True})
            sql(f'DROP TABLE {table},{table}_heap')
            tables.remove(table)
            tables.remove(table + '_heap')
        report['type_combinations'] = len(types)
        report['non_null_values'] = len(types) * 15
        checks['all_2001_scales_at_precision18_preserve_text_and_wire'] = True
        checks['precision1_to17_extremes_all_four_group_alignments_and_signed_boundaries'] = True
        checks['every_corpus_numeric_block_uses_compact_encoding'] = True

        if args.benchmark_rows:
            for scale in (-1000, -3, 0, 2, 19, 1000):
                table = 'de_decimal_bench_' + token + '_' + str(scale).replace('-', 'm')
                create(table, f'id integer,n numeric(18,{scale})')
                rows = '\n'.join(f'{i}\t{(i % 2001) - 1000}e{-scale}' for i in range(1, args.benchmark_rows + 1))
                entry = {'scale': scale, 'rows': args.benchmark_rows, 'repetitions': args.repetitions,
                    'load_method': 'COPY', 'serial': True, 'measurements': {}}
                expected = None
                for mode, destination in [('heap', table + '_heap'), ('colstore', table)]:
                    started = time.monotonic()
                    sql(f'COPY {destination} FROM STDIN;\n' + rows + '\n\\.\n')
                    copy_seconds = time.monotonic() - started
                    query = f'SELECT count(*),count(n),sum((n<0)::integer) FROM {destination}'
                    value = sql(query)
                    if expected is None:
                        expected = value
                    assert value == expected
                    sql(query)
                    plans = [json.loads(sql('EXPLAIN (ANALYZE,TIMING OFF,FORMAT JSON) ' + query))[0]
                             for _ in range(args.repetitions)]
                    elapsed = [plan['Execution Time'] for plan in plans]
                    entry['measurements'][mode] = {'copy_client_elapsed_seconds': copy_seconds,
                        'server_execution_ms': elapsed, 'p50_ms': percentile(elapsed, .5), 'p95_ms': percentile(elapsed, .95),
                        'logical_result_sha256': hashlib.sha256(value.encode()).hexdigest(), 'last_plan': plans[-1]}
                entry['compact_blocks'] = compact(table)
                report['benchmarks'].append(entry)
                sql(f'DROP TABLE {table},{table}_heap')
                tables.remove(table)
                tables.remove(table + '_heap')
        assert hashlib.sha256(library.read_bytes()).hexdigest() == report['extension_sha256']
        report['status'] = 'passed'
        print(f'PASS: {len(types)} decimal typmods, every supported scale, signed limits, NULLs and exact PostgreSQL text/wire equality')
    except Exception as error:
        report['error'] = str(error)
        raise
    finally:
        try:
            if tables:
                sql('DROP TABLE IF EXISTS ' + ','.join(tables))
        except Exception as error:
            report.update(status='failed', cleanup_error=str(error))
        session.close()
        (reports / 'decimal-conversion-test.json').write_text(json.dumps(report, indent=2) + '\n')
        if 'cleanup_error' in report and 'error' not in report:
            raise RuntimeError('Decimal conversion fixture cleanup failed')


if __name__ == '__main__':
    main()
