# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Unit tests for tools/testing/run_py_tests.py."""

import io
from pathlib import Path
import tempfile
import unittest

from tools.testing import run_py_tests


def _touch(path: Path, content: str = '') -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding='utf-8')


class DiscoverAndValidateTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_discover_filters_excluded_trees_and_allowlist(self):
        _touch(self.repo / 'util' / 'good_test.py')
        _touch(self.repo / 'util' / 'helper.py')
        _touch(self.repo / '.env' / 'ignored_test.py')
        _touch(self.repo / '.venv' / 'ignored_test.py')
        _touch(self.repo / '.git' / 'ignored_test.py')
        _touch(self.repo / 'node_modules' / 'ignored_test.py')
        _touch(self.repo / 'util' / '__pycache__' / 'ignored_test.py')
        _touch(self.repo / 'import-automation' / 'helper' / 'app_test.py')
        _touch(self.repo / 'import-automation' / 'validator' /
               'validator_test.py')
        _touch(self.repo / 'statvar_imports' / 'statvar_imports_test.py')
        _touch(self.repo / 'scripts' / 'broken_test.py')

        to_run, skipped = run_py_tests.discover_test_files(
            self.repo,
            targets=[],
            skipped_tests={'scripts/broken_test.py': 'known broken'},
        )

        self.assertEqual(to_run, ['util/good_test.py'])
        self.assertEqual(skipped, ['scripts/broken_test.py'])

    def test_discover_explicit_file_overrides_allowlist(self):
        _touch(self.repo / 'scripts' / 'broken_test.py')

        to_run, skipped = run_py_tests.discover_test_files(
            self.repo,
            targets=['scripts/broken_test.py'],
            skipped_tests={'scripts/broken_test.py': 'known broken'},
        )

        self.assertEqual(to_run, ['scripts/broken_test.py'])
        self.assertEqual(skipped, [])

    def test_discover_rejects_missing_and_outside_targets(self):
        with self.assertRaises(ValueError):
            run_py_tests.discover_test_files(self.repo, ['does_not_exist'], {})
        with self.assertRaises(ValueError):
            run_py_tests.discover_test_files(self.repo, ['..'], {})

    def test_validate_skipped_tests_reports_stale_paths(self):
        _touch(self.repo / 'scripts' / 'exists_test.py')
        stale = run_py_tests.validate_skipped_tests(
            self.repo,
            {
                'scripts/exists_test.py': 'still present',
                'scripts/deleted_test.py': 'removed',
                'a/gone_test.py': 'removed',
            },
        )
        self.assertEqual(stale, ['a/gone_test.py', 'scripts/deleted_test.py'])


class ResolveWorkersTest(unittest.TestCase):

    def test_precedence_and_cap(self):
        self.assertEqual(
            run_py_tests.resolve_workers(3, env_value='5', cpu_count=16), 3)
        self.assertEqual(
            run_py_tests.resolve_workers(None, env_value='5', cpu_count=16), 5)
        self.assertEqual(
            run_py_tests.resolve_workers(None, env_value='', cpu_count=16), 8)
        self.assertEqual(
            run_py_tests.resolve_workers(None, env_value=None, cpu_count=4), 4)

    def test_rejects_invalid_values(self):
        with self.assertRaises(ValueError):
            run_py_tests.resolve_workers(0)
        with self.assertRaises(ValueError):
            run_py_tests.resolve_workers(None, env_value='0')
        with self.assertRaises(ValueError):
            run_py_tests.resolve_workers(None, env_value='not-an-int')


class RunTestFilesTest(unittest.TestCase):

    def test_handles_pass_fail_zero_tests_and_timeout(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            repo = Path(tmp_dir)
            _touch(repo / 'pass_test.py', 'def test_ok():\n    assert True\n')
            _touch(repo / 'fail_test.py', 'def test_bad():\n    assert False\n')
            _touch(repo / 'empty_test.py', '# defines no tests\n')
            _touch(
                repo / 'slow_test.py',
                'import time\ndef test_slow():\n    time.sleep(30)\n',
            )

            stream = io.StringIO()
            results = run_py_tests.run_test_files(
                repo,
                [
                    'pass_test.py', 'fail_test.py', 'empty_test.py',
                    'slow_test.py'
                ],
                workers=4,
                timeout=1.5,
                stream=stream,
            )

        by_path = {r.path: r for r in results}
        self.assertEqual(by_path['pass_test.py'].status, 'PASS')
        self.assertEqual(by_path['pass_test.py'].returncode, 0)
        self.assertEqual(by_path['fail_test.py'].status, 'FAIL')
        self.assertEqual(by_path['fail_test.py'].returncode, 1)
        self.assertEqual(by_path['empty_test.py'].status, 'FAIL')
        self.assertEqual(by_path['empty_test.py'].returncode, 5)
        self.assertEqual(by_path['slow_test.py'].status, 'TIMEOUT')
        self.assertIn('exit 5: no tests collected', stream.getvalue())


if __name__ == '__main__':
    unittest.main()
