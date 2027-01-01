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
"""Hermetic unit tests for statvar_imports/india_nhm/geo_resolver.py."""

import csv
import os
import tempfile
import unittest

from statvar_imports.india_nhm import geo_resolver

_LGD_COLUMNS = (
    'StateName',
    'DistrictCode',
    'DistrictName',
    'AlternateLabel',
    'dcid',
)


def _write_lgd_csv(path: str, rows: list) -> None:
    """Writes a synthetic LGD district crosswalk CSV."""
    with open(path, mode='w', encoding='utf-8', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(_LGD_COLUMNS)
        writer.writerows(rows)


class NormalizeLgdStateNameTest(unittest.TestCase):

    def test_blank_and_whitespace_return_empty_string(self):
        self.assertEqual(geo_resolver.normalize_lgd_state_name(''), '')
        self.assertEqual(geo_resolver.normalize_lgd_state_name('   '), '')

    def test_variant_spellings_map_to_canonical_lgd_state(self):
        self.assertEqual(geo_resolver.normalize_lgd_state_name('Orissa'),
                         'ODISHA')
        self.assertEqual(
            geo_resolver.normalize_lgd_state_name('Jammu & Kashmir'),
            'JAMMU AND KASHMIR',
        )
        self.assertEqual(geo_resolver.normalize_lgd_state_name('Jharkhand#'),
                         'JHARKHAND')

    def test_merged_ut_names_normalize_to_combined_lgd_state(self):
        expected = 'THE DADRA AND NAGAR HAVELI AND DAMAN AND DIU'
        self.assertEqual(
            geo_resolver.normalize_lgd_state_name('Dadra & Nagar Haveli'),
            expected,
        )
        self.assertEqual(
            geo_resolver.normalize_lgd_state_name('Daman & Diu'),
            expected,
        )
        self.assertEqual(
            geo_resolver.normalize_lgd_state_name(
                'Dadra and Nagar Haveli and Daman and Diu'),
            expected,
        )

    def test_country_and_unknown_labels_return_uppercased_text(self):
        self.assertEqual(geo_resolver.normalize_lgd_state_name('All India'),
                         'ALL INDIA')
        self.assertEqual(
            geo_resolver.normalize_lgd_state_name('  Custom Region  '),
            'CUSTOM REGION',
        )


class LgdDistrictResolverLoadTest(unittest.TestCase):

    def setUp(self):
        super().setUp()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def test_rejects_row_with_missing_dcid(self):
        csv_path = os.path.join(self.tmpdir.name, 'missing_dcid.csv')
        _write_lgd_csv(csv_path, [['BIHAR', '189', 'AURANGABAD', '', '']])

        with self.assertRaisesRegex(ValueError, 'Missing DCID'):
            geo_resolver.LgdDistrictResolver(csv_path)

    def test_rejects_conflicting_dcids_for_same_padded_code(self):
        csv_path = os.path.join(self.tmpdir.name, 'conflict.csv')
        _write_lgd_csv(
            csv_path,
            [
                ['BIHAR', '7', 'DISTRICT A', '', 'wikidataId/Q1'],
                ['BIHAR', '007', 'DISTRICT B', '', 'wikidataId/Q2'],
            ],
        )

        with self.assertRaisesRegex(ValueError, 'Conflicting DCIDs'):
            geo_resolver.LgdDistrictResolver(csv_path)

    def test_rejects_empty_crosswalk_csv(self):
        csv_path = os.path.join(self.tmpdir.name, 'empty.csv')
        _write_lgd_csv(csv_path, [])

        with self.assertRaisesRegex(ValueError, 'Loaded 0 districts'):
            geo_resolver.LgdDistrictResolver(csv_path)


class LgdDistrictResolverResolveTest(unittest.TestCase):

    def setUp(self):
        super().setUp()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def _make_resolver(self, rows: list) -> geo_resolver.LgdDistrictResolver:
        csv_path = os.path.join(self.tmpdir.name, 'lgd.csv')
        _write_lgd_csv(csv_path, rows)
        return geo_resolver.LgdDistrictResolver(csv_path)

    def test_resolves_explicit_district_aliases(self):
        resolver = self._make_resolver([
            ['BIHAR', '189', 'AURANGABAD', '', 'wikidataId/Q43086'],
        ])

        self.assertEqual(resolver.resolve('Uttar Pradesh', 'Allahabad'), '120')
        self.assertEqual(resolver.resolve('NCT of Delhi', 'East'), '078')
        self.assertEqual(resolver.resolve('Sikkim', 'East'), '225')
        self.assertEqual(resolver.resolve('Chattisgarh', 'Kawardha'), '382')
        self.assertEqual(resolver.resolve('West Bengal', 'Haora'), '313')

    def test_falls_back_between_jammu_and_kashmir_and_ladakh(self):
        resolver = self._make_resolver([
            ['JAMMU AND KASHMIR', '1', 'ANANTNAG', '', 'wikidataId/Q2982349'],
            ['LADAKH', '6', 'KARGIL', '', 'wikidataId/Q1650798'],
        ])

        self.assertEqual(resolver.resolve('Jammu and Kashmir', 'Kargil'), '006')
        self.assertEqual(resolver.resolve('Ladakh', 'Anantnag'), '001')

    def test_falls_back_between_andhra_pradesh_and_telangana(self):
        resolver = self._make_resolver([
            ['ANDHRA PRADESH', '502', 'ANANTAPUR', '', 'wikidataId/Q15212'],
            ['TELANGANA', '540', 'WARANGAL', '', 'wikidataId/Q15394'],
        ])

        self.assertEqual(resolver.resolve('Andhra Pradesh', 'Warangal'), '540')
        self.assertEqual(resolver.resolve('Telangana', 'Anantapur'), '502')

    def test_resolves_merged_ut_districts_via_normalized_state_name(self):
        combined_ut = 'THE DADRA AND NAGAR HAVELI AND DAMAN AND DIU'
        resolver = self._make_resolver([
            [combined_ut, '495', 'DAMAN', '', 'wikidataId/Q66710'],
            [
                combined_ut, '496', 'DADRA AND NAGAR HAVELI', '',
                'wikidataId/Q46107'
            ],
        ])

        self.assertEqual(resolver.resolve('Dadra and Nagar Haveli', 'Daman'),
                         '495')
        self.assertEqual(
            resolver.resolve('Daman and Diu', 'Dadra and Nagar Haveli'), '496')

    def test_exact_alternate_label_matches_directly(self):
        resolver = self._make_resolver([
            ['KARNATAKA', '102', 'BAGALKOT', 'OLD NAME', 'wikidataId/Q102'],
        ])

        self.assertEqual(resolver.resolve('Karnataka', 'OLD NAME'), '102')

    def test_alphanumeric_match_beats_fuzzy_district_name(self):
        resolver = self._make_resolver([
            ['KARNATAKA', '100', 'NORTH-EASTE', '', 'wikidataId/Q100'],
            ['KARNATAKA', '101', 'NORTH EAST', '', 'wikidataId/Q101'],
        ])

        self.assertEqual(resolver.resolve('Karnataka', 'NORTH-EAST'), '101')

    def test_fuzzy_district_name_beats_closer_alternate_label(self):
        resolver = self._make_resolver([
            ['KARNATAKA', '102', 'BAGALKOT', '', 'wikidataId/Q102'],
            ['KARNATAKA', '103', 'MYSURU', 'BAGALKOTEE', 'wikidataId/Q103'],
        ])

        # 'BAGALKOTE' is closer to 'BAGALKOTEE' (0.947) than 'BAGALKOT' (0.941),
        # but fuzzy DistrictName lookup runs before fuzzy AlternateLabel lookup.
        self.assertEqual(resolver.resolve('Karnataka', 'BAGALKOTE'), '102')

    def test_fuzzy_alternate_label_matches_when_no_district_name_matches(self):
        resolver = self._make_resolver([
            [
                'KARNATAKA', '104', 'VIJAYAPURA', 'BELGAUMTOWN',
                'wikidataId/Q104'
            ],
        ])

        self.assertEqual(resolver.resolve('Karnataka', 'BELGAUMTOW'), '104')

    def test_returns_none_below_fuzzy_cutoff(self):
        resolver = self._make_resolver([
            ['KARNATAKA', '102', 'BAGALKOT', '', 'wikidataId/Q102'],
        ])

        self.assertIsNone(resolver.resolve('Karnataka', 'COMPLETELY UNRELATED'))

    def test_first_entry_wins_for_exact_key_collision(self):
        resolver = self._make_resolver([
            ['BIHAR', '201', 'ALPHA', 'SHARED', 'wikidataId/Q201'],
            ['BIHAR', '202', 'SHARED', '', 'wikidataId/Q202'],
        ])

        self.assertEqual(resolver.resolve('Bihar', 'SHARED'), '201')

    def test_first_entry_wins_for_alphanumeric_collision(self):
        resolver = self._make_resolver([
            ['BIHAR', '203', 'A-B', '', 'wikidataId/Q203'],
            ['BIHAR', '204', 'A B', '', 'wikidataId/Q204'],
        ])

        self.assertEqual(resolver.resolve('Bihar', 'A.B'), '203')

    def test_first_entry_wins_for_fuzzy_district_name_collision(self):
        resolver = self._make_resolver([
            ['BIHAR', '205', 'KALABURAGI', '', 'wikidataId/Q205'],
            ['BIHAR', '206', 'KALABURAGI', '', 'wikidataId/Q206'],
        ])

        self.assertEqual(resolver.resolve('Bihar', 'KALABURAGII'), '205')

    def test_first_entry_wins_for_fuzzy_alternate_label_collision(self):
        resolver = self._make_resolver([
            ['BIHAR', '207', 'ONE', 'GULBARGA', 'wikidataId/Q207'],
            ['BIHAR', '208', 'TWO', 'GULBARGA', 'wikidataId/Q208'],
        ])

        self.assertEqual(resolver.resolve('Bihar', 'GULBARGAA'), '207')

    def test_primary_state_entry_beats_fallback_state_entry(self):
        resolver = self._make_resolver([
            ['ANDHRA PRADESH', '301', 'PRIMARY', '', 'wikidataId/Q301'],
            ['TELANGANA', '302', 'PRIMARY', '', 'wikidataId/Q302'],
        ])

        self.assertEqual(resolver.resolve('Andhra Pradesh', 'PRIMARY'), '301')
        self.assertEqual(resolver.resolve('Telangana', 'PRIMARY'), '302')


class InferBlockStateTest(unittest.TestCase):

    def setUp(self):
        super().setUp()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def _make_resolver(self, rows: list) -> geo_resolver.LgdDistrictResolver:
        csv_path = os.path.join(self.tmpdir.name, 'lgd.csv')
        _write_lgd_csv(csv_path, rows)
        return geo_resolver.LgdDistrictResolver(csv_path)

    def test_sikkim_shortcut_applies_to_four_or_fewer_directional_names(self):
        resolver = self._make_resolver([
            ['DELHI', '78', 'EAST', '', 'wikidataId/Q107960'],
            ['DELHI', '80', 'NORTH', '', 'wikidataId/Q693367'],
        ])

        state = resolver.infer_block_state(['East', 'North', 'South', 'West'])

        self.assertEqual(state, 'SIKKIM')

    def test_more_than_four_directional_names_bypass_sikkim_shortcut(self):
        resolver = self._make_resolver([
            ['DELHI', '78', 'EAST', '', 'wikidataId/Q107960'],
            ['DELHI', '80', 'NORTH', '', 'wikidataId/Q693367'],
            ['DELHI', '86', 'EAST DISTRICT', '', 'wikidataId/Q86'],
        ])

        state = resolver.infer_block_state(
            ['East', 'North', 'South', 'West', 'East District'])

        self.assertEqual(state, 'DELHI')

    def test_majority_vote_includes_fuzzy_matches(self):
        resolver = self._make_resolver([
            ['JAMMU AND KASHMIR', '1', 'ANANTNAG', '', 'wikidataId/Q2982349'],
            ['JAMMU AND KASHMIR', '3', 'BARAMULLA', '', 'wikidataId/Q1912057'],
            ['BIHAR', '189', 'AURANGABAD', '', 'wikidataId/Q43086'],
        ])

        state = resolver.infer_block_state(
            ['Anantnaag', 'Baramulla', 'Aurangabad'])

        self.assertEqual(state, 'JAMMU AND KASHMIR')

    def test_returns_unknown_for_unmatched_or_empty_block(self):
        resolver = self._make_resolver([
            ['BIHAR', '189', 'AURANGABAD', '', 'wikidataId/Q43086'],
        ])

        self.assertEqual(resolver.infer_block_state(['No Such District']),
                         'UNKNOWN')
        self.assertEqual(resolver.infer_block_state([]), 'UNKNOWN')


if __name__ == '__main__':
    unittest.main()
