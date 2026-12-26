#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Verify builtin operator identity and native custom-comparison semantics."""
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
    config = os.environ.get('PG_CONFIG', 'pg_config')
    library = Path(subprocess.check_output([config, '--pkglibdir'], text=True).strip()) / 'dugres.so'
    session = Session()
    token = uuid.uuid4().hex[:10]
    schema, heap, column, reader, denied = [prefix + token for prefix in
        ('de_op_', 'de_op_heap_', 'de_op_col_', 'de_op_reader_', 'de_op_denied_')]
    checks = {}
    report = {'status': 'failed', 'scope': 'Actual builtin operator identity and custom operator native fallback on PostgreSQL/Velox; no universal SQL certification',
        'extension_sha256': hashlib.sha256(library.read_bytes()).hexdigest(),
        'harness_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'planner_source_sha256': hashlib.sha256((project / 'src/pvbridge/planner.c').read_bytes()).hexdigest(),
        'checks': checks, 'cases': []}

    def sql(statement):
        statement = statement.rstrip()
        return session.run(statement if statement.endswith(';') else statement + ';')

    def custom(plan):
        if plan.get('Custom Plan Provider') == 'DugresAggregate':
            return plan
        for child in plan.get('Plans', []):
            found = custom(child)
            if found:
                return found
        return None

    def compare(predicate, name, engine):
        case = {'name': name, 'predicate': predicate, 'results': {}, 'plans': {}}
        for relation, kind in [(heap, 'heap'), (column, 'colstore')]:
            for enabled in ('off', 'on'):
                sql('SET dugres.enabled=' + enabled)
                query = f'SELECT count(*),sum(id),avg(id),min(id),max(id) FROM {relation} WHERE {predicate}'
                key = kind + '_' + enabled
                case['results'][key] = sql(query)
                plan = json.loads(sql('EXPLAIN (ANALYZE,FORMAT JSON) ' + query))[0]['Plan']
                node = custom(plan)
                case['plans'][key] = {'custom': bool(node), 'path': node.get('DUGRES Path') if node else None,
                    'input_rows': node.get('DUGRES Input Rows') if node else None, 'plan': plan}
        report['cases'].append(case)
        assert len(set(case['results'].values())) == 1, case
        for kind in ('heap', 'colstore'):
            assert case['plans'][kind + '_off']['custom'] is False, case
            assert case['plans'][kind + '_on']['custom'] is engine, case
            if engine:
                assert case['plans'][kind + '_on']['path'].startswith('engine:'), case
        return case

    try:
        data = Path(sql('SHOW data_directory')).resolve()
        assert data.is_dir() and data.stat().st_uid == os.geteuid(), 'Use an OS-owned disposable cluster'
        sql('SET max_parallel_workers_per_gather=0; SET enable_indexscan=off; SET enable_indexonlyscan=off; '
            'SET enable_bitmapscan=off; SET jit=off; SET dugres.enabled=off')
        sql(f'CREATE SCHEMA {schema}; CREATE TABLE {heap}(id integer,b bigint) USING heap; '
            f'CREATE TABLE {column}(id integer,b bigint) USING colstore; '
            f'INSERT INTO {heap} SELECT i,i FROM generate_series(1,5) i; INSERT INTO {column} SELECT * FROM {heap}; '
            f'CREATE OPERATOR {schema}.= (LEFTARG=integer,RIGHTARG=integer,FUNCTION=pg_catalog.int4lt); '
            f'CREATE OPERATOR {schema}.< (LEFTARG=integer,RIGHTARG=integer,FUNCTION=pg_catalog.int4gt); '
            f'CREATE OPERATOR {schema}.= (LEFTARG=bigint,RIGHTARG=integer,FUNCTION=pg_catalog.int84gt); '
            f'CREATE OPERATOR {schema}.=== (LEFTARG=integer,RIGHTARG=integer,FUNCTION=pg_catalog.int4eq); '
            f'CREATE ROLE {reader}; CREATE ROLE {denied}; GRANT USAGE ON SCHEMA {schema} TO {reader},{denied}; '
            f'GRANT SELECT ON {heap},{column} TO {reader}')
        for predicate, name, expected in [
            (f'id OPERATOR({schema}.=) 3', 'named_equal_implements_less_than', '2|3|1.5000000000000000|1|2'),
            (f'id OPERATOR({schema}.<) 3', 'named_less_implements_greater_than', '2|9|4.5000000000000000|4|5'),
            (f'b OPERATOR({schema}.=) 3', 'cross_width_named_equal_implements_greater_than', '2|9|4.5000000000000000|4|5')]:
            case = compare(predicate, name, False)
            assert case['results']['heap_off'] == expected
        checks['custom_comparison_implementations_preserve_exact_native_semantics'] = True
        compare('id<3', 'builtin_less_than_accelerated_control', True)
        checks['builtin_integer_comparison_remains_accelerated'] = True
        compare(f'id OPERATOR({schema}.===) 3', 'unsupported_custom_name_native_control', False)
        checks['unsupported_custom_operator_name_retains_native_plan'] = True
        sql(f'SET ROLE {reader}')
        compare(f'id OPERATOR({schema}.=) 3', 'ordinary_reader_custom_comparison', False)
        sql('RESET ROLE')
        checks['ordinary_select_role_preserves_custom_operator_semantics'] = True
        result = subprocess.run(['psql', '-X', '-qAt', '-v', 'ON_ERROR_STOP=1'],
            input='\\set VERBOSITY sqlstate\n' + f'SET ROLE {denied}; SET dugres.enabled=on; '
                f'SELECT count(*) FROM {column} WHERE id OPERATOR({schema}.=) 3;\n',
            text=True, capture_output=True, timeout=20)
        assert result.returncode and '42501' in result.stderr, (result.returncode, result.stdout, result.stderr)
        checks['table_acl_denial_still_raises_42501'] = True
        sql(f'ALTER TABLE {heap} ENABLE ROW LEVEL SECURITY; ALTER TABLE {column} ENABLE ROW LEVEL SECURITY; '
            f'CREATE POLICY {schema}_heap ON {heap} USING(id>=2); CREATE POLICY {schema}_col ON {column} USING(id>=2); SET ROLE {reader}')
        case = compare(f'id OPERATOR({schema}.=) 3', 'ordinary_reader_rls_native_control', False)
        assert case['results']['heap_off'] == '1|2|2.0000000000000000|2|2'
        sql('RESET ROLE')
        checks['row_security_keeps_native_plan_and_visible_subset'] = True
        assert hashlib.sha256(library.read_bytes()).hexdigest() == report['extension_sha256']
        assert hashlib.sha256((project / 'src/pvbridge/planner.c').read_bytes()).hexdigest() == report['planner_source_sha256']
        report['status'] = 'passed'
        print('PASS: builtin operator acceleration and exact custom comparisons, ordinary roles, RLS and ACLs')
    except Exception as error:
        report['error'] = repr(error)
        raise
    finally:
        try:
            sql(f'RESET ROLE; DROP TABLE IF EXISTS {heap},{column}; DROP SCHEMA IF EXISTS {schema} CASCADE; '
                f'DROP ROLE IF EXISTS {reader},{denied}')
        except Exception as error:
            report.update(status='failed', cleanup_error=repr(error))
        session.close()
        (reports / 'custom-operator-acceptance.json').write_text(json.dumps(report, indent=2) + '\n')
        if 'cleanup_error' in report and 'error' not in report:
            raise RuntimeError('Custom operator fixture cleanup failed')


if __name__ == '__main__':
    main()
