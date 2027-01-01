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
"""Unit tests for India MoSPI NAS baseline_merge public helpers."""

from pathlib import Path
import tempfile
import unittest

import pandas as pd

from statvar_imports.india_mospi.india_national_accounts_statistics import baseline_merge


class BaselineHelpersTest(unittest.TestCase):
    """Tests fiscal year conversion and place-name mapping loaders."""

    def setUp(self):
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp_path = Path(self._tmpdir.name)

    def test_end_year_to_fiscal_year_converts_valid_years(self):
        self.assertEqual(baseline_merge.end_year_to_fiscal_year('2026'),
                         '2025-26')
        self.assertEqual(baseline_merge.end_year_to_fiscal_year(' 2000 '),
                         '1999-00')
        self.assertEqual(baseline_merge.end_year_to_fiscal_year('2001'),
                         '2000-01')

    def test_end_year_to_fiscal_year_rejects_invalid_input(self):
        for bad in ('', '26', '2025-26', '2026a'):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError,
                                            'Expected 4-digit year'):
                    baseline_merge.end_year_to_fiscal_year(bad)

    def test_load_dcid_to_place_name_prefers_first_row_and_strips_prefixes(
            self):
        places_csv = self.tmp_path / 'places.csv'
        places_csv.write_text(
            'place_name,dcid\n Assam ,dcid:wikidataId/Q1164\n'
            'Dadra & Nagar Haveli,wikidataId/Q77997266\n'
            'Dadra & Nagar Haveli & Daman & Diu,dcs:wikidataId/Q77997266\n'
            ',wikidataId/Q1185\n',
            encoding='utf-8',
        )

        mapping = baseline_merge.load_dcid_to_place_name(str(places_csv))

        self.assertEqual(
            mapping, {
                'wikidataId/Q1164': 'Assam',
                'wikidataId/Q77997266': 'Dadra & Nagar Haveli',
            })

    def test_load_place_name_canonicalizer_maps_aliases_to_first_row(self):
        places_csv = self.tmp_path / 'places.csv'
        places_csv.write_text(
            'place_name,dcid\nAssam,wikidataId/Q1164\nASSAM,wikidataId/Q1164\n'
            'Jammu & Kashmir,wikidataId/Q66278313\n'
            'Jammu & Kashmir-UT*,wikidataId/Q66278313\n',
            encoding='utf-8',
        )

        canonical = baseline_merge.load_place_name_canonicalizer(
            str(places_csv))

        self.assertEqual(canonical['ASSAM'], 'Assam')
        self.assertEqual(canonical['Jammu & Kashmir-UT*'], 'Jammu & Kashmir')


class BaselineConversionTest(unittest.TestCase):
    """Tests baseline DataFrame conversion, Ladakh repair, and CSV loading."""

    _OBS_COLS = [
        'observationDate',
        'observationAbout',
        'variableMeasured',
        'value',
        'measurementMethod',
    ]

    def setUp(self):
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.places_csv = Path(self._tmpdir.name) / 'places.csv'
        self.places_csv.write_text('place_name,dcid\nAssam,wikidataId/Q1164\n',
                                   encoding='utf-8')

    def _obs(
        self,
        statvar: str = '',
        value: str = '100',
        date: str = '2025',
        about: str = 'country/IND',
        method: str = 'MOSPIFirstAdvanceEstimates',
    ) -> dict[str, str]:
        return {
            'observationDate': date,
            'observationAbout': about,
            'variableMeasured': statvar,
            'value': value,
            'measurementMethod': method,
        }

    def _df(self, *rows: dict[str, str]) -> pd.DataFrame:
        return pd.DataFrame(list(rows), columns=self._OBS_COLS, dtype=str)

    def test_convert_gdp_merges_nominal_and_real_newest_first(self):
        nom = 'dcid:Amount_EconomicActivity_GrossDomesticProduction_Nominal'
        real = 'dcs:Amount_EconomicActivity_GrossDomesticProduction_RealValue'
        df_nom = self._df(self._obs(nom, '235973', '2022'),
                          self._obs(nom, '330000', '2025'))
        df_real = self._df(self._obs(real, '149258', '2022'),
                           self._obs(real, 'NA', '2025'))

        result = baseline_merge.convert_gdp_prod_dfs([df_nom, df_real])

        self.assertEqual(list(result['year']), ['2024-25', '2021-22'])
        by_year = result.set_index('year')
        self.assertEqual(by_year.loc['2024-25', 'constant_price'], '')
        self.assertEqual(by_year.loc['2021-22', 'current_price'], '235973')
        self.assertEqual(by_year.loc['2021-22', 'constant_price'], '149258')

    def test_convert_gdp_rejects_unknown_measurement_method(self):
        sv = 'Amount_EconomicActivity_GrossDomesticProduction_Nominal'
        df = self._df(self._obs(sv, method='UnknownMethod'))

        with self.assertRaisesRegex(ValueError,
                                    'Unknown GDP measurementMethod'):
            baseline_merge.convert_gdp_prod_dfs([df])

    def test_convert_gdp_rejects_unknown_statvar(self):
        df = self._df(self._obs('Unknown_GDP_StatVar'))

        with self.assertRaisesRegex(ValueError, 'Unknown GDP StatVar'):
            baseline_merge.convert_gdp_prod_dfs([df])

    def test_convert_gva_merges_nominal_and_real(self):
        nom = 'Nominal_Amount_EconomicActivity_GrossValueAdded_ManufacturingSector'
        real = 'RealValue_Amount_EconomicActivity_GrossValueAdded_ManufacturingSector'
        df = self._df(self._obs(nom, '450000'), self._obs(real, '310000'))

        std_df, third_df = baseline_merge.convert_gva_prod_dfs([df])

        self.assertTrue(third_df.empty)
        row = std_df.set_index('industry').loc['Manufacturing']
        self.assertEqual(row['current_price'], '450000')
        self.assertEqual(row['constant_price'], '310000')

    def test_convert_gva_splits_third_revised_into_second_table(self):
        sv = 'Nominal_Amount_EconomicActivity_GrossValueAdded_ManufacturingSector'
        df = self._df(
            self._obs(sv, method='MOSPIFirstAdvanceEstimates'),
            self._obs(sv, method='MOSPIThirdRevisedEstimates'),
        )

        std_df, third_df = baseline_merge.convert_gva_prod_dfs([df])

        self.assertEqual(list(std_df['revision']), ['First Advance Estimates'])
        self.assertEqual(list(third_df['revision']),
                         ['Third Revised Estimates'])

    def test_convert_gva_uses_method_specific_industry_names(self):
        sv = 'Nominal_Amount_EconomicActivity_GrossValueAdded_FinanceService'
        df = self._df(
            self._obs(sv, method='MOSPIProvisionalEstimates'),
            self._obs(sv, method='MOSPISecondRevisedEstimates'),
        )

        std_df, _ = baseline_merge.convert_gva_prod_dfs([df])

        by_rev = std_df.set_index('revision')['industry']
        self.assertEqual(by_rev['Provisional Estimates'],
                         'Financial, Real Estate & Professional Services')
        self.assertEqual(by_rev['Second Revised Estimates'],
                         'Financial Services')

    def test_convert_gva_rejects_unknown_measurement_method(self):
        sv = 'Nominal_Amount_EconomicActivity_GrossValueAdded'
        df = self._df(self._obs(sv, method='BadMethod'))

        with self.assertRaisesRegex(ValueError,
                                    'Unknown GVA measurementMethod'):
            baseline_merge.convert_gva_prod_dfs([df])

    def test_convert_gva_rejects_unknown_statvar(self):
        df = self._df(self._obs('Unknown_GVA_StatVar'))

        with self.assertRaisesRegex(ValueError, 'Unrecognized GVA StatVar'):
            baseline_merge.convert_gva_prod_dfs([df])

    def test_repair_ladakh_bug_reassigns_without_mutating_input(self):
        corrupted = self._df(
            self._obs(about=f'dcid:{baseline_merge.LADAKH_DCID}'),
            self._obs(about='wikidataId/Q1164'),
        )

        repaired = baseline_merge.repair_gsdp_constant_ladakh_bug(corrupted)

        self.assertEqual(
            list(corrupted['observationAbout']),
            [f'dcid:{baseline_merge.LADAKH_DCID}', 'wikidataId/Q1164'],
        )
        self.assertEqual(
            list(repaired['observationAbout']),
            [baseline_merge.PUDUCHERRY_DCID, 'wikidataId/Q1164'],
        )

    def test_repair_ladakh_bug_is_noop_when_puducherry_present(self):
        df = self._df(
            self._obs(about=baseline_merge.LADAKH_DCID),
            self._obs(about=baseline_merge.PUDUCHERRY_DCID),
        )

        result = baseline_merge.repair_gsdp_constant_ladakh_bug(df)

        self.assertEqual(
            list(result['observationAbout']),
            [baseline_merge.LADAKH_DCID, baseline_merge.PUDUCHERRY_DCID],
        )

    def test_repair_ladakh_bug_is_noop_when_ladakh_absent(self):
        df = self._df(self._obs(about='wikidataId/Q1164'))

        result = baseline_merge.repair_gsdp_constant_ladakh_bug(df)

        self.assertEqual(list(result['observationAbout']), ['wikidataId/Q1164'])

    def test_convert_gsdp_splits_monetary_and_growth_rate_tables(self):
        nom = 'Amount_EconomicActivity_GrossDomesticProduction_Nominal'
        real = 'Amount_EconomicActivity_GrossDomesticProduction_RealValue'
        gr = 'RealValue_GrowthRate_Amount_EconomicActivity_GrossDomesticProduction'
        assam = 'wikidataId/Q1164'
        const_df = self._df(self._obs(real, '337933', about=assam),
                            self._obs(gr, '7.96', about=assam))
        curr_df = self._df(self._obs(nom, '643667', about=assam))

        gsdp_df, growth_df = baseline_merge.convert_gsdp_prod_dfs(
            const_df, curr_df, {assam: 'Assam'})

        gsdp = gsdp_df.set_index('state').loc['Assam']
        rate = growth_df.set_index('state').loc['Assam']
        self.assertEqual(
            (gsdp['unit'], gsdp['current_price'], gsdp['constant_price']),
            ('INR', '643667', '337933'))
        self.assertEqual((rate['unit'], rate['constant_price']), ('%', '7.96'))

    def test_convert_gsdp_rejects_unmapped_place_dcid(self):
        nom = 'Amount_EconomicActivity_GrossDomesticProduction_Nominal'
        curr_df = self._df(self._obs(nom, about='wikidataId/Q999999'))

        with self.assertRaisesRegex(ValueError,
                                    'Unmapped GSDP observationAbout DCID'):
            baseline_merge.convert_gsdp_prod_dfs(self._df(), curr_df, {})

    def test_convert_gsdp_rejects_unknown_statvar(self):
        curr_df = self._df(
            self._obs('Unknown_GSDP_StatVar', about='wikidataId/Q1164'))

        with self.assertRaisesRegex(ValueError, 'Unknown GSDP StatVar'):
            baseline_merge.convert_gsdp_prod_dfs(self._df(), curr_df,
                                                 {'wikidataId/Q1164': 'Assam'})

    def test_load_baselines_prefers_primary_filename_over_fallback(self):
        sv = 'Nominal_Amount_EconomicActivity_GrossValueAdded_ManufacturingSector'
        files = {
            'GVA_FristAdvanceEstimates_output.csv':
                self._df(self._obs(sv, '41')),
            'GVA_FirstAdvanceEstimates_output.csv':
                self._df(self._obs(sv, '99')),
        }

        tables = baseline_merge.load_legacy_baselines(
            '/baseline/dir/',
            places_csv=str(self.places_csv),
            read_csv_fn=lambda p: files.get(Path(p).name, self._df()),
        )

        row = tables['india_nas_gva.csv'].set_index(
            'industry').loc['Manufacturing']
        self.assertEqual(row['current_price'], '41')

    def test_load_baselines_falls_back_when_primary_filename_is_absent(self):
        sv = 'Nominal_Amount_EconomicActivity_GrossValueAdded_ManufacturingSector'
        files: dict[str, pd.DataFrame | None] = {
            'GVA_FristAdvanceEstimates_output.csv':
                None,
            'GVA_FirstAdvanceEstimates_output.csv':
                self._df(self._obs(sv, '42')),
        }

        tables = baseline_merge.load_legacy_baselines(
            '/baseline/dir',
            places_csv=str(self.places_csv),
            read_csv_fn=lambda p: files.get(Path(p).name, self._df()),
        )

        row = tables['india_nas_gva.csv'].set_index(
            'industry').loc['Manufacturing']
        self.assertEqual(row['current_price'], '42')

    def test_load_baselines_raises_when_required_csv_is_missing(self):
        with self.assertRaisesRegex(FileNotFoundError, 'GDP_ANNUAL.csv'):
            baseline_merge.load_legacy_baselines(
                '/baseline/dir',
                places_csv=str(self.places_csv),
                read_csv_fn=lambda p: None,
            )


class MergeRecordsTest(unittest.TestCase):
    """Tests precision preservation, cell merging, pruning, and ordering."""

    _COLS = ['year', 'state', 'current_price', 'constant_price', 'unit']
    _KEYS = ['year', 'state']

    def _row(
        self,
        year: str = '2024-25',
        state: str = 'Assam',
        current: str = '',
        constant: str = '',
        unit: str = 'INR',
    ) -> dict[str, str]:
        return {
            'year': year,
            'state': state,
            'current_price': current,
            'constant_price': constant,
            'unit': unit,
        }

    def _df(self, *rows: dict[str, str]) -> pd.DataFrame:
        return pd.DataFrame(list(rows), columns=self._COLS, dtype=str)

    def test_keeps_higher_precision_baseline_over_coarser_live_inr(self):
        baseline = self._df(
            self._row(current='296577447350678', constant='232147032278018.25'))
        live = self._df(
            self._row(current='296577440000000', constant='232147030000000'))

        merged = baseline_merge.merge_records(baseline, live, self._COLS,
                                              self._KEYS)

        row = merged.set_index('state').loc['Assam']
        self.assertEqual(row['current_price'], '296577447350678')
        self.assertEqual(row['constant_price'], '232147032278018.25')

    def test_keeps_higher_precision_baseline_over_coarser_live_percent(self):
        baseline = self._df(
            self._row(current='12.85', constant='-8.15', unit='%'))
        live = self._df(self._row(current='12.9', constant='-8.1', unit='%'))

        merged = baseline_merge.merge_records(baseline, live, self._COLS,
                                              self._KEYS)

        row = merged.set_index('state').loc['Assam']
        self.assertEqual(row['current_price'], '12.85')
        self.assertEqual(row['constant_price'], '-8.15')

    def test_updates_baseline_on_genuine_revision(self):
        baseline = self._df(self._row(current='6600000000000'))
        live = self._df(self._row(current='7000000000000'))

        merged = baseline_merge.merge_records(baseline, live, self._COLS,
                                              self._KEYS)

        row = merged.set_index('state').loc['Assam']
        self.assertEqual(row['current_price'], '7000000000000')

    def test_does_not_overwrite_baseline_with_empty_or_placeholder_live(self):
        baseline = self._df(
            self._row(current='6436674500000', constant='3379332000000'))
        live = self._df(self._row(current='', constant='NA'))

        merged = baseline_merge.merge_records(baseline, live, self._COLS,
                                              self._KEYS)

        row = merged.set_index('state').loc['Assam']
        self.assertEqual(row['current_price'], '6436674500000')
        self.assertEqual(row['constant_price'], '3379332000000')

    def test_fills_empty_baseline_cell_from_live(self):
        baseline = self._df(self._row(current='8500000000000'))
        live = self._df(self._row(constant='4100000000000'))

        merged = baseline_merge.merge_records(baseline, live, self._COLS,
                                              self._KEYS)

        row = merged.set_index('state').loc['Assam']
        self.assertEqual(row['current_price'], '8500000000000')
        self.assertEqual(row['constant_price'], '4100000000000')

    def test_drops_all_empty_rows_and_sorts_newest_first(self):
        baseline = self._df(
            self._row('2023-24', 'Assam', current='100'),
            self._row('2022-23', 'Goa'),
        )
        live = self._df(
            self._row('2025-26', 'Bihar', current='200'),
            self._row('2025-26', 'Sikkim', current='-'),
        )

        merged = baseline_merge.merge_records(baseline, live, self._COLS,
                                              self._KEYS)

        self.assertEqual(list(zip(merged['year'], merged['state'])),
                         [('2025-26', 'Bihar'), ('2023-24', 'Assam')])

    def test_handles_none_and_empty_dataframes(self):
        single = self._df(self._row(current='100'))
        empty = self._df()

        only_base = baseline_merge.merge_records(single, None, self._COLS,
                                                 self._KEYS)
        only_live = baseline_merge.merge_records(empty, single, self._COLS,
                                                 self._KEYS)
        both_none = baseline_merge.merge_records(None, None, self._COLS,
                                                 self._KEYS)

        self.assertEqual(len(only_base), 1)
        self.assertEqual(len(only_live), 1)
        self.assertTrue(both_none.empty)
        self.assertEqual(list(both_none.columns), self._COLS)


if __name__ == '__main__':
    unittest.main()
