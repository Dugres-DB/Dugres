#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
set -euo pipefail
project=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
pg_prefix=${DUGRES_PG_PREFIX:-/workspace/scratch/dugres-package/artifacts/opt/pg}
build=${DUGRES_ECPG_BUILD_ROOT:-/workspace/scratch/dugres-ecpg}
reports=${DUGRES_COMPONENT_REPORT_ROOT:-$project/reports/components}
mkdir -p "$build" "$reports"
[[ -x "$pg_prefix/bin/ecpg" ]] || { echo 'The actual PostgreSQL ECPG preprocessor is missing' >&2; exit 1; }
export LD_LIBRARY_PATH="$pg_prefix/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
"$pg_prefix/bin/ecpg" -I "$pg_prefix/include" \
  -o "$build/embedded_sql.c" "$project/examples/embedded_sql.pgc" \
  >"$reports/ecpg-preprocess.log" 2>&1
"${CC:-cc}" -std=c11 -O1 -Wall -Wextra -Werror -I "$pg_prefix/include" \
  "$build/embedded_sql.c" -L "$pg_prefix/lib" -Wl,-rpath,"$pg_prefix/lib" \
  -lecpg -o "$build/embedded_sql" >"$reports/ecpg-compile.log" 2>&1
python3 - "$project" "$pg_prefix" "$build" "$reports" <<'PY'
from datetime import datetime, timezone
from pathlib import Path
import hashlib, json, subprocess, sys
project, pg, build, reports = map(Path, sys.argv[1:])
def digest(path): return hashlib.sha256(path.read_bytes()).hexdigest()
version = subprocess.check_output([str(pg/'bin/ecpg'), '--version'], text=True).strip()
report = {
    'recorded_at': datetime.now(timezone.utc).isoformat(),
    'scope': 'native ECPG preprocess, C compilation and libecpg linking; runtime acceptance is separate',
    'preprocessor': str(pg/'bin/ecpg'), 'preprocessor_sha256': digest(pg/'bin/ecpg'),
    'preprocessor_version': version, 'postgresql_prefix': str(pg),
    'postgresql_provenance': 'Existing source-built PostgreSQL 18 installation; this helper does not rebuild PostgreSQL',
    'source': 'examples/embedded_sql.pgc', 'source_sha256': digest(project/'examples/embedded_sql.pgc'),
    'generated_c_sha256': digest(build/'embedded_sql.c'),
    'binary': str(build/'embedded_sql'), 'binary_sha256': digest(build/'embedded_sql'),
    'compiler': subprocess.check_output([__import__('os').environ.get('CC','cc'),'--version'],text=True).splitlines()[0],
    'preprocessing_passed': True, 'compilation_linking_passed': True,
    'runtime_verified': False,
}
(reports/'ecpg-build.json').write_text(json.dumps(report, indent=2)+'\n')
print('PASS: real ECPG preprocessing, C compilation, and libecpg linking')
PY
