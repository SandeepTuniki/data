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
"""Unit tests for cbs_series_validation.py."""

import os
import sys
import unittest

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPT_DIR, '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from statvar_imports.israel_census import cbs_series_validation as val  # pylint: disable=wrong-import-position


class CbsSeriesValidationTest(unittest.TestCase):

    def test_is_ascii_digits_accepts_only_nonempty_ascii_digits(self):
        self.assertTrue(val._is_ascii_digits('2024'))
        for bad in ('', '20a4', '²', '٢٠٢٤', '-1'):
            self.assertFalse(val._is_ascii_digits(bad), msg=repr(bad))

    def test_parse_annual_year_accepts_yyyy_and_yyyy_01_only(self):
        self.assertEqual(val._parse_annual_year('2024'), '2024')
        self.assertEqual(val._parse_annual_year('2024-01'), '2024')
        for bad in ('2024-02', '2024-Q1', '٢٠٢٤-01', '2024xyz'):
            self.assertIsNone(val._parse_annual_year(bad), msg=repr(bad))

    def test_is_subannual_period_distinguishes_non_january_suffixes(self):
        self.assertTrue(val._is_subannual_period('2024-02'))
        self.assertTrue(val._is_subannual_period('2024-Q2'))
        self.assertFalse(val._is_subannual_period('2024-01'))
        self.assertFalse(val._is_subannual_period('2024'))

    def test_is_valid_numeric_obs_accepts_finite_nonnegative_with_commas(self):
        self.assertTrue(val._is_valid_numeric_obs('0'))
        self.assertTrue(val._is_valid_numeric_obs('1,234.5'))
        self.assertTrue(val._is_valid_numeric_obs(' 42 '))

    def test_is_valid_numeric_obs_rejects_placeholders_negatives_and_nonfinite(
            self):
        for bad in ('', '-', '..', '...', '*', '-0.1', 'nan', 'inf', '-inf',
                    'abc'):
            self.assertFalse(val._is_valid_numeric_obs(bad), msg=repr(bad))

    def test_page_int_column_accepts_consistent_positive_ascii_int(self):
        col = val._PageIntColumn(1)
        col.observe(['a', '2'])
        col.observe(['b', '2'])
        self.assertFalse(col.is_invalid())
        self.assertEqual(col.single_value(), 2)

    def test_page_int_column_flags_ragged_conflicting_and_nonpositive(self):
        ragged = val._PageIntColumn(0)
        ragged.observe(['1'])
        ragged.observe([''])
        self.assertTrue(ragged.is_invalid())

        conflict = val._PageIntColumn(0)
        conflict.observe(['1'])
        conflict.observe(['2'])
        self.assertTrue(conflict.is_invalid())

        nonpos = val._PageIntColumn(0)
        nonpos.observe(['0'])
        self.assertTrue(nonpos.is_invalid())

        nonascii = val._PageIntColumn(0)
        nonascii.observe(['²'])
        self.assertTrue(nonascii.is_invalid())

    def test_page_int_column_ignores_absent_column_or_all_blank(self):
        absent = val._PageIntColumn(None)
        absent.observe(['1'])
        self.assertFalse(absent.is_invalid())
        self.assertIsNone(absent.single_value())

        all_blank = val._PageIntColumn(0)
        all_blank.observe([''])
        self.assertFalse(all_blank.is_invalid())
        self.assertIsNone(all_blank.single_value())

    def test_sync_header_initializes_empty_target_without_drift(self):
        header: list[str] = []
        names: list[str] = []
        drifted = val._sync_header(header, names, ['id', ' val '],
                                   ['id', 'val'], [])
        self.assertFalse(drifted)
        self.assertEqual(header, ['id', ' val '])
        self.assertEqual(names, ['id', 'val'])

    def test_sync_header_extends_columns_and_pads_existing_rows(self):
        header = ['id', 'obs_value']
        names = ['id', 'obs_value']
        rows = [['3700', '10']]
        drifted = val._sync_header(header, names, ['obs_value', 'id', 'extra'],
                                   ['obs_value', 'id', 'extra'], rows)
        self.assertTrue(drifted)
        self.assertEqual(header, ['id', 'obs_value', 'extra'])
        self.assertEqual(rows, [['3700', '10', '']])

    def test_align_row_to_header_reorders_and_fills_missing_columns(self):
        aligned = val._align_row_to_header(['10', '3700'], ['obs_value', 'id'],
                                           ['id', 'obs_value', 'extra'])
        self.assertEqual(aligned, ['3700', '10', ''])

    def test_strip_trailing_blank_lines_and_serialize_csv_rows(self):
        self.assertEqual(val._strip_trailing_blank_lines(b'\r\n  \r\n'), b'')
        self.assertEqual(val._strip_trailing_blank_lines(b'a,b\r\n1,2\r\n\r\n'),
                         b'a,b\r\n1,2\r\n')
        self.assertEqual(val._strip_trailing_blank_lines(b'a,b\n1,2'),
                         b'a,b\n1,2\n')
        self.assertEqual(val._serialize_csv_rows(['a', 'b'], [['1', '2']]),
                         b'a,b\n1,2\n')

    def test_effective_annual_years_excludes_blank_unit_when_subannual_seen(
            self):
        explicit = {'3700': {'2024'}}
        blank = {'3700': {'2023'}, '3701': {'2022'}}
        subannual = {'3700'}
        self.assertEqual(
            val._effective_annual_years('3700', explicit, blank, subannual),
            {'2024'})
        self.assertEqual(
            val._effective_annual_count('3701', explicit, blank, subannual), 1)

    def test_find_incomplete_annual_rows_reports_below_floor_only(self):
        explicit = {'3700': {'2024', '2025'}, '3701': {'2024'}}
        incomplete = val._find_incomplete_annual_rows({
            '3700': 2,
            '3701': 2
        }, explicit, {}, set())
        self.assertEqual(incomplete, {'3701': (1, 2)})

    def test_find_missing_earliest_years_reports_absent_anchor(self):
        explicit = {'3700': {'1949', '1950'}, '3701': {'1950'}}
        missing = val._find_missing_earliest_years(
            {
                '3700': '1949',
                '3701': '1949',
                '3702': '1949'
            }, explicit, {}, set())
        self.assertEqual(missing, {
            '3701': ('1950', '1949'),
            '3702': (None, '1949'),
        })

    def test_find_missing_contiguous_years_respects_allowed_gaps(self):
        explicit = {'70001': {'1950', '1952', '1953'}}
        self.assertEqual(
            val._find_missing_contiguous_years({'70001': '1950'},
                                               {'70001': frozenset({'1951'})},
                                               explicit, {}, set()), {})
        self.assertEqual(
            val._find_missing_contiguous_years({'70001': '1950'}, {}, explicit,
                                               {}, set()), {'70001': ['1951']})

    def test_find_parity_mismatches_checks_shared_range_and_empty_series(self):
        explicit = {
            '3700': {'1949', '1950', '1951'},
            '3701': {'1949', '1950'},
        }
        self.assertEqual(
            val._find_parity_mismatches((('3700', '3701'),), explicit, {},
                                        set()), {})
        mismatched = val._find_parity_mismatches((('3700', '3702'),), explicit,
                                                 {}, set())
        self.assertEqual(
            mismatched, {
                ('3700', '3702'): {
                    'only_3700': ['1949', '1950', '1951'],
                    'only_3702': []
                }
            })

    def test_evaluate_completeness_combines_all_four_checks(self):
        spec = val._CompletenessSpec(
            req_annual_rows={'3700': 2},
            req_earliest_years={'3700': '1949'},
            req_allowed_gaps={},
            req_parity_pairs=(('3700', '3701'),),
        )
        ok_report = val._evaluate_completeness(spec, {
            '3700': {'1949', '1950'},
            '3701': {'1949', '1950'}
        }, {}, set())
        bad_report = val._evaluate_completeness(spec, {'3700': {'1951'}}, {},
                                                set())
        self.assertTrue(ok_report.is_complete)
        self.assertFalse(bad_report.is_complete)
        self.assertEqual(bad_report.incomplete, {'3700': (1, 2)})
        self.assertEqual(bad_report.missing_earliest,
                         {'3700': ('1951', '1949')})

    def test_parse_series_page_rejects_html_empty_and_missing_header(self):
        self.assertEqual(val._parse_series_page(b'', 1), (None, 'invalid_csv'))
        self.assertEqual(
            val._parse_series_page(b'<html>obs_time_period</html>', 1),
            (None, 'invalid_csv'))
        self.assertEqual(val._parse_series_page(b'id,obs_value\n1,2\n', 1),
                         (None, 'invalid_csv'))

    def test_parse_series_page_rejects_invalid_page_columns_and_no_sids(self):
        hdr = b'id,obs_time_period,obs_value,page_current_page,page_last_page,page_total_items\n'
        self.assertEqual(
            val._parse_series_page(hdr + b'3700,2024-01,10,1,0,1\n', 1),
            (None, 'invalid_page_last'))
        self.assertEqual(
            val._parse_series_page(hdr + b'3700,2024-01,10,0,1,1\n', 1),
            (None, 'invalid_page_current'))
        self.assertEqual(
            val._parse_series_page(hdr + b'3700,2024-01,10,1,1,0\n', 1),
            (None, 'invalid_page_total_items'))
        self.assertEqual(
            val._parse_series_page(hdr + b',2024-01,10,1,1,1\n', 1),
            (None, 'no_series_rows'))

    def test_parse_series_page_upgrades_placeholder_and_separates_unkeyed(self):
        content = (b'id,time_name,obs_time_period,obs_value\n'
                   b'3700,Year,2024-01,-\n'
                   b'3700,Year,2024-01,100.5\n'
                   b',Year,2024-01,5\n')
        parsed, err = val._parse_series_page(content, 1)
        self.assertIsNone(err)
        self.assertEqual(parsed.rows_by_key[('3700', 'Year', '2024-01')][0][3],
                         '100.5')
        self.assertTrue(parsed.rows_by_key[('3700', 'Year', '2024-01')][1])
        self.assertEqual(parsed.unkeyed_rows, [['', 'Year', '2024-01', '5']])
        self.assertEqual(parsed.explicit_annual, {'3700': {'2024'}})

    def test_parse_series_page_falls_back_to_time_unit_for_subannual(self):
        content = (b'id,time_name,time_unit,obs_time_period,obs_value\n'
                   b'3700,,Month,2024-01,10.0\n'
                   b'3701,,,2024-02,20.0\n'
                   b'3701,,,2024-01,30.0\n')
        parsed, err = val._parse_series_page(content, 1)
        self.assertIsNone(err)
        self.assertEqual(parsed.explicit_annual, {})
        self.assertEqual(parsed.subannual_blank_sids, {'3701'})
        self.assertEqual(parsed.blank_annual, {'3701': {'2024'}})


if __name__ == '__main__':
    unittest.main()
