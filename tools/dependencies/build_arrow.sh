#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
set -euo pipefail
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo_dir=$(cd -- "$script_dir/../.." && pwd)
command=${1:-build}
case "$command" in verify|configure|build) ;; *) echo "Usage: $0 [verify|configure|build]" >&2; exit 2 ;; esac
checkout=${DUGRES_ARROW_CHECKOUT:-/workspace/dependencies/arrow}
work=${DUGRES_ARROW_WORK_DIR:-$repo_dir/build/arrow-source}
prefix=${DUGRES_ARROW_PREFIX:-/opt/arrow}
reports=${DUGRES_COMPONENT_REPORT_ROOT:-$repo_dir/reports/components}
mkdir -p "$work" "$reports"
python3 - "$script_dir" "$checkout" "$reports" <<'PY'
from pathlib import Path
import hashlib,json,os,stat,subprocess,sys
recipes,source,reports=map(Path,sys.argv[1:])
sys.path.insert(0,str(recipes))
from resolve_sources import anonymous_environment
entry=next(x for x in json.loads((recipes/'sources.lock.json').read_text())['sources'] if x['name']=='arrow')
command=['git','-c','credential.helper=','-c','http.extraHeader=','-C',str(source)]
def git(*args):return subprocess.check_output(command+list(args),env=anonymous_environment(),text=True).strip()
if git('rev-parse','HEAD')!=entry['commit'] or git('remote','get-url','origin')!=entry['url']:
    raise SystemExit('Arrow source identity does not match the immutable lock')
if git('status','--porcelain','--untracked-files=no','--ignore-submodules=all'):
    raise SystemExit('Arrow tracked source differs from its immutable commit')
if subprocess.run(command+['config','--bool','--get','core.sparseCheckout'],env=anonymous_environment(),text=True,capture_output=True).stdout.strip()=='true':
    raise SystemExit('Arrow source must contain its complete root worktree')
files=subprocess.check_output(command+['ls-files','--stage','-z'],env=anonymous_environment()).split(b'\0')
verified=0
for record in files:
    if not record:continue
    metadata,name=record.split(b'\t',1);mode,expected,stage=metadata.split();path=source/os.fsdecode(name)
    if stage!=b'0':raise SystemExit('Arrow index has an unresolved source entry')
    if mode==b'160000':continue  # Report the two upstream test datasets independently below.
    if mode==b'120000':
        if not path.is_symlink():raise SystemExit('Arrow tracked source symlink is missing')
        body=os.fsencode(os.readlink(path))
    elif mode in (b'100644',b'100755'):
        if path.is_symlink() or not path.is_file():raise SystemExit('Arrow root source file is missing')
        if bool(path.stat().st_mode&stat.S_IXUSR)!=(mode==b'100755'):
            raise SystemExit('Arrow tracked source mode differs from its Git index')
        body=path.read_bytes()
    else:raise SystemExit('Unsupported Arrow tracked source mode')
    if hashlib.sha1(f'blob {len(body)}\0'.encode()+body).hexdigest().encode()!=expected:
        raise SystemExit('Arrow tracked source bytes differ from their Git index')
    verified+=1
submodules=subprocess.check_output(command+['submodule','status','--recursive'],env=anonymous_environment(),text=True).splitlines()
evidence={'source':{key:entry[key] for key in ('name','url','commit')},'root_source_verified':True,'source_build_completed':False,
          'tracked_source_files_verified':verified,'source_files_match_index':True,
          'submodules_complete':not any(line[:1] in ('-','+','U') for line in submodules),
          'submodule_status':submodules,
          'notes':'The Arrow test dataset submodules are not needed by this profile with upstream tests disabled. Their acquisition status is retained independently. Source verification alone does not establish a completed build. The build action compiles real Arrow, IPC, Parquet, Flight, and Flight SQL sources.'}
(reports/'arrow-source-build.json').write_text(json.dumps(evidence,indent=2)+'\n')
print('Verified Apache Arrow source '+entry['commit'])
PY
if [[ $command == verify ]]; then exit 0; fi
# A shared system protobuf/gRPC ABI is used by both Arrow and DUGRES. Do not
# build a second private protobuf implementation into the same worker process.
native_args=()
if [[ -n ${CMAKE_PREFIX_PATH:-} ]]; then native_args+=("-DCMAKE_PREFIX_PATH=$CMAKE_PREFIX_PATH"); fi
cmake -S "$checkout/cpp" -B "$work/build" -G Ninja "${native_args[@]}" \
  -DCMAKE_BUILD_TYPE=Release -DCMAKE_CXX_FLAGS_RELEASE='-O1 -DNDEBUG -g0' \
  -DCMAKE_C_FLAGS_RELEASE='-O1 -DNDEBUG -g0' -DCMAKE_INSTALL_PREFIX="$prefix" \
  -DCMAKE_INSTALL_LIBDIR=lib -DCMAKE_INSTALL_RPATH='$ORIGIN' \
  -DARROW_DEPENDENCY_SOURCE=SYSTEM -DARROW_DEPENDENCY_USE_SHARED=ON \
  -DProtobuf_SOURCE=SYSTEM -DgRPC_SOURCE=SYSTEM \
  -Dabsl_SOURCE=SYSTEM -Dre2_SOURCE=SYSTEM -DARROW_PROTOBUF_USE_SHARED=ON -DARROW_GRPC_USE_SHARED=ON \
  -DARROW_BUILD_SHARED=ON -DARROW_BUILD_STATIC=OFF -DARROW_BUILD_TESTS=OFF \
  -DARROW_BUILD_BENCHMARKS=OFF -DARROW_BUILD_EXAMPLES=OFF -DARROW_BUILD_INTEGRATION=OFF \
  -DARROW_IPC=ON -DARROW_PARQUET=ON -DARROW_FLIGHT=ON -DARROW_FLIGHT_SQL=ON \
  -DARROW_COMPUTE=OFF -DARROW_CSV=OFF -DARROW_JSON=OFF -DARROW_DATASET=OFF \
  -DARROW_FILESYSTEM=ON -DARROW_S3=OFF -DARROW_GCS=OFF -DARROW_AZURE=OFF \
  -DARROW_JEMALLOC=OFF -DARROW_MIMALLOC=OFF \
  -DARROW_WITH_UTF8PROC=OFF \
  -DARROW_WITH_LZ4=ON -DARROW_WITH_SNAPPY=ON -DARROW_WITH_ZLIB=ON -DARROW_WITH_ZSTD=ON \
  -DARROW_WITH_BROTLI=OFF -DARROW_WITH_BZ2=OFF \
  >"$reports/arrow-source-configure.log" 2>&1
if [[ $command == configure ]]; then exit 0; fi
cmake --build "$work/build" --parallel "${DUGRES_BUILD_JOBS:-1}" >"$reports/arrow-source-compile.log" 2>&1
cmake --install "$work/build" >"$reports/arrow-source-install.log" 2>&1
python3 - "$prefix" "$reports" <<'PY'
from datetime import datetime,timezone
from pathlib import Path
import hashlib,json,sys
prefix,reports=map(Path,sys.argv[1:]);path=reports/'arrow-source-build.json'
evidence=json.loads(path.read_text());outputs=[]
for name in ('arrow','parquet','arrow_flight','arrow_flight_sql'):
    library=prefix/'lib'/('lib'+name+'.so')
    if not library.is_file():raise SystemExit('Missing installed Arrow library: '+str(library))
    resolved=library.resolve()
    outputs.append({'name':name,'path':str(resolved),'sha256':hashlib.sha256(resolved.read_bytes()).hexdigest()})
evidence.update(source_build_completed=True,recorded_at=datetime.now(timezone.utc).isoformat(),
                outputs=outputs,runtime_tests_verified=False,license_audit_complete=False)
path.write_text(json.dumps(evidence,indent=2)+'\n')
print('Built Apache Arrow IPC, Parquet, Flight, and Flight SQL from locked sources')
PY
