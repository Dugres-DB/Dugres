#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
set -euo pipefail
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo_dir=$(cd -- "$script_dir/../.." && pwd)
command=${1:-build}
case "$command" in prepare|configure|build) ;; *) echo "Usage: $0 [prepare|configure|build]" >&2; exit 2 ;; esac
checkout=${DUGRES_VELOX_CHECKOUT:-/workspace/dependencies/velox}
work_dir=${DUGRES_VELOX_WORK_DIR:-$repo_dir/build/velox-engine}
staged_source=$work_dir/source
build_dir=${DUGRES_VELOX_BUILD_DIR:-$work_dir/build}
project_source=${DUGRES_VELOX_PROJECT_SOURCE:-$repo_dir}
profile=${DUGRES_VELOX_PROFILE:-core}
case "$profile" in core|dwio) ;; *) echo "DUGRES_VELOX_PROFILE must be core or dwio" >&2; exit 2 ;; esac
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0
python3 - "$script_dir" "$checkout" "$staged_source" <<'PY'
import hashlib, json, pathlib, subprocess, sys
recipes, checkout, stage = map(pathlib.Path, sys.argv[1:])
lock = json.loads((recipes / 'velox-build.lock.json').read_text())
commit = lock['velox']['commit']
actual = subprocess.check_output(['git', '-C', str(checkout), 'rev-parse', 'HEAD'], text=True).strip()
if actual != commit:
    raise SystemExit(f'Velox checkout must be locked commit {commit}; found {actual}')
patches = []
for entry in lock['patches']:
    patch = recipes / entry['path']
    if hashlib.sha256(patch.read_bytes()).hexdigest() != entry['sha256']:
        raise SystemExit(f'Patch checksum mismatch: {patch}')
    patches.append(patch)
evidence = {'commit': commit, 'patches': lock['patches']}
marker = stage / '.dugres-build-source.json'
if stage.exists():
    if not marker.is_file() or json.loads(marker.read_text()) != evidence:
        raise SystemExit(f'Refusing to overwrite unmatched staged source: {stage}')
else:
    stage.mkdir(parents=True)
    archive = subprocess.Popen(['git', '-C', str(checkout), 'archive', '--format=tar', commit], stdout=subprocess.PIPE)
    subprocess.run(['tar', '-xf', '-', '-C', str(stage)], stdin=archive.stdout, check=True)
    archive.stdout.close()
    if archive.wait():
        raise SystemExit('git archive failed')
    for patch in patches:
        subprocess.run(['git', '-C', str(stage), 'apply', '--check', '--whitespace=nowarn', str(patch)], check=True)
        subprocess.run(['git', '-C', str(stage), 'apply', '--whitespace=nowarn', str(patch)], check=True)
    marker.write_text(json.dumps(evidence, indent=2) + '\n')
print(f'DUGRES_VELOX_SOURCE_ROOT={stage}')
PY
if [[ $command == prepare ]]; then exit 0; fi
args=(-S "$project_source" -B "$build_dir" -G Ninja -C "$script_dir/velox.cmake"
  "-DDUGRES_VELOX_SOURCE_ROOT=$staged_source" -DDUGRES_WITH_VELOX=ON
  -DCMAKE_EXPORT_COMPILE_COMMANDS=ON)
if [[ -n ${CMAKE_PREFIX_PATH:-} ]]; then args+=("-DCMAKE_PREFIX_PATH=$CMAKE_PREFIX_PATH"); fi
if [[ -n ${DUGRES_ARROW_ROOT:-} ]]; then args+=("-DDUGRES_ARROW_ROOT=$DUGRES_ARROW_ROOT"); fi
if [[ -n ${DUGRES_ARROW_SOURCE_ROOT:-} ]]; then args+=("-DDUGRES_ARROW_SOURCE_ROOT=$DUGRES_ARROW_SOURCE_ROOT"); fi
if [[ $profile == core ]]; then
  args+=(-DVELOX_ENABLE_HIVE_CONNECTOR=OFF -DVELOX_ENABLE_PARQUET=OFF -DVELOX_ENABLE_ARROW=OFF)
else
  args+=(-DVELOX_ENABLE_HIVE_CONNECTOR=ON -DVELOX_ENABLE_PARQUET=ON -DVELOX_ENABLE_ARROW=ON)
fi
cmake "${args[@]}"
if [[ $command == build ]]; then
  mkdir -p "$work_dir/tmp"
  export TMPDIR="$work_dir/tmp"
  cmake --build "$build_dir" --target "${DUGRES_VELOX_TARGET:-velox}" --parallel "${DUGRES_BUILD_JOBS:-1}"
fi
