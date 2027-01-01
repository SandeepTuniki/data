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
"""Legacy 2026-02-02 MoSPI NAS baseline loading, repair, conversion, and merge.

Loads the 9 unmodified 2026-02-02 production CSVs (repairing the
GSDP_CONSTANT.csv Ladakh/Puducherry misattribution bug in memory), converts
them to the tidy input schema shared with live MoSPI API records, and merges
live API records on top without losing omitted places or sub-Crore / 2-decimal
baseline precision.
"""

from collections.abc import Callable, Iterator, Mapping, Sequence
from decimal import ROUND_DOWN
from decimal import ROUND_HALF_EVEN
from decimal import ROUND_HALF_UP
from decimal import Decimal
from decimal import InvalidOperation
import os
from typing import Any

from absl import logging
import pandas as pd

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PLACES_CSV = os.path.join(_SCRIPT_DIR, 'india_nas_places.csv')

CRORE_SCALE = Decimal('10000000')
LADAKH_DCID = 'wikidataId/Q200667'
PUDUCHERRY_DCID = 'wikidataId/Q66743'

BASE_YEAR_2011_12 = '2011-12'
SERIES_CURRENT = 'Current'

GDP_COLUMNS = [
    'base_year',
    'series',
    'year',
    'indicator',
    'frequency',
    'revision',
    'current_price',
    'constant_price',
    'unit',
]

GVA_COLUMNS = [
    'base_year',
    'series',
    'year',
    'indicator',
    'frequency',
    'revision',
    'industry',
    'current_price',
    'constant_price',
    'unit',
]

GSDP_COLUMNS = [
    'base_year',
    'series',
    'year',
    'indicator',
    'frequency',
    'state',
    'current_price',
    'constant_price',
    'unit',
]

VALUE_COLUMNS = ('current_price', 'constant_price')
NON_NUMERIC_PLACEHOLDERS = frozenset({'', 'na', 'n/a', 'null', 'none', '-'})

METHOD_TO_REVISION = {
    'MOSPIFirstAdvanceEstimates': 'First Advance Estimates',
    'MOSPISecondAdvanceEstimates': 'Second Advance Estimates',
    'MOSPIProvisionalEstimates': 'Provisional Estimates',
    'MOSPISecondRevisedEstimates': 'Second Revised Estimates',
    'MOSPIThirdRevisedEstimates': 'Third Revised Estimates',
}

HEADLINE_METHODS = frozenset({
    'MOSPIFirstAdvanceEstimates',
    'MOSPISecondAdvanceEstimates',
    'MOSPIProvisionalEstimates',
})

_GDP_STATVAR_PRICE_COL: dict[str, str] = {
    'Amount_EconomicActivity_GrossDomesticProduction_Nominal':
        'current_price',
    'Amount_EconomicActivity_GrossDomesticProduction_RealValue':
        'constant_price',
}

# Maps legacy prod StatVar DCID (without leading 'dcid:') to (price_col, industry).
# FinanceService and PublicAdministrationAndDefenceOrMOSPIOtherService depend on
# measurementMethod and are resolved via _resolve_gva_statvar().
_GVA_STATVAR_BASE_MAP: dict[str, tuple[str, str]] = {
    'Nominal_Amount_EconomicActivity_GrossValueAdded':
        ('current_price', 'Total Gross Value Added'),
    'Amount_EconomicActivity_GrossValueAdded_RealValue':
        ('constant_price', 'Total Gross Value Added'),
    'Nominal_Amount_EconomicActivity_GrossValueAdded_AgricultureForestryFishingSector':
        ('current_price', 'Agriculture, Livestock, Forestry and Fishing'),
    'RealValue_Amount_EconomicActivity_GrossValueAdded_AgricultureForestryFishingSector':
        ('constant_price', 'Agriculture, Livestock, Forestry and Fishing'),
    'Nominal_Amount_EconomicActivity_GrossValueAdded_MiningQuarrying':
        ('current_price', 'Mining and Quarrying'),
    'RealValue_Amount_EconomicActivity_GrossValueAdded_MiningQuarrying':
        ('constant_price', 'Mining and Quarrying'),
    'Nominal_Amount_EconomicActivity_GrossValueAdded_ManufacturingSector':
        ('current_price', 'Manufacturing'),
    'RealValue_Amount_EconomicActivity_GrossValueAdded_ManufacturingSector':
        ('constant_price', 'Manufacturing'),
    'Nominal_Amount_EconomicActivity_GrossValueAdded_ElectricityGasSteamAirConditionSupply':
        ('current_price',
         'Electricity, Gas, Water Supply & Other Utility Services'),
    'RealValue_Amount_EconomicActivity_GrossValueAdded_ElectricityGasSteamAirConditionSupply':
        ('constant_price',
         'Electricity, Gas, Water Supply & Other Utility Services'),
    'Nominal_Amount_EconomicActivity_GrossValueAdded_ConstructionSector':
        ('current_price', 'Construction'),
    'RealValue_Amount_EconomicActivity_GrossValueAdded_ConstructionSector':
        ('constant_price', 'Construction'),
    'Nominal_Amount_EconomicActivity_GrossValueAdded_TradeSectorOrTransportStorageSectorOrPublishingBroadcastingInformationActivities':
        ('current_price',
         'Trade, Hotels, Transport, Communication & Services Related to Broadcasting'
        ),
    'RealValue_Amount_EconomicActivity_GrossValueAdded_TradeSectorOrTransportStorageSectorOrPublishingBroadcastingInformationActivities':
        ('constant_price',
         'Trade, Hotels, Transport, Communication & Services Related to Broadcasting'
        ),
    'Nominal_Amount_EconomicActivity_GrossValueAdded_TradeSector':
        ('current_price', 'Trade, Repair, Hotels and Restaurants'),
    'RealValue_Amount_EconomicActivity_GrossValueAdded_TradeSector':
        ('constant_price', 'Trade, Repair, Hotels and Restaurants'),
    'Nominal_Amount_EconomicActivity_GrossValueAdded_TradeSectorOrMaintenanceAndRepairOrRestaurantAndHotels':
        ('current_price', 'Trade, Repair, Hotels and Restaurants'),
    'RealValue_Amount_EconomicActivity_GrossValueAdded_TradeSectorOrMaintenanceAndRepairOrRestaurantAndHotels':
        ('constant_price', 'Trade, Repair, Hotels and Restaurants'),
    'Nominal_Amount_EconomicActivity_GrossValueAdded_TransportStorageSectorOrPublishingBroadcastingInformationActivities':
        ('current_price',
         'Transport, Storage, Communication & Services Related to Broadcasting'
        ),
    'RealValue_Amount_EconomicActivity_GrossValueAdded_TransportStorageSectorOrPublishingBroadcastingInformationActivities':
        ('constant_price',
         'Transport, Storage, Communication & Services Related to Broadcasting'
        ),
    'Nominal_Amount_EconomicActivity_GrossValueAdded_RealEstateOrDwellingRelatedServicesOrProfessionalServices':
        ('current_price',
         'Real Estate, Ownership of Dwelling & Professional Services'),
    'RealValue_Amount_EconomicActivity_GrossValueAdded_RealEstateOrDwellingRelatedServicesOrProfessionalServices':
        ('constant_price',
         'Real Estate, Ownership of Dwelling & Professional Services'),
    'Nominal_Amount_EconomicActivity_GrossValueAdded_PublicAdministrationAndDefence':
        ('current_price', 'Public Administration and Defence'),
    'RealValue_Amount_EconomicActivity_GrossValueAdded_PublicAdministrationAndDefence':
        ('constant_price', 'Public Administration and Defence'),
    'Nominal_Amount_EconomicActivity_GrossValueAdded_MOSPIOtherService':
        ('current_price', 'Other Services'),
    'RealValue_Amount_EconomicActivity_GrossValueAdded_MOSPIOtherService':
        ('constant_price', 'Other Services'),
}

# Maps legacy GVA StatVar DCIDs whose industry label differs between headline
# and revised estimates: sv -> (price_col, headline_industry, revised_industry).
_GVA_HEADLINE_SENSITIVE_MAP: dict[str, tuple[str, str, str]] = {
    'Nominal_Amount_EconomicActivity_GrossValueAdded_FinanceService': (
        'current_price',
        'Financial, Real Estate & Professional Services',
        'Financial Services',
    ),
    'RealValue_Amount_EconomicActivity_GrossValueAdded_FinanceService': (
        'constant_price',
        'Financial, Real Estate & Professional Services',
        'Financial Services',
    ),
    'Nominal_Amount_EconomicActivity_GrossValueAdded_PublicAdministrationAndDefenceOrMOSPIOtherService':
        (
            'current_price',
            'Public Administration, Defence & Other Services',
            'Public Administration and Defence',
        ),
    'RealValue_Amount_EconomicActivity_GrossValueAdded_PublicAdministrationAndDefenceOrMOSPIOtherService':
        (
            'constant_price',
            'Public Administration, Defence & Other Services',
            'Public Administration and Defence',
        ),
}

# Maps legacy GSDP StatVar DCID -> (stream_key, price_col, indicator, unit).
_GSDP_STATVAR_SPEC: dict[str, tuple[str, str, str, str]] = {
    'Amount_EconomicActivity_GrossDomesticProduction_Nominal': (
        'gsdp',
        'current_price',
        'Gross State Domestic Product',
        'INR',
    ),
    'Amount_EconomicActivity_GrossDomesticProduction_RealValue': (
        'gsdp',
        'constant_price',
        'Gross State Domestic Product',
        'INR',
    ),
    'Nominal_GrowthRate_Amount_EconomicActivity_GrossDomesticProduction': (
        'growth',
        'current_price',
        'GSDP Growth Rate',
        '%',
    ),
    'RealValue_GrowthRate_Amount_EconomicActivity_GrossDomesticProduction': (
        'growth',
        'constant_price',
        'GSDP Growth Rate',
        '%',
    ),
}


def clean_str(value: Any) -> str:
    if value is None:
        return ''
    return str(value).strip()


def clean_optional_str(value: Any) -> str:
    text = clean_str(value)
    if text.lower() in NON_NUMERIC_PLACEHOLDERS:
        return ''
    return text


def clean_numeric_str(value: Any) -> str:
    return clean_optional_str(value)


def _strip_dcid_prefix(value: str) -> str:
    text = value.strip()
    if text.startswith('dcid:'):
        return text[5:]
    if text.startswith('dcs:'):
        return text[4:]
    return text


def end_year_to_fiscal_year(obs_date: str) -> str:
    """Converts ending calendar year YYYY (e.g. '2026') to fiscal year '2025-26'."""
    text = obs_date.strip()
    if not text.isdigit() or len(text) != 4:
        raise ValueError(
            f'Expected 4-digit year observationDate, got {obs_date!r}')
    end_year = int(text)
    return f'{end_year - 1}-{str(end_year)[-2:]}'


def _load_place_maps(places_csv: str) -> tuple[dict[str, str], dict[str, str]]:
    """Parses places_csv into (dcid_to_canonical_name, alias_to_canonical_name)."""
    df = pd.read_csv(places_csv, dtype=str, keep_default_na=False)
    dcid_to_canonical: dict[str, str] = {}
    name_to_canonical: dict[str, str] = {}
    for _, row in df.iterrows():
        name = row['place_name'].strip()
        dcid = _strip_dcid_prefix(row['dcid'])
        if not name or not dcid:
            continue
        canonical = dcid_to_canonical.setdefault(dcid, name)
        name_to_canonical[name] = canonical
    return dcid_to_canonical, name_to_canonical


def load_dcid_to_place_name(places_csv: str) -> dict[str, str]:
    """Loads canonical DCID -> state/UT name map (preferring first row per DCID)."""
    dcid_to_name, _ = _load_place_maps(places_csv)
    return dcid_to_name


def load_place_name_canonicalizer(places_csv: str) -> dict[str, str]:
    """Maps every place_name alias in places_csv to its DCID's canonical name.

    Ensures live API state names that use an alias (for example,
    'Dadra & Nagar Haveli & Daman & Diu' or 'Jammu & Kashmir-UT*') resolve to
    the same canonical name returned by load_dcid_to_place_name() before
    merge_records(), preventing duplicate rows for the same DCID.
    """
    _, name_to_canonical = _load_place_maps(places_csv)
    return name_to_canonical


def _resolve_gva_statvar(statvar: str, method: str) -> tuple[str, str]:
    """Maps a legacy GVA StatVar DCID and measurementMethod to (price_col, industry)."""
    sv = _strip_dcid_prefix(statvar)
    if sv in _GVA_STATVAR_BASE_MAP:
        return _GVA_STATVAR_BASE_MAP[sv]
    if sv in _GVA_HEADLINE_SENSITIVE_MAP:
        price_col, headline_industry, revised_industry = (
            _GVA_HEADLINE_SENSITIVE_MAP[sv])
        industry = (headline_industry
                    if method in HEADLINE_METHODS else revised_industry)
        return (price_col, industry)
    raise ValueError(
        f'Unrecognized GVA StatVar {statvar!r} for measurementMethod {method!r}'
    )


def _records_to_sorted_df(
    by_key: Mapping[tuple[str, ...], dict[str, str]],
    columns: Sequence[str],
) -> pd.DataFrame:
    """Converts a key-indexed record mapping to a reverse-key-sorted DataFrame."""
    rows = [by_key[k] for k in sorted(by_key, reverse=True)]
    return pd.DataFrame(rows, columns=list(columns), dtype=str)


def _read_first_existing_csv(
    source_dir: str,
    candidates: tuple[str, ...],
    read_csv_fn: Callable[[str], pd.DataFrame | None],
) -> pd.DataFrame:
    """Reads the first existing candidate CSV from a GCS or local directory."""
    base = source_dir.rstrip('/')
    for name in candidates:
        path = f'{base}/{name}'
        df = read_csv_fn(path)
        if df is not None:
            logging.info('Loaded legacy baseline CSV %s (%d rows)', path,
                         len(df))
            return df
    raise FileNotFoundError(
        f'None of {candidates} found in baseline directory {source_dir}')


def convert_gdp_prod_dfs(dfs: list[pd.DataFrame]) -> pd.DataFrame:
    """Converts legacy prod GDP_ANNUAL + GDP_India_FirstAdvanced CSVs to tidy schema."""
    by_key: dict[tuple[str, str], dict[str, str]] = {}
    for df in dfs:
        for _, row in df.iterrows():
            method = _strip_dcid_prefix(row['measurementMethod'])
            if method not in METHOD_TO_REVISION:
                raise ValueError(f'Unknown GDP measurementMethod: {method!r}')
            revision = METHOD_TO_REVISION[method]
            fy = end_year_to_fiscal_year(row['observationDate'])
            sv = _strip_dcid_prefix(row['variableMeasured'])
            price_col = _GDP_STATVAR_PRICE_COL.get(sv)
            if price_col is None:
                raise ValueError(f'Unknown GDP StatVar: {sv!r}')

            key = (fy, revision)
            rec = by_key.setdefault(
                key, {
                    'base_year': BASE_YEAR_2011_12,
                    'series': SERIES_CURRENT,
                    'year': fy,
                    'indicator': 'Gross Domestic Product',
                    'frequency': 'Annual',
                    'revision': revision,
                    'current_price': '',
                    'constant_price': '',
                    'unit': 'INR',
                })
            rec[price_col] = clean_numeric_str(row['value'])

    return _records_to_sorted_df(by_key, GDP_COLUMNS)


def convert_gva_prod_dfs(
    dfs: list[pd.DataFrame],) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Converts legacy prod GVA CSVs into (standard_gva_df, third_revised_gva_df)."""
    standard_by_key: dict[tuple[str, str, str], dict[str, str]] = {}
    third_by_key: dict[tuple[str, str, str], dict[str, str]] = {}

    for df in dfs:
        for _, row in df.iterrows():
            method = _strip_dcid_prefix(row['measurementMethod'])
            if method not in METHOD_TO_REVISION:
                raise ValueError(f'Unknown GVA measurementMethod: {method!r}')
            revision = METHOD_TO_REVISION[method]
            fy = end_year_to_fiscal_year(row['observationDate'])
            price_col, industry = _resolve_gva_statvar(row['variableMeasured'],
                                                       method)
            target = (third_by_key if method == 'MOSPIThirdRevisedEstimates'
                      else standard_by_key)
            key = (fy, revision, industry)
            rec = target.setdefault(
                key, {
                    'base_year': BASE_YEAR_2011_12,
                    'series': SERIES_CURRENT,
                    'year': fy,
                    'indicator': 'Gross Value Added',
                    'frequency': 'Annual',
                    'revision': revision,
                    'industry': industry,
                    'current_price': '',
                    'constant_price': '',
                    'unit': 'INR',
                })
            rec[price_col] = clean_numeric_str(row['value'])

    return (
        _records_to_sorted_df(standard_by_key, GVA_COLUMNS),
        _records_to_sorted_df(third_by_key, GVA_COLUMNS),
    )


def repair_gsdp_constant_ladakh_bug(df: pd.DataFrame) -> pd.DataFrame:
    """Repairs Puducherry rows misattributed to Ladakh in legacy GSDP_CONSTANT.csv.

    In the 2026-02-02 manual export, an empty Ladakh row immediately preceded
    Puducherry, causing all 27 constant-price observations for Puducherry
    (wikidataId/Q66743) to be emitted under Ladakh (wikidataId/Q200667) while
    Puducherry had zero constant-price rows.
    """
    fixed = df.copy()
    places = {_strip_dcid_prefix(p) for p in fixed['observationAbout']}
    if PUDUCHERRY_DCID not in places and LADAKH_DCID in places:
        mask = fixed['observationAbout'].map(_strip_dcid_prefix) == LADAKH_DCID
        repaired_count = int(mask.sum())
        logging.warning(
            'Repairing GSDP_CONSTANT.csv Ladakh/Puducherry bug: reassigning '
            '%d rows from %s to %s', repaired_count, LADAKH_DCID,
            PUDUCHERRY_DCID)
        fixed.loc[mask, 'observationAbout'] = PUDUCHERRY_DCID
    return fixed


def convert_gsdp_prod_dfs(
    gsdp_constant_df: pd.DataFrame,
    gsdp_current_df: pd.DataFrame,
    dcid_to_place: dict[str, str],
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Converts legacy prod GSDP_CONSTANT + GSDP_CURRENT CSVs into tidy GSDP + Growth."""
    fixed_constant_df = repair_gsdp_constant_ladakh_bug(gsdp_constant_df)
    by_stream: dict[str, dict[tuple[str, str], dict[str, str]]] = {
        'gsdp': {},
        'growth': {},
    }

    for df in (fixed_constant_df, gsdp_current_df):
        for _, row in df.iterrows():
            place_dcid = _strip_dcid_prefix(row['observationAbout'])
            if place_dcid not in dcid_to_place:
                raise ValueError(
                    f'Unmapped GSDP observationAbout DCID: {place_dcid!r}')
            state_name = dcid_to_place[place_dcid]
            fy = end_year_to_fiscal_year(row['observationDate'])
            sv = _strip_dcid_prefix(row['variableMeasured'])

            spec = _GSDP_STATVAR_SPEC.get(sv)
            if spec is None:
                raise ValueError(f'Unknown GSDP StatVar: {sv!r}')
            stream_key, price_col, indicator, unit = spec

            key = (fy, state_name)
            rec = by_stream[stream_key].setdefault(
                key, {
                    'base_year': BASE_YEAR_2011_12,
                    'series': SERIES_CURRENT,
                    'year': fy,
                    'indicator': indicator,
                    'frequency': 'Annual',
                    'state': state_name,
                    'current_price': '',
                    'constant_price': '',
                    'unit': unit,
                })
            rec[price_col] = clean_numeric_str(row['value'])

    return (
        _records_to_sorted_df(by_stream['gsdp'], GSDP_COLUMNS),
        _records_to_sorted_df(by_stream['growth'], GSDP_COLUMNS),
    )


def load_legacy_baselines(
    baseline_dir: str,
    places_csv: str = DEFAULT_PLACES_CSV,
    *,
    read_csv_fn: Callable[[str], pd.DataFrame | None],
) -> dict[str, pd.DataFrame]:
    """Loads the 9 unmodified 20260202 legacy CSVs from GCS or local disk."""
    dcid_to_place = load_dcid_to_place_name(places_csv)
    gdp_dfs = [
        _read_first_existing_csv(baseline_dir, ('GDP_ANNUAL.csv',),
                                 read_csv_fn),
        _read_first_existing_csv(baseline_dir, ('GDP_India_FirstAdvanced.csv',),
                                 read_csv_fn),
    ]
    gva_dfs = [
        _read_first_existing_csv(
            baseline_dir,
            ('GVA_FristAdvanceEstimates_output.csv',
             'GVA_FirstAdvanceEstimates_output.csv'),
            read_csv_fn,
        ),
        _read_first_existing_csv(
            baseline_dir,
            ('GVA_AdvancedEstimates_output.csv',
             'GVA_SecondAdvanceEstimates_output.csv'),
            read_csv_fn,
        ),
        _read_first_existing_csv(baseline_dir,
                                 ('GVA_ProvisionalEstimates_output.csv',),
                                 read_csv_fn),
        _read_first_existing_csv(baseline_dir,
                                 ('GVA_SecondRevisedEstimates_output.csv',),
                                 read_csv_fn),
        _read_first_existing_csv(baseline_dir,
                                 ('GVA_ThirdRevisedEstimates_output.csv',),
                                 read_csv_fn),
    ]
    gsdp_constant_df = _read_first_existing_csv(baseline_dir,
                                                ('GSDP_CONSTANT.csv',),
                                                read_csv_fn)
    gsdp_current_df = _read_first_existing_csv(baseline_dir,
                                               ('GSDP_CURRENT.csv',),
                                               read_csv_fn)

    gdp_df = convert_gdp_prod_dfs(gdp_dfs)
    gva_df, gva_third_df = convert_gva_prod_dfs(gva_dfs)
    gsdp_df, gsdp_growth_df = convert_gsdp_prod_dfs(gsdp_constant_df,
                                                    gsdp_current_df,
                                                    dcid_to_place)
    return {
        'india_nas_gdp.csv': gdp_df,
        'india_nas_gva.csv': gva_df,
        'india_nas_gva_third_revised.csv': gva_third_df,
        'india_nas_gsdp.csv': gsdp_df,
        'india_nas_gsdp_growth.csv': gsdp_growth_df,
    }


def _is_coarser_api_representation(
    baseline_val: str,
    live_val: str,
    unit: str,
) -> bool:
    """Returns True if live_val is only a truncated/rounded form of baseline_val.

    MoSPI's live REST API truncates monetary amounts to whole Crores (multiples
    of 1e7 INR) and rounds percentage growth rates to 1 decimal place, whereas
    the staged 2026-02-02 production baseline holds exact sub-Crore INR and
    2-decimal percentages. Keeping the baseline value when live_val matches it
    under API truncation or 1-decimal rounding preserves precision while still
    accepting genuine upstream revisions.
    """
    try:
        base_dec = Decimal(baseline_val)
        live_dec = Decimal(live_val)
    except InvalidOperation:
        return False

    if base_dec == live_dec:
        return True

    unit_norm = unit.strip().lower()
    if unit_norm in ('inr', '₹ crore', 'crore'):
        scale = CRORE_SCALE if unit_norm == 'inr' else Decimal('1')
        base_crore = base_dec / scale
        live_crore = live_dec / scale
        if (live_crore != live_crore.to_integral_value() or
                base_crore == base_crore.to_integral_value()):
            return False
        candidates = {
            base_crore.to_integral_value(rounding=ROUND_DOWN),
            base_crore.to_integral_value(rounding=ROUND_HALF_UP),
            base_crore.to_integral_value(rounding=ROUND_HALF_EVEN),
        }
        return live_crore in candidates

    if unit_norm in ('%', 'percent'):
        tenth = Decimal('0.1')
        live_1dp = live_dec.quantize(tenth, rounding=ROUND_HALF_UP)
        base_1dp = base_dec.quantize(tenth, rounding=ROUND_HALF_UP)
        # Covers ROUND_HALF_UP, ROUND_HALF_EVEN, and IEEE-754 half-tie
        # rounding (for example 12.85 -> 12.9, 9.15 -> 9.1, -8.15 -> -8.1).
        return (live_dec == live_1dp and base_dec != base_1dp and
                abs(base_dec - live_dec) <= Decimal('0.05'))

    return False


def _iter_normalized_rows(
    df: pd.DataFrame | None,
    columns: Sequence[str],
    key_columns: Sequence[str],
) -> Iterator[tuple[tuple[str, ...], dict[str, str]]]:
    """Yields (key_tuple, cleaned_row_dict) pairs from a DataFrame."""
    if df is None or df.empty:
        return
    for _, row in df[list(columns)].iterrows():
        rec = {col: clean_str(row[col]) for col in columns}
        for vcol in VALUE_COLUMNS:
            rec[vcol] = clean_numeric_str(rec[vcol])
        yield tuple(rec[k] for k in key_columns), rec


def merge_records(
    baseline_df: pd.DataFrame | None,
    live_df: pd.DataFrame | None,
    columns: list[str],
    key_columns: list[str],
) -> pd.DataFrame:
    """Merges live MoSPI rows over baseline without losing keys or precision.

    For each unique key tuple:
      - Baseline rows absent from live_df (e.g. Assam, Haryana, Ladakh, Nagaland)
        are preserved intact.
      - Live non-empty values in current_price / constant_price update the
        corresponding baseline cells unless the live value is merely a coarser
        integer-Crore truncation/rounding or 1-decimal percentage rounding of
        the higher-precision baseline value.
      - Empty/null live cells never overwrite populated baseline values.
      - Rows where both current_price and constant_price are empty are omitted.
    """
    merged_by_key: dict[tuple[str, ...], dict[str, str]] = {}

    for key, rec in _iter_normalized_rows(baseline_df, columns, key_columns):
        merged_by_key[key] = rec

    for key, rec in _iter_normalized_rows(live_df, columns, key_columns):
        existing = merged_by_key.get(key)
        if existing is None:
            merged_by_key[key] = rec
            continue
        unit = existing.get('unit') or rec.get('unit', '')
        for col in columns:
            val = rec[col]
            if not val:
                continue
            if (col in VALUE_COLUMNS and existing[col] and
                    _is_coarser_api_representation(existing[col], val, unit)):
                continue
            existing[col] = val

    non_empty = {
        k: rec
        for k, rec in merged_by_key.items()
        if any(rec[vcol] for vcol in VALUE_COLUMNS)
    }
    return _records_to_sorted_df(non_empty, columns)
