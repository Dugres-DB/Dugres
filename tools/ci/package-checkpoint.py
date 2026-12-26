#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Bundle committed DUGRES source with the exact evidence used by its checkpoint."""
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tempfile
import zipfile


MANIFEST = 'DUGRES-CHECKPOINT.json'
STAGES = ('image-reference-contract', 'kernel', 'three-engine', 'ecpg-build',
          'ecpg-and-flight-clients', 'operations-and-pgx-node')
KERNEL_FIELDS = ('extension_sha256', 'extension_sha256_before_launch', 'extension_sha256_after_test')
BLOCKED_PARTS = {'.git', '.env', 'secrets', '.ssh'}
BLOCKED_NAMES = {'id_rsa', 'id_ed25519'}
TOKEN = re.compile(rb'\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b')
PRIVATE_KEY = re.compile(rb'(?m)^-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----\r?\n[A-Za-z0-9+/=]{32,}')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def json_bytes(value):
    return (json.dumps(value, indent=2, sort_keys=True) + '\n').encode()


def safe_name(name):
    path = PurePosixPath(name)
    if not name or '\\' in name or any(ord(character) < 32 for character in name) or re.match(r'^[A-Za-z]:', name) or path.is_absolute() or str(path) != name or \
            any(part in ('..', '.') or part in BLOCKED_PARTS or part in BLOCKED_NAMES for part in path.parts):
        raise ValueError('Unsafe or credential-bearing bundle path')
    return name


def check_content(name, data, exclusions):
    safe_name(name)
    if TOKEN.search(data) or PRIVATE_KEY.search(data) or any(pattern.search(name.encode()) or pattern.search(data) for pattern in exclusions):
        # Do not print the excluded identity, token, content or matching path.
        raise ValueError('Bundle input matched a private-content exclusion')


def exclusion_patterns(path):
    if path is None:
        return []
    try:
        return [re.compile(line.encode(), re.IGNORECASE) for line in Path(path).read_text().splitlines()
                if line and not line.startswith('#')]
    except re.error:
        raise ValueError('Invalid private-content exclusion expression') from None


def result_count(report):
    """Count only explicitly represented outcomes; a report pass is not N tests."""
    checks = report.get('checks')
    if isinstance(checks, dict) and checks:
        if all(isinstance(value, bool) for value in checks.values()):
            return {'kind': 'named_check_groups', 'total': len(checks),
                    'passed': sum(value is True for value in checks.values()),
                    'failed': sum(value is False for value in checks.values())}
        return {'kind': 'check_records', 'total': len(checks), 'individual_outcomes_counted': False}
    for field, kind in (('steps', 'regression_stages'), ('cases', 'cases')):
        records = report.get(field)
        if isinstance(records, list) and records:
            if all(isinstance(record, dict) and isinstance(record.get('status'), str) for record in records):
                statuses = [record['status'] for record in records]
                return {'kind': kind, 'total': len(statuses), 'passed': statuses.count('passed'),
                        'failed': statuses.count('failed'),
                        'other': len(statuses) - statuses.count('passed') - statuses.count('failed')}
            return {'kind': field + '_records', 'total': len(records), 'individual_outcomes_counted': False}
    return {'kind': 'report_only', 'individual_outcomes_counted': False}


def report_summary(name, data, kernel_hash):
    try:
        report = json.loads(data)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {'report': name, 'sha256': digest(data), 'reported_status': 'unreadable_json',
                'kernel_binding': 'not_recorded', 'observed_kernel_fields': {},
                'results': {'kind': 'report_only', 'individual_outcomes_counted': False}}
    if not isinstance(report, dict):
        return None
    observed = {key: report[key] for key in KERNEL_FIELDS if isinstance(report.get(key), str)}
    hashes = set(observed.values())
    binding = 'not_recorded' if not hashes else 'matches_current_kernel' if hashes == {kernel_hash} else 'different_kernel'
    return {'report': name, 'sha256': digest(data), 'reported_status': report.get('status', 'not_recorded'),
            'kernel_binding': binding, 'observed_kernel_fields': observed, 'results': result_count(report)}


def incomplete_current_report(summary):
    status = str(summary['reported_status']).casefold()
    return status in ('failed', 'unreadable_json', 'running', 'pending', 'unrun', 'incomplete', 'skipped') or \
        (status == 'passed' and (summary['results'].get('failed', 0) or summary['results'].get('other', 0)))


def check_profile(report, kernel_hash, read_log):
    if report.get('status') != 'passed' or report.get('extension_sha256') != kernel_hash:
        raise ValueError('Native checkpoint is not passed for the selected kernel')
    steps = report.get('steps', [])
    if not isinstance(steps, list) or any(not isinstance(step, dict) for step in steps) or \
            [step.get('name') for step in steps] != list(STAGES):
        raise ValueError('Native checkpoint does not contain the fixed complete regression profile')
    for step in steps:
        if step.get('status') != 'passed' or step.get('exit_code') != 0 or \
                step.get('extension_sha256_before') != kernel_hash or step.get('extension_sha256_after') != kernel_hash:
            raise ValueError('Native checkpoint contains an unsuccessful or mismatched stage')
        if digest(read_log(step['name'] + '.log')) != step.get('log_sha256'):
            raise ValueError('Native regression stage log is missing or changed')


def git(project, *arguments):
    return subprocess.check_output(['git', '-C', str(project), *arguments], stderr=subprocess.PIPE)


def source_inventory(project):
    script = project / 'tools/ci/full-regression.py'
    spec = importlib.util.spec_from_file_location('dugres_packaged_native_profile', script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.source_hashes(project)


def committed_attributes(project, commit, entries, names):
    """Resolve committed attributes without local info/global attributes or filters."""
    environment = {name: value for name, value in os.environ.items() if not name.startswith('GIT_')}
    environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_ATTR_NOSYSTEM='1')
    attribute_files = {}
    with tempfile.TemporaryDirectory(prefix='dugres-committed-attributes-') as temporary:
        root = Path(temporary)
        template = root / 'empty-template'
        template.mkdir()
        checkout = root / 'attributes'
        subprocess.run(['git', 'init', '--quiet', '--template=' + str(template), str(checkout)],
                       env=environment, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for name, (data, role, mode) in entries.items():
            if PurePosixPath(name).name != '.gitattributes':
                continue
            canonical = git(project, 'cat-file', 'blob', commit + ':' + name)
            if data != canonical:
                raise ValueError('Archived attributes differ from their committed blob')
            target = checkout / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(canonical)
            attribute_files[name] = digest(canonical)
        output = subprocess.check_output(['git', '-C', str(checkout), '-c', 'core.attributesFile=' + os.devnull,
            'check-attr', '-z', '--stdin', 'text', 'eol', 'filter', 'working-tree-encoding', 'ident'],
            input=b''.join(name.encode() + b'\0' for name in names), env=environment, stderr=subprocess.PIPE)
    values = output.split(b'\0')
    if values[-1:] != [b''] or (len(values) - 1) % 3:
        raise ValueError('Unexpected committed attribute resolution output')
    attributes = {name: {} for name in names}
    for offset in range(0, len(values) - 1, 3):
        name, attribute, value = (part.decode() for part in values[offset:offset + 3])
        if name not in attributes:
            raise ValueError('Unexpected path in committed attribute resolution')
        attributes[name][attribute] = value
    return attributes, attribute_files


def committed_blobs(project, commit, names):
    queries = b''.join((commit + ':' + name).encode() + b'\n' for name in names)
    output = subprocess.check_output(['git', '-C', str(project), 'cat-file', '--batch'],
                                     input=queries, stderr=subprocess.PIPE)
    blobs, offset = {}, 0
    for name in names:
        end = output.find(b'\n', offset)
        header = output[offset:end].split()
        if end < 0 or len(header) != 3 or header[1] != b'blob':
            raise ValueError('Tested source is missing from the committed blob tree')
        size = int(header[2])
        begin, offset = end + 1, end + 1 + size
        if offset >= len(output) or output[offset:offset + 1] != b'\n':
            raise ValueError('Truncated committed source blob')
        blobs[name] = (output[begin:offset], header[0].decode())
        offset += 1
    if offset != len(output):
        raise ValueError('Unexpected committed source blob output')
    return blobs


def preserve_tested_checkout(project, commit, entries, expected_sources):
    names = [name for name in expected_sources if name in entries]
    blobs = committed_blobs(project, commit, names)
    tested_bytes = {name: (project / name).read_bytes() for name in names}
    mismatches = [name for name in names if blobs[name][0] != tested_bytes[name]]
    attributes, attribute_files = committed_attributes(project, commit, entries, mismatches) if mismatches else ({}, {})
    transforms = {}
    for name in names:
        canonical, oid = blobs[name]
        tested = tested_bytes[name]
        if canonical == tested:
            entries[name] = (tested, entries[name][1], entries[name][2])
            continue
        declared = attributes[name]
        if b'\0' in canonical or \
                declared.get('text') not in ('set', 'auto') or declared.get('eol') != 'crlf' or \
                any(declared.get(field) not in ('unspecified', 'unset') for field in ('filter', 'working-tree-encoding', 'ident')) or \
                tested != canonical.replace(b'\n', b'\r\n') or tested.replace(b'\r\n', b'\n') != canonical or \
                digest(tested) != expected_sources[name]:
            raise ValueError('Committed source does not match the native tested source inventory')
        entries[name] = (tested, entries[name][1], entries[name][2])
        transforms[name] = {'kind': 'declared_CRLF_checkout_from_committed_LF',
            'committed_sha256': digest(canonical),
            'committed_blob_oid': oid,
            'committed_attributes': declared, 'attribute_files_sha256': attribute_files}
    return transforms


def evidence_files(root, profile, history):
    selected = root if history else profile
    if root.is_symlink() or any(path.is_symlink() for path in [selected, *selected.parents] if path != root.parent and path.is_relative_to(root)):
        raise ValueError('Evidence roots must not be symlinks')
    for path in sorted(selected.rglob('*')):
        if path.is_symlink():
            raise ValueError('Evidence symlinks are not bundled')
        if path.is_file():
            relative = path.relative_to(root).as_posix()
            role = 'current_profile_evidence' if path.is_relative_to(profile) else 'historical_evidence'
            yield 'reports/' + relative, path.read_bytes(), role


def create_bundle(project, checkpoint, kernel, output, history=True, exclusions=()):
    project, checkpoint, kernel, output = map(lambda path: Path(path).absolute(), (project, checkpoint, kernel, output))
    reports = project / 'reports'
    if output.is_relative_to(project):
        raise ValueError('Write the bundle outside the source checkout')
    if checkpoint.name != 'checkpoint.json' or not checkpoint.is_relative_to(reports):
        raise ValueError('Select checkpoint.json inside this project reports directory')
    profile = checkpoint.parent
    if git(project, 'status', '--porcelain', '--untracked-files=normal').strip():
        raise ValueError('Commit source changes before creating an acceptance bundle')
    commit = git(project, 'rev-parse', 'HEAD').decode().strip()
    kernel_hash = digest(kernel.read_bytes())
    checkpoint_data = checkpoint.read_bytes()
    native = json.loads(checkpoint_data)
    check_profile(native, kernel_hash, lambda name: (profile / name).read_bytes())
    expected_sources = native.get('source_sha256')
    if not expected_sources or source_inventory(project) != expected_sources:
        raise ValueError('Native checkpoint is stale for the current tested source inventory')
    artifacts = native.get('artifact_sha256', {})
    if len(artifacts) < 9 or artifacts.get(str(kernel)) != kernel_hash or \
            any(not Path(path).is_file() or digest(Path(path).read_bytes()) != value for path, value in artifacts.items()):
        raise ValueError('Native checkpoint binary inventory is incomplete, missing or changed')

    entries = {}
    with zipfile.ZipFile(io.BytesIO(git(project, 'archive', '--format=zip', commit))) as archive:
        for member in archive.infolist():
            if member.is_dir():
                continue
            if stat.S_ISLNK(member.external_attr >> 16):
                raise ValueError('Committed source symlinks are not bundled')
            name, data = safe_name(member.filename), archive.read(member)
            check_content(name, data, exclusions)
            if name == MANIFEST or name.startswith('reports/'):
                raise ValueError('Committed source conflicts with reserved evidence bundle paths')
            entries[name] = (data, 'source', 0o755 if member.external_attr >> 16 & 0o111 else 0o644)
    transforms = preserve_tested_checkout(project, commit, entries, expected_sources)
    for name, expected in expected_sources.items():
        if name not in entries or digest(entries[name][0]) != expected:
            raise ValueError('Committed source does not match the native tested source inventory')
        check_content(name, entries[name][0], exclusions)

    current, supporting, historical = [], [], []
    for name, data, role in evidence_files(reports, profile, history):
        check_content(name, data, exclusions)
        entries[name] = (data, role, 0o644)
        if name.endswith('.json'):
            summary = report_summary(name, data, kernel_hash)
            if summary is None:
                continue
            if role == 'historical_evidence':
                summary['acceptance_role'] = 'historical_only'
                historical.append(summary)
            else:
                if summary['kernel_binding'] == 'different_kernel':
                    raise ValueError('Current native profile contains a mismatched kernel report')
                if incomplete_current_report(summary):
                    raise ValueError('Current native profile contains failed or contradictory evidence')
                target = current if summary['kernel_binding'] == 'matches_current_kernel' else supporting
                summary['acceptance_role'] = 'current_kernel' if target is current else 'current_profile_supporting'
                target.append(summary)
    origins = {record['report']: [candidate['report'] for candidate in historical if candidate['sha256'] == record['sha256']]
               for record in supporting}
    origins = {name: candidates for name, candidates in origins.items() if candidates}
    manifest = {'format': 'DUGRES source and native evidence bundle', 'commit': commit,
        'recorded_at': native.get('recorded_at'), 'product_release_assigned': False,
        'github_published': False, 'registry_published': False, 'complete_docker_image_verified': False,
        'full_engineering_map_accepted': False, 'review_benchmark_gate_passed': False,
        'scope': 'Committed first-party development source and included native evidence; integrity checks do not reexecute tests or certify complete product, Docker, licensing or performance acceptance',
        'current_acceptance': {'profile': 'reports/' + checkpoint.relative_to(reports).as_posix(),
            'extension_sha256': kernel_hash, 'native_regression_stages_passed': len(STAGES),
            'tested_source_inventory_verified': True, 'native_binary_inventory_verified_at_creation': True,
            'reports': current, 'supporting_reports': supporting, 'identical_historical_report_origins': origins},
        'historical_evidence': {'included': history, 'current_acceptance': False, 'reports': historical},
        'source_checkout_transforms': transforms,
        'privacy_checks': {'git_history_excluded': True, 'credential_paths_and_token_patterns_checked': True,
                           'private_content_exclusions_applied': bool(exclusions), 'complete_privacy_audit_claimed': False},
        'files': {name: {'sha256': digest(data), 'bytes': len(data), 'role': role}
                  for name, (data, role, mode) in sorted(entries.items())}}
    payload = json_bytes(manifest)
    check_content(MANIFEST, payload, exclusions)
    entries[MANIFEST] = (payload, 'manifest', 0o644)
    timestamp = int(git(project, 'show', '-s', '--format=%ct', commit).strip())
    date = datetime.fromtimestamp(max(timestamp, 315532800), timezone.utc)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(prefix='.dugres-checkpoint.', suffix='.zip', dir=output.parent, delete=False) as stream:
            temporary = Path(stream.name)
        with zipfile.ZipFile(temporary, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for name, (data, role, mode) in sorted(entries.items()):
                item = zipfile.ZipInfo(name, (date.year, date.month, date.day, date.hour, date.minute, date.second))
                item.compress_type = zipfile.ZIP_DEFLATED
                item.create_system = 3
                item.external_attr = (stat.S_IFREG | mode) << 16
                archive.writestr(item, data)
        verify_bundle(temporary, exclusions)
        # A concurrent source change must not produce a newly approved bundle.
        if git(project, 'rev-parse', 'HEAD').decode().strip() != commit or \
                git(project, 'status', '--porcelain', '--untracked-files=normal').strip() or \
                source_inventory(project) != expected_sources or \
                any(not Path(path).is_file() or digest(Path(path).read_bytes()) != value for path, value in artifacts.items()):
            raise ValueError('Source or native binary inputs changed while creating the bundle')
        with temporary.open('rb') as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, output)
        temporary = None
        checksum = digest(output.read_bytes())
        output.with_name(output.name + '.sha256').write_text(checksum + '  ' + output.name + '\n')
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return {'commit': commit, 'bundle_sha256': checksum, 'bundle_bytes': output.stat().st_size,
            'native_stages': len(STAGES), 'reports_in_same_zip': True}


def verify_bundle(path, exclusions=()):
    """Offline integrity verification; installed native binaries are not required."""
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)) or any(member.is_dir() or
                stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG) for member in archive.infolist()):
            raise ValueError('Bundle contains duplicate, directory or symlink entries')
        if archive.testzip() is not None:
            raise ValueError('Bundle ZIP CRC verification failed')
        for name in names:
            check_content(name, archive.read(name), exclusions)
        manifest = json.loads(archive.read(MANIFEST))
        fixed_false = ('product_release_assigned', 'github_published', 'registry_published',
                       'complete_docker_image_verified', 'full_engineering_map_accepted', 'review_benchmark_gate_passed')
        if any(manifest.get(field) is not False for field in fixed_false):
            raise ValueError('Bundle claims acceptance outside its native evidence scope')
        files = manifest['files']
        if set(files) != set(names) - {MANIFEST}:
            raise ValueError('Bundle file inventory is incomplete or contains unlisted entries')
        for name, entry in files.items():
            data = archive.read(name)
            if len(data) != entry['bytes'] or digest(data) != entry['sha256']:
                raise ValueError('Bundle file digest or size does not match its inventory')
        current = manifest['current_acceptance']
        if current.get('native_regression_stages_passed') != len(STAGES) or \
                current.get('tested_source_inventory_verified') is not True or \
                current.get('native_binary_inventory_verified_at_creation') is not True or \
                manifest['historical_evidence'].get('current_acceptance') is not False:
            raise ValueError('Bundle acceptance metadata contradicts the fixed native profile')
        profile_name, kernel_hash = current['profile'], current['extension_sha256']
        native = json.loads(archive.read(profile_name))
        prefix = PurePosixPath(profile_name).parent.as_posix() + '/'
        check_profile(native, kernel_hash, lambda name: archive.read(prefix + name))
        for name, expected in native['source_sha256'].items():
            if files.get(name, {}).get('role') != 'source' or digest(archive.read(name)) != expected:
                raise ValueError('Packaged source does not match the tested source inventory')
        for name, transform in manifest['source_checkout_transforms'].items():
            tested = archive.read(name)
            canonical = tested.replace(b'\r\n', b'\n')
            attributes = transform['committed_attributes']
            oid = transform['committed_blob_oid']
            algorithm = {40: hashlib.sha1, 64: hashlib.sha256}.get(len(oid))
            if transform['kind'] != 'declared_CRLF_checkout_from_committed_LF' or \
                    files[name]['role'] != 'source' or name not in native['source_sha256'] or b'\0' in tested or \
                    canonical.replace(b'\n', b'\r\n') != tested or digest(canonical) != transform['committed_sha256'] or \
                    attributes.get('text') not in ('set', 'auto') or attributes.get('eol') != 'crlf' or \
                    any(attributes.get(field) not in ('unspecified', 'unset') for field in ('filter', 'working-tree-encoding', 'ident')) or \
                    algorithm is None or algorithm(b'blob ' + str(len(canonical)).encode() + b'\0' + canonical).hexdigest() != oid:
                raise ValueError('Checkout line-ending proof does not match the packaged tested bytes')
            for attribute_name, expected in transform['attribute_files_sha256'].items():
                if PurePosixPath(attribute_name).name != '.gitattributes' or \
                        files[attribute_name]['role'] != 'source' or digest(archive.read(attribute_name)) != expected:
                    raise ValueError('Checkout attribute proof does not match committed attribute files')
        groups = [(current['reports'], 'current_kernel'), (current['supporting_reports'], 'current_profile_supporting'),
                  (manifest['historical_evidence']['reports'], 'historical_only')]
        classified = set()
        for records, role in groups:
            for record in records:
                if record['report'] in classified:
                    raise ValueError('Evidence report is classified more than once')
                classified.add(record['report'])
                expected = report_summary(record['report'], archive.read(record['report']), kernel_hash)
                expected['acceptance_role'] = role
                if expected != record:
                    raise ValueError('Packaged report summary does not match its included evidence')
                evidence_role = files[record['report']]['role']
                if (role == 'historical_only') != (evidence_role == 'historical_evidence'):
                    raise ValueError('Historical evidence was classified as current acceptance')
                if role == 'current_kernel' and record['kernel_binding'] != 'matches_current_kernel':
                    raise ValueError('Current acceptance report does not match the selected kernel')
                if role == 'current_profile_supporting' and record['kernel_binding'] != 'not_recorded':
                    raise ValueError('Supporting report has an incompatible kernel binding')
                if role != 'historical_only' and incomplete_current_report(record):
                    raise ValueError('Current profile has failed or contradictory evidence')
        expected_reports = {name for name, entry in files.items() if entry['role'] in ('current_profile_evidence', 'historical_evidence')
                            and name.endswith('.json') and report_summary(name, archive.read(name), kernel_hash) is not None}
        if classified != expected_reports:
            raise ValueError('Report classification does not cover the included JSON evidence')
        for name, candidates in current['identical_historical_report_origins'].items():
            if files[name]['role'] != 'current_profile_evidence':
                raise ValueError('Invalid supporting report origin')
            for candidate in candidates:
                if files[candidate]['role'] != 'historical_evidence' or files[name]['sha256'] != files[candidate]['sha256']:
                    raise ValueError('Copied report origin does not have identical evidence bytes')
    return {'commit': manifest['commit'], 'files_verified': len(files), 'reports_in_same_zip': True,
            'installed_binaries_reverified': False, 'tests_reexecuted': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    create = commands.add_parser('create', help='Require current committed source, passed full profile and matching installed binaries')
    create.add_argument('--project', type=Path, default=Path(__file__).resolve().parents[2])
    create.add_argument('--checkpoint', type=Path, required=True)
    create.add_argument('--kernel', type=Path, required=True)
    create.add_argument('--output', type=Path, required=True)
    create.add_argument('--history', choices=('all', 'none'), default='all')
    verify = commands.add_parser('verify', help='Verify included source/reports and their hashes without installing the database')
    verify.add_argument('bundle', type=Path)
    for command in (create, verify):
        command.add_argument('--deny-pattern-file', type=Path, help='Private local newline-delimited regex exclusions; this file and its expressions are never bundled')
    args = parser.parse_args()
    exclusions = exclusion_patterns(args.deny_pattern_file)
    if args.command == 'create':
        result = create_bundle(args.project, args.checkpoint, args.kernel, args.output, args.history == 'all', exclusions)
    else:
        result = verify_bundle(args.bundle, exclusions)
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
