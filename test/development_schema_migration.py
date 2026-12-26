#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Migrate real legacy/fresh databases without adopting conflicting objects.

Uses copied PostgreSQL binaries/share assets and an owned disposable cluster.
The selected prefix and accepted legacy library are never modified.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main():
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pg-prefix', type=Path, required=True, help='Built pending-store candidate')
    parser.add_argument('--legacy-kernel', type=Path, help='Optional retained older library; otherwise exercise old SQL/data with the current direct producer')
    parser.add_argument('--pg-tools-prefix', type=Path, help='Complete matching PostgreSQL tools if a diagnostic prefix omits pg_dump/pg_restore')
    parser.add_argument('--work-root', type=Path, default=Path('/dev/shm/dm'))
    parser.add_argument('--reports', type=Path, default=project / 'reports/development-schema')
    parser.add_argument('--port', type=int, default=55771)
    args = parser.parse_args()
    if os.geteuid() == 0:
        raise ValueError('Run as an unprivileged user with an owned disposable cluster')
    args.work_root.mkdir(parents=True, exist_ok=True)
    args.reports.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='run.', dir=args.work_root))
    prefix, data, run = work / 'pg', work / 'data', work / 'run'
    run.mkdir()
    legacy_sql = project / 'test/fixtures/dugres-before-pending.sql'
    assert digest(legacy_sql) == '23594c2191ada7557326c1420ff17c3435dea73621ec202a48ebeb089cb1cc7f'
    current_sql = project / 'sql/dugres--0.2.0.sql'
    migration = project / 'sql/dugres-development-schema.sql'
    inputs = {str(path.relative_to(project)): digest(path) for path in [legacy_sql, current_sql, migration,
        project / 'tools/supervise.py', Path(__file__)]}
    library = args.pg_prefix / 'lib/postgresql/dugres.so'
    legacy_kernel = args.legacy_kernel or library
    candidate_sha, legacy_sha = digest(library), digest(legacy_kernel)
    tools = args.pg_tools_prefix or args.pg_prefix
    if not all((tools / 'bin' / name).is_file() for name in ('pg_dump', 'pg_restore')):
        raise ValueError('A complete PostgreSQL tools prefix with pg_dump/pg_restore is required; use --pg-tools-prefix')
    if digest(tools / 'bin/postgres') != digest(args.pg_prefix / 'bin/postgres'):
        raise ValueError('The tool prefix must match the selected PostgreSQL binary exactly')
    checks = {}
    report = {'status': 'failed', 'scope': 'Actual native old-schema compatible-volume bootstrap and atomic development migration; not Docker or general PostgreSQL-major upgrades',
        'extension_sha256': candidate_sha, 'legacy_kernel_sha256': legacy_sha,
        'distinct_legacy_library': candidate_sha != legacy_sha,
        'legacy_schema_source_commit': '2b4e27f95e5e30d9bdd0ec8569d591ea16ffc974', 'source_sha256': inputs, 'checks': checks}
    report['postgresql_tools_sha256'] = {name: digest(tools / 'bin' / name) for name in ('postgres', 'pg_dump', 'pg_restore')}
    environment = {name: value for name, value in os.environ.items() if not name.startswith(('PG', 'DUGRES_'))}
    environment.update(PGHOST=str(run), PGPORT=str(args.port), PGUSER='postgres', PGDATABASE='postgres',
        DUGRES_ADMIN_USER='postgres', DUGRES_CONFIG_FILE=str(project / 'deploy/postgresql.conf.template'),
        DUGRES_ARCHIVE_DIR=str(work / 'archive'), DUGRES_FLIGHT_ENABLED='0')
    environment['PATH'] = str(prefix / 'bin') + ':' + environment.get('PATH', '')
    started = False
    command_counter = 0

    def command(arguments, *, statement=None, succeeds=True, timeout=60):
        nonlocal command_counter
        command_counter += 1
        result = subprocess.run(list(map(str, arguments)), input=statement, text=True, env=environment,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        (args.reports / f'command-{command_counter:03d}.log').write_text(result.stdout)
        if succeeds and result.returncode:
            raise RuntimeError(f'Command {command_counter} failed: {result.stdout[-3000:]}')
        if not succeeds and result.returncode == 0:
            raise AssertionError('A conflicting migration was accepted')
        return result.stdout.strip()

    def sql(statement, database='dugres', succeeds=True):
        return command([prefix / 'bin/psql', '-X', '-qAt', '-v', 'ON_ERROR_STOP=1', '-d', database],
            statement=statement, succeeds=succeeds)

    def start():
        nonlocal started
        command([prefix / 'bin/pg_ctl', '-D', data, '-l', args.reports / 'postgres.log', '-w', 'start', '-o',
            f"-k {run} -p {args.port} -c listen_addresses='' -c shared_preload_libraries=dugres"])
        started = True

    def stop():
        nonlocal started
        command([prefix / 'bin/pg_ctl', '-D', data, '-m', 'fast', '-w', 'stop'])
        started = False

    def migrate(database='dugres', failure=None):
        result = sql(migration.read_text(), database, succeeds=failure is None)
        if failure:
            assert failure in result, result
        return result

    def legacy_database(name):
        asset = prefix / 'share/postgresql/extension/dugres--0.2.0.sql'
        asset.write_bytes(legacy_sql.read_bytes())
        try:
            sql('CREATE DATABASE ' + name, 'postgres')
            sql('CREATE EXTENSION dugres;', name)
        finally:
            asset.write_bytes(current_sql.read_bytes())

    def fingerprint(database='dugres'):
        return sql("SET dugres.enabled=off; SELECT count(*),sum(id),sum(v),md5(string_agg(payload,',' ORDER BY id)) FROM preserved;", database)

    try:
        prefix.mkdir()
        (prefix / 'bin').mkdir()
        (prefix / 'lib/postgresql').mkdir(parents=True)
        for path in (args.pg_prefix / 'bin').iterdir():
            if path.name in ('postgres', 'initdb', 'pg_ctl', 'psql', 'pg_config', 'pg_dump', 'pg_restore'):
                shutil.copy2(path, prefix / 'bin' / path.name)
            else:
                (prefix / 'bin' / path.name).symlink_to(path.resolve())
        for name in ('pg_dump', 'pg_restore'):
            if not (prefix / 'bin' / name).exists():
                shutil.copy2(tools / 'bin' / name, prefix / 'bin' / name)
        for path in (args.pg_prefix / 'lib').iterdir():
            if path.name != 'postgresql':
                (prefix / 'lib' / path.name).symlink_to(path.resolve())
        for path in (args.pg_prefix / 'lib/postgresql').iterdir():
            if path.name != 'dugres.so':
                (prefix / 'lib/postgresql' / path.name).symlink_to(path.resolve())
        shutil.copytree(args.pg_prefix / 'share', prefix / 'share', symlinks=False)
        asset = prefix / 'share/postgresql/extension/dugres--0.2.0.sql'
        asset.write_bytes(legacy_sql.read_bytes())
        shutil.copy2(legacy_kernel, prefix / 'lib/postgresql/dugres.so')
        command([prefix / 'bin/initdb', '-D', data, '--username=postgres', '--auth-local=trust', '--auth-host=reject', '--no-locale', '--encoding=UTF8'])
        start()
        sql('CREATE ROLE dugres LOGIN; CREATE ROLE migration_reader;', 'postgres')
        sql('CREATE DATABASE dugres OWNER dugres;', 'postgres')
        direct_producer = 'SET dugres.delta_store=off; ' if candidate_sha == legacy_sha else ''
        sql("CREATE EXTENSION dugres; SET dugres.enabled=off; " + direct_producer + "SET ROLE dugres; "
            "CREATE TABLE preserved(id integer PRIMARY KEY,v bigint,payload text) USING colstore; "
            "INSERT INTO preserved SELECT i,i*7,'legacy-'||i FROM generate_series(1,50) i; RESET ROLE;")
        legacy_result = fingerprint()
        old_oid = sql("SELECT oid FROM pg_extension WHERE extname='dugres'")
        assert sql("SELECT to_regclass('dugres_internal.delta_rows') IS NULL") == 't'
        stop()
        shutil.copy2(library, prefix / 'lib/postgresql/dugres.so')
        asset.write_bytes(current_sql.read_bytes())
        shutil.copy2(migration, asset.parent / migration.name)
        (data / '.dugres-initialized').write_text('DUGRES 0.2 initialization completed\n')
        (data / '.dugres-runtime-extensions').write_text('DUGRES runtime extensions initialized\n')

        # Exercise the actual old-marker supervisor path. It must not return
        # early merely because all prior runtime extension markers exist.
        supervisor_call = ("import sys;from pathlib import Path;sys.path.insert(0," + repr(str(project / 'tools')) +
            ");import supervise;supervise.bootstrap(Path(" + repr(str(data)) + "),Path(" + repr(str(run / 'vexd.sock')) + ")," + str(args.port) + ")")
        command([sys.executable, '-c', supervisor_call], timeout=90)
        start()
        assert fingerprint() == legacy_result
        assert sql("SELECT oid FROM pg_extension WHERE extname='dugres'") == old_oid
        assert sql("SELECT extversion FROM pg_extension WHERE extname='dugres'") == '0.2.0'
        assert sql("SELECT count(*) FROM pg_depend WHERE refclassid='pg_extension'::regclass AND refobjid=(SELECT oid FROM pg_extension WHERE extname='dugres') "
            "AND deptype='e' AND ((classid='pg_class'::regclass AND objid='dugres_internal.delta_rows'::regclass) OR "
            "(classid='pg_proc'::regclass AND objid='dugres_flush(regclass,integer)'::regprocedure))") == '2'
        checks['legacy_schema_data_and_extension_oid_survive_actual_bootstrap'] = True
        assert sql('SHOW dugres.delta_store') == 'on'
        before = sql("SELECT count(*) FROM dugres_internal.segments WHERE table_oid='preserved'::regclass")
        sql("SET ROLE dugres; INSERT INTO preserved SELECT i,i*7,'pending-'||i FROM generate_series(51,100) i; RESET ROLE;")
        assert sql("SELECT count(*) FROM dugres_internal.delta_rows WHERE table_oid='preserved'::regclass AND payload IS NOT NULL") == '50'
        assert sql("SELECT count(*) FROM dugres_internal.segments WHERE table_oid='preserved'::regclass") == before
        pending_result = fingerprint()
        sql("SET ROLE dugres; SELECT dugres_flush('preserved',1000); RESET ROLE;")
        assert fingerprint() == pending_result
        checks['migrated_default_pending_writes_owned_flush_and_old_segments_match'] = True
        objects = sql("SELECT json_build_object('table','dugres_internal.delta_rows'::regclass::oid,'function','dugres_flush(regclass,integer)'::regprocedure::oid,'index','dugres_internal.delta_rows_pending'::regclass::oid)")
        migrate()
        migrate()
        assert fingerprint() == pending_result
        assert objects == sql("SELECT json_build_object('table','dugres_internal.delta_rows'::regclass::oid,'function','dugres_flush(regclass,integer)'::regprocedure::oid,'index','dugres_internal.delta_rows_pending'::regclass::oid)")
        checks['repeated_migration_preserves_data_objects_and_internal_extension_identifier'] = True
        sql('CREATE DATABASE fresh;', 'postgres')
        sql('CREATE EXTENSION dugres;', 'fresh')
        migrate('fresh')
        checks['fresh_current_extension_is_validated_without_recreation'] = True

        legacy_database('conflict_table')
        sql('CREATE TABLE dugres_internal.delta_rows(value integer); INSERT INTO dugres_internal.delta_rows VALUES(73);', 'conflict_table')
        migrate('conflict_table', 'ownership, membership')
        assert sql('TABLE dugres_internal.delta_rows;', 'conflict_table') == '73'
        assert sql("SELECT to_regprocedure('dugres_flush(regclass,integer)') IS NULL", 'conflict_table') == 't'
        checks['preexisting_nonmember_table_is_not_adopted_or_modified'] = True
        legacy_database('conflict_function')
        sql("CREATE FUNCTION dugres_flush(regclass,integer DEFAULT 4096) RETURNS integer LANGUAGE SQL AS 'SELECT 91';", 'conflict_function')
        migrate('conflict_function', 'function definition, membership')
        assert sql("SELECT to_regclass('dugres_internal.delta_rows') IS NULL; SELECT dugres_flush('pg_class',1);", 'conflict_function') == 't\n91'
        checks['function_conflict_rolls_back_new_table_and_membership_without_replacing_function'] = True
        legacy_database('conflict_overload')
        sql("CREATE FUNCTION dugres_flush(text) RETURNS integer LANGUAGE SQL AS 'SELECT 92';", 'conflict_overload')
        migrate('conflict_overload', 'conflicting overloads')
        assert sql("SELECT to_regclass('dugres_internal.delta_rows') IS NULL; SELECT to_regprocedure('dugres_flush(regclass,integer)') IS NULL; SELECT dugres_flush('x'::text)", 'conflict_overload') == 't\nt\n92'
        checks['conflicting_overload_rejects_and_rolls_back_all_new_objects'] = True

        sql('GRANT SELECT ON dugres_internal.delta_rows TO migration_reader;', 'fresh')
        migrate('fresh', 'privileges do not match')
        assert sql("SELECT has_table_privilege('migration_reader','dugres_internal.delta_rows','SELECT')", 'fresh') == 't'
        sql('REVOKE SELECT ON dugres_internal.delta_rows FROM migration_reader; GRANT USAGE ON SCHEMA dugres_internal TO PUBLIC;', 'fresh')
        migrate('fresh', 'private schema ownership, membership or privileges')
        sql('REVOKE USAGE ON SCHEMA dugres_internal FROM PUBLIC;', 'fresh')
        checks['unsafe_table_and_schema_acls_are_rejected_without_silently_rewriting_grants'] = True
        rejected = sql('SET ROLE migration_reader; ' + migration.read_text(), 'fresh', succeeds=False)
        assert 'requires the existing extension owner' in rejected
        sql('ALTER SCHEMA dugres_internal OWNER TO migration_reader;', 'fresh')
        migrate('fresh', 'private schema ownership, membership or privileges')
        sql('ALTER SCHEMA dugres_internal OWNER TO postgres;', 'fresh')
        sql('ALTER EXTENSION dugres DROP TABLE dugres_internal.delta_rows;', 'fresh')
        migrate('fresh', 'ownership, membership')
        sql('ALTER EXTENSION dugres ADD TABLE dugres_internal.delta_rows;', 'fresh')
        checks['wrong_role_schema_owner_and_detached_catalog_are_not_adopted'] = True
        sql('DROP INDEX dugres_internal.delta_rows_pending; CREATE INDEX delta_rows_pending ON dugres_internal.delta_rows(row_id,table_oid) WHERE payload IS NULL;', 'fresh')
        migrate('fresh', 'indexes do not match')
        sql('DROP INDEX dugres_internal.delta_rows_pending;', 'fresh')
        migrate('fresh')
        checks['conflicting_index_is_rejected_and_missing_valid_index_can_be_recreated'] = True

        dump = work / 'retained.dump'
        command([prefix / 'bin/pg_dump', '-Fc', '--no-owner', '--no-acl', '-d', 'dugres', '-f', dump])
        sql('CREATE DATABASE restored;', 'postgres')
        command([prefix / 'bin/pg_restore', '--exit-on-error', '--no-owner', '--no-acl', '-d', 'restored', dump])
        assert fingerprint('restored') == pending_result
        migrate('restored')
        checks['real_pg_dump_restore_uses_extension_membership_without_duplicate_delta_definitions'] = True
        stop()
        command([sys.executable, '-c', supervisor_call], timeout=90)
        start()
        assert fingerprint() == pending_result
        checks['second_actual_existing_volume_bootstrap_is_idempotent'] = True
        assert digest(library) == candidate_sha and digest(legacy_kernel) == legacy_sha
        assert all(digest(project / name) == value for name, value in inputs.items())
        report['status'] = 'passed'
        print(f'PASS: {len(checks)} real development-schema migration check groups')
    except Exception as error:
        report['error'] = repr(error)
        raise
    finally:
        if started:
            subprocess.run([str(prefix / 'bin/pg_ctl'), '-D', str(data), '-m', 'immediate', '-w', 'stop'],
                env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not (data / 'postmaster.pid').exists():
            shutil.rmtree(work)
        else:
            report.update(status='failed', cleanup_error='Owned PostgreSQL is still running; retained its cluster')
        (args.reports / 'development-schema-test.json').write_text(json.dumps(report, indent=2) + '\n')


if __name__ == '__main__':
    main()
