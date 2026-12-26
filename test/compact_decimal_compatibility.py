#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Read genuine pre-conversion compact anchors through the current decoder."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import uuid

from column_concurrency import Session
from date_storage import checksum
from decimal_storage import install_anchor


def main():
    project = Path(__file__).resolve().parents[1]
    reports = Path(os.environ.get('DUGRES_REPORT_DIR', project / 'reports'))
    reports.mkdir(parents=True, exist_ok=True)
    fixture_path = project / 'test/fixtures/legacy-compact-decimals.json'
    fixture = json.loads(fixture_path.read_text())
    library = Path(subprocess.check_output([os.environ.get('PG_CONFIG', 'pg_config'), '--pkglibdir'], text=True).strip()) / 'dugres.so'
    report = {'status': 'failed', 'scope': 'Actual older compact payloads rebound only to new envelope identities; cold/warm exact text and binary results',
        'extension_sha256': hashlib.sha256(library.read_bytes()).hexdigest(), 'fixture_sha256': hashlib.sha256(fixture_path.read_bytes()).hexdigest(),
        'producer_library_sha256': fixture['producer_library_sha256'], 'cases': []}
    session = Session()
    tables = []

    def sql(statement):
        statement = statement.rstrip()
        return session.run(statement if statement.endswith((';', '\\.')) else statement + ';')

    try:
        sql('SET dugres.enabled=off')
        settings = json.loads(sql("SELECT json_build_object('data',current_setting('data_directory'),"
            "'archive',current_setting('dugres.archive_dir'),'encoding',pg_char_to_encoding(current_setting('server_encoding')))"))
        assert Path(settings['data']).resolve().stat().st_uid == os.geteuid(), 'Use a caller-owned disposable cluster'
        assert len(fixture['segments']) == 19
        for entry in fixture['segments']:
            table = 'de_compact_legacy_' + uuid.uuid4().hex[:10]
            tables.append(table)
            assert entry['type'].startswith('numeric(') and entry['info']['rows'] == 5
            assert entry['info']['column_blocks'][1]['encoding'] in (3, 4)
            sql(f'CREATE TABLE {table}(id bigint,n ' + entry['type'] + ') USING colstore')
            sql(f'COPY {table} FROM STDIN;\n' + '\n'.join(str(i) + '\t0' for i in range(1, 6)) + '\n\\.\n')
            actual = bytearray.fromhex(sql("SELECT encode(anchor,'hex') FROM dugres_internal.segments WHERE table_oid='" + table + "'::regclass"))
            legacy = bytearray.fromhex(entry['anchor'])
            original_blocks = bytes(legacy[128:])
            legacy[96:112] = actual[96:112]
            legacy[88:92] = int(settings['encoding']).to_bytes(4, 'little')
            rebound = checksum(legacy)
            assert rebound[128:] == original_blocks
            install_anchor(table, rebound, settings)
            expression = "SELECT jsonb_agg(jsonb_build_array(id,n::text,encode(numeric_send(n),'hex')) ORDER BY id) FROM " + table
            for state in ('cold', 'warm'):
                assert json.loads(sql(expression)) == entry['expected'], (entry['type'], state)
            report['cases'].append({'type': entry['type'], 'rows': 5, 'cold_and_warm_text_wire_equal': True})
            sql(f'DROP TABLE {table}')
            tables.remove(table)
        assert hashlib.sha256(library.read_bytes()).hexdigest() == report['extension_sha256']
        report['status'] = 'passed'
        print('PASS: 19 genuine old compact decimal anchors, exact cold/warm text and wire compatibility')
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
        (reports / 'compact-decimal-compatibility-test.json').write_text(json.dumps(report, indent=2) + '\n')
        if 'cleanup_error' in report and 'error' not in report:
            raise RuntimeError('Compact decimal compatibility cleanup failed')


if __name__ == '__main__':
    main()
