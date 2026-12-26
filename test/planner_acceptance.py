#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise real prefiltered offload, plan IDs, instrumentation and runtime fallback."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import uuid

from column_concurrency import Session


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def main():
    project = Path(__file__).resolve().parents[1]
    reports = Path(os.environ.get('DUGRES_REPORT_DIR', project / 'reports'))
    reports.mkdir(parents=True, exist_ok=True)
    config = os.environ.get('PG_CONFIG', 'pg_config')
    include = Path(subprocess.check_output([config, '--includedir-server'], text=True).strip())
    library = Path(subprocess.check_output([config, '--pkglibdir'], text=True).strip()) / 'dugres.so'
    token = uuid.uuid4().hex[:12]
    column, heap = 'de_prefilter_' + token, 'de_prefilter_heap_' + token
    role = 'de_prefilter_role_' + token
    connection = Session()

    def sql(statement):
        statement = statement.rstrip()
        return connection.run(statement if statement.endswith(';') else statement + ';')

    checks = {}
    report = {'status': 'failed', 'scope': 'native prefiltered integer offload, global streaming and planner safety; grouped streaming, pruning and cost model remain separate',
              'extension_sha256': hashlib.sha256(library.read_bytes()).hexdigest(), 'checks': checks, 'cases': []}
    temporary = tempfile.TemporaryDirectory(prefix='dugres-plan-fault-')
    try:
        module = Path(temporary.name) / 'planner_faults.so'
        cppflags = shlex.split(subprocess.check_output([config, '--cppflags'], text=True))
        build = subprocess.run([*shlex.split(os.environ.get('CC', 'cc')), *cppflags, '-shared', '-fPIC', '-std=c11', '-O1',
            '-Wall', '-Wextra', '-Werror=implicit-function-declaration', '-I' + str(include),
            '-I' + str(include.parent / 'internal'), '-o', str(module), str(project / 'test/planner_faults.c')],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        (reports / 'planner-faults-build.log').write_text(build.stdout)
        if build.returncode:
            raise RuntimeError('The actual PostgreSQL test hook did not compile')
        report['test_module_sha256'] = hashlib.sha256(module.read_bytes()).hexdigest()
        sql("SET dugres.enabled=off; SET max_parallel_workers_per_gather=0; SET max_parallel_maintenance_workers=0; "
                       "SET enable_indexscan=off; SET enable_bitmapscan=off; SET jit=off; "
                       "CREATE EXTENSION IF NOT EXISTS pg_stat_statements; LOAD 'auto_explain'; "
                       "SET auto_explain.log_min_duration=0; SET auto_explain.log_analyze=on; SET auto_explain.log_timing=off; "
                       "SET auto_explain.log_verbose=on; LOAD " + literal(module) + ';')
        sql(f'CREATE TABLE {column}(id bigint,g integer,v bigint) USING colstore; '
                       f'CREATE TABLE {heap}(LIKE {column}) USING heap;')
        rows = '\n'.join(f'{i}\t' + ('\\N' if i % 17 == 0 else str(i % 100)) + '\t' +
                         ('\\N' if i % 13 == 0 else str((i % 2001) - 1000)) for i in range(1, 50001))
        for table in (column, heap):
            sql(f'COPY {table} FROM STDIN;\n' + rows + '\n\\.\nANALYZE ' + table + ';')

        def explain(query):
            return json.loads(sql('EXPLAIN (ANALYZE,VERBOSE,COSTS OFF,FORMAT JSON) ' + query))[0]['Plan']

        def custom(plan):
            if plan.get('Custom Plan Provider') == 'DugresAggregate':
                return plan
            for child in plan.get('Plans', []):
                found = custom(child)
                if found:
                    return found
            return None

        for name, predicate, grouped in [('range', 'v>=990', False), ('nulls', 'v IS NULL', False),
            ('empty', 'v>100000', False), ('boolean', '(g=0 OR g=1) AND (v<0 OR v IS NULL)', False),
            ('grouped', 'v>=990 OR g IS NULL', True)]:
            select = 'g,count(*),sum(v)' if grouped else 'count(*),sum(v),min(v),max(v)'
            suffix = f' WHERE {predicate}' + (' GROUP BY g ORDER BY g NULLS FIRST' if grouped else '')
            expected = sql(f'SET dugres.enabled=off; SELECT {select} FROM {heap}{suffix};')
            count = int(sql(f'SELECT count(*) FROM {heap} WHERE {predicate};'))
            assert count < 32768
            sql('SET dugres.enabled=on;')
            query = f'SELECT {select} FROM {column}{suffix}'
            assert sql(query) == expected, name
            node = custom(explain(query))
            assert node and node['DUGRES Path'].startswith('engine: PostgreSQL TableAM scan'), (name, node)
            assert node['DUGRES Input Rows'] == count, (name, count, node)
            ids = [node[key] for key in ('DUGRES Plan Node Id', 'DUGRES Source Node Id', 'DUGRES Fallback Node Id')]
            assert min(ids[:2]) > 0 and ids[2] >= 0 and len(set(ids)) == 3
            report['cases'].append({'name': name, 'relation_rows': 50000, 'serialized_rows': count,
                                    'plan_ids': ids, 'path': node['DUGRES Path']})
        checks['large_relation_serializes_only_qualified_rows'] = True
        checks['heap_differential_null_boolean_empty_and_grouped_results'] = True
        checks['all_plan_ids_unique_under_real_executor_hook'] = True
        node = custom(explain(f'SELECT sum(v) FROM {column}'))
        assert node and node['DUGRES Path'].endswith('streaming vexd partial aggregates'), node
        assert node['DUGRES Input Rows'] == 50000 and node['DUGRES Input Batches'] > 1, node
        checks['unfiltered_global_sources_stream_past_one_batch_without_rescan'] = True
        node = custom(explain(f'SELECT g,sum(v) FROM {column} GROUP BY g'))
        assert node and node['DUGRES Path'] == 'PostgreSQL fallback: source batch limit'
        checks['grouped_oversized_sources_retain_explicit_bounded_fallback'] = True

        query = f'SELECT sum(v) FROM {column} WHERE v>=990'
        sql('SET dugres.enabled=off;')
        expected = sql(query)
        sql('SET dugres.enabled=on; SET dugres_test.invalidate_request=on;')
        node = custom(explain(query))
        assert node and node['DUGRES Path'] == 'PostgreSQL fallback: offload plan no longer eligible'
        assert sql(query) == expected
        sql('SET dugres_test.invalidate_request=off;')
        assert custom(explain(query))['DUGRES Path'].startswith('engine: PostgreSQL TableAM scan')
        checks['real_runtime_null_request_falls_back_and_backend_recovers'] = True

        prepared = 'de_prefilter_prepared_' + token
        sql(f'PREPARE {prepared} AS {query};')
        assert sql('EXECUTE ' + prepared) == expected
        assert sql('EXECUTE ' + prepared) == expected
        sql('DEALLOCATE ' + prepared)
        checks['cached_prepared_execution_preserves_ids_and_results'] = True
        assert int(sql("SELECT count(*) FROM pg_stat_statements WHERE query LIKE " + literal('%' + column + '%') + ' AND calls>0;')) > 0
        checks['auto_explain_hook_and_pg_stat_statements_execute'] = True
        sql('CREATE ROLE ' + role + '; SET ROLE ' + role + ';')
        sql("DO $$ BEGIN BEGIN EXECUTE 'SET dugres.memory_limit_mb=1'; "
                       "RAISE EXCEPTION 'An ordinary role changed the protected engine memory limit'; "
                       "EXCEPTION WHEN insufficient_privilege THEN NULL; END; END $$;")
        assert sql("SET dugres.enabled=off; SET dugres.timeout_ms=1200; "
                              "SELECT current_setting('dugres.enabled'),setting FROM pg_settings WHERE name='dugres.timeout_ms';") == 'off|1200'
        sql('RESET ROLE; SET dugres.enabled=on; RESET dugres.timeout_ms;')
        checks['ordinary_role_cannot_change_memory_but_can_select_offload_and_timeout'] = True
        available = sql('SELECT pg_jit_available();') == 't'
        report['jit_available'] = available
        if available:
            sql('SET jit=on; SET jit_above_cost=0; SET jit_inline_above_cost=0; SET jit_optimize_above_cost=0;')
            assert sql(query) == expected
            checks['actual_jit_execution'] = True
        else:
            report['unrun_requirements'] = ['JIT execution: this PostgreSQL installation was built without LLVM']
        assert hashlib.sha256(library.read_bytes()).hexdigest() == report['extension_sha256']
        report.update(status='passed', planner_source_sha256=hashlib.sha256((project / 'src/pvbridge/planner.c').read_bytes()).hexdigest())
        print('PASS: prefiltered offload, unique plan IDs, real runtime fallback and native instrumentation')
    except Exception as error:
        report['error'] = str(error)
        raise
    finally:
        cleanup_errors = []
        try:
            sql('RESET ROLE; SET dugres_test.invalidate_request=off; ' +
                           f'DROP TABLE IF EXISTS {column},{heap}; DROP ROLE IF EXISTS {role};')
        except Exception as error:
            cleanup_errors.append(str(error))
        connection.close()
        temporary.cleanup()
        if cleanup_errors:
            report.update(status='failed', cleanup_errors=cleanup_errors)
        (reports / 'planner-acceptance.json').write_text(json.dumps(report, indent=2) + '\n')
        if cleanup_errors and 'error' not in report:
            raise RuntimeError('Planner fixture cleanup failed')


if __name__ == '__main__':
    main()
