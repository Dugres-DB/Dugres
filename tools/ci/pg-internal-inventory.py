#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Inventory real PostgreSQL ELF imports and unclassified C member sites."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def symbols(path, mode):
    output = subprocess.check_output(['nm', '-D', '--format=posix', mode, str(path)], text=True)
    return {line.split()[0].split('@')[0] for line in output.splitlines() if line.split()}


def main():
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pg-config', default=os.environ.get('PG_CONFIG', 'pg_config'))
    parser.add_argument('--reports', type=Path, default=root / 'reports/pg-internals')
    args = parser.parse_args()
    args.reports.mkdir(parents=True, exist_ok=True)

    def config(flag):
        return subprocess.check_output([args.pg_config, flag], text=True).strip()

    postgres = Path(config('--bindir')) / 'postgres'
    library = Path(config('--pkglibdir')) / 'dugres.so'
    imports = sorted(symbols(library, '--undefined-only') & symbols(postgres, '--defined-only'))
    sites = []
    # This lexical inventory intentionally over-includes custom/protobuf
    # members and can miss multiline/macro forms. It is not an ABI classifier.
    member = re.compile(r'\b[A-Za-z_][A-Za-z_0-9]*(?:\s*->\s*|\.)[A-Za-z_][A-Za-z_0-9]*')
    for source in sorted((root / 'src').rglob('*.c')):
        if 'generated' in source.parts:
            continue
        for number, line in enumerate(source.read_text().splitlines(), 1):
            for match in member.finditer(line):
                sites.append({'path': str(source.relative_to(root)), 'line': number, 'member': match.group()})
    report = {'recorded_at': datetime.now(timezone.utc).isoformat(),
        'scope': 'Actual PostgreSQL ELF import intersection and unclassified lexical direct-member sites; inline/macro APIs and complete ABI classification remain separate',
        'postgres_version': config('--version'), 'extension_sha256': sha(library), 'postgres_binary_sha256': sha(postgres),
        'postgres_imports': imports, 'direct_member_sites': sites, 'minor_version_matrix_verified': False,
        'inventory_source_sha256': sha(Path(__file__))}
    (args.reports / 'native-symbols.json').write_text(json.dumps(report, indent=2) + '\n')
    guard = {'status': 'failed', 'scope': 'Actual compilation of the major guard with synthetic version macros; not builds against other PostgreSQL installations', 'checks': {}}
    try:
        with tempfile.TemporaryDirectory(prefix='dugres-major-guard-') as temporary:
            directory = Path(temporary)
            header = directory / 'pg_config.h'
            source = directory / 'guard.c'
            source.write_text('#include "dugres/column_am.h"\n')
            for version in (170000, 180000, 180007, 190000):
                header.write_text('#define PG_VERSION_NUM ' + str(version) + '\n')
                result = subprocess.run([*shlex.split(os.environ.get('CC', 'cc')), '-std=c11', '-fsyntax-only',
                    '-I' + str(directory), '-I' + str(root / 'include'), str(source)], text=True, capture_output=True)
                expected = 180000 <= version < 190000
                assert (result.returncode == 0) == expected
                if not expected:
                    assert 'DUGRES column access method requires PostgreSQL 18' in result.stderr
                guard['checks'][str(version)] = {'preprocessor_accepts_major': expected, 'exit_code': result.returncode}
        guard['status'] = 'passed'
    finally:
        (args.reports / 'major-guard-test.json').write_text(json.dumps(guard, indent=2) + '\n')
    print(f'Inventoried {len(imports)} actual PostgreSQL imports and {len(sites)} unclassified member sites; major guard passed')


if __name__ == '__main__':
    main()
