#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise real global aggregate streaming, exact averages and interrupted batches."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import select
import socket
import struct
import subprocess
import tempfile
import threading
import time
import traceback
import uuid

from column_concurrency import Session


PATH = 'engine: PostgreSQL TableAM scan, streaming vexd partial aggregates'


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def wire_fields(data):
    """Observe length-delimited source batches without changing the protobuf."""
    cursor = 0

    def varint():
        nonlocal cursor
        value, shift = 0, 0
        while cursor < len(data) and shift < 70:
            byte = data[cursor]
            cursor += 1
            value |= (byte & 127) << shift
            if byte < 128:
                return value
            shift += 7
        raise AssertionError('Invalid observed protobuf varint')

    while cursor < len(data):
        key = varint()
        field, kind = key >> 3, key & 7
        if kind == 0:
            payload = varint()
        elif kind in (1, 5):
            length = 8 if kind == 1 else 4
            payload = data[cursor:cursor + length]
            cursor += length
        elif kind == 2:
            length = varint()
            payload = data[cursor:cursor + length]
            cursor += length
            assert len(payload) == length
        else:
            raise AssertionError('Unexpected observed protobuf wire type')
        assert field > 0 and cursor <= len(data)
        yield field, kind, payload


def source_dimensions(request):
    rows = values = sources = 0
    for field, kind, source in wire_fields(request):
        if field != 7 or kind != 2:
            continue
        sources += 1
        for child, child_kind, batch in wire_fields(source):
            if child != 2 or child_kind != 2:
                continue
            for entry, entry_kind, row in wire_fields(batch):
                if entry == 2 and entry_kind == 2:
                    rows += 1
                    values += sum(number == 1 and wire == 2 for number, wire, _ in wire_fields(row))
    assert sources == 1 and 0 <= rows <= 32768 and values <= 131072
    return {'rows': rows, 'values': values, 'request_bytes': len(request),
            'request_sha256': hashlib.sha256(request).hexdigest()}


class RealEngineRelay:
    """Forward actual Velox responses, then interrupt or delay a later batch."""
    def __init__(self, path, engine_path, mode):
        self.path, self.engine_path, self.mode = path, engine_path, mode
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(path))
        self.listener.listen(4)
        self.listener.settimeout(.1)
        self.stop = threading.Event()
        self.second_request = threading.Event()
        self.release = threading.Event()
        self.requests, self.errors = [], []
        self.forwarded_responses = 0
        self.real_responses = 0
        self.client_closed = False
        self.thread = threading.Thread(target=self.serve, daemon=True)

    @staticmethod
    def receive(connection, size):
        data = bytearray()
        while len(data) < size:
            part = connection.recv(size - len(data))
            if not part:
                raise RuntimeError('Connection closed during a real relay frame')
            data.extend(part)
        return bytes(data)

    def serve(self):
        try:
            while not self.stop.is_set():
                try:
                    connection, _ = self.listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    if self.stop.is_set():
                        return
                    raise
                with connection:
                    connection.settimeout(5)
                    header = self.receive(connection, 4)
                    length = struct.unpack('!I', header)[0]
                    assert 0 < length <= 4 * 1024 * 1024
                    body = self.receive(connection, length)
                    self.requests.append(source_dimensions(body))
                    second = len(self.requests) == 2
                    if second:
                        self.second_request.set()
                    if second and self.mode == 'close':
                        continue
                    if second and self.mode == 'cancel':
                        connection.settimeout(.1)
                        deadline = time.monotonic() + 10
                        while not self.stop.is_set() and time.monotonic() < deadline:
                            try:
                                if not connection.recv(1):
                                    self.client_closed = True
                                    break
                            except socket.timeout:
                                continue
                        assert self.client_closed or self.stop.is_set(), 'Cancelled batch retained its socket'
                        continue
                    if second and self.mode == 'snapshot':
                        assert self.release.wait(10), 'Snapshot writer did not release the real second request'
                        if self.stop.is_set():
                            return
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as engine:
                        engine.settimeout(5)
                        engine.connect(self.engine_path)
                        engine.sendall(header + body)
                        response_header = self.receive(engine, 4)
                        response_length = struct.unpack('!I', response_header)[0]
                        assert 0 < response_length <= 8 * 1024 * 1024
                        response = self.receive(engine, response_length)
                        self.real_responses += 1
                    if self.mode == 'deadline' and self.stop.wait(1.2):
                        return
                    try:
                        connection.sendall(response_header + response)
                        self.forwarded_responses += 1
                    except (BrokenPipeError, ConnectionResetError):
                        if self.mode != 'deadline':
                            raise
                        self.client_closed = True
        except Exception as error:
            self.errors.append(str(error))

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, kind, value, traceback):
        self.stop.set()
        self.release.set()
        self.listener.close()
        self.thread.join(timeout=8)
        self.path.unlink(missing_ok=True)
        if kind is None:
            assert not self.thread.is_alive() and not self.errors, self.errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--large-rows', type=int, default=1000000)
    args = parser.parse_args()
    if args.large_rows < 100000:
        raise ValueError('The streaming scale must include at least 100,000 rows')
    reports = Path(os.environ.get('DUGRES_REPORT_DIR', 'reports'))
    reports.mkdir(parents=True, exist_ok=True)
    project = Path(__file__).resolve().parents[1]
    config = os.environ.get('PG_CONFIG', 'pg_config')
    library = Path(subprocess.check_output([config, '--pkglibdir'], text=True).strip()) / 'dugres.so'
    session, observer = Session(), Session()
    token = uuid.uuid4().hex[:10]
    column, heap, nulls, null_heap, prefix, prefix_heap, wide, wide_heap = [name + token for name in
        ('de_stream_', 'de_stream_heap_', 'de_stream_null_', 'de_stream_null_heap_',
         'de_stream_prefix_', 'de_stream_prefix_heap_', 'de_stream_wide_', 'de_stream_wide_heap_')]
    tables = [column, heap, nulls, null_heap, prefix, prefix_heap, wide, wide_heap]
    checks = {}
    report = {'status': 'failed', 'scope': 'Actual ungrouped integer aggregate streaming and exact AVG through real Velox partials; grouped streaming, direct vectors, Arrow transport and performance-target acceptance remain separate',
        'extension_sha256': hashlib.sha256(library.read_bytes()).hexdigest(),
        'harness_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'large_rows': args.large_rows, 'checks': checks, 'cases': [], 'interrupted_queries': []}

    def sql(statement, connection=session, timeout=60):
        statement = statement.rstrip()
        if not statement.endswith((';', '\\.')):
            statement += ';'
        return connection.finish(connection.send(statement), timeout=timeout)

    def custom(plan):
        if plan.get('Custom Plan Provider') == 'DugresAggregate':
            return plan
        for child in plan.get('Plans', []):
            found = custom(child)
            if found:
                return found
        return None

    def compare(name, query, baseline, rows, minimum_batches=None):
        expected = sql('SET dugres.enabled=off; ' + baseline)
        actual = sql('SET dugres.enabled=on; ' + query)
        assert actual == expected, (name, expected, actual)
        plan = json.loads(sql('EXPLAIN (ANALYZE,VERBOSE,TIMING OFF,COSTS OFF,FORMAT JSON) ' + query))[0]['Plan']
        node = custom(plan)
        assert node and node['DUGRES Path'].startswith(PATH), (name, node)
        assert node['DUGRES Input Rows'] == rows, (name, rows, node)
        batches = node['DUGRES Input Batches']
        assert batches >= (minimum_batches or max(1, math.ceil(rows / 32768))), (name, batches, rows)
        report['cases'].append({'name': name, 'input_rows': rows, 'input_batches': batches,
            'result_text_sha256': hashlib.sha256(actual.encode()).hexdigest(), 'path': node['DUGRES Path']})
        return actual

    def copy_fixture(table, path):
        sql(f'COPY {table} FROM ' + literal(path), timeout=120)

    def read_errors(connection):
        error = bytearray()
        while select.select([connection.process.stderr], [], [], .05)[0]:
            data = os.read(connection.process.stderr.fileno(), 65536)
            if not data:
                break
            error.extend(data)
        return error.decode()

    def descriptors(pid):
        result = {}
        for path in (Path('/proc') / str(pid) / 'fd').iterdir():
            try:
                result[path.name] = os.readlink(path)
            except FileNotFoundError:
                # The backend can close its temporary directory descriptor
                # while /proc is enumerated. Socket targets are stable here.
                continue
        return result

    temporary = tempfile.TemporaryDirectory(prefix='ds.', dir=os.environ.get('TMPDIR'))
    work = Path(temporary.name)
    try:
        sql('SET dugres.enabled=off; SET jit=off; SET max_parallel_workers_per_gather=0; '
            'SET max_parallel_maintenance_workers=0; SET enable_indexscan=off; SET enable_indexonlyscan=off; '
            'SET enable_bitmapscan=off; SET dugres.timeout_ms=30000')
        settings = json.loads(sql("SELECT json_build_object('data',current_setting('data_directory'),'socket',current_setting('dugres.socket_path'))"))
        data = Path(settings['data']).resolve()
        assert data.stat().st_uid == os.geteuid(), 'Use a caller-owned disposable cluster'
        report['data_filesystem_type'] = subprocess.check_output(['stat', '-f', '-c', '%T', str(data)], text=True).strip()
        sql(f'CREATE TABLE {column}(id integer,s smallint,i integer,b bigint,g integer) USING colstore; '
            f'CREATE TABLE {heap}(LIKE {column}) USING heap')
        fixture = work / 'main.tsv'
        with fixture.open('w') as stream:
            for number in range(1, args.large_rows + 1):
                big = '\\N' if number % 11 == 0 else ('9223372036854775807' if number <= 32768 else
                    '-9223372036854775808' if number <= 65536 else str(number % 2001 - 1000))
                small = '\\N' if number % 17 == 0 else str(number % 65536 - 32768)
                integer = '\\N' if number % 13 == 0 else str(2147483647 if number % 2 else -2147483648)
                stream.write(f'{number}\t{small}\t{integer}\t{big}\t{number % 100}\n')
        for table in (column, heap):
            copy_fixture(table, fixture)
            sql('ANALYZE ' + table)
        fixture.unlink()
        select_list = 'count(*),avg(s),sum(b),min(b),avg(i),count(b),max(b),sum(s),avg(b),sum(i),min(s),max(i),avg(b)'
        for rows in (32768, 32769, 100000):
            suffix = f' WHERE id<={rows}'
            compare('boundary_' + str(rows), f'SELECT {select_list} FROM {column}{suffix}',
                    f'SELECT {select_list} FROM {heap}{suffix}', rows)
        compare('full_scale', f'SELECT {select_list} FROM {column}', f'SELECT {select_list} FROM {heap}', args.large_rows)
        checks['streamed_32768_32769_100000_and_large_copy_rows_match_heap'] = True
        checks['interleaved_repeated_averages_all_integer_types_preserve_exact_text'] = True

        positives = int(sql(f'SET dugres.enabled=off; SELECT count(*) FROM {heap} WHERE id<=100000 AND b>0'))
        assert int(sql(f'SELECT sum(b) FROM {heap} WHERE id<=100000 AND b>0')) > 9223372036854775807
        compare('sum_above_int64', f'SELECT sum(b),avg(b) FROM {column} WHERE id<=100000 AND b>0',
                f'SELECT sum(b),avg(b) FROM {heap} WHERE id<=100000 AND b>0', positives)
        compare('empty', f'SELECT {select_list} FROM {column} WHERE id<0',
                f'SELECT {select_list} FROM {heap} WHERE id<0', 0)
        checks['exact_large_integer_sum_and_empty_aggregate_identities'] = True

        sql(f'CREATE TABLE {nulls}(b bigint) USING colstore; CREATE TABLE {null_heap}(LIKE {nulls}) USING heap; '
            f'CREATE TABLE {prefix}(b bigint) USING colstore; CREATE TABLE {prefix_heap}(LIKE {prefix}) USING heap')
        fixture = work / 'nulls.tsv'
        fixture.write_text('\\N\n' * 65539)
        for table in (nulls, null_heap):
            copy_fixture(table, fixture)
        compare('all_null_batches', f'SELECT count(*),count(b),sum(b),avg(b),min(b),max(b) FROM {nulls}',
                f'SELECT count(*),count(b),sum(b),avg(b),min(b),max(b) FROM {null_heap}', 65539)
        fixture = work / 'prefix.tsv'
        with fixture.open('w') as stream:
            stream.write('\\N\n' * 32768)
            stream.write('1\n-1\n' * 16384)
            stream.write('2\n\\N\n-1\n')
        for table in (prefix, prefix_heap):
            copy_fixture(table, fixture)
        compare('null_then_zero_sum_partials', f'SELECT avg(b),sum(b),count(b),avg(b) FROM {prefix}',
                f'SELECT avg(b),sum(b),count(b),avg(b) FROM {prefix_heap}', 65539)
        checks['null_prefix_zero_partial_sum_and_nonterminating_average_are_exact'] = True

        captured, reference = 'de_stream_average_' + token, 'de_stream_average_heap_' + token
        tables += [captured, reference]
        sql(f'SET dugres.enabled=off; CREATE TEMP TABLE {reference} AS SELECT avg(s) s,avg(i) i,avg(b) b FROM {heap} WHERE id<=100000')
        before = int(sql("SELECT (dugres_status()->>'backend_engine_queries_completed')::bigint"))
        sql(f'SET dugres.enabled=on; CREATE TEMP TABLE {captured} AS SELECT avg(s) s,avg(i) i,avg(b) b FROM {column} WHERE id<=100000')
        after = int(sql("SELECT (dugres_status()->>'backend_engine_queries_completed')::bigint"))
        assert after - before >= 4, (before, after)
        wire = "SELECT json_build_array(encode(numeric_send(s),'hex'),encode(numeric_send(i),'hex'),encode(numeric_send(b),'hex')) FROM "
        assert sql(wire + captured) == sql(wire + reference)
        checks['actual_offloaded_ctas_average_results_match_numeric_wire_representation'] = True
        report['ctas_engine_requests'] = after - before

        sql(f'CREATE TABLE {wide}(' + ','.join(f'c{i} bigint' for i in range(64)) + ') USING colstore; '
            f'CREATE TABLE {wide_heap}(LIKE {wide}) USING heap')
        fixture = work / 'wide.tsv'
        with fixture.open('w') as stream:
            for row in range(8193):
                stream.write('\t'.join(str((row + col) % 2001 - 1000) for col in range(64)) + '\n')
        for table in (wide, wide_heap):
            copy_fixture(table, fixture)
        wide_select = ','.join(f'avg(c{i})' for i in range(64))
        compare('64_average_value_cap', f'SELECT {wide_select} FROM {wide}', f'SELECT {wide_select} FROM {wide_heap}', 8193, 5)
        checks['64_average_hidden_counts_and_source_value_cap'] = True

        prepared = 'de_stream_prepared_' + token
        query = f'SELECT count(*),sum(b),avg(b) FROM {column} WHERE id<=100000'
        expected = sql(f'SET dugres.enabled=off; SELECT count(*),sum(b),avg(b) FROM {heap} WHERE id<=100000')
        sql(f'SET dugres.enabled=on; PREPARE {prepared} AS {query}')
        assert sql('EXECUTE ' + prepared) == expected
        assert sql('EXECUTE ' + prepared) == expected
        plan = json.loads(sql('EXPLAIN (ANALYZE,TIMING OFF,FORMAT JSON) EXECUTE ' + prepared))[0]['Plan']
        assert custom(plan)['DUGRES Input Rows'] == 100000
        sql('DEALLOCATE ' + prepared)
        checks['prepared_reexecution_restarts_stream_and_returns_complete_results'] = True

        snapshot_worker = Session()
        try:
            sql('SET dugres.enabled=on; SET jit=off; SET max_parallel_workers_per_gather=0; '
                'SET enable_indexscan=off; SET enable_indexonlyscan=off; SET enable_bitmapscan=off; '
                'SET dugres.timeout_ms=30000', snapshot_worker)
            original = sql(f'SELECT b FROM {column} WHERE id=90000', observer)
            with RealEngineRelay(work / 'snapshot.sock', settings['socket'], 'snapshot') as relay:
                sql('SET dugres.socket_path=' + literal(relay.path), snapshot_worker)
                marker = snapshot_worker.send(query + ';')
                assert relay.second_request.wait(10), 'No later streaming batch reached the real snapshot barrier'
                try:
                    sql(f'BEGIN; UPDATE {column} SET b=777 WHERE id=90000; '
                        f'INSERT INTO {column} VALUES(100000,1,1,123,-1); COMMIT', observer)
                    relay.release.set()
                    assert snapshot_worker.finish(marker, timeout=30) == expected, 'Streaming batches changed the query snapshot'
                finally:
                    relay.release.set()
                    sql(f'ROLLBACK; UPDATE {column} SET b={original} WHERE id=90000; '
                        f'DELETE FROM {column} WHERE id=100000 AND g=-1', observer)
                report['concurrent_snapshot'] = {'committed_update_after_batch_one': True,
                    'committed_insert_after_batch_one': True, 'result_matches_original_snapshot': True,
                    'input_rows': sum(request['rows'] for request in relay.requests),
                    'input_batches': len(relay.requests), 'forwarded_responses': relay.forwarded_responses}
                assert report['concurrent_snapshot']['input_rows'] == 100000
            checks['all_batches_keep_original_mvcc_snapshot_across_committed_writes'] = True
        finally:
            snapshot_worker.close()

        for mode, sqlstate in [('close', '08006'), ('cancel', '57014'), ('deadline', '57014')]:
            worker = Session()
            try:
                sql('SET dugres.enabled=on; SET jit=off; SET max_parallel_workers_per_gather=0; '
                    'SET enable_indexscan=off; SET enable_indexonlyscan=off; SET enable_bitmapscan=off; '
                    'SET dugres.timeout_ms=30000', worker)
                assert sql(query, worker) == expected
                pid = int(sql('SELECT pg_backend_pid()', worker))
                before_descriptors = descriptors(pid)
                budget = 2000 if mode == 'deadline' else 30000
                with RealEngineRelay(work / (mode + '.sock'), settings['socket'], mode) as relay:
                    sql('SET dugres.socket_path=' + literal(relay.path) + f'; SET dugres.timeout_ms={budget}', worker)
                    started = time.monotonic()
                    marker = worker.send('\\set VERBOSITY sqlstate\n\\set ON_ERROR_STOP off\n' + query +
                        ";\n\\set ON_ERROR_STOP on\nSELECT 'stream-backend-usable';")
                    if mode == 'cancel':
                        assert relay.second_request.wait(10), 'No second streamed request arrived'
                        assert sql(f'SELECT pg_cancel_backend({pid})', observer) == 't'
                    output = worker.finish(marker, timeout=12)
                    elapsed = time.monotonic() - started
                    assert output == 'stream-backend-usable', ('Partial aggregate escaped', mode, output)
                    errors = read_errors(worker)
                    assert sqlstate in errors, (mode, errors)
                    assert len(relay.requests) >= 2 and relay.forwarded_responses >= 1, (mode, relay.requests, relay.errors)
                    if mode == 'deadline':
                        assert 1.6 <= elapsed < 6, elapsed
                    interrupted = {'mode': mode, 'sqlstate': sqlstate,
                        'elapsed_seconds': round(elapsed, 3), 'timeout_ms': budget,
                        'requests': relay.requests.copy(), 'real_responses': relay.real_responses,
                        'forwarded_responses': relay.forwarded_responses, 'partial_result_emitted': False,
                        'backend_fd_targets_before': before_descriptors}
                    report['interrupted_queries'].append(interrupted)
                sql('SET dugres.socket_path=' + literal(settings['socket']) + '; SET dugres.timeout_ms=30000', worker)
                assert sql(query, worker) == expected
                after_descriptors = descriptors(pid)
                interrupted['backend_fd_targets_after'] = after_descriptors
                before_sockets = sorted(value for value in before_descriptors.values() if value.startswith('socket:['))
                after_sockets = sorted(value for value in after_descriptors.values() if value.startswith('socket:['))
                assert after_sockets == before_sockets, ('Interrupted stream retained a socket', mode, before_sockets, after_sockets)
            finally:
                worker.close()
        checks['after_partial_disconnect_and_cancellation_emit_no_partial_result_and_backend_recovers'] = True
        checks['one_deadline_covers_scan_and_all_actual_engine_batches'] = True
        checks['interrupted_streams_close_backend_socket_descriptors'] = True
        assert hashlib.sha256(library.read_bytes()).hexdigest() == report['extension_sha256']
        report['planner_source_sha256'] = hashlib.sha256((project / 'src/pvbridge/planner.c').read_bytes()).hexdigest()
        report['status'] = 'passed'
        print('PASS: real multi-batch global aggregates, exact integer AVG, old NULL identities, value caps and interrupted-stream recovery')
    except Exception as error:
        report['error'] = type(error).__name__ + ': ' + str(error)
        report['traceback'] = traceback.format_exc()
        raise
    finally:
        cleanup_errors = []
        try:
            sql('ROLLBACK; SET dugres.enabled=off; DROP TABLE IF EXISTS ' + ','.join(tables))
        except Exception as error:
            cleanup_errors.append(str(error))
        session.close()
        observer.close()
        temporary.cleanup()
        if cleanup_errors:
            report.update(status='failed', cleanup_errors=cleanup_errors)
        (reports / 'streaming-aggregates-test.json').write_text(json.dumps(report, indent=2) + '\n')
        if cleanup_errors and 'error' not in report:
            raise RuntimeError('Streaming aggregate fixture cleanup failed')


if __name__ == '__main__':
    main()
