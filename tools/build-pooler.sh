#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
set -euo pipefail
project_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
mode=${1:-all}
case "$mode" in build|test|all) ;; *) echo 'Usage: tools/build-pooler.sh [build|test|all]' >&2; exit 2 ;; esac
source_root=${DUGRES_DEPENDENCIES_ROOT:-/workspace/dependencies}
build_root=${DUGRES_POOLER_BUILD_ROOT:-/dev/shm/dugres-pooler-build}
prefix=${DUGRES_POOLER_PREFIX:-/workspace/scratch/dugres-pooler}
reports=${DUGRES_COMPONENT_REPORT_ROOT:-$project_root/reports/components}
python=${DUGRES_CLIENT_PYTHON:-/workspace/scratch/dugres-client-venv/bin/python}
pg_prefix=${DUGRES_PG_PREFIX:-/workspace/scratch/dugres-package/artifacts/opt/pg}
autotools=${DUGRES_POOLER_AUTOTOOLS:-pinned}
case "$autotools" in pinned|system) ;; *) echo "DUGRES_POOLER_AUTOTOOLS must be pinned or system" >&2; exit 2 ;; esac
mkdir -p "$build_root" "$reports"
build_root=$(cd "$build_root" && pwd)
reports=$(cd "$reports" && pwd)

if [[ "$mode" != test ]]; then
  python3 - "$project_root" "$source_root" "$build_root" "$autotools" <<'PY'
import hashlib, json, shutil, subprocess, sys, urllib.request
from pathlib import Path
project, sources, build = map(Path, sys.argv[1:4])
tool_mode = sys.argv[4]
sys.path.insert(0, str(project / 'tools/dependencies'))
from export_build_sources import export_source
provenance = [export_source(name, sources / name, build / name,
                           project / 'tools/dependencies/sources.lock.json')
              for name in ('libevent', 'c-ares', 'pgbouncer')]
(build / 'sources.json').write_text(json.dumps(provenance, indent=2) + '\n')
if tool_mode == 'system':
    evidence = []
    for name in ('autoconf', 'autoheader', 'aclocal', 'automake', 'm4'):
        executable = shutil.which(name)
        if not executable:
            raise SystemExit('Missing declared system build tool: ' + name)
        version = subprocess.check_output([executable, '--version'], text=True).splitlines()[0]
        evidence.append({'name': name, 'path': executable, 'version': version,
                         'sha256': hashlib.sha256(Path(executable).read_bytes()).hexdigest(),
                         'provenance': 'image toolchain OS package; repository snapshot not yet locked'})
    (build / 'build-tools.json').write_text(json.dumps(evidence, indent=2) + '\n')
    raise SystemExit(0)

# Build-only tools, extracted into a user-owned prefix; no package-manager or
# system configuration writes. Exact Debian archive hashes are fixed here.
packages = [
 ('autoconf', '2.72-3.1', 'pool/main/a/autoconf/autoconf_2.72-3.1_all.deb', '0de76b647b0afb6c7934999aaefeb463656c147672464a367df1019969e77af3'),
 ('automake', '1:1.17-4', 'pool/main/a/automake-1.17/automake_1.17-4_all.deb', '8d4b172d4ff8070789c54b48a95585b53e4c65faeb07a2ae52da16cb364df635'),
 ('autotools-dev', '20240727.1', 'pool/main/a/autotools-dev/autotools-dev_20240727.1_all.deb', 'd07d476c1fcd713ed04695f25ac290c3ae2317e6fd974ad6b2168e3be1c795c3'),
 ('libtool', '2.5.4-4', 'pool/main/libt/libtool/libtool_2.5.4-4_all.deb', 'be5361a8c1fce2758c3e19608bf97393d5f3afdb7e926aeb83e2818355bd885f')]
downloads = build / 'downloads'; downloads.mkdir(exist_ok=True)
tools = build / 'tools'; tools.mkdir(exist_ok=True)
for name, version, filename, checksum in packages:
    archive = downloads / Path(filename).name
    if not archive.exists():
        with urllib.request.urlopen('https://deb.debian.org/debian/' + filename) as response, archive.open('wb') as output:
            shutil.copyfileobj(response, output)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != checksum:
        raise SystemExit(f'Build tool checksum differs: {name}')
    subprocess.run(['dpkg-deb', '-x', str(archive), str(tools)], check=True)
(build / 'build-tools.json').write_text(json.dumps([dict(name=x[0], version=x[1], filename=x[2], sha256=x[3]) for x in packages], indent=2) + '\n')
PY
  if [[ $autotools == pinned ]]; then
    export PATH="$build_root/tools/usr/bin:$PATH"
    export M4=${M4:-/dev/shm/dugres-velox-native/usr/bin/m4}
    [[ -x "$M4" ]] || { echo 'A real m4 executable is required; restore the native development prerequisites' >&2; exit 1; }
    export autom4te_perllibdir="$build_root/tools/usr/share/autoconf"
    sed "s|/usr/share/autoconf|$build_root/tools/usr/share/autoconf|g" \
      "$build_root/tools/usr/share/autoconf/autom4te.cfg" >"$build_root/autom4te.cfg"
    export AUTOM4TE_CFG="$build_root/autom4te.cfg"
    export AC_MACRODIR="$build_root/tools/usr/share/autoconf"
    export trailer_m4="$build_root/tools/usr/share/autoconf/autoconf/trailer.m4"
    export AUTOMAKE_LIBDIR="$build_root/tools/usr/share/automake-1.17"
    export automake_perllibdir="$build_root/tools/usr/share/automake-1.17"
    export PERL5LIB="$build_root/tools/usr/share/automake-1.17${PERL5LIB:+:$PERL5LIB}"
    export AUTOM4TE="$build_root/tools/usr/bin/autom4te"
    export ACLOCAL_PATH="$build_root/tools/usr/share/aclocal:/usr/share/aclocal"
    aclocal_command=(aclocal-1.17 "--automake-acdir=$build_root/tools/usr/share/aclocal-1.17"
      "--system-acdir=$build_root/tools/usr/share/aclocal")
    auxiliary_dir="$build_root/tools/usr/share/misc"
  else
    export M4=${DUGRES_POOLER_M4:-$(command -v m4)}
    unset autom4te_perllibdir AUTOM4TE_CFG AC_MACRODIR trailer_m4 AUTOMAKE_LIBDIR automake_perllibdir AUTOM4TE
    aclocal_command=(aclocal)
    auxiliary_dir=$(automake --print-libdir)
  fi
  cmake -S "$build_root/libevent" -B "$build_root/libevent-build" -G Ninja \
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_C_FLAGS_RELEASE=-O1 -DCMAKE_INSTALL_PREFIX="$prefix" \
    -DEVENT__LIBRARY_TYPE=STATIC -DEVENT__DISABLE_OPENSSL=ON -DEVENT__DISABLE_MBEDTLS=ON \
    -DEVENT__DISABLE_TESTS=ON -DEVENT__DISABLE_REGRESS=ON -DEVENT__DISABLE_SAMPLES=ON \
    -DEVENT__DISABLE_BENCHMARK=ON >"$reports/pooler-libevent-configure.log" 2>&1
  cmake --build "$build_root/libevent-build" --parallel 1 >"$reports/pooler-libevent-build.log" 2>&1
  python3 - "$prefix" <<'PY'
import shutil,sys
from pathlib import Path
p=Path(sys.argv[1]); p.parent.mkdir(parents=True,exist_ok=True)
if shutil.disk_usage(p.parent).free < 256 * 1024 * 1024:
    raise SystemExit('Pooler installation stopped at 256 MiB free-space reserve')
PY
  cmake --install "$build_root/libevent-build" >"$reports/pooler-libevent-install.log" 2>&1
  cmake -S "$build_root/c-ares" -B "$build_root/cares-build" -G Ninja \
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_C_FLAGS_RELEASE=-O1 -DCMAKE_INSTALL_PREFIX="$prefix" \
    -DCARES_STATIC=ON -DCARES_SHARED=OFF -DCARES_BUILD_TESTS=OFF -DCARES_BUILD_TOOLS=OFF \
    >"$reports/pooler-cares-configure.log" 2>&1
  cmake --build "$build_root/cares-build" --parallel 1 >"$reports/pooler-cares-build.log" 2>&1
  cmake --install "$build_root/cares-build" >"$reports/pooler-cares-install.log" 2>&1
  (
    cd "$build_root/pgbouncer"
    # PgBouncer uses autoconf but no libtool macros. Generate the actual
    # upstream configure script with the verified tools and auxiliary files.
    cp "$auxiliary_dir/config.guess" config.guess
    cp "$auxiliary_dir/config.sub" config.sub
    cp lib/mk/install-sh install-sh
    "${aclocal_command[@]}" -I lib/m4
    autoheader
    autoconf
    export PKG_CONFIG_PATH="$prefix/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
    ./configure --prefix="$prefix" --with-cares="$prefix" --with-openssl --without-systemd \
      CFLAGS=-O1 >"$reports/pooler-configure.log" 2>&1
    make -j1 pgbouncer >"$reports/pooler-build.log" 2>&1
    mkdir -p "$prefix/bin" "$prefix/share/doc/pgbouncer"
    install -m755 pgbouncer "$prefix/bin/pgbouncer"
    strip "$prefix/bin/pgbouncer"
    install -m644 COPYRIGHT "$prefix/share/doc/pgbouncer/COPYRIGHT"
  )
  python3 - "$prefix" "$build_root" "$reports" <<'PY'
from datetime import datetime,timezone
import hashlib,json,subprocess,sys
from pathlib import Path
prefix,build,reports=map(Path,sys.argv[1:]); executable=prefix/'bin/pgbouncer'
version=subprocess.check_output([str(executable),'--version'],text=True).strip()
if 'c-ares' not in version or 'OpenSSL' not in version:
    raise SystemExit('PgBouncer build is missing required actual c-ares or TLS support')
report={'recorded_at':datetime.now(timezone.utc).isoformat(),'scope':'native development integration; no release artifact',
        'sources':json.loads((build/'sources.json').read_text()),'source_built_components':['PgBouncer','libevent','c-ares'],
        'external_binary_components':['system OpenSSL'], 'build_tools':json.loads((build/'build-tools.json').read_text()),
        'version_output':version,'executable':str(executable),'sha256':hashlib.sha256(executable.read_bytes()).hexdigest(),
        'integration_verified':False}
(reports/'pooler-build.json').write_text(json.dumps(report,indent=2)+'\n')
print(version)
PY
fi
if [[ "$mode" != build ]]; then
  "$python" "$project_root/test/pooler_integration.py" --pooler-bin "$prefix/bin/pgbouncer" \
    --pg-prefix "$pg_prefix" --work-root "$build_root" --report-dir "$reports"
fi
echo "PgBouncer $mode completed; evidence: $reports"
