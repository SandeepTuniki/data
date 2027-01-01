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
"""Direct unit tests for India MoSPI NAS baseline_merge helpers."""

from pathlib import Path
import tempfile
import unittest

import pandas as pd

from statvar_imports.india_mospi.india_national_accounts_statistics import baseline_merge

_PROD_COLUMNS = [
    'observationDate',
    'observationAbout',
    'variableMeasured',
    'value',
    'unit',
    'measurementMethod',
    'observationPeriod',
]


def _prod_df(rows: list[dict[str, str]]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=_PROD_COLUMNS, dtype=str)


def _prod_row(
    obs_date: str,
    about: str,
    statvar: str,
    value: str,
    method: str,
    unit: str = 'INR',
) -> dict[str, str]:
    return {
        'observationDate': obs_date,
        'observationAbout': about,
        'variableMeasured': statvar,
        'value': value,
        'unit': unit,
        'measurementMethod': method,
        'observationPeriod': 'P1Y',
    }


def _gsdp_tidy_row(
    year: str,
    state: str,
    current_price: str = '',
    constant_price: str = '',
    unit: str = 'INR',
    indicator: str = 'Gross State Domestic Product',
) -> dict[str, str]:
    return {
        'base_year': baseline_merge.BASE_YEAR_2011_12,
        'series': baseline_merge.SERIES_CURRENT,
        'year': year,
        'indicator': indicator,
        'frequency': 'Annual',
        'state': state,
        'current_price': current_price,
        'constant_price': constant_price,
        'unit': unit,
    }


class BaselineMergeHelpersTest(unittest.TestCase):
    """Tests string cleaning, date conversion, place maps, and GVA lookup."""

    def setUp(self):
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp_path = Path(self._tmpdir.name)

    def test_clean_string_helpers_normalize_placeholders_and_whitespace(self):
        self.assertEqual(baseline_merge.clean_str(None), '')
        self.assertEqual(baseline_merge.clean_str('  Andhra Pradesh  '),
                         'Andhra Pradesh')
        self.assertEqual(baseline_merge.clean_str(2026), '2026')

        for placeholder in (None, '', '   ', 'NA', 'n/a', 'NULL', 'None', '-'):
            with self.subTest(placeholder=placeholder):
                self.assertEqual(baseline_merge.clean_optional_str(placeholder),
                                 '')
                self.assertEqual(baseline_merge.clean_numeric_str(placeholder),
                                 '')

        self.assertEqual(baseline_merge.clean_optional_str('  Manufacturing '),
                         'Manufacturing')
        self.assertEqual(baseline_merge.clean_numeric_str('  12345.67 '),
                         '12345.67')

    def test_end_year_to_fiscal_year_converts_valid_and_rejects_invalid(self):
        self.assertEqual(baseline_merge.end_year_to_fiscal_year('2026'),
                         '2025-26')
        self.assertEqual(baseline_merge.end_year_to_fiscal_year(' 2000 '),
                         '1999-00')
        self.assertEqual(baseline_merge.end_year_to_fiscal_year('2001'),
                         '2000-01')

        for bad in ('', '26', '2025-26', '2026a', '20260'):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError,
                                            'Expected 4-digit year'):
                    baseline_merge.end_year_to_fiscal_year(bad)

    def test_place_maps_prefer_first_row_canonical_name_and_skip_blanks(self):
        places_csv = self.tmp_path / 'places.csv'
        places_csv.write_text(
            'place_name,dcid\n'
            '  Assam ,dcid:wikidataId/Q1164\n'
            'Dadra & Nagar Haveli,wikidataId/Q77997266\n'
            'Dadra & Nagar Haveli & Daman & Diu,dcs:wikidataId/Q77997266\n'
            'Jammu & Kashmir,wikidataId/Q66278313\n'
            'Jammu & Kashmir-UT*,wikidataId/Q66278313\n'
            ',wikidataId/Q1185\n'
            'Missing DCID,\n',
            encoding='utf-8',
        )

        dcid_to_name = baseline_merge.load_dcid_to_place_name(str(places_csv))
        canonicalizer = baseline_merge.load_place_name_canonicalizer(
            str(places_csv))

        self.assertEqual(
            dcid_to_name,
            {
                'wikidataId/Q1164': 'Assam',
                'wikidataId/Q77997266': 'Dadra & Nagar Haveli',
                'wikidataId/Q66278313': 'Jammu & Kashmir',
            },
        )
        self.assertEqual(
            canonicalizer,
            {
                'Assam': 'Assam',
                'Dadra & Nagar Haveli': 'Dadra & Nagar Haveli',
                'Dadra & Nagar Haveli & Daman & Diu': 'Dadra & Nagar Haveli',
                'Jammu & Kashmir': 'Jammu & Kashmir',
                'Jammu & Kashmir-UT*': 'Jammu & Kashmir',
            },
        )

    def test_resolve_gva_statvar_handles_base_sensitive_and_unknown(self):
        self.assertEqual(
            baseline_merge._resolve_gva_statvar(
                'dcid:Nominal_Amount_EconomicActivity_GrossValueAdded',
                'MOSPIFirstAdvanceEstimates',
            ),
            ('current_price', 'Total Gross Value Added'),
        )
        self.assertEqual(
            baseline_merge._resolve_gva_statvar(
                'dcs:RealValue_Amount_EconomicActivity_GrossValueAdded_ManufacturingSector',
                'MOSPISecondRevisedEstimates',
            ),
            ('constant_price', 'Manufacturing'),
        )

        finance_nominal = (
            'Nominal_Amount_EconomicActivity_GrossValueAdded_FinanceService')
        self.assertEqual(
            baseline_merge._resolve_gva_statvar(finance_nominal,
                                                'MOSPIProvisionalEstimates'),
            ('current_price', 'Financial, Real Estate & Professional Services'),
        )
        self.assertEqual(
            baseline_merge._resolve_gva_statvar(finance_nominal,
                                                'MOSPISecondRevisedEstimates'),
            ('current_price', 'Financial Services'),
        )

        pub_real = ('dcid:RealValue_Amount_EconomicActivity_GrossValueAdded_'
                    'PublicAdministrationAndDefenceOrMOSPIOtherService')
        self.assertEqual(
            baseline_merge._resolve_gva_statvar(pub_real,
                                                'MOSPISecondAdvanceEstimates'),
            ('constant_price',
             'Public Administration, Defence & Other Services'),
        )
        self.assertEqual(
            baseline_merge._resolve_gva_statvar(pub_real,
                                                'MOSPIThirdRevisedEstimates'),
            ('constant_price', 'Public Administration and Defence'),
        )

        with self.assertRaisesRegex(ValueError, 'Unrecognized GVA StatVar'):
            baseline_merge._resolve_gva_statvar('dcid:Unknown_GVA_StatVar',
                                                'MOSPIFirstAdvanceEstimates')


class BaselineConversionTest(unittest.TestCase):
    """Tests baseline CSV conversion, Ladakh repair, and file loading."""

    def setUp(self):
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp_path = Path(self._tmpdir.name)

    def test_convert_gdp_prod_dfs_merges_prices_sorts_reverse_and_validates(
            self):
        df_nominal = _prod_df([
            _prod_row(
                '2022',
                'country/IND',
                'dcid:Amount_EconomicActivity_GrossDomesticProduction_Nominal',
                '235973985282904',
                'dcs:MOSPISecondRevisedEstimates',
            ),
            _prod_row(
                '2025',
                'country/IND',
                'Amount_EconomicActivity_GrossDomesticProduction_Nominal',
                '330000000000000',
                'MOSPIFirstAdvanceEstimates',
            ),
        ])
        df_real = _prod_df([
            _prod_row(
                '2022',
                'country/IND',
                'dcs:Amount_EconomicActivity_GrossDomesticProduction_RealValue',
                '149258400000000',
                'MOSPISecondRevisedEstimates',
            ),
            _prod_row(
                '2025',
                'country/IND',
                'dcid:Amount_EconomicActivity_GrossDomesticProduction_RealValue',
                'NA',
                'MOSPIFirstAdvanceEstimates',
            ),
        ])

        result = baseline_merge.convert_gdp_prod_dfs([df_nominal, df_real])

        self.assertEqual(list(result.columns), baseline_merge.GDP_COLUMNS)
        self.assertEqual(list(result['year']), ['2024-25', '2021-22'])
        self.assertEqual(result.iloc[0]['current_price'], '330000000000000')
        self.assertEqual(result.iloc[0]['constant_price'], '')
        self.assertEqual(result.iloc[1]['current_price'], '235973985282904')
        self.assertEqual(result.iloc[1]['constant_price'], '149258400000000')

        bad_method_df = _prod_df([
            _prod_row(
                '2025',
                'country/IND',
                'Amount_EconomicActivity_GrossDomesticProduction_Nominal',
                '100',
                'UnknownMethod',
            )
        ])
        with self.assertRaisesRegex(ValueError,
                                    'Unknown GDP measurementMethod'):
            baseline_merge.convert_gdp_prod_dfs([bad_method_df])

        bad_sv_df = _prod_df([
            _prod_row(
                '2025',
                'country/IND',
                'Unknown_GDP_StatVar',
                '100',
                'MOSPIFirstAdvanceEstimates',
            )
        ])
        with self.assertRaisesRegex(ValueError, 'Unknown GDP StatVar'):
            baseline_merge.convert_gdp_prod_dfs([bad_sv_df])

    def test_convert_gva_prod_dfs_splits_third_revised_and_resolves_industries(
            self):
        df = _prod_df([
            _prod_row(
                '2025',
                'country/IND',
                'dcid:Nominal_Amount_EconomicActivity_GrossValueAdded_FinanceService',
                '76000000000000',
                'MOSPIProvisionalEstimates',
            ),
            _prod_row(
                '2025',
                'country/IND',
                'dcid:RealValue_Amount_EconomicActivity_GrossValueAdded_FinanceService',
                '49000000000000',
                'MOSPIProvisionalEstimates',
            ),
            _prod_row(
                '2022',
                'country/IND',
                'dcid:Nominal_Amount_EconomicActivity_GrossValueAdded_FinanceService',
                '12000000000000',
                'MOSPISecondRevisedEstimates',
            ),
            _prod_row(
                '2021',
                'country/IND',
                'dcid:Nominal_Amount_EconomicActivity_GrossValueAdded_FinanceService',
                '11000000000000',
                'MOSPIThirdRevisedEstimates',
            ),
        ])

        std_df, third_df = baseline_merge.convert_gva_prod_dfs([df])

        self.assertEqual(list(std_df.columns), baseline_merge.GVA_COLUMNS)
        self.assertEqual(list(third_df.columns), baseline_merge.GVA_COLUMNS)
        self.assertEqual(len(std_df), 2)
        self.assertEqual(std_df.iloc[0]['year'], '2024-25')
        self.assertEqual(std_df.iloc[0]['industry'],
                         'Financial, Real Estate & Professional Services')
        self.assertEqual(std_df.iloc[0]['current_price'], '76000000000000')
        self.assertEqual(std_df.iloc[0]['constant_price'], '49000000000000')
        self.assertEqual(std_df.iloc[1]['year'], '2021-22')
        self.assertEqual(std_df.iloc[1]['industry'], 'Financial Services')

        self.assertEqual(len(third_df), 1)
        self.assertEqual(third_df.iloc[0]['revision'],
                         'Third Revised Estimates')
        self.assertEqual(third_df.iloc[0]['industry'], 'Financial Services')

        bad_method_df = _prod_df([
            _prod_row(
                '2025',
                'country/IND',
                'Nominal_Amount_EconomicActivity_GrossValueAdded',
                '100',
                'BadMethod',
            )
        ])
        with self.assertRaisesRegex(ValueError,
                                    'Unknown GVA measurementMethod'):
            baseline_merge.convert_gva_prod_dfs([bad_method_df])

    def test_repair_gsdp_constant_ladakh_bug_trigger_conditions_and_immutability(
            self):
        corrupted = _prod_df([
            _prod_row(
                '2025',
                f'dcid:{baseline_merge.LADAKH_DCID}',
                'Amount_EconomicActivity_GrossDomesticProduction_RealValue',
                '295410000000',
                'ConstantPrice_WithBaseYear2011_12',
            ),
            _prod_row(
                '2025',
                'wikidataId/Q1164',
                'Amount_EconomicActivity_GrossDomesticProduction_RealValue',
                '3379330000000',
                'ConstantPrice_WithBaseYear2011_12',
            ),
        ])
        original_places = list(corrupted['observationAbout'])

        repaired = baseline_merge.repair_gsdp_constant_ladakh_bug(corrupted)

        self.assertEqual(list(corrupted['observationAbout']), original_places)
        self.assertEqual(
            list(repaired['observationAbout']),
            [baseline_merge.PUDUCHERRY_DCID, 'wikidataId/Q1164'],
        )

        # Does not trigger when Puducherry is already present alongside Ladakh.
        with_both = _prod_df([
            _prod_row(
                '2025',
                baseline_merge.LADAKH_DCID,
                'Amount_EconomicActivity_GrossDomesticProduction_RealValue',
                '85000000000',
                'ConstantPrice_WithBaseYear2011_12',
            ),
            _prod_row(
                '2025',
                baseline_merge.PUDUCHERRY_DCID,
                'Amount_EconomicActivity_GrossDomesticProduction_RealValue',
                '295410000000',
                'ConstantPrice_WithBaseYear2011_12',
            ),
        ])
        untouched_both = baseline_merge.repair_gsdp_constant_ladakh_bug(
            with_both)
        self.assertEqual(
            list(untouched_both['observationAbout']),
            [baseline_merge.LADAKH_DCID, baseline_merge.PUDUCHERRY_DCID],
        )

        # Does not trigger when Ladakh is absent.
        without_ladakh = _prod_df([
            _prod_row(
                '2025',
                'wikidataId/Q1164',
                'Amount_EconomicActivity_GrossDomesticProduction_RealValue',
                '3379330000000',
                'ConstantPrice_WithBaseYear2011_12',
            )
        ])
        untouched_no_ladakh = baseline_merge.repair_gsdp_constant_ladakh_bug(
            without_ladakh)
        self.assertEqual(list(untouched_no_ladakh['observationAbout']),
                         ['wikidataId/Q1164'])

    def test_convert_gsdp_prod_dfs_splits_streams_and_rejects_unmapped(self):
        dcid_to_place = {
            'wikidataId/Q1164': 'Assam',
            baseline_merge.LADAKH_DCID: 'Ladakh',
            baseline_merge.PUDUCHERRY_DCID: 'Puducherry',
        }
        gsdp_const = _prod_df([
            _prod_row(
                '2025',
                baseline_merge.LADAKH_DCID,
                'dcid:Amount_EconomicActivity_GrossDomesticProduction_RealValue',
                '295410000000',
                'ConstantPrice_WithBaseYear2011_12',
            ),
            _prod_row(
                '2025',
                'wikidataId/Q1164',
                'dcid:RealValue_GrowthRate_Amount_EconomicActivity_GrossDomesticProduction',
                '7.96',
                'ConstantPrice_WithBaseYear2011_12',
                unit='Percent',
            ),
        ])
        gsdp_curr = _prod_df([
            _prod_row(
                '2025',
                baseline_merge.PUDUCHERRY_DCID,
                'Amount_EconomicActivity_GrossDomesticProduction_Nominal',
                '521630000000',
                'CurrentPrice_WithBaseYear2011_12',
            ),
            _prod_row(
                '2025',
                'wikidataId/Q1164',
                'Nominal_GrowthRate_Amount_EconomicActivity_GrossDomesticProduction',
                '11.25',
                'CurrentPrice_WithBaseYear2011_12',
                unit='Percent',
            ),
        ])

        gsdp_df, growth_df = baseline_merge.convert_gsdp_prod_dfs(
            gsdp_const, gsdp_curr, dcid_to_place)

        self.assertEqual(len(gsdp_df), 1)
        self.assertEqual(gsdp_df.iloc[0]['state'], 'Puducherry')
        self.assertEqual(gsdp_df.iloc[0]['current_price'], '521630000000')
        self.assertEqual(gsdp_df.iloc[0]['constant_price'], '295410000000')
        self.assertEqual(gsdp_df.iloc[0]['unit'], 'INR')

        self.assertEqual(len(growth_df), 1)
        self.assertEqual(growth_df.iloc[0]['state'], 'Assam')
        self.assertEqual(growth_df.iloc[0]['current_price'], '11.25')
        self.assertEqual(growth_df.iloc[0]['constant_price'], '7.96')
        self.assertEqual(growth_df.iloc[0]['unit'], '%')

        unmapped_place = _prod_df([
            _prod_row(
                '2025',
                'wikidataId/Q999999',
                'Amount_EconomicActivity_GrossDomesticProduction_Nominal',
                '100',
                'CurrentPrice_WithBaseYear2011_12',
            )
        ])
        with self.assertRaisesRegex(ValueError,
                                    'Unmapped GSDP observationAbout DCID'):
            baseline_merge.convert_gsdp_prod_dfs(_prod_df([]), unmapped_place,
                                                 dcid_to_place)

        unknown_sv = _prod_df([
            _prod_row(
                '2025',
                'wikidataId/Q1164',
                'Unknown_GSDP_StatVar',
                '100',
                'CurrentPrice_WithBaseYear2011_12',
            )
        ])
        with self.assertRaisesRegex(ValueError, 'Unknown GSDP StatVar'):
            baseline_merge.convert_gsdp_prod_dfs(_prod_df([]), unknown_sv,
                                                 dcid_to_place)

    def _write_minimal_places_csv(self) -> str:
        places_csv = self.tmp_path / 'places.csv'
        places_csv.write_text(
            'place_name,dcid\nAssam,wikidataId/Q1164\n',
            encoding='utf-8',
        )
        return str(places_csv)

    def _base_csv_fixture_map(self) -> dict[str, pd.DataFrame]:
        return {
            'GDP_ANNUAL.csv':
                _prod_df([
                    _prod_row(
                        '2022',
                        'country/IND',
                        'Amount_EconomicActivity_GrossDomesticProduction_Nominal',
                        '235973985282904',
                        'MOSPISecondRevisedEstimates',
                    )
                ]),
            'GDP_India_FirstAdvanced.csv':
                _prod_df([
                    _prod_row(
                        '2025',
                        'country/IND',
                        'Amount_EconomicActivity_GrossDomesticProduction_Nominal',
                        '330000000000000',
                        'MOSPIFirstAdvanceEstimates',
                    )
                ]),
            'GVA_ProvisionalEstimates_output.csv':
                _prod_df([
                    _prod_row(
                        '2025',
                        'country/IND',
                        'Nominal_Amount_EconomicActivity_GrossValueAdded_MiningQuarrying',
                        '5000000000000',
                        'MOSPIProvisionalEstimates',
                    )
                ]),
            'GVA_SecondRevisedEstimates_output.csv':
                _prod_df([
                    _prod_row(
                        '2022',
                        'country/IND',
                        'Nominal_Amount_EconomicActivity_GrossValueAdded_ConstructionSector',
                        '21000000000000',
                        'MOSPISecondRevisedEstimates',
                    )
                ]),
            'GVA_ThirdRevisedEstimates_output.csv':
                _prod_df([
                    _prod_row(
                        '2021',
                        'country/IND',
                        'Nominal_Amount_EconomicActivity_GrossValueAdded_MOSPIOtherService',
                        '12000000000000',
                        'MOSPIThirdRevisedEstimates',
                    )
                ]),
            'GSDP_CONSTANT.csv':
                _prod_df([
                    _prod_row(
                        '2025',
                        'wikidataId/Q1164',
                        'Amount_EconomicActivity_GrossDomesticProduction_RealValue',
                        '3379330000000',
                        'ConstantPrice_WithBaseYear2011_12',
                    )
                ]),
            'GSDP_CURRENT.csv':
                _prod_df([
                    _prod_row(
                        '2025',
                        'wikidataId/Q1164',
                        'Amount_EconomicActivity_GrossDomesticProduction_Nominal',
                        '6436670000000',
                        'CurrentPrice_WithBaseYear2011_12',
                    )
                ]),
        }

    def test_load_baselines_prefers_primary_filenames_over_fallbacks(self):
        places_csv = self._write_minimal_places_csv()
        files = self._base_csv_fixture_map()
        files['GVA_FristAdvanceEstimates_output.csv'] = _prod_df([
            _prod_row(
                '2025',
                'country/IND',
                'Nominal_Amount_EconomicActivity_GrossValueAdded_ManufacturingSector',
                '41000000000000',
                'MOSPIFirstAdvanceEstimates',
            )
        ])
        files['GVA_FirstAdvanceEstimates_output.csv'] = _prod_df([
            _prod_row(
                '2025',
                'country/IND',
                'Nominal_Amount_EconomicActivity_GrossValueAdded_ManufacturingSector',
                '99999999999999',
                'MOSPIFirstAdvanceEstimates',
            )
        ])
        files['GVA_AdvancedEstimates_output.csv'] = _prod_df([
            _prod_row(
                '2025',
                'country/IND',
                'Nominal_Amount_EconomicActivity_GrossValueAdded_ConstructionSector',
                '25000000000000',
                'MOSPISecondAdvanceEstimates',
            )
        ])
        files['GVA_SecondAdvanceEstimates_output.csv'] = _prod_df([
            _prod_row(
                '2025',
                'country/IND',
                'Nominal_Amount_EconomicActivity_GrossValueAdded_ConstructionSector',
                '88888888888888',
                'MOSPISecondAdvanceEstimates',
            )
        ])
        requested_paths: list[str] = []

        def _fake_read(path: str) -> pd.DataFrame | None:
            requested_paths.append(path)
            return files.get(path.removeprefix('gs://bucket/base/'))

        loaded = baseline_merge.load_legacy_baselines(
            'gs://bucket/base/',
            places_csv=places_csv,
            read_csv_fn=_fake_read,
        )

        self.assertEqual(
            set(loaded),
            {
                'india_nas_gdp.csv',
                'india_nas_gva.csv',
                'india_nas_gva_third_revised.csv',
                'india_nas_gsdp.csv',
                'india_nas_gsdp_growth.csv',
            },
        )
        gva_by_rev = {
            r['revision']: r['current_price']
            for _, r in loaded['india_nas_gva.csv'].iterrows()
        }
        self.assertEqual(gva_by_rev['First Advance Estimates'],
                         '41000000000000')
        self.assertEqual(gva_by_rev['Second Advance Estimates'],
                         '25000000000000')
        self.assertNotIn(
            'gs://bucket/base/GVA_FirstAdvanceEstimates_output.csv',
            requested_paths,
        )

    def test_load_baselines_uses_fallback_filenames_and_errors_when_missing(
            self):
        places_csv = self._write_minimal_places_csv()
        files = self._base_csv_fixture_map()
        files['GVA_FirstAdvanceEstimates_output.csv'] = _prod_df([
            _prod_row(
                '2025',
                'country/IND',
                'Nominal_Amount_EconomicActivity_GrossValueAdded_ManufacturingSector',
                '42000000000000',
                'MOSPIFirstAdvanceEstimates',
            )
        ])
        files['GVA_SecondAdvanceEstimates_output.csv'] = _prod_df([
            _prod_row(
                '2025',
                'country/IND',
                'Nominal_Amount_EconomicActivity_GrossValueAdded_ConstructionSector',
                '26000000000000',
                'MOSPISecondAdvanceEstimates',
            )
        ])

        loaded = baseline_merge.load_legacy_baselines(
            '/baseline/dir',
            places_csv=places_csv,
            read_csv_fn=lambda p: files.get(Path(p).name),
        )
        gva_by_rev = {
            r['revision']: r['current_price']
            for _, r in loaded['india_nas_gva.csv'].iterrows()
        }
        self.assertEqual(gva_by_rev['First Advance Estimates'],
                         '42000000000000')
        self.assertEqual(gva_by_rev['Second Advance Estimates'],
                         '26000000000000')

        del files['GSDP_CURRENT.csv']
        with self.assertRaisesRegex(FileNotFoundError, 'GSDP_CURRENT.csv'):
            baseline_merge.load_legacy_baselines(
                '/baseline/dir',
                places_csv=places_csv,
                read_csv_fn=lambda p: files.get(Path(p).name),
            )


class PrecisionAndMergeTest(unittest.TestCase):
    """Tests coarser-representation detection and record merging."""

    def test_is_coarser_api_representation_monetary_rounding_and_negatives(
            self):
        cases = [
            # Exact numeric equality across formats.
            ('100.00', '100', 'INR', True),
            ('100.00', '100', 'USD', True),
            # INR sub-Crore values matched by DOWN / HALF_UP / HALF_EVEN.
            ('15000000', '10000000', 'INR', True),
            ('15000000', '20000000', 'INR', True),
            ('15000000', '30000000', 'INR', False),
            ('25000000', '20000000', 'INR', True),
            ('25000000', '30000000', 'INR', True),
            ('-25000000', '-20000000', 'INR', True),
            ('-25000000', '-30000000', 'INR', True),
            ('-25000000', '-40000000', 'INR', False),
            # Non-integral live value or already-integral baseline -> revision.
            ('15000000', '15100000', 'INR', False),
            ('20000000', '30000000', 'INR', False),
            # Crore-denominated units scale by 1 instead of 1e7.
            ('124.5', '124', '₹ Crore', True),
            ('124.5', '125', 'crore', True),
            ('-124.5', '-124', '₹ Crore', True),
            ('-124.5', '-125', '₹ Crore', True),
            ('124.5', '124.4', '₹ Crore', False),
            ('124', '125', '₹ Crore', False),
        ]
        for base_val, live_val, unit, expected in cases:
            with self.subTest(base=base_val, live=live_val, unit=unit):
                self.assertEqual(
                    baseline_merge._is_coarser_api_representation(
                        base_val, live_val, unit),
                    expected,
                )

    def test_is_coarser_api_representation_percent_and_invalid_decimals(self):
        cases = [
            # Half-ties (positive and negative) within 0.05 tolerance.
            ('12.85', '12.9', '%', True),
            ('12.85', '12.8', '%', True),
            ('9.15', '9.1', 'Percent', True),
            ('9.15', '9.2', 'Percent', True),
            ('-8.15', '-8.1', '%', True),
            ('-8.15', '-8.2', '%', True),
            ('-8.15', '-8.3', '%', False),
            # Exceeds 0.05 or baseline/live precision does not match pattern.
            ('8.26', '8.2', '%', False),
            ('8.2', '8.3', '%', False),
            ('8.25', '8.26', '%', False),
            # Unrecognized unit or invalid decimals.
            ('12.85', '12.9', 'USD', False),
            ('not-a-number', '12.9', '%', False),
            ('12.85', '', '%', False),
        ]
        for base_val, live_val, unit, expected in cases:
            with self.subTest(base=base_val, live=live_val, unit=unit):
                self.assertEqual(
                    baseline_merge._is_coarser_api_representation(
                        base_val, live_val, unit),
                    expected,
                )

    def test_merge_records_preserves_precision_avoids_clobber_and_sorts_reverse(
            self):
        key_cols = ['base_year', 'series', 'year', 'frequency', 'state']
        baseline_df = pd.DataFrame(
            [
                _gsdp_tidy_row('2023-24', 'Assam', '6436674500000',
                               '3379332000000'),
                _gsdp_tidy_row('2024-25', 'Assam', '6600000000000',
                               '3400000000000'),
                _gsdp_tidy_row('2024-25', 'Bihar', '8500000000000', ''),
                _gsdp_tidy_row('2022-23', 'Goa', '', ''),
            ],
            columns=baseline_merge.GSDP_COLUMNS,
        )
        live_df = pd.DataFrame(
            [
                # Coarser current_price must keep baseline; empty constant_price
                # must not clobber baseline.
                _gsdp_tidy_row('2023-24', 'Assam', '6436670000000', 'NA'),
                # Empty current_price preserves baseline; populated constant_price
                # fills empty baseline cell.
                _gsdp_tidy_row('2024-25', 'Bihar', '', '4100000000000'),
                # Genuine upstream revision updates populated baseline cell.
                _gsdp_tidy_row('2024-25', 'Assam', '7000000000000',
                               '3500000000000'),
                # Brand-new live row.
                _gsdp_tidy_row('2025-26', 'Andhra Pradesh', '17623570000000',
                               '9522610000000'),
                # All-empty live row is omitted.
                _gsdp_tidy_row('2025-26', 'Sikkim', '-', 'None'),
            ],
            columns=baseline_merge.GSDP_COLUMNS,
        )

        merged = baseline_merge.merge_records(baseline_df, live_df,
                                              baseline_merge.GSDP_COLUMNS,
                                              key_cols)

        self.assertEqual(
            list(zip(merged['year'], merged['state'])),
            [
                ('2025-26', 'Andhra Pradesh'),
                ('2024-25', 'Bihar'),
                ('2024-25', 'Assam'),
                ('2023-24', 'Assam'),
            ],
        )
        self.assertEqual(merged.iloc[1]['current_price'], '8500000000000')
        self.assertEqual(merged.iloc[1]['constant_price'], '4100000000000')
        self.assertEqual(merged.iloc[2]['current_price'], '7000000000000')
        self.assertEqual(merged.iloc[2]['constant_price'], '3500000000000')
        self.assertEqual(merged.iloc[3]['current_price'], '6436674500000')
        self.assertEqual(merged.iloc[3]['constant_price'], '3379332000000')

    def test_merge_records_handles_none_and_empty_inputs(self):
        key_cols = ['base_year', 'series', 'year', 'frequency', 'state']
        single = pd.DataFrame(
            [_gsdp_tidy_row('2024-25', 'Assam', '6436670000000', '')],
            columns=baseline_merge.GSDP_COLUMNS,
        )
        empty = pd.DataFrame(columns=baseline_merge.GSDP_COLUMNS, dtype=str)

        only_base = baseline_merge.merge_records(single, None,
                                                 baseline_merge.GSDP_COLUMNS,
                                                 key_cols)
        only_live = baseline_merge.merge_records(empty, single,
                                                 baseline_merge.GSDP_COLUMNS,
                                                 key_cols)
        both_none = baseline_merge.merge_records(None, None,
                                                 baseline_merge.GSDP_COLUMNS,
                                                 key_cols)

        self.assertEqual(len(only_base), 1)
        self.assertEqual(len(only_live), 1)
        self.assertTrue(both_none.empty)
        self.assertEqual(list(both_none.columns), baseline_merge.GSDP_COLUMNS)


if __name__ == '__main__':
    unittest.main()
