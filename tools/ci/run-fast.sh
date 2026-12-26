#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
set -euo pipefail
project=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
report=${DUGRES_FAST_REPORTS:-$project/reports/fast}
mkdir -p "$report"
cd "$project"
for program in python3 git cc cmake ninja tar readelf go rg; do
  command -v "$program" >/dev/null
done
python3 --version >"$report/toolchain.txt"
go version >>"$report/toolchain.txt"
cmake --version >>"$report/toolchain.txt"
python3 - <<'PY' | tee "$report/syntax.txt"
import ast
from pathlib import Path
count = 0
for folder in ('src', 'test', 'tools'):
    for path in Path(folder).rglob('*.py'):
        if '__pycache__' not in path.parts:
            ast.parse(path.read_text(), filename=str(path))
            count += 1
print(f'PASS: parsed {count} Python source files')
PY
while IFS= read -r -d '' script; do bash -n "$script"; done < <(rg --files --null tools test -g '*.sh')
python3 tools/ci/check_image_tags.py | tee "$report/image-reference.txt"
python3 tools/ci/check_active_docs.py | tee "$report/active-docs.txt"
python3 -m unittest discover -s tools/ci -p 'test_*.py' -v >"$report/ci-unit-tests.txt" 2>&1
PYTHONPATH="$project" python3 -m unittest discover -s test/clients -v >"$report/client-unit-tests.txt" 2>&1
printf 'PASS: fast syntax, policy/provenance tests and client unit checks; native/image acceptance remains separate\n' \
  | tee "$report/result.txt"
