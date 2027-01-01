# Copyright 2027 Google LLC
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
"""Hermetic unit tests for statvar_imports/india_nhm/workbook_parser.py."""

import csv
import os
import tempfile
import unittest
from unittest import mock

import openpyxl
import pandas as pd

from statvar_imports.india_nhm import geo_resolver
from statvar_imports.india_nhm import workbook_parser


def _write_xlsx(path: str, rows: list) -> None:
    """Writes rows directly to an .xlsx workbook."""
    wb = openpyxl.Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    wb.save(path)


def _write_lgd_csv(path: str, rows: list) -> None:
    """Writes a minimal LGD district crosswalk CSV."""
    with open(path, mode='w', encoding='utf-8', newline='') as f:
        writer = csv.writer(f)
        writer.writerow([
            'StateName', 'DistrictCode', 'DistrictName', 'AlternateLabel',
            'dcid'
        ])
        writer.writerows(rows)


class WorkbookMetadataAndCellTest(unittest.TestCase):

    def test_parse_fiscal_year_metadata_valid(self):
        self.assertEqual(
            workbook_parser.parse_fiscal_year_metadata('/tmp/2008-09.xls'),
            ('2008-09', '2009-03'),
        )
        self.assertEqual(
            workbook_parser.parse_fiscal_year_metadata('HMIS_2019_2020.xlsx'),
            ('2019-20', '2020-03'),
        )
        self.assertEqual(
            workbook_parser.parse_fiscal_year_metadata('1999-00.xls'),
            ('1999-00', '2000-03'),
        )

    def test_parse_fiscal_year_metadata_rejects_missing_year_pattern(self):
        with self.assertRaisesRegex(ValueError,
                                    'Cannot extract financial year'):
            workbook_parser.parse_fiscal_year_metadata('summary.xlsx')

    def test_parse_fiscal_year_metadata_rejects_non_consecutive_span(self):
        with self.assertRaisesRegex(ValueError, 'Invalid financial year span'):
            workbook_parser.parse_fiscal_year_metadata('2020-22.xlsx')

    def test_normalize_indicator_key_expands_percent_and_strips_punctuation(
            self):
        actual = workbook_parser.normalize_indicator_key(
            '  % Live Births (Public + Pvt.) # ')

        self.assertEqual(actual, 'percent live births public pvt')

    def test_clean_numeric_cell_preserves_numeric_text_without_commas(self):
        self.assertEqual(workbook_parser._clean_numeric_cell('30,000,000'),
                         '30000000')
        self.assertEqual(workbook_parser._clean_numeric_cell(' 99.50 '),
                         '99.50')
        self.assertEqual(workbook_parser._clean_numeric_cell('0'), '0')
        self.assertEqual(workbook_parser._clean_numeric_cell(42), '42')

    def test_clean_numeric_cell_returns_empty_for_missing_and_non_numeric(self):
        self.assertEqual(workbook_parser._clean_numeric_cell(None), '')
        self.assertEqual(workbook_parser._clean_numeric_cell(float('nan')), '')
        self.assertEqual(workbook_parser._clean_numeric_cell('-'), '')
        self.assertEqual(workbook_parser._clean_numeric_cell('N/A'), '')
        self.assertEqual(workbook_parser._clean_numeric_cell('NR'), '')
        self.assertEqual(workbook_parser._clean_numeric_cell('not-a-num'), '')


class WorkbookHelpersTest(unittest.TestCase):

    def setUp(self):
        super().setUp()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def test_read_raw_workbook_raises_for_empty_state_html_tables(self):
        html_path = os.path.join(self.tmpdir.name, '2019-20.xls')
        with open(html_path, 'w', encoding='utf-8') as f:
            f.write('<html><body><p>Empty report</p></body></html>')

        with mock.patch.object(workbook_parser.pd, 'read_html',
                               return_value=[]):
            with self.assertRaisesRegex(
                    ValueError,
                    r'No HTML tables found in state workbook: .*2019-20\.xls',
            ):
                workbook_parser._read_raw_workbook(html_path, 'state')

    def test_read_raw_workbook_raises_for_empty_district_html_tables(self):
        html_path = os.path.join(self.tmpdir.name, '2019-20.xls')
        with open(html_path, 'w', encoding='utf-8') as f:
            f.write('<html><body><p>Empty report</p></body></html>')

        with mock.patch.object(workbook_parser.pd, 'read_html',
                               return_value=[]):
            with self.assertRaisesRegex(
                    ValueError,
                    r'No HTML tables found in district workbook: .*2019-20\.xls',
            ):
                workbook_parser._read_raw_workbook(html_path, 'district')

    def test_find_first_data_row_skips_header_tokens_within_max_cols(self):
        df = pd.DataFrame([
            [None, 'Indicators', 'Extra'],
            ['', 'State/UT', 'Ignored Because max_cols=2'],
            [1, 'Goa', 100],
        ])
        skip = frozenset(('', 'indicators', 'state/ut'))

        idx = workbook_parser._find_first_data_row(df, 0, 2, skip)

        self.assertEqual(idx, 2)

    def test_find_first_data_row_stops_early_when_max_cols_includes_data(self):
        df = pd.DataFrame([
            [None, 'Indicators', 'Extra'],
            [1, 'Goa', 100],
        ])
        skip = frozenset(('', 'indicators', 'state/ut'))

        idx = workbook_parser._find_first_data_row(df, 0, 3, skip)

        self.assertEqual(idx, 0)

    def test_find_first_data_row_returns_len_when_all_rows_skipped(self):
        df = pd.DataFrame([[None, 'Indicators'], ['', 'State/UT']])
        skip = frozenset(('', 'indicators', 'state/ut'))

        idx = workbook_parser._find_first_data_row(df, 0, 2, skip)

        self.assertEqual(idx, 2)

    def test_match_flat_indicator_columns_filters_by_fy_with_forward_fill(self):
        columns = ['OPD (Allopathic)', 'Unnamed: 1', 'OPD (Allopathic)']
        fy_row = ['2018-19', '2019-20', '2019-2020']

        matched = workbook_parser._match_flat_indicator_columns(
            columns, {'opd allopathic'}, fy_row, '2019-20')

        self.assertEqual(matched, {'opd allopathic': 1})

    def test_match_flat_indicator_columns_accepts_spaced_fy_label(self):
        columns = ['% Live Births to Total Deliveries']

        matched = workbook_parser._match_flat_indicator_columns(
            columns, {'percent live births to total deliveries'}, ['2019 - 20'],
            '2019-20')

        self.assertEqual(matched,
                         {'percent live births to total deliveries': 0})

    def test_match_flat_indicator_columns_picks_first_match_without_fy_row(
            self):
        columns = ['OPD (Allopathic)', 'Unnamed: 1', 'OPD (Allopathic)']
        target_keys = {'opd allopathic'}

        matched = workbook_parser._match_flat_indicator_columns(
            columns, target_keys, None, '2019-20')

        self.assertEqual(matched, {'opd allopathic': 0})


class SplitDistrictStateBlocksTest(unittest.TestCase):

    def test_explicit_state_mode_groups_normalized_states_and_keeps_header_text(
            self):
        df = pd.DataFrame([
            [1, 'Orissa', 'Angul'],
            [2, 'Odisha', 'District'],
            [3, None, 'Anantapur'],
        ])

        blocks = workbook_parser._split_district_state_blocks(
            df, sn_col=0, district_col=2, explicit_state_col=1)

        self.assertEqual(blocks, [
            ('ODISHA', [(0, 'Angul'), (1, 'District')]),
            (None, [(2, 'Anantapur')]),
        ])

    def test_explicit_state_mode_skips_missing_district_rows(self):
        df = pd.DataFrame([
            [1, 'Odisha', None],
            [2, 'Odisha', '   '],
            [3, 'Odisha', 'Angul'],
        ])

        blocks = workbook_parser._split_district_state_blocks(
            df, sn_col=0, district_col=2, explicit_state_col=1)

        self.assertEqual(blocks, [('ODISHA', [(2, 'Angul')])])

    def test_inferred_mode_splits_on_serial_one_when_prev_sn_is_none(self):
        df = pd.DataFrame([
            ['bad', 'FirstDistrict'],
            [1, 'SecondBlockFirst'],
        ])

        blocks = workbook_parser._split_district_state_blocks(
            df, sn_col=0, district_col=1, explicit_state_col=None)

        self.assertEqual(
            blocks,
            [(None, [(0, 'FirstDistrict')]), (None, [(1, 'SecondBlockFirst')])],
        )

    def test_inferred_mode_splits_on_non_increasing_serial_number(self):
        df = pd.DataFrame([
            [2, 'Bilaspur'],
            [2, 'Ambala'],
            [3, 'Bhiwani'],
        ])

        blocks = workbook_parser._split_district_state_blocks(
            df, sn_col=0, district_col=1, explicit_state_col=None)

        self.assertEqual(
            blocks,
            [(None, [(0, 'Bilaspur')]), (None, [(1, 'Ambala'),
                                                (2, 'Bhiwani')])],
        )

    def test_inferred_mode_splits_on_t_to_c_alpha_wrap_only(self):
        df = pd.DataFrame([
            [1, 'Patna'],
            [2, 'Gaya'],
            [3, 'Yamunanagar'],
            [4, 'Bilaspur'],
        ])

        blocks = workbook_parser._split_district_state_blocks(
            df, sn_col=0, district_col=1, explicit_state_col=None)

        self.assertEqual(
            blocks,
            [
                (None, [(0, 'Patna'), (1, 'Gaya'), (2, 'Yamunanagar')]),
                (None, [(3, 'Bilaspur')]),
            ],
        )

    def test_inferred_mode_skips_non_district_header_tokens(self):
        df = pd.DataFrame([
            [1, 'All India'],
            [2, 'Indicators'],
            [3, 'District'],
            [4, 'Lunglei'],
        ])

        blocks = workbook_parser._split_district_state_blocks(
            df, sn_col=0, district_col=1, explicit_state_col=None)

        self.assertEqual(blocks, [(None, [(3, 'Lunglei')])])


class ParseStateWorkbookTest(unittest.TestCase):

    def setUp(self):
        super().setUp()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def test_parses_flat_xlsx_with_fy_subheader(self):
        path = os.path.join(self.tmpdir.name, '2024-25.xlsx')
        _write_xlsx(path, [
            ['S.No.', 'State', 'OPD (Allopathic)', None],
            [None, 'State', '2023-24', '2024-25'],
            [1, 'Goa', 100, '1,250'],
        ])

        rows = workbook_parser._parse_state_workbook(path, {'opd allopathic'})

        self.assertEqual(rows, [{
            'Level': 'Level:State',
            'PlaceKey': 'wikidataId/Q1171',
            'Date': '2025-03',
            'opd allopathic': '1250',
        }])

    def test_raises_on_duplicate_state_key(self):
        path = os.path.join(self.tmpdir.name, 'dup_2024-25.xlsx')
        _write_xlsx(
            path,
            [
                ['S.No.', 'State', 'OPD (Allopathic)'],
                [1, 'Goa', 100],
                [2, 'Goa', 200],
            ],
        )

        with self.assertRaisesRegex(ValueError, 'Duplicate state key'):
            workbook_parser._parse_state_workbook(path, {'opd allopathic'})

    def test_raises_when_zero_target_indicators_match(self):
        path = os.path.join(self.tmpdir.name, 'noind_2024-25.xlsx')
        _write_xlsx(
            path,
            [['S.No.', 'State', 'Other Metric'], [1, 'Goa', 100]],
        )

        with self.assertRaisesRegex(ValueError,
                                    'Matched 0 target HMIS indicators'):
            workbook_parser._parse_state_workbook(path, {'opd allopathic'})


class ParseDistrictWorkbookTest(unittest.TestCase):

    def setUp(self):
        super().setUp()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        lgd_path = os.path.join(self.tmpdir.name, 'lgd.csv')
        _write_lgd_csv(
            lgd_path,
            [['MIZORAM', '264', 'LUNGLEI', '', 'wikidataId/Q1947352']],
        )
        self.resolver = geo_resolver.LgdDistrictResolver(lgd_path)

    def test_explicit_district_column_uses_last_matching_header(self):
        path = os.path.join(self.tmpdir.name, '2023-24.xlsx')
        _write_xlsx(path, [
            [
                'S.No.', 'State/UT', 'District', 'District Name',
                'OPD (Allopathic)'
            ],
            [1, 'Mizoram', 'Ignored', 'Lunglei', '2,500'],
        ])

        rows, excluded = workbook_parser._parse_district_workbook(
            path, {'opd allopathic'}, self.resolver)

        self.assertEqual(excluded, 0)
        self.assertEqual(rows, [{
            'Level': 'Level:District',
            'PlaceKey': 'wikidataId/Q1947352',
            'Date': '2024-03',
            'opd allopathic': '2500',
        }])

    def test_excludes_subdistrict_health_zones_from_district_rows(self):
        path = os.path.join(self.tmpdir.name, '2023-24.xlsx')
        _write_xlsx(
            path,
            [
                ['S.No.', 'State', 'District', 'OPD (Allopathic)'],
                [1, 'Mizoram', 'Aizawl East', 50],
                [2, 'Mizoram', 'Lunglei', 300],
            ],
        )

        rows, excluded = workbook_parser._parse_district_workbook(
            path, {'opd allopathic'}, self.resolver)

        self.assertEqual(excluded, 1)
        self.assertEqual([r['PlaceKey'] for r in rows], ['wikidataId/Q1947352'])

    def test_raises_on_empty_district_workbook(self):
        path = os.path.join(self.tmpdir.name, 'empty_2023-24.xlsx')
        _write_xlsx(path, [])

        with self.assertRaisesRegex(ValueError, 'Empty district workbook'):
            workbook_parser._parse_district_workbook(path, {'opd allopathic'},
                                                     self.resolver)

    def test_raises_when_zero_target_indicators_match(self):
        path = os.path.join(self.tmpdir.name, 'noind_2023-24.xlsx')
        _write_xlsx(
            path,
            [['S.No.', 'State', 'District', 'Unrelated'],
             [1, 'Mizoram', 'Lunglei', 10]],
        )

        with self.assertRaisesRegex(ValueError,
                                    'Matched 0 target HMIS indicators'):
            workbook_parser._parse_district_workbook(path, {'opd allopathic'},
                                                     self.resolver)


if __name__ == '__main__':
    unittest.main()
