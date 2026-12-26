#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Compare PostgreSQL aggregate signatures and complex SQL on heap and colstore."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import uuid

from column_concurrency import Session


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def main():
    project = Path(__file__).resolve().parents[1]
    reports = Path(os.environ.get('DUGRES_REPORT_DIR', project / 'reports'))
    reports.mkdir(parents=True, exist_ok=True)
    library = Path(subprocess.check_output([os.environ.get('PG_CONFIG', 'pg_config'), '--pkglibdir'], text=True).strip()) / 'dugres.so'
    schema = 'de_sql_compat_' + uuid.uuid4().hex[:10]
    heap, column = schema + '.heap_data', schema + '.column_data'
    session = Session()
    checks, catalog_cases, complex_cases = {}, [], []
    report = {'status': 'failed', 'scope': 'Every available PostgreSQL builtin aggregate catalog signature with explicit representative polymorphic types, modifiers and complex SQL on real heap/colstore; PostgreSQL execution is distinct from Velox acceleration',
        'extension_sha256': hashlib.sha256(library.read_bytes()).hexdigest(),
        'harness_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'checks': checks, 'catalog_cases': catalog_cases, 'complex_cases': complex_cases,
        'universal_sql_compatibility_verified': False, 'all_aggregate_engine_acceleration_verified': False}

    def sql(statement):
        statement = statement.rstrip()
        return session.run(statement if statement.endswith(';') else statement + ';')

    def result(query):
        return sql('SELECT to_jsonb(result)::text FROM (' + query + ') result')

    def paths(query):
        plan = json.loads(sql('EXPLAIN (ANALYZE,VERBOSE,COSTS OFF,FORMAT JSON) ' + query))[0]['Plan']
        providers = []

        def visit(node):
            if node.get('Custom Plan Provider') == 'DugresAggregate':
                providers.append(node.get('DUGRES Path', 'CustomScan without execution-path metadata'))
            for child in node.get('Plans', []):
                visit(child)

        visit(plan)
        return providers

    def compare(query, description, explain=False):
        sql('SET dugres.enabled=off')
        expected = result(query.format(table=heap, schema=schema))
        observed = {'expected_sha256': hashlib.sha256(expected.encode()).hexdigest()}
        for enabled in ('off', 'on'):
            sql('SET dugres.enabled=' + enabled)
            actual_query = query.format(table=column, schema=schema)
            actual = result(actual_query)
            assert actual == expected, (description, enabled, expected, actual)
            entry = {'equal_to_heap': True}
            if explain:
                entry['custom_paths'] = paths(actual_query)
            observed[enabled] = entry
        return observed

    try:
        sql("SET dugres.enabled=off; SET max_parallel_workers_per_gather=0; SET max_parallel_maintenance_workers=0; "
            "SET jit=off; SET timezone='UTC'; SET datestyle='ISO,YMD'; SET intervalstyle='postgres'; SET extra_float_digits=3; "
            f'CREATE SCHEMA {schema}; CREATE TYPE {schema}.mood AS ENUM(\'cold\',\'warm\',\'hot\')')
        definition = ('id integer,g integer,s smallint,i integer,bi bigint,n numeric(18,3),r real,f double precision,'
            'iv interval,o oid,d date,t time,tz timetz,cash money,ts timestamp,tstz timestamptz,txt text,ch character(3),'
            f'ti tid,ip inet,lsn pg_lsn,xid xid8,bytes bytea,bits bit(8),flag boolean,arr integer[],mood {schema}.mood,'
            'doc xml,span int4range,ranges int4multirange')
        sql(f'CREATE TABLE {heap}({definition}) USING heap; CREATE TABLE {column}({definition}) USING colstore')
        expressions = ['(id%5-2)::smallint', 'id%5-2', '(id%5-2)::bigint*10000000000',
            '(id%5-2)::numeric*0.125+id%3', '(id%5-2)::real*1.25', '(id%5-2)::double precision*1.25+id/100.0',
            "make_interval(secs=>id*2)+interval '1 month'", 'id::oid', "date '2026-12-01'+id",
            "time '12:00'+id*interval '1 minute'", "timetz '12:00-05'+id*interval '1 minute'",
            '((id-7)::numeric/10)::money', "timestamp '2026-12-01 12:00'+id*interval '1 hour'",
            "timestamptz '2026-12-01 12:00+00'+id*interval '1 hour'",
            "(ARRAY['alpha','Beta','gamma','delta'])[id%4+1]", "lpad((id%9)::text,3,'0')::character(3)",
            "format('(%s,%s)',id/4,id%4+1)::tid", "('10.0.0.'||id)::inet", "('0/'||to_hex(id*128))::pg_lsn",
            'id::text::xid8', "decode(lpad(to_hex(id),2,'0')||'00ff','hex')", 'id::bit(8)', 'id%3=0',
            'ARRAY[id%5,id%3]', f"(ARRAY['cold','warm','hot'])[id%3+1]::{schema}.mood",
            "xmlelement(name item,xmlattributes(id AS id),'row-'||id)", "int4range(id,id+30,'[)')",
            "int4multirange(int4range(id,id+30,'[)'))"]
        sql(f'INSERT INTO {heap} SELECT id,id%3,' + ','.join('CASE WHEN id%7=0 THEN NULL ELSE ' + value + ' END' for value in expressions) +
            ' FROM generate_series(1,16) id; ' + f'INSERT INTO {column} SELECT * FROM {heap}; ANALYZE {heap}; ANALYZE {column}')
        inventory = json.loads(sql("SELECT json_agg(json_build_object('oid',p.oid,'name',p.proname,'arguments',pg_get_function_identity_arguments(p.oid),"
            "'kind',a.aggkind,'types',oidvectortypes(p.proargtypes)) ORDER BY p.proname,p.oid) FROM pg_aggregate a "
            "JOIN pg_proc p ON p.oid=a.aggfnoid JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='pg_catalog'"))
        report['postgres_version'] = sql('SHOW server_version')
        report['aggregate_catalog'] = inventory
        types = {'smallint': 's', 'integer': 'i', 'bigint': 'bi', 'numeric': 'n', 'real': 'r', 'double precision': 'f',
            'interval': 'iv', 'oid': 'o', 'date': 'd', 'time without time zone': 't', 'time with time zone': 'tz',
            'money': 'cash', 'timestamp without time zone': 'ts', 'timestamp with time zone': 'tstz', 'text': 'txt',
            'character': 'ch', 'tid': 'ti', 'inet': 'ip', 'pg_lsn': 'lsn', 'xid8': 'xid', 'bytea': 'bytes', 'bit': 'bits',
            'boolean': 'flag', 'anyarray': 'arr', 'anyenum': 'mood', 'record': 'ROW(i,txt)', 'anyelement': 'txt',
            'anynonarray': 'txt', 'anyrange': 'span', 'anymultirange': 'ranges', 'xml': 'doc', '"any"': 'i'}
        ordered = {'array_agg', 'string_agg', 'xmlagg', 'any_value', 'json_agg', 'json_agg_strict', 'jsonb_agg', 'jsonb_agg_strict'}
        statistical = {'corr', 'covar_pop', 'covar_samp', 'stddev', 'stddev_pop', 'stddev_samp', 'variance', 'var_pop', 'var_samp'}
        for aggregate in inventory:
            name, signature, kind = aggregate['name'], aggregate['types'], aggregate['kind']
            condition = ''
            if kind == 'h':
                expression = name + "(1::integer,'beta'::text) WITHIN GROUP (ORDER BY i,txt)"
            elif name == 'mode' and kind == 'o':
                expression = 'mode() WITHIN GROUP (ORDER BY txt)'
            elif name in ('percentile_cont', 'percentile_disc') and kind == 'o':
                fraction = 'ARRAY[0,0.5,1]::double precision[]' if signature.startswith('double precision[]') else '0.5::double precision'
                value = 'iv' if signature.endswith('interval') else 'd' if name == 'percentile_disc' else 'f'
                expression = name + '(' + fraction + ') WITHIN GROUP (ORDER BY ' + value + ')'
            elif kind != 'n':
                raise AssertionError('Uncovered aggregate kind: ' + repr(aggregate))
            elif not signature:
                assert name == 'count', aggregate
                expression = 'count(*)'
            elif name.startswith(('json_object_agg', 'jsonb_object_agg')):
                expression = name + "('key-'||id,n ORDER BY id)"
            elif name == 'string_agg':
                expression = name + ("(bytes,decode('ff','hex') ORDER BY id)" if signature == 'bytea, bytea' else "(txt,',' ORDER BY id)")
            else:
                arguments = signature.split(', ')
                assert all(value in types for value in arguments), ('Uncovered aggregate argument type', aggregate)
                values = [types[value] for value in arguments]
                if signature == 'double precision, double precision':
                    values = ['f', 'r::double precision']
                ordering = name in ordered or name in statistical or name.startswith('regr_') or (name in ('avg', 'sum') and signature in ('real', 'double precision'))
                expression = name + '(' + ','.join(values) + (' ORDER BY id' if ordering else '') + ')'
                if name == 'array_agg' and signature == 'anyarray':
                    condition = ' FILTER (WHERE arr IS NOT NULL)'
            query = 'SELECT ' + expression + condition + ' AS value FROM {table}'
            entry = dict(aggregate)
            entry['query'] = query
            entry['scenarios'] = {}
            catalog_cases.append(entry)
            for scenario, predicate in [('all_rows', ''), ('empty', ' WHERE false'), ('all_nullable_inputs_null', ' WHERE id IN(7,14)'), ('one_row', ' WHERE id=1')]:
                entry['scenarios'][scenario] = compare(query + predicate, (name, signature, scenario), explain=scenario == 'all_rows')
        assert len(catalog_cases) == len(inventory) and {x['oid'] for x in catalog_cases} == {x['oid'] for x in inventory}
        report['aggregate_signatures_covered'] = len(catalog_cases)
        report['aggregate_names_covered'] = len({value['name'] for value in catalog_cases})
        report['polymorphic_representatives'] = {key: value for key, value in types.items() if key.startswith('any') or key in ('record', '"any"')}
        report['engine_executed_signatures'] = [value['name'] + '(' + value['types'] + ')' for value in catalog_cases
            if any(path.startswith('engine:') for path in value['scenarios']['all_rows']['on']['custom_paths'])]
        report['postgresql_native_signature_count'] = sum(not value['scenarios']['all_rows']['on']['custom_paths'] for value in catalog_cases)
        assert report['engine_executed_signatures'] and report['postgresql_native_signature_count'] > 0
        checks['every_available_builtin_aggregate_signature_has_a_representative_case'] = True
        checks['every_signature_matches_heap_with_offload_disabled_and_enabled'] = True
        checks['empty_null_and_singleton_semantics_match_heap'] = True
        checks['actual_engine_execution_and_native_postgresql_execution_are_distinguished'] = True

        sql(f'CREATE FUNCTION {schema}.square_state(numeric,integer) RETURNS numeric LANGUAGE SQL IMMUTABLE '
            "AS 'SELECT coalesce($1,0)+coalesce($2::numeric*$2::numeric,0)'; "
            f'CREATE AGGREGATE {schema}.sum_squares(integer)(SFUNC={schema}.square_state,STYPE=numeric,INITCOND=\'0\'); '
            f'CREATE AGGREGATE {schema}.avg(integer)(SFUNC={schema}.square_state,STYPE=numeric,INITCOND=\'0\'); '
            f'CREATE FUNCTION {schema}.ordered_state(text,integer) RETURNS text LANGUAGE SQL IMMUTABLE '
            "AS 'SELECT $1||coalesce($2::text,''NULL'')||'','''; "
            f'CREATE AGGREGATE {schema}.ordered_values(integer)(SFUNC={schema}.ordered_state,STYPE=text,INITCOND=\'\')')
        queries = {
            'modifiers': 'SELECT count(DISTINCT i),sum(DISTINCT bi) FILTER(WHERE flag IS NOT FALSE),avg(DISTINCT n),'
                'array_agg(DISTINCT txt ORDER BY txt),jsonb_agg(txt ORDER BY id) FILTER(WHERE id%2=0) FROM {table}',
            'grouped_mixed_types': "SELECT g,avg(n),min(d),max(tstz),string_agg(txt,',' ORDER BY id) FROM {table} GROUP BY g HAVING count(*)>=3 ORDER BY g",
            'grouping_sets': 'SELECT g,txt,count(*),sum(n),GROUPING(g,txt) AS level FROM {table} '
                'GROUP BY GROUPING SETS((g,txt),(g),()) ORDER BY level,g NULLS FIRST,txt NULLS FIRST',
            'rollup': 'SELECT g,flag,count(*),avg(n),GROUPING(g,flag) AS level FROM {table} '
                'GROUP BY ROLLUP(g,flag) ORDER BY level,g NULLS FIRST,flag NULLS FIRST',
            'cube': 'SELECT g,flag,count(*),avg(n),GROUPING(g,flag) AS level FROM {table} '
                'GROUP BY CUBE(g,flag) ORDER BY level,g NULLS FIRST,flag NULLS FIRST',
            'ordered_set_grouped_filter': 'SELECT g,percentile_cont(0.25) WITHIN GROUP(ORDER BY f) FILTER(WHERE flag IS NOT FALSE),'
                'mode() WITHIN GROUP(ORDER BY txt) FROM {table} GROUP BY g ORDER BY g',
            'windows_and_frames': 'SELECT id,g,sum(n) OVER(PARTITION BY g ORDER BY id ROWS BETWEEN 2 PRECEDING AND CURRENT ROW),'
                'avg(n) OVER(PARTITION BY g ORDER BY id RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW),'
                'lag(txt) OVER(PARTITION BY g ORDER BY id),rank() OVER(ORDER BY i NULLS LAST),'
                'nth_value(n,2) OVER(PARTITION BY g ORDER BY id ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) FROM {table} ORDER BY id',
            'window_exclusion': 'SELECT id,sum(n) OVER(ORDER BY i GROUPS BETWEEN 1 PRECEDING AND 1 FOLLOWING EXCLUDE TIES) FROM {table} ORDER BY id',
            'inner_and_left_join': 'SELECT a.id,b.id,c.txt,coalesce(a.n,0)+coalesce(b.n,0) FROM {table} a '
                'JOIN {table} b ON b.id=a.id+1 LEFT JOIN {table} c ON c.id=a.id+20 ORDER BY a.id,b.id',
            'full_join': 'SELECT coalesce(a.id,b.id),a.txt,b.n FROM (SELECT * FROM {table} WHERE id<5) a '
                'FULL JOIN (SELECT * FROM {table} WHERE id>3 AND id<8) b USING(id) ORDER BY 1',
            'correlated_lateral': 'SELECT a.id,(SELECT avg(b.n) FROM {table} b WHERE b.g=a.g),x.maximum FROM {table} a '
                'LEFT JOIN LATERAL(SELECT max(c.d) AS maximum FROM {table} c WHERE c.id<a.id) x ON true ORDER BY a.id',
            'materialized_ctes': 'WITH x AS MATERIALIZED(SELECT g,count(*) AS quantity,sum(n) AS total FROM {table} GROUP BY g),'
                'y AS NOT MATERIALIZED(SELECT * FROM {table} WHERE id%2=0) SELECT x.g,x.quantity,x.total,count(y.id) '
                'FROM x LEFT JOIN y USING(g) GROUP BY x.g,x.quantity,x.total ORDER BY x.g',
            'recursive_cte': 'WITH RECURSIVE walk(id,total) AS(SELECT min(id),0::numeric FROM {table} UNION ALL '
                'SELECT walk.id+1,walk.total+coalesce(t.n,0) FROM walk JOIN {table} t ON t.id=walk.id+1 WHERE walk.id<10) '
                'SELECT id,total FROM walk ORDER BY id',
            'exists_and_quantifiers': 'SELECT a.id,a.i=ANY(SELECT b.i FROM {table} b WHERE b.id<5),'
                'EXISTS(SELECT 1 FROM {table} b WHERE b.i=a.i AND b.id<>a.id),'
                'NOT EXISTS(SELECT 1 FROM {table} b WHERE b.id>a.id) FROM {table} a ORDER BY a.id',
            'set_bags': 'SELECT g,i FROM ((SELECT g,i FROM {table} WHERE id<10 UNION ALL SELECT g,i FROM {table} WHERE id<4) '
                'EXCEPT ALL SELECT g,i FROM {table} WHERE id=1) data ORDER BY g,i NULLS FIRST',
            'set_intersection': 'SELECT g,i FROM(SELECT g,i FROM {table} WHERE id<10 INTERSECT ALL SELECT g,i FROM {table} WHERE id>4) data ORDER BY g,i NULLS FIRST',
            'user_defined_aggregates': 'SELECT g,{schema}.sum_squares(i),{schema}.ordered_values(i ORDER BY id DESC) FILTER(WHERE id%2=0),'
                '{schema}.sum_squares(DISTINCT i),{schema}.avg(i) FROM {table} GROUP BY g ORDER BY g',
            'date_and_text_expressions': "SELECT date_trunc('day',tstz),lower(txt),avg(n),count(*) FROM {table} "
                "GROUP BY date_trunc('day',tstz),lower(txt) ORDER BY 1 NULLS FIRST,2 NULLS FIRST",
            'mixed_heap_column_join': 'SELECT a.g,avg(a.n),sum(b.bi),count(*) FROM {table} a '
                'JOIN {schema}.heap_data b ON b.id=a.id GROUP BY a.g ORDER BY a.g',
            'sql_json_aggregate_syntax': "SELECT JSON_ARRAYAGG(txt ORDER BY id ABSENT ON NULL RETURNING jsonb),"
                "JSON_OBJECTAGG(('key-'||id) VALUE n ABSENT ON NULL WITH UNIQUE KEYS RETURNING jsonb) FROM {table}",
            'complex_aggregate_above_one_batch': 'SELECT g,count(*),sum(n),avg(n),stddev_pop(n) FROM {table} '
                'CROSS JOIN generate_series(1,4097) expanded GROUP BY g ORDER BY g',
        }
        for name, query in queries.items():
            complex_cases.append({'name': name, 'query': query, 'results': compare(query, name, explain=True)})
        checks['distinct_filter_ordered_set_grouping_sets_rollup_and_cube_match_heap'] = True
        checks['joins_subqueries_lateral_ctes_recursive_and_set_bags_match_heap'] = True
        checks['windows_frames_and_user_defined_aggregates_match_heap'] = True
        for mode in ('force_custom_plan', 'force_generic_plan'):
            sql('SET plan_cache_mode=' + mode)
            observed = []
            for table, enabled in ((heap, 'off'), (column, 'off'), (column, 'on')):
                sql('SET dugres.enabled=' + enabled + '; PREPARE aggregate_compat(integer) AS '
                    f'SELECT g,avg(n),count(DISTINCT txt),sum(bi) FILTER(WHERE flag) FROM {table} WHERE id>$1 GROUP BY g ORDER BY g')
                values = [sql('EXECUTE aggregate_compat(' + str(value) + ')') for value in (0, 8, 20, 3)]
                sql('DEALLOCATE aggregate_compat')
                observed.append(values)
            assert observed[0] == observed[1] == observed[2], mode
        checks['custom_and_generic_prepared_plans_match_heap'] = True
        sql(f'CREATE FUNCTION {schema}.try_query(text) RETURNS text LANGUAGE plpgsql AS '
            "'BEGIN EXECUTE $1; RETURN ''success''; EXCEPTION WHEN OTHERS THEN RETURN SQLSTATE; END'")
        errors = [
            ('duplicate_json_key', "SELECT json_object_agg_unique('duplicate',n) FROM {table}", '22030'),
            ('null_json_key', 'SELECT json_object_agg(NULL::text,n) FROM {table}', '22004'),
            ('null_array_input', 'SELECT array_agg(arr) FROM {table}', '22004'),
        ]
        report['error_cases'] = []
        for name, query, state in errors:
            observed = []
            for table, enabled in ((heap, 'off'), (column, 'off'), (column, 'on')):
                sql('SET dugres.enabled=' + enabled)
                observed.append(sql(f'SELECT {schema}.try_query(' + literal(query.format(table=table)) + ')'))
            assert observed == [state] * 3, (name, observed)
            report['error_cases'].append({'name': name, 'sqlstate': state, 'heap_off_colstore_off_on_equal': True})
        checks['aggregate_error_sqlstates_match_heap_and_backend_recovers'] = True
        assert sql('SELECT 42') == '42'
        assert hashlib.sha256(library.read_bytes()).hexdigest() == report['extension_sha256'], 'Installed kernel changed during acceptance'
        report['status'] = 'passed'
        print(f"PASS: {len(inventory)} builtin aggregate signatures, four input scenarios, offload off/on, {len(complex_cases)} complex SQL cases, prepared plans and error parity")
    except Exception as error:
        report['error'] = str(error)
        raise
    finally:
        try:
            sql('ROLLBACK; DROP SCHEMA IF EXISTS ' + schema + ' CASCADE')
        except Exception as error:
            report.update(status='failed', cleanup_error=str(error))
        session.close()
        (reports / 'sql-aggregate-compatibility-test.json').write_text(json.dumps(report, indent=2) + '\n')
        if 'cleanup_error' in report and 'error' not in report:
            raise RuntimeError('SQL aggregate compatibility cleanup failed')


if __name__ == '__main__':
    main()
