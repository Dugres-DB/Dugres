#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
set -euo pipefail

project_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
mode=${1:-all}
case "$mode" in build|test|all) ;; *) echo 'Usage: tools/build-extensions.sh [build|test|all]' >&2; exit 2 ;; esac
pg_config=${PG_CONFIG:-/workspace/scratch/dugres-package/artifacts/opt/pg/bin/pg_config}
source_root=${DUGRES_DEPENDENCIES_ROOT:-/workspace/dependencies}
build_root=${DUGRES_EXTENSIONS_BUILD_ROOT:-/dev/shm/dugres-extensions-build}
report_root=${DUGRES_COMPONENT_REPORT_ROOT:-$project_root/reports/components}
jobs=${DUGRES_EXTENSIONS_JOBS:-2}
port=${DUGRES_EXTENSIONS_PORT:-55437}
modules=(pgaudit pgvector hypopg pg-cron pg-partman pgtap)
[[ -x "$pg_config" ]] || { echo "Missing PostgreSQL pg_config: $pg_config" >&2; exit 1; }
[[ "$jobs" =~ ^[1-9][0-9]*$ && "$port" =~ ^[0-9]+$ ]] || { echo 'Invalid jobs or port' >&2; exit 2; }
pg_version=$("$pg_config" --version)
[[ "$pg_version" == 'PostgreSQL 18.'* ]] || { echo "PostgreSQL 18 is required; found $pg_version" >&2; exit 1; }
pg_bindir=$("$pg_config" --bindir)
pg_libdir=$("$pg_config" --libdir)
pg_pkglibdir=$("$pg_config" --pkglibdir)
pg_sharedir=$("$pg_config" --sharedir)
[[ -f "$("$pg_config" --pgxs)" ]] || { echo 'PostgreSQL PGXS makefiles are missing' >&2; exit 1; }
export PATH="$pg_bindir:$PATH"
export LD_LIBRARY_PATH="$pg_libdir${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
unset PGPASSWORD PGSERVICE PGSERVICEFILE
mkdir -p "$build_root/sources" "$report_root"
build_root=$(cd "$build_root" && pwd)
report_root=$(cd "$report_root" && pwd)

if [[ "$mode" != test ]]; then
  for module in "${modules[@]}"; do
    if [[ ! -e "$source_root/$module/.git" && "${DUGRES_EXTENSIONS_RESTORE:-0}" == 1 ]]; then
      python3 "$project_root/tools/dependencies/fetch_sources.py" \
        --destination "$source_root" --name "$module" --restore-archives \
        --minimum-free-mib 64 --report "$build_root/restore-$module.json"
    fi
    python3 - "$project_root" "$source_root" "$build_root" "$module" <<'PY'
import json
from pathlib import Path
import subprocess
import sys
import tarfile

project, sources, build, name = map(Path, sys.argv[1:])
name = str(name)
sys.path.insert(0, str(project / "tools/dependencies"))
from resolve_sources import anonymous_environment
entries = json.loads((project / "tools/dependencies/sources.lock.json").read_text())["sources"]
entry = next(item for item in entries if item["name"] == name)
source = sources / name
environment = anonymous_environment()
command = ["git", "-c", "credential.helper=", "-c", "http.extraHeader=", "-C", str(source)]
def git(*arguments):
    return subprocess.check_output(command + list(arguments), env=environment, text=True).strip()
if git("rev-parse", "HEAD") != entry["commit"]:
    raise SystemExit(f"{name}: checkout HEAD differs from immutable source lock")
if git("remote", "get-url", "origin") != entry["url"]:
    raise SystemExit(f"{name}: checkout origin differs from immutable source lock")
if git("status", "--porcelain", "--untracked-files=no"):
    raise SystemExit(f"{name}: tracked source files differ from the locked commit")
tracked = subprocess.check_output(command + ["ls-files", "-z"], env=environment).split(b"\0")
if any(not (source / path.decode()).exists() for path in tracked if path):
    raise SystemExit(f"{name}: checkout is missing tracked source files")
destination = build / "sources" / name
marker = destination / ".dugres-source.json"
if destination.exists():
    if not marker.is_file() or json.loads(marker.read_text()).get("commit") != entry["commit"]:
        raise SystemExit(f"{name}: existing build directory has no matching source manifest")
else:
    destination.mkdir()
    process = subprocess.Popen(command + ["archive", "--format=tar", entry["commit"]],
                               env=environment, stdout=subprocess.PIPE)
    with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
        archive.extractall(destination, filter="data")
    process.stdout.close()
    if process.wait():
        raise SystemExit(f"{name}: cannot export locked source")
    marker.write_text(json.dumps({key: entry[key] for key in ("name", "url", "commit")}, indent=2) + "\n")
print(f"Verified {name} at {entry['commit']}")
PY
    make -C "$build_root/sources/$module" -j "$jobs" \
      PG_CONFIG="$pg_config" USE_PGXS=1 all 2>&1 | tee "$report_root/extensions-build-$module.log"
    make -C "$build_root/sources/$module" PG_CONFIG="$pg_config" USE_PGXS=1 install \
      2>&1 | tee -a "$report_root/extensions-build-$module.log"
  done
fi

# Validate installed outputs even in test-only mode. SQL-only pgTAP is checked
# through its real extension files and the disposable server, not a fake .so.
python3 - "$pg_config" "$pg_pkglibdir" "$pg_sharedir" "$report_root" "$build_root" "$project_root" "$mode" <<'PY'
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

config, library, shared, reports, build, project, mode = sys.argv[1:]
manifest_path = Path(reports) / "extensions-build.json"
prior = json.loads(manifest_path.read_text()) if mode == "test" and manifest_path.is_file() else None
if mode == "test" and prior is None:
    raise SystemExit("Test-only mode requires the recorded source-build manifest")
locked = {item["name"]: item for item in json.loads(
    (Path(project) / "tools/dependencies/sources.lock.json").read_text())["sources"]}
prior_components = {item["source"]["name"]: item for item in prior["components"]} if prior else {}
components = [("pgaudit", "pgaudit", "pgaudit.so"),
              ("pgvector", "vector", "vector.so"),
              ("hypopg", "hypopg", "hypopg.so"),
              ("pg-cron", "pg_cron", "pg_cron.so"),
              ("pg-partman", "pg_partman", "pg_partman_bgw.so"),
              ("pgtap", "pgtap", None)]
outputs = []
for source, extension, module in components:
    control = Path(shared) / "extension" / f"{extension}.control"
    if not control.is_file():
        raise SystemExit(f"Missing installed control file: {control}")
    version = re.search(r"default_version\s*=\s*'([^']+)'", control.read_text())
    if not version:
        raise SystemExit(f"Missing installed upstream version in {control}")
    sql = sorted(control.parent.glob(f"{extension}--*.sql"))
    paths = [control] + sql
    if not sql:
        raise SystemExit(f"Missing installed SQL for {extension}")
    if module:
        paths.append(Path(library) / module)
    if any(not path.is_file() for path in paths):
        raise SystemExit(f"Missing installed binary for {extension}")
    marker = Path(build) / "sources" / source / ".dugres-source.json"
    provenance = json.loads(marker.read_text()) if marker.is_file() else (
        prior_components.get(source, {}).get("source") if mode == "test" else None)
    if provenance is None:
        raise SystemExit(f"Missing verified source-build manifest for {source}")
    if any(provenance.get(key) != locked[source][key] for key in ("name", "url", "commit")):
        raise SystemExit(f"Recorded source build differs from current immutable lock: {source}")
    file_hashes = [{"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                   for path in paths]
    if mode == "test" and file_hashes != prior_components.get(source, {}).get("files"):
        raise SystemExit(f"Installed files differ from recorded source-build hashes: {source}")
    outputs.append({"source": provenance, "extension": extension,
                    "upstream_version": version.group(1),
                    "files": file_hashes})
manifest = {"recorded_at": datetime.now(timezone.utc).isoformat(),
            "postgresql": subprocess.check_output([config, "--version"], text=True).strip(),
            "pg_config": config, "components": outputs,
            "sql_verified": False, "scope": "native development integration; no release artifact"}
manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
PY

if [[ "$mode" != build ]]; then
  cluster_dir=$(mktemp -d "$build_root/cluster.XXXXXX")
  socket_dir="$cluster_dir/socket"
  mkdir "$socket_dir"
  cleanup() {
    if [[ -f "$cluster_dir/data/postmaster.pid" ]]; then
      "$pg_bindir/pg_ctl" -D "$cluster_dir/data" -m fast -w stop >/dev/null 2>&1 || true
    fi
    if [[ ! -f "$cluster_dir/data/postmaster.pid" ]]; then
      rm -rf -- "$cluster_dir"
    else
      echo "PostgreSQL cluster still running; retained $cluster_dir" >&2
    fi
  }
  trap cleanup EXIT
  "$pg_bindir/initdb" -D "$cluster_dir/data" --auth=trust --no-locale --encoding=UTF8 \
    >"$report_root/extensions-initdb.log" 2>&1
  cat >>"$cluster_dir/data/postgresql.conf" <<EOF
listen_addresses = ''
port = $port
unix_socket_directories = '$socket_dir'
shared_preload_libraries = 'pgaudit,pg_cron'
cron.database_name = 'postgres'
cron.use_background_workers = on
cron.log_run = off
max_worker_processes = 8
pgaudit.log = 'write,ddl'
pgaudit.log_parameter = off
EOF
  : >"$report_root/extensions-server.log"
  "$pg_bindir/pg_ctl" -D "$cluster_dir/data" -l "$report_root/extensions-server.log" -w start
  "$pg_bindir/psql" -X -h "$socket_dir" -p "$port" -d postgres -v ON_ERROR_STOP=1 \
    -f "$project_root/test/sql/external_components.sql" 2>&1 | tee "$report_root/extensions-sql.log"
  "$pg_bindir/pg_ctl" -D "$cluster_dir/data" -m fast -w stop
  python3 - "$report_root/extensions-build.json" "$report_root" <<'PY'
import json
from pathlib import Path
import sys
p = Path(sys.argv[1]); reports = Path(sys.argv[2]); manifest = json.loads(p.read_text())
audit = (reports / "extensions-server.log").read_text().splitlines()
if not any("AUDIT:" in line and ",DDL,CREATE TABLE," in line
           and "dugres_components.vectors" in line for line in audit):
    raise SystemExit("Missing actual pgAudit DDL log evidence")
if not any("AUDIT:" in line and ",WRITE,INSERT," in line
           and "executed-by-pg-cron" in line for line in audit):
    raise SystemExit("Missing actual pgAudit write evidence from the scheduled pg_cron job")
tap = (reports / "extensions-sql.log").read_text().splitlines()
assertions = [line for line in tap if line.startswith("ok ")]
if len(assertions) != 14 or any(line.startswith("not ok ") for line in tap):
    raise SystemExit("Expected fourteen successful actual pgTAP assertions")
manifest.update(sql_verified=True, audit_log_verified=True,
                cron_background_execution_verified=True, pg_tap_assertions=len(assertions))
p.write_text(json.dumps(manifest, indent=2) + "\n")
PY
  cleanup
  trap - EXIT
fi
echo "PostgreSQL extension $mode completed; evidence: $report_root/extensions-build.json"
