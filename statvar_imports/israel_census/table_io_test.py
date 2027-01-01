# Copyright 2027 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the 'License');
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#         https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an 'AS IS' BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Unit tests for table_io.py."""

import os
import sys
import tempfile
import unittest
from unittest import mock

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPT_DIR, '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from statvar_imports.israel_census import table_io  # pylint: disable=wrong-import-position


class TableIoTest(unittest.TestCase):

    def test_parse_number_parses_commas_and_rejects_placeholders(self):
        self.assertEqual(table_io._parse_number(' 1,234.5 '), 1234.5)
        self.assertEqual(table_io._parse_number('0'), 0.0)
        for token in (None, '', '  ', '-', '..', '...', '*', 'abc'):
            self.assertIsNone(table_io._parse_number(token))

    def test_parse_number_rejects_non_finite_floats(self):
        for token in ('nan', 'NaN', 'inf', '-inf', 'Infinity', '1e500'):
            self.assertIsNone(table_io._parse_number(token))

    def test_format_number_strips_trailing_zeros(self):
        self.assertEqual(table_io._format_number(42.0), '42')
        self.assertEqual(table_io._format_number(12.3400), '12.34')
        self.assertEqual(table_io._format_number(3.14159), '3.1416')

    def test_write_rows_atomically_writes_utf8_lf_csv(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = os.path.join(tmp_dir, 'nested', 'rows.csv')
            rows = [{'a': ' 1 ', 'b': None, 'extra': 'ignored'}]
            table_io._write_rows_atomically(dest, ('a', 'b'), rows)

            with open(dest, 'rb') as fp:
                content = fp.read()
            self.assertEqual(content, b'a,b\n1,\n')

    def test_write_table_atomically_writes_utf8_lf_csv(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = os.path.join(tmp_dir, 'table.csv')
            table_io._write_table_atomically(dest, ['Region', 'Label'],
                                             [['ISR', 'סך הכל']])

            with open(dest, 'rb') as fp:
                content = fp.read()
            self.assertEqual(content, 'Region,Label\nISR,סך הכל\n'.encode())

    def test_write_rows_atomically_cleans_temp_file_on_error(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = os.path.join(tmp_dir, 'rows.csv')
            with mock.patch.object(os,
                                   'replace',
                                   side_effect=OSError('replace failed')):
                with self.assertRaisesRegex(OSError, 'replace failed'):
                    table_io._write_rows_atomically(dest, ('a',), [{'a': '1'}])

            self.assertEqual(os.listdir(tmp_dir), [])

    def test_write_table_atomically_cleans_temp_file_on_error(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = os.path.join(tmp_dir, 'table.csv')
            with mock.patch.object(os,
                                   'replace',
                                   side_effect=OSError('replace failed')):
                with self.assertRaisesRegex(OSError, 'replace failed'):
                    table_io._write_table_atomically(dest, ['a'], [['1']])

            self.assertEqual(os.listdir(tmp_dir), [])


if __name__ == '__main__':
    unittest.main()
