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
"""Parses State- and District-level HMIS Excel/HTML workbooks into normalized rows."""

from collections.abc import Set as AbstractSet
import os
import re
import sys
from typing import Dict, List, Optional, Sequence, Set, Tuple

import pandas as pd

_REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from statvar_imports.india_nhm import geo_resolver

_NON_NUMERIC_PLACEHOLDERS: Set[str] = {
    '',
    '-',
    '--',
    'na',
    'n/a',
    'nan',
    'null',
    'none',
    'nil',
    'nr',
}

_STATE_HEADER_SKIP_TOKENS = frozenset(
    ('', 'indicators', 'indicators.1', 'state', 'state/ut'))
_DISTRICT_HEADER_SKIP_TOKENS = frozenset(
    ('', 'indicators', 'indicators.1', 's.no.', 'sr.no.'))
_DISTRICT_ROW_SKIP_TOKENS = frozenset(
    ('', 'indicators', 'indicators.1', 'district', 'all india'))
_EXPLICIT_STATE_HEADERS = frozenset(('state', 'state name', 'state/ut'))
_EXPLICIT_DISTRICT_HEADERS = frozenset(('district', 'district name'))


def normalize_indicator_key(text: str) -> str:
    """Normalizes an HMIS indicator header to lowercase alphanumeric tokens."""
    normalized = str(text).strip().lower()
    normalized = normalized.replace('%', 'percent ')
    normalized = re.sub(r'[^a-z0-9]+', ' ', normalized)
    return re.sub(r'\s+', ' ', normalized).strip()


def parse_fiscal_year_metadata(filename: str) -> Tuple[str, str]:
    """Extracts (short_fy_label, observation_date) from an HMIS workbook filename.

    Examples:
      '2008-09.xls' -> ('2008-09', '2009-03')
      '2019-2020.xlsx' -> ('2019-20', '2020-03')
      'HMIS_State_2024-25.xlsx' -> ('2024-25', '2025-03')

    Raises:
      ValueError: If no Indian financial year range (YYYY-YY or YYYY-YYYY) is found
        or the end year is not start_year + 1.
    """
    stem = os.path.splitext(os.path.basename(filename))[0]
    match = re.search(r'(\d{4})\s*[-_]\s*(\d{2,4})', stem)
    if not match:
        raise ValueError(
            f'Cannot extract financial year (YYYY-YY or YYYY-YYYY) from filename: {filename!r}'
        )
    start_year = int(match.group(1))
    end_token = match.group(2)
    if len(end_token) == 2:
        century = (start_year // 100) * 100
        end_year = century + int(end_token)
        if end_year < start_year:
            end_year += 100
    else:
        end_year = int(end_token)
    if end_year != start_year + 1:
        raise ValueError(
            f'Invalid financial year span {start_year}-{end_year} in filename: {filename!r}'
        )
    short_fy = f'{start_year}-{str(end_year)[-2:]}'
    obs_date = f'{end_year:04d}-03'
    return short_fy, obs_date


def _parse_state_workbook(
    filepath: str,
    target_keys: Set[str],
) -> List[Dict[str, str]]:
    """Parses one State-level HMIS workbook (.xls HTML table or .xlsx) into normalized rows."""
    short_fy, obs_date = parse_fiscal_year_metadata(filepath)
    raw_df = _read_raw_workbook(filepath, 'state')

    # Extract state series and indicator->series mapping for both MultiIndex (SAS HTML)
    # and flat/2-row header Excel exports.
    indicator_series: Dict[str, pd.Series] = {}
    state_series: Optional[pd.Series] = None

    if isinstance(raw_df.columns, pd.MultiIndex):
        # Standard HMIS SAS HTML export: 3 header levels (index_num, indicator_name, fy).
        df = raw_df.copy()
        if df.columns.nlevels >= 3:
            df.columns = df.columns.droplevel(0)
        df = df.drop_duplicates().reset_index(drop=True)
        # Locate State name column (usually ('Indicators', 'Indicators.1') or column 1).
        for ci, col_tuple in enumerate(df.columns):
            lvl0 = str(col_tuple[0]).strip().lower()
            lvl1 = str(col_tuple[1]).strip().lower()
            if 'indicator' in lvl0 and ('indicators.1' in lvl1 or
                                        'state' in lvl1):
                state_series = df.iloc[:, ci]
                break
        if state_series is None:
            state_series = df.iloc[:, 1]

        for ci, col_tuple in enumerate(df.columns):
            ind_name = str(col_tuple[0]).strip()
            yr_label = str(col_tuple[1]).strip()
            norm_key = normalize_indicator_key(ind_name)
            if norm_key in target_keys and _matches_fy_label(
                    yr_label, short_fy):
                indicator_series.setdefault(norm_key, df.iloc[:, ci])
    else:
        # Flat Excel workbook where row 0 may contain FY subheaders (like 2019-20 / 2018-19).
        df = raw_df.copy()
        first_row_vals = [str(v).strip() for v in df.iloc[0].tolist()
                         ] if len(df) else []
        has_fy_subheader = any(
            _matches_fy_label(v, short_fy) for v in first_row_vals)
        data_start = _find_first_data_row(
            df,
            1 if has_fy_subheader else 0,
            2,
            _STATE_HEADER_SKIP_TOKENS,
        )
        data_df = df.iloc[data_start:].reset_index(drop=True)
        # Pick the column containing recognizable state names (col 1 or col 0).
        col_idx_state = 1 if data_df.shape[1] > 1 else 0
        for ci in range(min(3, data_df.shape[1])):
            sample_vals = {
                str(v).strip().lower() for v in data_df.iloc[:10, ci].dropna()
            }
            if sample_vals & geo_resolver.INDIA_STATE_ISO_CODES.keys():
                col_idx_state = ci
                break
        state_series = data_df.iloc[:, col_idx_state]

        matched_cols = _match_flat_indicator_columns(
            df.columns,
            target_keys,
            first_row_vals if has_fy_subheader else None,
            short_fy,
        )
        indicator_series = {
            norm_key: data_df.iloc[:, ci]
            for norm_key, ci in matched_cols.items()
        }

    if not indicator_series:
        raise ValueError(
            f'Matched 0 target HMIS indicators in state workbook {filepath} for FY {short_fy}'
        )

    rows: List[Dict[str, str]] = []
    unmapped_states: List[str] = []
    seen_keys: Set[Tuple[str, str]] = set()
    for idx, raw_state in state_series.items():
        if pd.isna(raw_state):
            continue
        state_str = str(raw_state).strip()
        if state_str.lower() in _STATE_HEADER_SKIP_TOKENS:
            continue
        iso_code = geo_resolver.INDIA_STATE_ISO_CODES.get(state_str.lower())
        if not iso_code:
            unmapped_states.append(state_str)
            continue
        place_key = geo_resolver.INDIA_ISO_TO_DCID.get(iso_code)
        if not place_key:
            raise ValueError(
                f'Missing DCID mapping for ISO code {iso_code!r} (raw={state_str!r}) in {filepath}'
            )
        if (place_key, obs_date) in seen_keys:
            raise ValueError(
                f'Duplicate state key {(place_key, obs_date)} (raw={state_str!r}) in {filepath}'
            )
        seen_keys.add((place_key, obs_date))
        row: Dict[str, str] = {
            'Level': 'Level:State',
            'PlaceKey': place_key,
            'Date': obs_date,
        }
        for norm_key, series in indicator_series.items():
            row[norm_key] = _clean_numeric_cell(series.iloc[idx])
        rows.append(row)

    if unmapped_states:
        raise ValueError(
            f'Unmapped State/UT names in {filepath}: {sorted(set(unmapped_states))}'
        )
    if not rows:
        raise ValueError(f'Extracted 0 state rows from {filepath}')
    return rows


def _parse_district_workbook(
    filepath: str,
    target_keys: Set[str],
    resolver: geo_resolver.LgdDistrictResolver,
) -> Tuple[List[Dict[str, str]], int]:
    """Parses one District-level HMIS workbook (.xlsx/.xls) into normalized rows."""
    short_fy, obs_date = parse_fiscal_year_metadata(filepath)
    raw_df = _read_raw_workbook(filepath, 'district')

    if raw_df.empty:
        raise ValueError(f'Empty district workbook: {filepath}')

    is_multiindex = isinstance(raw_df.columns, pd.MultiIndex)
    has_multiindex_fy = is_multiindex and any(
        len(c) >= 2 and _matches_fy_label(str(c[-1]).strip(), short_fy)
        for c in raw_df.columns)
    first_row_vals = [str(v).strip() for v in raw_df.iloc[0].tolist()]
    has_fy_subheader = (not has_multiindex_fy) and any(
        _matches_fy_label(v, short_fy) for v in first_row_vals)

    # Identify the first data row dynamically (no blind iloc[2:] slice).
    data_start = _find_first_data_row(
        raw_df,
        1 if has_fy_subheader else 0,
        3,
        _DISTRICT_HEADER_SKIP_TOKENS,
    )
    data_df = raw_df.iloc[data_start:].reset_index(drop=True)

    # Detect explicit State/District columns if present in newer HMIS exports;
    # historical workbooks place serial number in col 0 and district name in col 2.
    explicit_state_col: Optional[int] = None
    sn_col = 0
    district_col = 2
    for ci, col in enumerate(raw_df.columns[:5]):
        raw_parts = col if isinstance(col, tuple) else (col,)
        parts = {str(p).strip().lower() for p in raw_parts}
        if parts & _EXPLICIT_STATE_HEADERS:
            explicit_state_col = ci
        elif parts & _EXPLICIT_DISTRICT_HEADERS:
            district_col = ci

    # Map normalized target indicator keys to their exact target-FY column index.
    indicator_col_idx: Dict[str, int] = {}
    if is_multiindex:
        for ci, col_tuple in enumerate(raw_df.columns):
            if len(col_tuple) >= 2:
                ind_name = str(col_tuple[-2]).strip()
                yr_label = str(col_tuple[-1]).strip()
            else:
                ind_name = str(col_tuple[0]).strip()
                yr_label = ''
            norm_key = normalize_indicator_key(ind_name)
            if norm_key not in target_keys:
                continue
            if has_multiindex_fy and not _matches_fy_label(yr_label, short_fy):
                continue
            if has_fy_subheader and not _matches_fy_label(
                    first_row_vals[ci], short_fy):
                continue
            indicator_col_idx.setdefault(norm_key, ci)
    else:
        indicator_col_idx = _match_flat_indicator_columns(
            raw_df.columns,
            target_keys,
            first_row_vals if has_fy_subheader else None,
            short_fy,
        )

    if not indicator_col_idx:
        raise ValueError(
            f'Matched 0 target HMIS indicators in district workbook {filepath} for FY {short_fy}'
        )

    blocks = _split_district_state_blocks(data_df, sn_col, district_col,
                                          explicit_state_col)
    rows: List[Dict[str, str]] = []
    seen_keys: Dict[Tuple[str, str], Tuple[str, str]] = {}
    unresolved: List[Tuple[str, str]] = []
    excluded_subdistrict_count = 0

    for explicit_state, entries in blocks:
        inferred_state = explicit_state or resolver.infer_block_state(
            [d for _, d in entries])
        for row_idx, raw_district in entries:
            if raw_district.upper().strip(
            ) in geo_resolver.EXCLUDED_SUBDISTRICT_HEALTH_ZONES:
                excluded_subdistrict_count += 1
                continue
            lgd_code = resolver.resolve(inferred_state, raw_district)
            if not lgd_code:
                unresolved.append((inferred_state, raw_district))
                continue
            place_key = resolver.code_to_dcid.get(lgd_code)
            if not place_key:
                raise ValueError(
                    f'Missing DCID mapping for LGD code {lgd_code!r} '
                    f'({inferred_state}, {raw_district!r}) in {filepath}')
            dedup_key = (place_key, obs_date)
            if dedup_key in seen_keys:
                prev_state, prev_name = seen_keys[dedup_key]
                raise ValueError(
                    f'Duplicate district key {dedup_key} in {filepath}: '
                    f'({prev_state}, {prev_name!r}) vs ({inferred_state}, {raw_district!r})'
                )
            seen_keys[dedup_key] = (inferred_state, raw_district)
            row: Dict[str, str] = {
                'Level': 'Level:District',
                'PlaceKey': place_key,
                'Date': obs_date,
            }
            for norm_key, ci in indicator_col_idx.items():
                row[norm_key] = _clean_numeric_cell(data_df.iat[row_idx, ci])
            rows.append(row)

    if unresolved:
        raise ValueError(
            f'Unresolved districts in {filepath} ({len(unresolved)}): {unresolved[:15]}'
        )
    if not rows:
        raise ValueError(f'Extracted 0 district rows from {filepath}')
    return rows, excluded_subdistrict_count


def _split_district_state_blocks(
    data_df: pd.DataFrame,
    sn_col: int,
    district_col: int,
    explicit_state_col: Optional[int],
) -> List[Tuple[Optional[str], List[Tuple[int, str]]]]:
    """Groups district rows into state blocks for deterministic LGD disambiguation."""
    if explicit_state_col is not None:
        by_state: Dict[str, List[Tuple[int, str]]] = {}
        for row_idx in range(len(data_df)):
            raw_d = data_df.iat[row_idx, district_col]
            raw_s = data_df.iat[row_idx, explicit_state_col]
            if pd.isna(raw_d) or not str(raw_d).strip():
                continue
            st_val = (geo_resolver.normalize_lgd_state_name(str(raw_s))
                      if pd.notna(raw_s) else '')
            by_state.setdefault(st_val, []).append(
                (row_idx, str(raw_d).strip()))
        return [(st or None, entries) for st, entries in by_state.items()]

    blocks: List[Tuple[Optional[str], List[Tuple[int, str]]]] = []
    current: List[Tuple[int, str]] = []
    prev_sn: Optional[float] = None
    prev_dname = ''
    for row_idx in range(len(data_df)):
        raw_d = data_df.iat[row_idx, district_col]
        if pd.isna(raw_d):
            continue
        dname = str(raw_d).strip()
        if dname.lower() in _DISTRICT_ROW_SKIP_TOKENS:
            continue
        raw_sn = data_df.iat[row_idx, sn_col]
        sn_val: Optional[float] = None
        if pd.notna(raw_sn):
            try:
                sn_val = float(str(raw_sn).strip())
            except ValueError:
                sn_val = None

        is_serial_reset = (sn_val == 1.0 or
                           (prev_sn is not None and sn_val is not None and
                            sn_val <= prev_sn))
        # Catches files (such as 2018-2019.xlsx) where a state boundary omits
        # resetting the serial number to 1 (e.g., Yamunanagar -> Bilaspur).
        is_alpha_wrap = bool(prev_dname and prev_dname[0].upper() >= 'T' and
                             dname[0].upper() <= 'C')
        if current and (is_serial_reset or is_alpha_wrap):
            blocks.append((None, current))
            current = []
        current.append((row_idx, dname))
        prev_sn = sn_val
        prev_dname = dname
    if current:
        blocks.append((None, current))
    return blocks


def _read_raw_workbook(filepath: str, level_label: str) -> pd.DataFrame:
    """Reads an HTML-exported .xls or Excel workbook into a raw DataFrame."""
    if _is_html_workbook(filepath):
        tables = pd.read_html(filepath)
        if not tables:
            raise ValueError(
                f'No HTML tables found in {level_label} workbook: {filepath}')
        return tables[0]
    ext = os.path.splitext(filepath)[1].lower()
    engine = 'openpyxl' if ext == '.xlsx' else None
    return pd.read_excel(filepath, engine=engine)


def _find_first_data_row(
    df: pd.DataFrame,
    start_row: int,
    max_cols: int,
    skip_tokens: AbstractSet[str],
) -> int:
    """Finds the first non-blank, non-header row index at or after start_row."""
    data_start = start_row
    col_limit = min(max_cols, df.shape[1])
    while data_start < len(df):
        row_vals = df.iloc[data_start, :col_limit].tolist()
        if any(
                pd.notna(v) and str(v).strip().lower() not in skip_tokens
                for v in row_vals):
            break
        data_start += 1
    return data_start


def _match_flat_indicator_columns(
    columns: Sequence[object],
    target_keys: AbstractSet[str],
    fy_row: Optional[Sequence[str]],
    short_fy: str,
) -> Dict[str, int]:
    """Maps normalized target indicator keys to the first matching column index."""
    matched: Dict[str, int] = {}
    last_indicator = ''
    for ci, col_name in enumerate(columns):
        col_str = str(col_name).strip()
        if not col_str.startswith('Unnamed:'):
            last_indicator = col_str
        norm_key = normalize_indicator_key(last_indicator)
        if norm_key not in target_keys:
            continue
        if fy_row is not None and not _matches_fy_label(fy_row[ci], short_fy):
            continue
        matched.setdefault(norm_key, ci)
    return matched


def _is_html_workbook(filepath: str) -> bool:
    """Detects whether an .xls file is actually an HTML table export (SAS/HMIS)."""
    with open(filepath, 'rb') as f:
        head = f.read(512).lstrip().lower()
    return (head.startswith(b'<!doctype') or b'<table' in head or
            b'<html' in head)


def _clean_numeric_cell(value: object) -> str:
    """Returns a cleaned numeric string, or empty string for NaN/placeholder cells."""
    if value is None or pd.isna(value):
        return ''
    text = str(value).strip()
    if text.lower() in _NON_NUMERIC_PLACEHOLDERS:
        return ''
    cleaned = text.replace(',', '').strip()
    try:
        float(cleaned)
    except ValueError:
        return ''
    return cleaned


def _matches_fy_label(cell_text: str, short_fy: str) -> bool:
    """Checks whether a year subheader matches target short_fy (e.g. '2019-20')."""
    text = str(cell_text).strip()
    if text == short_fy:
        return True
    start_yr = short_fy[:4]
    end_yr = f'{int(start_yr) + 1:04d}'
    return text in (f'{start_yr}-{end_yr}', f'{start_yr} - {short_fy[-2:]}',
                    f'{start_yr} - {end_yr}')
