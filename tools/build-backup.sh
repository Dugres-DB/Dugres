#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
set -euo pipefail
project=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
work=${DUGRES_BACKUP_BUILD_ROOT:-/dev/shm/dugres-backup-build}
sources=${DUGRES_DEPENDENCIES_ROOT:-/workspace/dependencies}
prefix=${DUGRES_BACKUP_PREFIX:-/workspace/scratch/dugres-backup}
pg_prefix=${DUGRES_PG_PREFIX:-/workspace/scratch/dugres-package/artifacts/opt/pg}
native_prefix=${DUGRES_VELOX_NATIVE_PREFIX:-/dev/shm/dugres-velox-native/usr}
reports=${DUGRES_COMPONENT_REPORT_ROOT:-$project/reports/components}
mkdir -p "$work/source" "$work/tools" "$work/pkgconfig" "$reports"
python3 - "$project" "$sources" "$work" "$pg_prefix" "$native_prefix" <<'PY'
import hashlib,json,shutil,subprocess,sys,tarfile,urllib.request,zipfile
from pathlib import Path
project,sources,work,pg,native=map(Path,sys.argv[1:])
sys.path.insert(0,str(project/'tools/dependencies'))
from export_build_sources import export_source
locked={x['name']:x for x in json.loads((project/'tools/dependencies/sources.lock.json').read_text())['sources']}
evidence=[]
for name in ('libxml2','pgbackrest'):
    acquired=sources/name
    if not (acquired/'.git').exists():
        acquired=work/'acquired'/name
        if not acquired.exists():
            prior=json.loads((sources/(name+'.source.json')).read_text());archive=Path(prior['archive_path'])
            if hashlib.sha256(archive.read_bytes()).hexdigest()!=prior['archive_sha256']:
                raise SystemExit(name+': source archive checksum mismatch')
            acquired.parent.mkdir(parents=True,exist_ok=True)
            with tarfile.open(archive,'r:gz') as stream:stream.extractall(acquired.parent,filter='data')
    evidence.append(export_source(name,acquired,work/'source'/name,
                                  project/'tools/dependencies/sources.lock.json'))
(work/'sources.json').write_text(json.dumps(evidence,indent=2)+'\n')
tool=json.loads((project/'tools/dependencies/backup-build.lock.json').read_text())['meson']
wheel=work/'tools'/tool['filename']
if not wheel.exists():
    with urllib.request.urlopen(tool['url']) as response,wheel.open('wb') as out:shutil.copyfileobj(response,out)
if hashlib.sha256(wheel.read_bytes()).hexdigest()!=tool['sha256']:raise SystemExit('Meson checksum mismatch')
with zipfile.ZipFile(wheel) as archive:archive.extractall(work/'tools/meson')
# Relocate only copies of development pkg-config files; installed files stay intact.
for name,root in [('libpq',pg),('liblz4',native)]:
    directory='lib/pkgconfig' if name=='libpq' else 'lib/x86_64-linux-gnu/pkgconfig'
    text=(root/directory/(name+'.pc')).read_text()
    text='\n'.join('prefix='+str(root) if line.startswith('prefix=') else line for line in text.splitlines())+'\n'
    (work/'pkgconfig'/(name+'.pc')).write_text(text)
PY
export PATH="$pg_prefix/bin:$PATH"
export LD_LIBRARY_PATH="$pg_prefix/lib:$native_prefix/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
cmake -S "$work/source/libxml2" -B "$work/xml-build" -G Ninja \
  -DCMAKE_BUILD_TYPE=Release -DCMAKE_C_FLAGS_RELEASE=-O1 -DCMAKE_INSTALL_PREFIX="$prefix" \
  -DBUILD_SHARED_LIBS=OFF -DLIBXML2_WITH_TESTS=OFF -DLIBXML2_WITH_PROGRAMS=OFF \
  -DLIBXML2_WITH_PYTHON=OFF -DLIBXML2_WITH_ICU=OFF -DLIBXML2_WITH_READLINE=OFF \
  -DLIBXML2_WITH_ZLIB=OFF >"$reports/backup-xml-configure.log" 2>&1
cmake --build "$work/xml-build" --parallel 1 >"$reports/backup-xml-build.log" 2>&1
cmake --install "$work/xml-build" >"$reports/backup-xml-install.log" 2>&1
export PKG_CONFIG_PATH="$work/pkgconfig:$prefix/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
export PYTHONPATH="$work/tools/meson${PYTHONPATH:+:$PYTHONPATH}"
meson_setup=()
if [[ -f "$work/backup-build/meson-private/coredata.dat" ]]; then meson_setup+=(--reconfigure); fi
python3 -m mesonbuild.mesonmain setup "$work/backup-build" "$work/source/pgbackrest" \
  "${meson_setup[@]}" \
  --prefix "$prefix" --buildtype release -Doptimization=1 -Dlibssh2=disabled -Dlibsystemd=disabled \
  "-Dc_args=-I$native_prefix/include" "-Dc_link_args=-L$native_prefix/lib/x86_64-linux-gnu" \
  >"$reports/backup-configure.log" 2>&1
python3 -m mesonbuild.mesonmain compile -C "$work/backup-build" -j1 >"$reports/backup-build.log" 2>&1
python3 -m mesonbuild.mesonmain install -C "$work/backup-build" >"$reports/backup-install.log" 2>&1
python3 - "$project" "$work" "$prefix" "$reports" <<'PY'
from pathlib import Path
from datetime import datetime,timezone
import hashlib,json,subprocess,sys
project,work,prefix,reports=map(Path,sys.argv[1:]);binary=prefix/'bin/pgbackrest'
binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest()
previous_test=reports/'backup-test.json'
verified=False
if previous_test.exists():
    previous=json.loads(previous_test.read_text())
    verified=previous.get('status')=='passed' and previous.get('binary_sha256')==binary_sha256
report={'recorded_at':datetime.now(timezone.utc).isoformat(),'scope':'native development component build; not a Docker release',
        'source_built_components':['pgBackRest','libxml2'],'sources':json.loads((work/'sources.json').read_text()),
        'build_tools':json.loads((project/'tools/dependencies/backup-build.lock.json').read_text()),
        'binary':str(binary),'sha256':binary_sha256,
        'version_output':subprocess.check_output([str(binary),'version'],text=True).strip(),
        'backup_restore_verified':verified}
(reports/'backup-build.json').write_text(json.dumps(report,indent=2)+'\n')
print(report['version_output'])
PY
