#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Compare actual PostgreSQL, Velox PlanIR, and DuckDB results on identical data."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, localcontext
import argparse
import hashlib
import importlib
import json
import os
from pathlib import Path
import random
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time

import duckdb


@dataclass
class Case:
    name: str
    plan: object
    sql: str
    width: int
    ordered: bool = False
    sources: tuple = ()


def canonical(value):
    if value is None:
        return ('null',)
    if isinstance(value, bool):
        return ('bool', value)
    if isinstance(value, (int, float, Decimal)):
        return ('number', Decimal(str(value)))
    if isinstance(value, (list, tuple)):
        return ('list', tuple(canonical(x) for x in value))
    return ('text', value)


def comparable(rows, ordered):
    result = [tuple(canonical(x) for x in row) for row in rows]
    return result if ordered else Counter(result)


def make_cases(p):
    def field(name, kind):
        result = p.Field(name=name, nullable=True)
        if isinstance(kind, tuple):
            result.type = p.LIST
            result.children.add().CopyFrom(field('element', kind[1]))
        else:
            result.type = kind
        return result

    def value(item, kind):
        typ = p.LIST if isinstance(kind, tuple) else kind
        out = p.Value(type=typ, is_null=item is None)
        if item is None:
            return out
        if typ == p.INT64:
            out.int64_value = item
        elif typ == p.UTF8:
            out.string_value = item
        elif typ == p.BOOL:
            out.bool_value = item
        elif typ == p.FLOAT64:
            out.float64_value = item
        elif typ == p.LIST:
            for element in item:
                out.elements.add().CopyFrom(value(element, kind[1]))
        else:
            raise ValueError('Unsupported fixture type')
        return out

    def values(rows, fields):
        out = p.PlanNode(kind=p.VALUES)
        for name, kind in fields:
            out.batch.schema.add().CopyFrom(field(name, kind))
        for row in rows:
            encoded = out.batch.rows.add()
            for item, (_, kind) in zip(row, fields, strict=True):
                encoded.values.add().CopyFrom(value(item, kind))
        return out

    def sql_type(kind):
        if isinstance(kind, tuple):
            return sql_type(kind[1]) + '[]'
        return {p.INT64: 'BIGINT', p.UTF8: 'TEXT', p.BOOL: 'BOOLEAN', p.FLOAT64: 'DOUBLE PRECISION'}[kind]

    def sql_literal(item, kind):
        typ = sql_type(kind)
        if item is None:
            body = 'NULL'
        elif isinstance(kind, tuple):
            body = 'ARRAY[' + ','.join(sql_literal(x, kind[1]) for x in item) + ']'
        elif kind == p.UTF8:
            body = "'" + item.replace("'", "''") + "'"
        elif kind == p.BOOL:
            body = 'TRUE' if item else 'FALSE'
        else:
            body = str(item)
        return f'CAST({body} AS {typ})'

    def relation(rows, fields):
        if not rows:
            return 'SELECT ' + ','.join(f'CAST(NULL AS {sql_type(kind)}) AS {name}' for name, kind in fields) + ' WHERE FALSE'
        body = ','.join('(' + ','.join(sql_literal(x, kind) for x, (_, kind) in zip(row, fields, strict=True)) + ')' for row in rows)
        return 'SELECT * FROM (VALUES ' + body + ') AS source(' + ','.join(name for name, _ in fields) + ')'

    def col(index):
        return p.Expr(kind=p.COLUMN, column_index=index)

    def literal(item, kind=p.INT64):
        out = p.Expr(kind=p.LITERAL)
        out.literal.CopyFrom(value(item, kind))
        return out

    def call(name, *inputs):
        out = p.Expr(kind=p.CALL, function=name)
        out.args.extend(inputs)
        return out

    def unary(kind, source):
        out = p.PlanNode(kind=kind)
        out.inputs.add().CopyFrom(source)
        return out

    def aggregate(source, grouped=(), functions=()):
        out = unary(p.AGGREGATE, source)
        out.group_keys.extend(col(i) for i in grouped)
        for fn, index, distinct in functions:
            item = out.aggregates.add(function=fn, distinct=distinct)
            if index is None:
                item.count_star = True
            else:
                item.argument.CopyFrom(col(index))
            if fn == p.SUM:
                item.result_type = p.DECIMAL
        return out

    def order(source, keys, *, kind=p.SORT, offset=0, limit=0):
        out = unary(kind, source)
        out.offset, out.limit = offset, limit
        for index, descending, nulls_first in keys:
            key = out.order_by.add(descending=descending, nulls_first=nulls_first)
            key.expression.CopyFrom(col(index))
        return out

    cases = []
    fields = [('k', p.INT64), ('v', p.INT64)]
    rows = [(1, 3), (1, None), (2, 7), (2, -1), (None, 5), (2, 7)]
    data, rel = values(rows, fields), relation(rows, fields)
    scan = p.PlanNode(kind=p.SCAN, source_id=41)
    filtered = unary(p.FILTER, scan)
    filtered.predicate.CopyFrom(call('and', call('is_not_null', col(0)), call('ge', col(1), literal(0))))
    projected = unary(p.PROJECT, filtered)
    projected.projections.extend([col(0), call('add', col(1), literal(1))])
    plan = aggregate(projected, (0,), ((p.SUM, 1, False), (p.COUNT, 1, False)))
    plan = order(plan, [(0, False, False)])
    cases.append(Case('scan_filter_project_group', plan,
                      f'WITH data AS ({rel}) SELECT k,sum(v+1),count(v+1) FROM data WHERE k IS NOT NULL AND v>=0 GROUP BY k ORDER BY k',
                      3, True, ((41, data.batch),)))
    for name, sample in [('global', rows), ('empty_global', []), ('all_null_global', [(None, None), (None, None)])]:
        sample_data, sample_rel = values(sample, fields), relation(sample, fields)
        plan = aggregate(sample_data, (), ((p.SUM, 1, False), (p.COUNT, 1, False), (p.COUNT, None, False), (p.MIN, 1, False), (p.MAX, 1, False)))
        cases.append(Case(name, plan, f'WITH data AS ({sample_rel}) SELECT sum(v),count(v),count(*),min(v),max(v) FROM data', 5))
        grouped = aggregate(sample_data, (0,), ((p.SUM, 1, False), (p.COUNT, 1, False)))
        cases.append(Case(name + '_grouped', grouped, f'WITH data AS ({sample_rel}) SELECT k,sum(v),count(v) FROM data GROUP BY k', 3))
    distinct = aggregate(data, (), ((p.SUM, 1, True), (p.COUNT, 1, True)))
    cases.append(Case('distinct_aggregates', distinct, f'WITH data AS ({rel}) SELECT sum(DISTINCT v),count(DISTINCT v) FROM data', 2))
    for name, numbers in [('sum_above_int64', [2**63-1, 2**63-1]), ('signed_bounds', [-(2**63), 2**63-1, 1])]:
        f = [('v', p.INT64)]; r = [(x,) for x in numbers]
        plan = aggregate(values(r, f), (), ((p.SUM, 0, False), (p.MIN, 0, False), (p.MAX, 0, False)))
        cases.append(Case(name, plan, f'WITH data AS ({relation(r,f)}) SELECT sum(v),min(v),max(v) FROM data', 3))
    avg_rows = [(1,), (2,), (None,), (3,), (4,)]
    avg = aggregate(values(avg_rows, [('v', p.INT64)]), (), ((p.AVG, 0, False),))
    cases.append(Case('average_exact_half', avg, f'WITH data AS ({relation(avg_rows,[("v",p.INT64)])}) SELECT avg(v) FROM data', 1))
    textual = [('a',), ('a',), ('',), (None,), ("O'Reilly",), ('数据库',), ('café',)]
    tfields = [('v', p.UTF8)]
    grouped = aggregate(values(textual, tfields), (0,), ((p.COUNT, None, False),))
    cases.append(Case('utf8_null_grouping', grouped, f'WITH data AS ({relation(textual,tfields)}) SELECT v,count(*) FROM data GROUP BY v', 2))

    left_rows = [(1, 10), (1, 30), (2, 40), (None, 90)]
    right_rows = [(1, 20), (1, 35), (3, 60), (None, 99)]
    left, right = values(left_rows, [('id',p.INT64),('value',p.INT64)]), values(right_rows, [('id',p.INT64),('value',p.INT64)])
    lsql, rsql = relation(left_rows,[('id',p.INT64),('value',p.INT64)]), relation(right_rows,[('id',p.INT64),('value',p.INT64)])
    for join_kind, keyword in [(p.INNER,'INNER'),(p.LEFT,'LEFT'),(p.RIGHT,'RIGHT'),(p.FULL,'FULL'),(p.SEMI,'SEMI'),(p.ANTI,'ANTI')]:
        joined = p.PlanNode(kind=p.HASH_JOIN, join_type=join_kind)
        joined.inputs.extend([left,right]);joined.left_keys.append(0);joined.right_keys.append(0)
        joined.predicate.CopyFrom(call('gt',col(3),col(1)))
        if join_kind in (p.SEMI,p.ANTI):
            query = f'SELECT l.id,l.value FROM l WHERE {"NOT " if join_kind==p.ANTI else ""}EXISTS(SELECT 1 FROM r WHERE l.id=r.id AND r.value>l.value)'
            width = 2
        else:
            query = f'SELECT l.id,l.value,r.id,r.value FROM l {keyword} JOIN r ON l.id=r.id AND r.value>l.value'
            width = 4
        cases.append(Case('join_'+keyword.lower(), joined, f'WITH l AS ({lsql}),r AS ({rsql}) '+query, width))

    nrows=[(4,), (1,), (3,), (2,), (None,), (2,)]
    nfields=[('n',p.INT64)]
    numbers, nsql = values(nrows,nfields), relation(nrows,nfields)
    cases.append(Case('sort_nulls_last', order(numbers,[(0,False,False)]), f'WITH data AS ({nsql}) SELECT n FROM data ORDER BY n ASC NULLS LAST',1,True))
    cases.append(Case('sort_desc_nulls_first', order(numbers,[(0,True,True)]), f'WITH data AS ({nsql}) SELECT n FROM data ORDER BY n DESC NULLS FIRST',1,True))
    cases.append(Case('topn_offset', order(numbers,[(0,False,False)],kind=p.TOP_N,offset=1,limit=3), f'WITH data AS ({nsql}) SELECT n FROM data ORDER BY n NULLS LAST LIMIT 3 OFFSET 1',1,True))
    limited=unary(p.LIMIT,order(numbers,[(0,False,False)]));limited.limit=2;limited.offset=3
    cases.append(Case('limit_after_sort',limited,f'WITH data AS ({nsql}) SELECT n FROM data ORDER BY n NULLS LAST LIMIT 2 OFFSET 3',1,True))
    empty_top=order(numbers,[(0,False,False)],kind=p.TOP_N,limit=0)
    cases.append(Case('topn_zero',empty_top,f'WITH data AS ({nsql}) SELECT n FROM data ORDER BY n NULLS LAST LIMIT 0',1,True))
    for all_rows in (False,True):
        arows,brows=[(1,),(2,),(None,)],[(2,),(3,),(None,)]
        union=p.PlanNode(kind=p.UNION,union_all=all_rows)
        union.inputs.extend([values(arows,nfields),values(brows,nfields)])
        sql=f'({relation(arows,nfields)}) UNION {"ALL " if all_rows else ""}({relation(brows,nfields)})'
        cases.append(Case('union_all' if all_rows else 'union_distinct',union,sql,1))

    wfields=[('ord',p.INT64),('g',p.INT64),('v',p.INT64)]
    wrows=[(1,1,30),(2,2,10),(3,1,10),(4,2,20),(5,1,10)]
    window=unary(p.WINDOW,values(wrows,wfields))
    rank=window.windows.add(function=p.RANK,name='ranked');rank.partition_by.add().CopyFrom(col(1));rank.order_by.add().expression.CopyFrom(col(2))
    running=window.windows.add(function=p.RUNNING_SUM,name='running');running.partition_by.add().CopyFrom(col(1));running.argument.CopyFrom(col(2));key=running.order_by.add(descending=True);key.expression.CopyFrom(col(2))
    dense=window.windows.add(function=p.DENSE_RANK,name='dense');key=dense.order_by.add(descending=True);key.expression.CopyFrom(col(1))
    numbered=window.windows.add(function=p.ROW_NUMBER,name='numbered');numbered.partition_by.add().CopyFrom(col(1));numbered.order_by.add().expression.CopyFrom(col(2));numbered.order_by.add().expression.CopyFrom(col(0))
    wsql=f'''WITH data AS ({relation(wrows,wfields)}) SELECT ord,g,v,
      rank() OVER(PARTITION BY g ORDER BY v NULLS LAST),
      sum(v) OVER(PARTITION BY g ORDER BY v DESC NULLS LAST,ord ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW),
      dense_rank() OVER(ORDER BY g DESC NULLS LAST),
      row_number() OVER(PARTITION BY g ORDER BY v NULLS LAST,ord) FROM data ORDER BY ord'''
    cases.append(Case('independent_windows_stable_peers',window,wsql,7,True))
    lfields=[('id',p.INT64),('items',('list',p.INT64))]
    for name,lrows in [('unnest_null_empty',[(10,[1,None,2]),(20,[]),(30,None),(40,[2,2])]),('unnest_empty_source',[])]:
        unnest=unary(p.UNNEST,values(lrows,lfields));unnest.unnest_column=1
        query=f'WITH data AS ({relation(lrows,lfields)}) SELECT id,u.item FROM data CROSS JOIN LATERAL unnest(items) AS u(item)'
        cases.append(Case(name,unnest,query,2))

    rng=random.Random(492713)
    for seed in range(16):
        sample=[(None if rng.randrange(7)==0 else rng.randrange(-3,4),None if rng.randrange(5)==0 else rng.randrange(-1000,1001)) for _ in range(64)]
        plan=aggregate(values(sample,fields),(0,),((p.SUM,1,False),(p.COUNT,1,False),(p.MIN,1,False),(p.MAX,1,False)))
        cases.append(Case(f'seeded_group_{seed:02}',plan,f'WITH data AS ({relation(sample,fields)}) SELECT k,sum(v),count(v),min(v),max(v) FROM data GROUP BY k',5))
    return cases


def exact(connection, size):
    out=bytearray()
    while len(out)<size:
        block=connection.recv(size-len(out))
        if not block:
            raise RuntimeError('Velox daemon closed a partial response')
        out.extend(block)
    return bytes(out)


def decoded_value(value, p):
    if value.is_null:
        return None
    if value.type==p.INT64:
        return value.int64_value
    if value.type==p.FLOAT64:
        return value.float64_value
    if value.type==p.UTF8:
        return value.string_value
    if value.type==p.BOOL:
        return value.bool_value
    if value.type==p.DECIMAL:
        unscaled=Decimal(value.string_value) if value.string_value else Decimal(value.decimal_unscaled)
        with localcontext() as context:
            context.prec=80
            return unscaled.scaleb(-value.decimal_scale)
    if value.type==p.LIST:
        return [decoded_value(x,p) for x in value.elements]
    raise RuntimeError('Unknown result type '+str(value.type))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--vexd',type=Path)
    parser.add_argument('--socket',type=Path)
    parser.add_argument('--check-sql',action='store_true',help='Verify only actual PG/DuckDB reference SQL; explicitly leaves Velox unrun')
    parser.add_argument('--case',action='append',default=[])
    parser.add_argument('--pg-prefix',type=Path,default=Path('/workspace/scratch/dugres-package/artifacts/opt/pg'))
    parser.add_argument('--protoc',type=Path,default=Path('/workspace/scratch/native-toolchain/usr/bin/protoc'))
    parser.add_argument('--work-root',type=Path,default=Path('/dev/shm/dugres-differential'))
    parser.add_argument('--report-dir',type=Path,default=Path(__file__).resolve().parents[1]/'reports/components')
    args=parser.parse_args()
    if not args.check_sql and not (args.vexd or args.socket):
        parser.error('Supply the actual --vexd binary or --socket; use --check-sql only for reference preparation')
    if args.check_sql and (args.vexd or args.socket):
        parser.error('--check-sql cannot be combined with a Velox daemon')
    if os.geteuid()==0:
        raise RuntimeError('Run the disposable PostgreSQL cluster as the task user')
    args.work_root.mkdir(parents=True,exist_ok=True);args.report_dir.mkdir(parents=True,exist_ok=True)
    work=Path(tempfile.mkdtemp(prefix='run.',dir=args.work_root));work.chmod(0o700)
    project=Path(__file__).resolve().parents[1]
    environment=os.environ.copy()
    for name in ('PGPASSWORD','PGSERVICE','PGSERVICEFILE','PGPASSFILE'):
        environment.pop(name,None)
    environment['LD_LIBRARY_PATH']=str(args.pg_prefix/'lib')+':'+environment.get('LD_LIBRARY_PATH','')
    generated=work/'generated';generated.mkdir()
    subprocess.run([str(args.protoc),'--proto_path='+str(project/'proto'),'--python_out='+str(generated),str(project/'proto/plan_ir.proto')],env=environment,check=True)
    sys.path.insert(0,str(generated));p=importlib.import_module('plan_ir_pb2')
    cases=[x for x in make_cases(p) if not args.case or any(pattern in x.name for pattern in args.case)]
    if not cases:
        raise RuntimeError('No differential cases selected')
    report={'recorded_at':datetime.now(timezone.utc).isoformat(),'status':'failed','scope':'native component differential tests; not full SQL/TPC-H acceptance',
            'mode':'PG-DuckDB references only; Velox unrun' if args.check_sql else 'PostgreSQL vs actual Velox daemon vs DuckDB',
            'seed':492713,'duckdb_version':duckdb.__version__,'cases':[]}
    binary=args.vexd.resolve() if args.vexd else None
    if binary:
        report['vexd_sha256']=hashlib.sha256(binary.read_bytes()).hexdigest()
    protoc_version=subprocess.check_output([str(args.protoc),'--version'],env=environment,text=True).strip()
    report['protoc_version']=protoc_version
    dependency_lock=project/'test/differential-dependencies.lock.json'
    report['test_dependencies']=json.loads(dependency_lock.read_text())
    pgdata,pgsock=work/'data',work/'pgsocket';pgsock.mkdir(mode=0o700)
    engine=None;engine_output=None;pg_started=False
    duck=duckdb.connect(':memory:');duck.execute("SET threads=1; SET memory_limit='128MB'")

    def command(arguments):
        result=subprocess.run([str(x) for x in arguments],env=environment,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=45)
        if result.returncode:
            raise RuntimeError(Path(str(arguments[0])).name+' failed: '+result.stderr[-3000:])
        return result.stdout.strip()

    def postgres(case):
        aliases=','.join('c'+str(i) for i in range(case.width))
        query=f"SELECT coalesce(json_agg(json_build_array({aliases})), '[]')::text FROM ({case.sql}) AS result({aliases})"
        encoded=command([args.pg_prefix/'bin/psql','-X','--no-password','-v','ON_ERROR_STOP=1','-h',pgsock,'-p','55442','-U','postgres','-d','postgres','-Atqc',query])
        return json.loads(encoded,parse_float=Decimal)

    def velox(case,query_id):
        request=p.QueryRequest(version=2,query_id=query_id,memory_limit_bytes=128*1024*1024,timeout_ms=20000)
        request.plan.CopyFrom(case.plan)
        for identity,batch in case.sources:
            source=request.sources.add(source_id=identity);source.batch.CopyFrom(batch)
        encoded=request.SerializeToString()
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as connection:
            connection.settimeout(25);connection.connect(str(engine_socket));connection.sendall(struct.pack('!I',len(encoded))+encoded)
            size=struct.unpack('!I',exact(connection,4))[0]
            if size>8*1024*1024:
                raise RuntimeError('Velox response exceeds the frame contract')
            response=p.QueryResponse.FromString(exact(connection,size))
        if response.version!=2 or response.query_id!=query_id:
            raise RuntimeError('Velox response identity mismatch')
        if response.engine_backend!='Velox':
            raise RuntimeError('The daemon is not the required Velox backend')
        if response.error:
            raise RuntimeError(response.error)
        if len(response.batch.schema)!=case.width:
            raise RuntimeError('Velox output schema width differs from SQL')
        result=[[decoded_value(x,p) for x in row.values] for row in response.batch.rows]
        if response.stats.output_rows!=len(result):
            raise RuntimeError('Velox output statistics disagree with actual rows')
        return result,response.stats

    try:
        command([args.pg_prefix/'bin/initdb','-D',pgdata,'--username=postgres','--auth-local=trust','--auth-host=reject','--no-locale','--encoding=UTF8'])
        command([args.pg_prefix/'bin/pg_ctl','-D',pgdata,'-l',work/'postgres.log','-w','start','-o',f"-k {pgsock} -p 55442 -c listen_addresses='' -c max_parallel_workers_per_gather=0"])
        pg_started=True
        if not args.check_sql:
            engine_socket=args.socket if args.socket else work/'vexd.sock'
            if binary:
                engine_output=(work/'vexd.log').open('w')
                engine=subprocess.Popen([str(binary),'--socket',str(engine_socket),'--memory-limit','268435456','--workers','1'],env=environment,stdout=engine_output,stderr=subprocess.STDOUT)
                deadline=time.monotonic()+30
                while not engine_socket.is_socket():
                    if engine.poll() is not None:
                        raise RuntimeError('The actual Velox daemon failed during startup')
                    if time.monotonic()>=deadline:
                        raise RuntimeError('Velox daemon socket startup timed out')
                    time.sleep(0.05)
        failures=0
        for identity,case in enumerate(cases,1):
            started=time.monotonic();entry={'name':case.name,'comparison':'ordered rows' if case.ordered else 'duplicate-preserving bag','status':'failed'}
            try:
                pg_rows=postgres(case);duck_rows=duck.execute(case.sql).fetchall()
                expected=comparable(pg_rows,case.ordered)
                if comparable(duck_rows,case.ordered)!=expected:
                    raise AssertionError('PostgreSQL and DuckDB results differ')
                entry['reference_rows']=len(pg_rows)
                if args.check_sql:
                    entry['status']='references-passed-velox-unrun'
                else:
                    actual,stats=velox(case,identity)
                    if comparable(actual,case.ordered)!=expected:
                        raise AssertionError('Velox differs from PostgreSQL and DuckDB: '+repr(actual[:5])+' vs '+repr(pg_rows[:5]))
                    entry.update(status='passed',velox_input_rows=stats.input_rows,velox_peak_memory_bytes=stats.peak_memory_bytes)
            except Exception as error:
                entry['error']=str(error);failures+=1
            entry['elapsed_ms']=round((time.monotonic()-started)*1000,3);report['cases'].append(entry)
        report['case_count']=len(cases);report['failed_cases']=failures
        report['status']='failed' if failures else 'references-passed-velox-unrun' if args.check_sql else 'passed'
        if failures:
            raise RuntimeError(f'{failures}/{len(cases)} differential cases failed; see the retained JSON report')
        print(f'{report["status"]}: {len(cases)} actual comparison cases')
    except Exception as error:
        report['error']=str(error)
        raise
    finally:
        duck.close()
        if engine:
            engine.terminate()
            try:engine.wait(timeout=10)
            except subprocess.TimeoutExpired:engine.kill();engine.wait()
        if engine_output:engine_output.close()
        if pg_started:
            subprocess.run([str(args.pg_prefix/'bin/pg_ctl'),'-D',str(pgdata),'-m','immediate','-w','stop'],env=environment,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=30)
        for name in ('postgres.log','vexd.log'):
            path=work/name
            if path.exists():(args.report_dir/('differential-'+name)).write_text(path.read_text(errors='replace'))
        report['disposable_processes_stopped']=True
        filename='three-engine-reference-test.json' if args.check_sql else 'three-engine-test.json'
        (args.report_dir/filename).write_text(json.dumps(report,indent=2)+'\n')
        shutil.rmtree(work)


if __name__=='__main__':
    main()
