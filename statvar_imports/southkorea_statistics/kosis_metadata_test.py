#!/usr/bin/env python3
# Copyright 2027 Google LLC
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
"""Unit tests for kosis_metadata.py."""

import os
import sys
import unittest

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_DIR = os.path.abspath(os.path.join(_SCRIPT_DIR, '../..'))
if _REPO_DIR not in sys.path:
    sys.path.insert(0, _REPO_DIR)

from statvar_imports.southkorea_statistics import kosis_metadata


def _spec(**overrides) -> kosis_metadata.TableSpec:
    defaults = {
        'name': 'sample',
        'tbl_id': 'DT_001',
        'org_id': '101',
        'view_code': 'MT_ETITLE',
        'list_id': 'L1',
        'start_year': 2020,
        'header_rows': 1,
        'expected_leading_headers': ('Region', 'Period'),
    }
    defaults.update(overrides)
    return kosis_metadata.TableSpec(**defaults)


def _sample_html(*,
                 years: tuple[int, ...] = (2024, 2025),
                 default_period: str = 'defaultPeriodArr.Y = [2025];',
                 extra_script: str = '') -> str:
    options = ''.join(f'<option value="{y}">{y}</option>' for y in years)
    return ('<form id="ParamInfo">'
            '<input type="hidden" name="orgId" value="101" />'
            '<input type="hidden" name="note" value="A &amp; B" />'
            '<input type="radio" name="sort" value="asc" checked="checked" />'
            '<input type="radio" name="sort" value="desc" />'
            '<input type="checkbox" name="opt" value="Y" />'
            '</form>'
            f'<select id="selectStrtTimeY">{options}</select>'
            '<script>'
            'var defaultClassId = "C1";'
            'defaultTempClass.push("C1^1#00");'
            'classLvlObj.objVarId = "C1"; classLvlObj.lvl = "1"; '
            'classLvlObj.lvlCnt = "1";'
            'defaultTempItem.push("T1");'
            'obj.targetId = "ITM_ID"; obj.targetValue = "T1";'
            'defaultRowList.push("C1");'
            'defaultColList.push("TIME");'
            f'{default_period}{extra_script}'
            '</script>')


class ClassSelectionTest(unittest.TestCase):

    def test_required_levels_merges_levels_and_prefix_levels(self) -> None:
        selection = kosis_metadata.ClassSelection(
            levels=(1, 2),
            extra_level_prefixes=((2, ('11',)), (3, ('21',))),
        )
        self.assertEqual(selection.required_levels(), {1, 2, 3})

    def test_rejects_codes_combined_with_levels(self) -> None:
        with self.assertRaises(ValueError):
            kosis_metadata.ClassSelection(levels=(1,), codes=('00',))

    def test_rejects_codes_combined_with_extra_level_prefixes(self) -> None:
        with self.assertRaises(ValueError):
            kosis_metadata.ClassSelection(
                extra_level_prefixes=((2, ('11',)),),
                codes=('00',),
            )

    def test_rejects_duplicate_extra_level_prefix_keys(self) -> None:
        with self.assertRaisesRegex(ValueError, 'duplicate level'):
            kosis_metadata.ClassSelection(extra_level_prefixes=((3, ('11',)),
                                                                (3, ('21',))),)


class TableSpecTest(unittest.TestCase):

    def test_accepts_minimal_valid_spec(self) -> None:
        spec = _spec()
        self.assertEqual(spec.language, 'en')
        self.assertEqual(spec.min_cols_per_year, 1)

    def test_rejects_empty_expected_leading_headers(self) -> None:
        with self.assertRaisesRegex(ValueError, 'expected_leading_headers'):
            _spec(expected_leading_headers=())

    def test_rejects_header_rows_below_one(self) -> None:
        with self.assertRaisesRegex(ValueError, 'header_rows'):
            _spec(header_rows=0)

    def test_rejects_unsupported_language(self) -> None:
        with self.assertRaisesRegex(ValueError, 'unsupported language'):
            _spec(language='jp')

    def test_rejects_fixed_end_year_before_start_year(self) -> None:
        with self.assertRaisesRegex(ValueError, 'fixed_end_year'):
            _spec(start_year=2020, fixed_end_year=2019)

    def test_rejects_out_of_range_year_col_index(self) -> None:
        with self.assertRaisesRegex(ValueError, 'year_col_index'):
            _spec(expected_leading_headers=('Region',), year_col_index=1)

    def test_rejects_partial_batch_configuration(self) -> None:
        with self.assertRaisesRegex(ValueError, 'batch_class_id'):
            _spec(batch_class_id='C1', batch_size=None)
        with self.assertRaisesRegex(ValueError, 'batch_class_id'):
            _spec(batch_class_id=None, batch_size=5)

    def test_rejects_batch_size_below_one(self) -> None:
        with self.assertRaisesRegex(ValueError, 'batch_size'):
            _spec(batch_class_id='C1', batch_size=0)

    def test_rejects_duplicate_class_selection_keys(self) -> None:
        sel = kosis_metadata.ClassSelection(levels=(1,))
        with self.assertRaisesRegex(ValueError, 'duplicate class_id'):
            _spec(class_selections=(('C1', sel), ('C1', sel)))

    def test_rejects_floor_counts_below_one(self) -> None:
        for field in (
                'min_cols_per_year',
                'min_rows_per_year',
                'min_data_cols',
                'min_data_rows',
        ):
            with self.subTest(field=field):
                with self.assertRaisesRegex(ValueError, field):
                    _spec(**{field: 0})

    def test_rejects_min_cols_per_year_with_year_col_index(self) -> None:
        with self.assertRaisesRegex(ValueError, 'min_cols_per_year'):
            _spec(year_col_index=1, min_cols_per_year=2)

    def test_rejects_min_rows_per_year_without_year_col_index(self) -> None:
        with self.assertRaisesRegex(ValueError, 'min_rows_per_year'):
            _spec(min_rows_per_year=2)

    def test_rejects_min_total_rows_per_year_without_year_col_index(
            self) -> None:
        with self.assertRaisesRegex(ValueError, 'min_total_rows_per_year'):
            _spec(min_total_rows_per_year=5)

    def test_rejects_min_total_rows_per_year_below_one(self) -> None:
        with self.assertRaisesRegex(ValueError, 'min_total_rows_per_year'):
            _spec(year_col_index=1, min_total_rows_per_year=0)


class ParseTableMetadataTest(unittest.TestCase):

    def test_parses_form_inputs_axes_items_and_sorted_years(self) -> None:
        html = _sample_html(
            years=(2026, 2024, 2025),
            default_period='defaultPeriodArr.Y = ["2024", \'2025\'];',
            extra_script='var defaultClassId = "C1";',
        )
        meta = kosis_metadata.parse_table_metadata(html, 'DT_001')
        self.assertEqual(meta.form_data['note'], 'A & B')
        self.assertEqual(meta.form_data['sort'], 'asc')
        self.assertNotIn('opt', meta.form_data)
        self.assertEqual(meta.class_ids, ['C1'])
        self.assertEqual(meta.item_ids, ['T1'])
        self.assertEqual(meta.row_axis, 'C1')
        self.assertEqual(meta.col_axis, 'TIME')
        self.assertEqual(meta.available_years, [2024, 2025, 2026])
        self.assertEqual(meta.default_period_years, [2024, 2025])

    def test_falls_back_to_latest_year_when_default_period_absent(self) -> None:
        html = _sample_html(years=(2023, 2027), default_period='')
        meta = kosis_metadata.parse_table_metadata(html, 'DT_001')
        self.assertEqual(meta.default_period_years, [2027])

    def test_falls_back_to_default_temp_items_when_item_id_absent(self) -> None:
        html = _sample_html().replace(
            'obj.targetId = "ITM_ID"; obj.targetValue = "T1";',
            '',
        )
        meta = kosis_metadata.parse_table_metadata(html, 'DT_001')
        self.assertEqual(meta.item_ids, ['T1'])
        self.assertEqual(meta.default_item_ids, ['T1'])

    def test_dedups_codes_per_class_and_per_level_independently(self) -> None:
        html = _sample_html(extra_script='defaultTempClass.push("C1^2#00");'
                            'defaultTempClass.push("C1^2#00");',)
        meta = kosis_metadata.parse_table_metadata(html, 'DT_001')
        self.assertEqual(meta.default_class_codes['C1'], ['00'])
        self.assertEqual(meta.default_class_entries['C1'], [(1, '00')])
        self.assertEqual(meta.default_class_by_level[('C1', 1)], ['00'])
        self.assertEqual(meta.default_class_by_level[('C1', 2)], ['00'])

    def test_rejects_missing_param_info_form(self) -> None:
        with self.assertRaisesRegex(kosis_metadata.KosisDownloadError,
                                    'ParamInfo'):
            kosis_metadata.parse_table_metadata('<p>error</p>', 'DT_001')

    def test_rejects_malformed_default_temp_class_entry(self) -> None:
        html = _sample_html().replace('C1^1#00', 'BROKEN')
        with self.assertRaisesRegex(kosis_metadata.KosisDownloadError,
                                    'defaultTempClass'):
            kosis_metadata.parse_table_metadata(html, 'DT_001')

    def test_rejects_non_integer_class_level(self) -> None:
        html = _sample_html().replace('lvl = "1"', 'lvl = "X"')
        with self.assertRaisesRegex(kosis_metadata.KosisDownloadError,
                                    'classLvlObj level'):
            kosis_metadata.parse_table_metadata(html, 'DT_001')

    def test_rejects_duplicate_class_level_entry(self) -> None:
        dup = ('classLvlObj.objVarId = "C1"; classLvlObj.lvl = "1"; '
               'classLvlObj.lvlCnt = "1";')
        html = _sample_html(extra_script=dup)
        with self.assertRaisesRegex(kosis_metadata.KosisDownloadError,
                                    'duplicate classLvlObj'):
            kosis_metadata.parse_table_metadata(html, 'DT_001')

    def test_rejects_missing_required_metadata_fields(self) -> None:
        html = _sample_html(years=())
        with self.assertRaisesRegex(kosis_metadata.KosisDownloadError,
                                    'available_years'):
            kosis_metadata.parse_table_metadata(html, 'DT_001')

    def test_rejects_missing_class_level_counts(self) -> None:
        html = _sample_html().replace(
            'classLvlObj.objVarId = "C1"; classLvlObj.lvl = "1"; '
            'classLvlObj.lvlCnt = "1";',
            '',
        )
        with self.assertRaisesRegex(kosis_metadata.KosisDownloadError,
                                    'missing classLvlObj counts'):
            kosis_metadata.parse_table_metadata(html, 'DT_001')


class ParseTreeInfoEntriesTest(unittest.TestCase):

    def test_parses_deduped_entries_and_uses_fallback(self) -> None:
        tree_html = ('var tempClassArr = new Array();'
                     'var tempClassArr = new Array;'
                     'obj.lvlInfo = "1"; obj.value = "A1"+"@";'
                     'obj.lvlInfo = "2"; obj.value = "A2"+"@";'
                     'obj.lvlInfo = "2"; obj.value = "A2"+"@";')
        fallback = {'C1': [(1, '00')], 'C2': [(1, 'A1')]}
        totals = {'C1': 1, 'C2': 2}
        entries = kosis_metadata.parse_tree_info_entries(
            tree_html, ['C1', 'C2'], fallback, totals, 'DT_001')
        self.assertEqual(entries['C1'], [(1, '00')])
        self.assertEqual(entries['C2'], [(1, 'A1'), (2, 'A2')])

    def test_uses_none_level_when_lvl_info_missing(self) -> None:
        tree_html = 'var tempClassArr = new Array; obj.value = "A1"+"@";'
        entries = kosis_metadata.parse_tree_info_entries(
            tree_html, ['C1'], {}, {'C1': 1}, 'DT_001')
        self.assertEqual(entries['C1'], [(None, 'A1')])

    def test_rejects_too_few_temp_class_arr_blocks(self) -> None:
        with self.assertRaisesRegex(kosis_metadata.KosisDownloadError,
                                    'tempClassArr'):
            kosis_metadata.parse_tree_info_entries('<html>error</html>', ['C1'],
                                                   {}, {'C1': 1}, 'DT_001')

    def test_rejects_missing_class_level_total(self) -> None:
        tree_html = 'var tempClassArr = new Array; obj.value = "A1"+"@";'
        with self.assertRaisesRegex(kosis_metadata.KosisDownloadError,
                                    'missing classLvlObj total'):
            kosis_metadata.parse_tree_info_entries(tree_html, ['C1'], {}, {},
                                                   'DT_001')

    def test_rejects_fewer_entries_than_expected_total(self) -> None:
        tree_html = 'var tempClassArr = new Array; obj.value = "A1"+"@";'
        with self.assertRaisesRegex(kosis_metadata.KosisDownloadError,
                                    'expected at least 2'):
            kosis_metadata.parse_tree_info_entries(tree_html, ['C1'], {},
                                                   {'C1': 2}, 'DT_001')


class ApplyClassSelectionTest(unittest.TestCase):

    def test_returns_all_codes_for_none_or_empty_selection(self) -> None:
        entries = [(1, '00'), (2, '11')]
        self.assertEqual(
            kosis_metadata.apply_class_selection(entries, None, 'C1', 'DT_001'),
            ['00', '11'],
        )
        self.assertEqual(
            kosis_metadata.apply_class_selection(
                entries, kosis_metadata.ClassSelection(), 'C1', 'DT_001'),
            ['00', '11'],
        )

    def test_filters_by_levels_and_extra_level_prefixes(self) -> None:
        entries = [(1, '00'), (2, '110'), (3, '1101'), (3, '3101')]
        sel = kosis_metadata.ClassSelection(levels=(1, 2),
                                            extra_level_prefixes=((3,
                                                                   ('11',)),))
        self.assertEqual(
            kosis_metadata.apply_class_selection(entries, sel, 'C1', 'DT_001'),
            ['00', '110', '1101'],
        )

    def test_returns_explicit_codes_in_requested_order(self) -> None:
        entries = [(1, '00'), (1, '11'), (2, '22')]
        sel = kosis_metadata.ClassSelection(codes=('22', '00'))
        self.assertEqual(
            kosis_metadata.apply_class_selection(entries, sel, 'C1', 'DT_001'),
            ['22', '00'],
        )

    def test_rejects_empty_entries_with_value_error(self) -> None:
        with self.assertRaisesRegex(ValueError, 'non-empty'):
            kosis_metadata.apply_class_selection([], None, 'C1', 'DT_001')

    def test_rejects_missing_requested_codes(self) -> None:
        sel = kosis_metadata.ClassSelection(codes=('99',))
        with self.assertRaisesRegex(kosis_metadata.KosisDownloadError,
                                    'missing requested codes'):
            kosis_metadata.apply_class_selection([(1, '00')], sel, 'C1',
                                                 'DT_001')

    def test_rejects_none_level_when_filtering_by_level(self) -> None:
        sel = kosis_metadata.ClassSelection(levels=(1,))
        with self.assertRaisesRegex(kosis_metadata.KosisDownloadError,
                                    'lvlInfo'):
            kosis_metadata.apply_class_selection([(None, '00')], sel, 'C1',
                                                 'DT_001')

    def test_rejects_selection_matching_zero_codes(self) -> None:
        sel = kosis_metadata.ClassSelection(levels=(2,))
        with self.assertRaisesRegex(kosis_metadata.KosisDownloadError,
                                    'matched 0 codes'):
            kosis_metadata.apply_class_selection([(1, '00')], sel, 'C1',
                                                 'DT_001')


if __name__ == '__main__':
    unittest.main()
