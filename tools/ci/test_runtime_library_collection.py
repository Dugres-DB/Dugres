# SPDX-License-Identifier: MIT
"""Inspect real linked ELF fixtures, including missing dynamic dependencies."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COLLECTOR = ROOT / 'tools/dependencies/collect_runtime_libraries.py'


@unittest.skipUnless(shutil.which('cc') and shutil.which('readelf') and shutil.which('ldd'),
                     'The actual ELF compiler and inspection tools are required')
class RuntimeLibraryCollectionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='dugres-elf-')
        self.work = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def compile(self, *arguments):
        subprocess.run(['cc', *map(str, arguments)], check=True, capture_output=True, text=True)

    def collect(self, binary, *, check=True):
        result = subprocess.run([sys.executable, str(COLLECTOR), '--output', str(self.work / 'libraries'),
                                 '--notices', str(self.work / 'notices'), '--report', str(self.work / 'report.json'),
                                 '--keep-prefix', str(self.work), str(binary)],
                                capture_output=True, text=True)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads((self.work / 'report.json').read_text())
        self.assertNotEqual(result.returncode, 0, result.stdout)
        return result

    def test_static_executable_has_no_dynamic_library_closure(self):
        source = self.work / 'entry.c'
        source.write_text('void _start(void) { for (;;) {} }\n')
        binary = self.work / 'static-entry'
        self.compile('-nostdlib', '-static', '-fno-stack-protector', '-Wl,-e,_start', source, '-o', binary)
        report = self.collect(binary)
        inspected, = report['inspected_binaries']
        self.assertEqual(inspected['linkage'], 'static')
        self.assertEqual(inspected['provided_by'], 'self-contained executable')
        self.assertEqual(inspected['dependencies'], [])
        self.assertEqual(report['libraries'], [])
        self.assertFalse(report['license_audit_complete'])

    def test_missing_dynamic_dependency_is_never_treated_as_static(self):
        dependency = self.work / 'dependency.c'
        dependency.write_text('int fixture_value(void) { return 7; }\n')
        library = self.work / 'libdugres_closure_fixture.so'
        self.compile('-shared', '-fPIC', '-Wl,-soname,libdugres_closure_fixture.so', dependency, '-o', library)
        source = self.work / 'main.c'
        source.write_text('extern int fixture_value(void); int main(void) { return fixture_value() != 7; }\n')
        binary = self.work / 'dynamic-entry'
        self.compile(source, '-L' + str(self.work), '-ldugres_closure_fixture',
                     '-Wl,-rpath,' + str(self.work), '-o', binary)
        report = self.collect(binary)
        inspected, = report['inspected_binaries']
        self.assertEqual(inspected['linkage'], 'dynamic')
        self.assertTrue(any(item['name'] == library.name for item in inspected['dependencies']))
        library.unlink()
        result = self.collect(binary, check=False)
        self.assertIn('Cannot resolve actual runtime dependencies', result.stderr)

    def test_non_elf_and_relocatable_object_are_rejected(self):
        source = self.work / 'object.c'
        source.write_text('int fixture_value(void) { return 7; }\n')
        invalid = self.collect(source, check=False)
        self.assertIn('not an ELF binary', invalid.stderr)
        binary = self.work / 'object.o'
        self.compile('-c', source, '-o', binary)
        invalid = self.collect(binary, check=False)
        self.assertIn('not a loadable executable or shared object', invalid.stderr)


if __name__ == '__main__':
    unittest.main()
