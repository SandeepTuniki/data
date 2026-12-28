# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import contextlib
import io
import os
import tempfile
import unittest

from tools.lint import yapf_lint


def _write_file(root: str, rel_path: str, content: str) -> str:
    full_path = os.path.join(root, rel_path)
    os.makedirs(os.path.dirname(full_path), exist_ok=True)
    with open(full_path, 'w', encoding='utf-8') as fp:
        fp.write(content)
    return full_path


class ParseIgnorePatternsTest(unittest.TestCase):

    def test_strips_comments_blanks_and_trailing_slashes(self):
        lines = [
            '# Generated files',
            '',
            '  util/naics_codes.py  ',
            '.env/',
            '*/__pycache__/',
            '*_pb2.py',
        ]
        self.assertEqual(
            yapf_lint.parse_ignore_patterns(lines),
            ('util/naics_codes.py', '.env', '*/__pycache__', '*_pb2.py'),
        )

    def test_rejects_leading_dot_slash(self):
        with self.assertRaises(ValueError):
            yapf_lint.parse_ignore_patterns(['./util/naics_codes.py'])


class IsIgnoredTest(unittest.TestCase):

    def test_matches_exact_file_and_glob_patterns(self):
        patterns = ('util/naics_codes.py', '*_pb2.py')
        self.assertTrue(yapf_lint.is_ignored('util/naics_codes.py', patterns))
        self.assertTrue(yapf_lint.is_ignored('./util/naics_codes.py', patterns))
        self.assertTrue(
            yapf_lint.is_ignored('import-automation/dc_manifest_pb2.py',
                                 patterns))
        self.assertFalse(yapf_lint.is_ignored('util/timer.py', patterns))

    def test_matches_directory_and_nested_descendants(self):
        patterns = ('.env', '*/__pycache__', 'scripts/*/*/scratch')
        self.assertTrue(yapf_lint.is_ignored('.env', patterns))
        self.assertTrue(yapf_lint.is_ignored('.env/lib/site.py', patterns))
        self.assertTrue(yapf_lint.is_ignored('pkg/__pycache__/mod.py',
                                             patterns))
        self.assertTrue(
            yapf_lint.is_ignored('scripts/us/census/scratch/tmp.py', patterns))
        self.assertFalse(
            yapf_lint.is_ignored('scripts/us/census/scratch_helper.py',
                                 patterns))


class SortLargestFirstTest(unittest.TestCase):

    def test_orders_by_descending_size_with_deterministic_tie_break(self):
        sizes = {
            'small.py': 10,
            'big.py': 500,
            'a_mid.py': 100,
            'b_mid.py': 100
        }
        ordered = yapf_lint.sort_largest_first(
            ['small.py', 'b_mid.py', 'big.py', 'a_mid.py'],
            size_of=sizes.__getitem__,
        )
        self.assertEqual(ordered,
                         ['big.py', 'a_mid.py', 'b_mid.py', 'small.py'])


class DiscoverPythonFilesTest(unittest.TestCase):

    def test_collects_only_py_and_pyi_honors_yapfignore_and_sorts_largest_first(
            self):
        with tempfile.TemporaryDirectory() as root:
            _write_file(
                root,
                '.yapfignore',
                '\n'.join([
                    'util/naics_codes.py',
                    '*_pb2.py',
                    '.env/',
                    '*/__pycache__/',
                    'scripts/*/*/scratch',
                ]),
            )
            _write_file(root, 'util/small.py', 'x = 1\n')
            _write_file(root, 'util/large.py', 'x = 1\n' * 100)
            _write_file(root, 'util/types.pyi', 'x: int\n' * 10)
            # Ignored files and directories.
            _write_file(root, 'util/naics_codes.py', 'DATA = {}\n')
            _write_file(root, 'proto/schema_pb2.py', 'PB = 1\n')
            _write_file(root, '.env/lib/pkg.py', 'ENV = 1\n')
            _write_file(root, 'util/__pycache__/cached.py', 'CACHE = 1\n')
            _write_file(root, 'scripts/a/b/scratch/temp.py', 'TMP = 1\n')
            # Non-Python files (including one with a Python shebang) are skipped.
            _write_file(root, 'data/table.csv', 'a,b\n1,2\n')
            _write_file(root, 'scripts/extensionless',
                        '#!/usr/bin/env python3\nprint(1)\n')

            found = yapf_lint.discover_python_files([root],
                                                    root_dir=root,
                                                    cwd=root)
            self.assertEqual(
                found, ['util/large.py', 'util/types.pyi', 'util/small.py'])

    def test_explicit_ignored_file_and_deduplication(self):
        with tempfile.TemporaryDirectory() as root:
            _write_file(root, '.yapfignore',
                        'util/naics_codes.py\nscripts/*/*/scratch\n')
            keep = _write_file(root, 'util/keep.py', 'x = 1\n')
            ignored = _write_file(root, 'util/naics_codes.py', 'x = 1\n')
            nested_ignored = _write_file(root, 'scripts/a/b/scratch/tmp.py',
                                         'x = 1\n')

            found = yapf_lint.discover_python_files(
                [keep, keep, ignored, nested_ignored],
                root_dir=root,
                cwd=root,
            )
            self.assertEqual(found, ['util/keep.py'])

    def test_missing_path_raises(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(FileNotFoundError):
                yapf_lint.discover_python_files(
                    [os.path.join(root, 'does_not_exist.py')],
                    root_dir=root,
                    cwd=root,
                )


class RunTest(unittest.TestCase):

    def test_formatted_file_passes(self):
        with tempfile.TemporaryDirectory() as root:
            _write_file(root, 'ok.py', 'x = 1\n')
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(
                    stderr):
                rc = yapf_lint.run([root], root_dir=root)

            self.assertEqual(rc, 0)
            self.assertIn('Checked 1 files, 0 failed', stdout.getvalue())
            self.assertEqual(stderr.getvalue(), '')

    def test_unformatted_file_fails_in_check_mode_and_fixes_in_place(self):
        with tempfile.TemporaryDirectory() as root:
            path = _write_file(root, 'bad.py', 'x=1\n')

            # Check mode fails without modifying the file. YAPF writes diffs to
            # `sys.stdout.buffer`, so capture with a TextIOWrapper over BytesIO.
            raw_stdout = io.BytesIO()
            stdout = io.TextIOWrapper(raw_stdout, encoding='utf-8')
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(
                    stderr):
                rc = yapf_lint.run([root], root_dir=root)
            stdout.flush()
            stdout_text = raw_stdout.getvalue().decode('utf-8')

            self.assertEqual(rc, 1)
            self.assertIn('-x=1', stdout_text)
            self.assertIn('+x = 1', stdout_text)
            self.assertIn('Checked 1 files, formatting errors found',
                          stdout_text)
            self.assertIn('./run_tests.sh -f', stderr.getvalue())
            with open(path, 'r', encoding='utf-8') as fp:
                self.assertEqual(fp.read(), 'x=1\n')

            # In-place mode reformats the file and succeeds.
            stdout_fix = io.StringIO()
            with contextlib.redirect_stdout(stdout_fix):
                rc_fix = yapf_lint.run([root], in_place=True, root_dir=root)

            self.assertEqual(rc_fix, 0)
            self.assertIn('Formatted 1 files', stdout_fix.getvalue())
            with open(path, 'r', encoding='utf-8') as fp:
                self.assertEqual(fp.read(), 'x = 1\n')

    def test_syntax_error_returns_nonzero(self):
        with tempfile.TemporaryDirectory() as root:
            _write_file(root, 'broken.py', 'def broken(:\n')
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc = yapf_lint.run([root], root_dir=root)

            self.assertEqual(rc, 1)
            self.assertIn('YAPF failed', stderr.getvalue())

    def test_empty_directory_passes_without_calling_formatter(self):
        with tempfile.TemporaryDirectory() as root:
            called = False

            def _unexpected_formatter(*args, **kwargs):
                nonlocal called
                called = True
                return False

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = yapf_lint.run([root],
                                   root_dir=root,
                                   formatter=_unexpected_formatter)

            self.assertEqual(rc, 0)
            self.assertFalse(called)
            self.assertIn('Checked 0 files, 0 failed', stdout.getvalue())

    def test_missing_path_returns_nonzero(self):
        with tempfile.TemporaryDirectory() as root:
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc = yapf_lint.run([os.path.join(root, 'missing.py')],
                                   root_dir=root)

            self.assertEqual(rc, 1)
            self.assertIn('no such file or directory', stderr.getvalue())


if __name__ == '__main__':
    unittest.main()
