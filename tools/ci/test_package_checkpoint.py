# SPDX-License-Identifier: MIT
"""Black-box evidence-bundle checks for provenance, visibility and exclusion failures."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import zipfile


SCRIPT = Path(__file__).with_name('package-checkpoint.py')
SPEC = importlib.util.spec_from_file_location('dugres_checkpoint_bundle', SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class EvidenceBundleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='dugres-evidence-bundle-')
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.project = self.base / 'source'
        self.project.mkdir()
        self.environment = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1',
            GIT_AUTHOR_NAME='DUGRES tests', GIT_AUTHOR_EMAIL='tests@dugres.invalid',
            GIT_COMMITTER_NAME='DUGRES tests', GIT_COMMITTER_EMAIL='tests@dugres.invalid')
        self.git('init', '--quiet')
        (self.project / '.gitignore').write_text('reports/\n__pycache__/\n*.pyc\n')
        (self.project / 'tools/ci').mkdir(parents=True)
        shutil.copy2(SCRIPT, self.project / 'tools/ci/package-checkpoint.py')
        shutil.copy2(SCRIPT.with_name('full-regression.py'), self.project / 'tools/ci/full-regression.py')
        for name in ('CMakeLists.txt', 'Dockerfile', 'versions.lock', 'requirements-clients.lock',
                     'docker-compose.yml', '.dockerignore', 'start.bat', 'stop.bat', 'src/core.c'):
            path = self.project / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('Original evidence integrity fixture\n')
        self.git('add', '.')
        self.git('commit', '--quiet', '-m', 'Public evidence integrity fixture')
        native = self.base / 'native'
        native.mkdir()
        self.kernel = native / 'dugres.so'
        self.kernel.write_bytes(b'Native checksum fixture; not an executable kernel')
        self.artifacts = [self.kernel]
        for index in range(8):
            artifact = native / ('binary-' + str(index))
            artifact.write_bytes(('Native binary inventory fixture ' + str(index)).encode())
            self.artifacts.append(artifact)
        self.kernel_hash = MODULE.digest(self.kernel.read_bytes())
        self.profile = self.project / 'reports/native-current'
        self.profile.mkdir(parents=True)
        steps = []
        for name in MODULE.STAGES:
            data = ('Actual report integrity fixture log for ' + name + '\n').encode()
            (self.profile / (name + '.log')).write_bytes(data)
            steps.append({'name': name, 'status': 'passed', 'exit_code': 0,
                'extension_sha256_before': self.kernel_hash, 'extension_sha256_after': self.kernel_hash,
                'log_sha256': MODULE.digest(data)})
        self.checkpoint = self.profile / 'checkpoint.json'
        self.native_report = {'recorded_at': '2026-12-13T00:00:00+00:00', 'status': 'passed',
            'scope': 'Synthetic integrity-test report, not product runtime evidence',
            'extension_sha256': self.kernel_hash, 'source_sha256': MODULE.source_inventory(self.project),
            'artifact_sha256': {str(path): MODULE.digest(path.read_bytes()) for path in self.artifacts}, 'steps': steps}
        self.write(self.checkpoint, self.native_report)
        self.write(self.profile / 'groups.json', {'status': 'passed', 'extension_sha256': self.kernel_hash,
            'checks': {'first': True, 'second': True}})
        self.write(self.profile / 'compact.json', {'status': 'passed', 'extension_sha256': self.kernel_hash,
            'producer_library_sha256': 'prior-writer-fixture', 'cases': [{'cold_warm_equal': True}, {'cold_warm_equal': True}]})
        self.write(self.profile / 'cases.json', {'status': 'passed', 'extension_sha256': self.kernel_hash,
            'cases': [{'name': 'one', 'status': 'passed'}, {'name': 'two', 'status': 'passed'}]})
        self.write(self.profile / 'guard.json', {'status': 'passed',
            'checks': {'negative': {'exit_code': 1, 'expected': 1}, 'positive': {'exit_code': 0, 'expected': 0}}})
        self.write(self.project / 'reports/earlier/programs.json', {'status': 'passed',
            'extension_sha256': 'older-kernel-fixture', 'checks': {'old_check': True}})
        build = {'scope': 'Original source-build provenance with its own earlier log', 'runtime_test_report': 'runtime.json'}
        self.write(self.project / 'reports/components/build.json', build)
        self.write(self.profile / 'components/build.json', build)
        self.output = self.base / 'DUGRES-checkpoint.zip'

    def git(self, *arguments):
        return subprocess.check_output(['git', '-C', str(self.project), *arguments], env=self.environment,
                                       stderr=subprocess.PIPE).decode().strip()

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, sort_keys=True) + '\n')

    def create(self, **kwargs):
        return MODULE.create_bundle(self.project, self.checkpoint, self.kernel, self.output, **kwargs)

    def manifest(self):
        with zipfile.ZipFile(self.output) as archive:
            return json.loads(archive.read(MODULE.MANIFEST)), set(archive.namelist())

    def crlf_checkout(self, attributes='*.bat text eol=crlf\n'):
        (self.project / '.gitattributes').write_text('* text=auto eol=lf\n' + attributes)
        self.git('add', '.gitattributes')
        self.git('commit', '--quiet', '-m', 'Declare batch checkout line endings')
        for name in ('start.bat', 'stop.bat'):
            path = self.project / name
            path.write_bytes(path.read_bytes().replace(b'\n', b'\r\n'))
        self.git('add', '--renormalize', 'start.bat', 'stop.bat')
        self.assertEqual(self.git('diff', '--cached', '--name-only'), '')
        self.assertEqual(self.git('status', '--porcelain'), '')
        self.native_report['source_sha256'] = MODULE.source_inventory(self.project)
        self.write(self.checkpoint, self.native_report)

    def test_declared_crlf_checkout_bytes_are_preserved_and_proved(self):
        self.crlf_checkout()
        self.create()
        original = self.output.read_bytes()
        self.create()
        self.assertEqual(self.output.read_bytes(), original)
        MODULE.verify_bundle(self.output)
        manifest, _ = self.manifest()
        self.assertEqual(set(manifest['source_checkout_transforms']), {'start.bat', 'stop.bat'})
        with zipfile.ZipFile(self.output) as archive:
            native = json.loads(archive.read('reports/native-current/checkpoint.json'))
            for name in ('start.bat', 'stop.bat'):
                data = archive.read(name)
                self.assertIn(b'\r\n', data)
                self.assertEqual(data, (self.project / name).read_bytes())
                self.assertEqual(MODULE.digest(data), native['source_sha256'][name])
                proof = manifest['source_checkout_transforms'][name]
                self.assertEqual(proof['committed_sha256'], MODULE.digest(data.replace(b'\r\n', b'\n')))
                self.assertEqual(proof['committed_blob_oid'], self.git('rev-parse', 'HEAD:' + name))
                self.assertEqual(proof['committed_attributes']['eol'], 'crlf')
                self.assertEqual(proof['attribute_files_sha256']['.gitattributes'],
                                 MODULE.digest(archive.read('.gitattributes')))

    def test_declared_crlf_archive_does_not_replace_tested_canonical_lf(self):
        (self.project / '.gitattributes').write_text('* text=auto eol=lf\n*.bat text eol=crlf\n')
        self.git('add', '.gitattributes')
        self.git('commit', '--quiet', '-m', 'Declare CRLF without converting the tested checkout')
        self.native_report['source_sha256'] = MODULE.source_inventory(self.project)
        self.write(self.checkpoint, self.native_report)
        self.create()
        MODULE.verify_bundle(self.output)
        manifest, _ = self.manifest()
        self.assertEqual(manifest['source_checkout_transforms'], {})
        with zipfile.ZipFile(self.output) as archive:
            for name in ('start.bat', 'stop.bat'):
                data = archive.read(name)
                self.assertNotIn(b'\r\n', data)
                self.assertEqual(data, (self.project / name).read_bytes())
                self.assertEqual(MODULE.digest(data), self.native_report['source_sha256'][name])

    def test_undeclared_line_ending_changes_are_not_bundled(self):
        path = self.project / 'start.bat'
        path.write_bytes(path.read_bytes().replace(b'\n', b'\r\n'))
        # Even a Git status hidden by assume-unchanged cannot substitute bytes
        # without committed attributes proving the permitted transformation.
        self.git('update-index', '--assume-unchanged', 'start.bat')
        self.native_report['source_sha256'] = MODULE.source_inventory(self.project)
        self.write(self.checkpoint, self.native_report)
        with self.assertRaisesRegex(ValueError, 'Committed source does not match'):
            self.create()

    def test_declared_crlf_does_not_authorize_other_source_edits_or_filters(self):
        self.crlf_checkout()
        path = self.project / 'start.bat'
        original = path.read_bytes()
        path.write_bytes(original.replace(b'Original', b'Uncommitted'))
        self.git('update-index', '--assume-unchanged', 'start.bat')
        self.native_report['source_sha256'] = MODULE.source_inventory(self.project)
        self.write(self.checkpoint, self.native_report)
        with self.assertRaisesRegex(ValueError, 'Committed source does not match'):
            self.create()
        path.write_bytes(original)
        self.git('update-index', '--no-assume-unchanged', 'start.bat')
        (self.project / '.gitattributes').write_text('*.bat text eol=crlf filter=unsupported-fixture\n')
        self.git('add', '.gitattributes')
        self.git('commit', '--quiet', '-m', 'Declare unsupported filter fixture')
        self.native_report['source_sha256'] = MODULE.source_inventory(self.project)
        self.write(self.checkpoint, self.native_report)
        with self.assertRaisesRegex(ValueError, 'Committed source does not match'):
            self.create()

    def test_offline_verifier_rejects_changed_checkout_proof(self):
        self.crlf_checkout()
        self.create()
        with zipfile.ZipFile(self.output) as archive:
            entries = {name: archive.read(name) for name in archive.namelist()}
        manifest = json.loads(entries[MODULE.MANIFEST])
        manifest['source_checkout_transforms']['start.bat']['committed_sha256'] = 'changed-proof'
        entries[MODULE.MANIFEST] = MODULE.json_bytes(manifest)
        altered = self.base / 'changed-checkout-proof.zip'
        with zipfile.ZipFile(altered, 'w') as archive:
            for name, value in entries.items():
                archive.writestr(name, value)
        with self.assertRaisesRegex(ValueError, 'line-ending proof'):
            MODULE.verify_bundle(altered)

    def test_one_zip_contains_every_cited_report_and_deterministic_source(self):
        first = self.create()
        before = self.output.read_bytes()
        self.create()
        self.assertEqual(self.output.read_bytes(), before)
        self.assertEqual(MODULE.digest(before), first['bundle_sha256'])
        self.assertEqual(MODULE.verify_bundle(self.output)['commit'], first['commit'])
        manifest, names = self.manifest()
        current = manifest['current_acceptance']
        self.assertEqual(current['native_regression_stages_passed'], 6)
        records = current['reports'] + current['supporting_reports'] + manifest['historical_evidence']['reports']
        self.assertTrue(all(record['report'] in names for record in records))
        self.assertTrue(any(name.startswith('reports/') for name in names))
        self.assertFalse(any('.git' in Path(name).parts for name in names))
        self.assertFalse(manifest['github_published'])
        self.assertFalse(manifest['complete_docker_image_verified'])
        self.assertFalse(manifest['full_engineering_map_accepted'])
        self.assertEqual(current['identical_historical_report_origins'],
            {'reports/native-current/components/build.json': ['reports/components/build.json']})

    def test_schema_aware_counts_and_historical_kernel_are_explicit(self):
        self.create()
        manifest, _ = self.manifest()
        current = manifest['current_acceptance']
        records = {Path(record['report']).name: record for record in current['reports'] + current['supporting_reports']}
        self.assertEqual(records['checkpoint.json']['results']['kind'], 'regression_stages')
        self.assertEqual(records['checkpoint.json']['results']['passed'], 6)
        self.assertEqual(records['groups.json']['results']['passed'], 2)
        self.assertEqual(records['cases.json']['results']['passed'], 2)
        self.assertEqual(records['compact.json']['results'],
                         {'kind': 'cases_records', 'total': 2, 'individual_outcomes_counted': False})
        self.assertEqual(records['guard.json']['results']['kind'], 'check_records')
        self.assertNotIn('passed', records['guard.json']['results'])
        history = manifest['historical_evidence']['reports']
        old = next(record for record in history if record['report'].endswith('/programs.json'))
        self.assertEqual(old['acceptance_role'], 'historical_only')
        self.assertEqual(old['kernel_binding'], 'different_kernel')
        self.assertFalse(manifest['historical_evidence']['current_acceptance'])
        self.assertNotIn('check_groups_passed', json.dumps(manifest))

    def test_history_none_does_not_claim_missing_reports(self):
        self.create(history=False)
        manifest, names = self.manifest()
        self.assertFalse(manifest['historical_evidence']['included'])
        self.assertEqual(manifest['historical_evidence']['reports'], [])
        self.assertNotIn('reports/earlier/programs.json', names)
        self.assertIn('reports/native-current/compact.json', names)

    def test_dirty_source_and_stale_source_inventory_are_rejected(self):
        source = self.project / 'src/core.c'
        original = source.read_bytes()
        source.write_bytes(b'Uncommitted kernel change')
        with self.assertRaisesRegex(ValueError, 'Commit source changes'):
            self.create()
        source.write_bytes(original)
        self.native_report['source_sha256']['src/core.c'] = 'stale fixture'
        self.write(self.checkpoint, self.native_report)
        with self.assertRaisesRegex(ValueError, 'stale.*source inventory'):
            self.create()

    def test_changed_or_incomplete_native_inventory_is_rejected(self):
        self.artifacts[-1].write_bytes(b'Changed native binary')
        with self.assertRaisesRegex(ValueError, 'binary inventory'):
            self.create()
        self.native_report['artifact_sha256'] = {str(self.kernel): self.kernel_hash}
        self.write(self.checkpoint, self.native_report)
        with self.assertRaisesRegex(ValueError, 'binary inventory'):
            self.create()

    def test_stage_log_and_incomplete_profile_are_rejected(self):
        log = self.profile / (MODULE.STAGES[0] + '.log')
        original = log.read_bytes()
        log.write_bytes(b'Changed log')
        with self.assertRaisesRegex(ValueError, 'stage log'):
            self.create()
        log.write_bytes(original)
        self.native_report['steps'].pop()
        self.write(self.checkpoint, self.native_report)
        with self.assertRaisesRegex(ValueError, 'complete regression profile'):
            self.create()

    def test_mismatched_current_report_and_false_pass_are_rejected(self):
        target = self.profile / 'groups.json'
        self.write(target, {'status': 'passed', 'extension_sha256': 'other-kernel', 'checks': {'check': True}})
        with self.assertRaisesRegex(ValueError, 'mismatched kernel'):
            self.create()
        self.write(target, {'status': 'passed', 'extension_sha256': self.kernel_hash, 'checks': {'check': False}})
        with self.assertRaisesRegex(ValueError, 'contradictory evidence'):
            self.create()

    def test_unfinished_current_report_or_cases_are_rejected(self):
        for value in ({'status': 'RUNNING', 'extension_sha256': self.kernel_hash},
                      {'status': 'passed', 'extension_sha256': self.kernel_hash, 'cases': [{'status': 'running'}]}):
            self.write(self.profile / 'groups.json', value)
            with self.assertRaisesRegex(ValueError, 'contradictory evidence'):
                self.create()

    def test_offline_verifier_rejects_manifest_acceptance_tampering(self):
        self.create()
        with zipfile.ZipFile(self.output) as archive:
            entries = {name: archive.read(name) for name in archive.namelist()}
        for field in ('complete_docker_image_verified', 'stage_count'):
            manifest = json.loads(entries[MODULE.MANIFEST])
            if field == 'stage_count':
                manifest['current_acceptance']['native_regression_stages_passed'] = 999
            else:
                manifest[field] = True
            changed = self.base / (field + '.zip')
            with zipfile.ZipFile(changed, 'w') as archive:
                for name, value in entries.items():
                    archive.writestr(name, MODULE.json_bytes(manifest) if name == MODULE.MANIFEST else value)
            with self.assertRaisesRegex(ValueError, 'acceptance'):
                MODULE.verify_bundle(changed)

    def test_partial_historical_json_is_retained_without_approval(self):
        (self.project / 'reports/earlier/interrupted.json').write_bytes(b'{"status":')
        self.create()
        manifest, _ = self.manifest()
        record = next(record for record in manifest['historical_evidence']['reports'] if record['report'].endswith('interrupted.json'))
        self.assertEqual(record['reported_status'], 'unreadable_json')
        self.assertEqual(record['acceptance_role'], 'historical_only')
        self.assertNotIn('passed', record['results'])

    def test_private_exclusions_and_tokens_fail_without_replacing_valid_output(self):
        self.create()
        original = self.output.read_bytes()
        private = b'private-fixture@example.invalid'
        (self.profile / 'private.log').write_bytes(private)
        patterns = self.base / 'private-exclusions'
        patterns.write_text('private-fixture@example[.]invalid\n')
        with self.assertRaisesRegex(ValueError, 'private-content exclusion') as error:
            self.create(exclusions=MODULE.exclusion_patterns(patterns))
        self.assertNotIn(private.decode(), str(error.exception))
        self.assertEqual(original, self.output.read_bytes())
        (self.profile / 'private.log').write_bytes(('ghp_' + 'a' * 32).encode())
        with self.assertRaisesRegex(ValueError, 'private-content exclusion'):
            self.create()

    def test_symlink_evidence_and_unsafe_zip_paths_are_rejected(self):
        for name in ('../outside.txt', '/outside.txt', 'C:/outside.txt', 'folder\\outside.txt', 'hidden\x00.txt'):
            with self.subTest(name=repr(name)), self.assertRaises(ValueError):
                MODULE.safe_name(name)
        (self.profile / 'external.log').symlink_to(self.kernel)
        with self.assertRaisesRegex(ValueError, 'symlinks'):
            self.create()
        (self.profile / 'external.log').unlink()
        self.create()
        with zipfile.ZipFile(self.output, 'a') as archive:
            archive.writestr('../outside.txt', b'Unexpected hidden input')
        with self.assertRaisesRegex(ValueError, 'Unsafe'):
            MODULE.verify_bundle(self.output)

    def test_offline_verifier_rejects_changed_or_missing_report(self):
        self.create()
        with zipfile.ZipFile(self.output) as archive:
            data = {name: archive.read(name) for name in archive.namelist()}
        for missing in (False, True):
            altered = self.base / ('changed-' + str(missing) + '.zip')
            with zipfile.ZipFile(altered, 'w') as archive:
                for name, value in data.items():
                    if name == 'reports/native-current/groups.json':
                        if missing:
                            continue
                        value += b' '
                    archive.writestr(name, value)
            with self.assertRaisesRegex(ValueError, 'inventory'):
                MODULE.verify_bundle(altered)


if __name__ == '__main__':
    unittest.main()
