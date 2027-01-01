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
"""2008 Israel Census JSON and Mifkad .xls/.xlsx conversion helpers."""

from collections import defaultdict
import csv
import json
import os
import sys
from typing import Any

from absl import logging

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPT_DIR, '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from statvar_imports.israel_census import table_io  # pylint: disable=wrong-import-position

CENSUS_2008_REGION_CODE_MAP = {
    '999': 'ISR',
    '1': 'DIST_1',
    '2': 'DIST_2',
    '3': 'DIST_3',
    '4': 'DIST_4',
    '5': 'DIST_5',
    '6': 'DIST_6',
    '7': 'DIST_7',
    '21': 'SUBDIST_21',
    '24': 'SUBDIST_24',
    '29': 'SUBDIST_29',
    '31': 'SUBDIST_31',
    '32': 'SUBDIST_32',
    '41': 'SUBDIST_41',
    '42': 'SUBDIST_42',
    '43': 'SUBDIST_43',
    '44': 'SUBDIST_44',
    '61': 'SUBDIST_61',
    '62': 'SUBDIST_62',
}

CENSUS_2008_AGE_SUBJECT_COL_MAP = {
    '218': 'Those aged 15 and over – total',
    '219': 'Men aged 15 and over– total',
    '220': 'Women aged 15 and over– total',
    '221': 'Those aged 5 and over – total **',
    '222': 'Percentage of males aged 5 and over **',
    '223': 'Percentage of females aged 5 and over **',
    '224': 'Those aged 65+ – total **',
}

CENSUS_2008_POP_SUBJECT_COL_MAP = {
    '18': 'Population – total',
    '19': 'Males – total',
    '20': 'Females – total',
}

MIFKAD_2008_AGE_ROWS_1_14 = {
    'Total': '',
    'TOTAL': '',
    'סך הכל': '',
    '14-0': '_0To14Years',
    '0-14': '_0To14Years',
    '24-15': '_15To24Years',
    '15-24': '_15To24Years',
    '34-25': '_25To34Years',
    '25-34': '_25To34Years',
    '39-35': '_35To39Years',
    '35-39': '_35To39Years',
    '44-40': '_40To44Years',
    '40-44': '_40To44Years',
    '49-45': '_45To49Years',
    '45-49': '_45To49Years',
    '54-50': '_50To54Years',
    '50-54': '_50To54Years',
    '59-55': '_55To59Years',
    '55-59': '_55To59Years',
    '64-60': '_60To64Years',
    '60-64': '_60To64Years',
    '69-65': '_65To69Years',
    '65-69': '_65To69Years',
    '74-70': '_70To74Years',
    '70-74': '_70To74Years',
    '79-75': '_75To79Years',
    '75-79': '_75To79Years',
    '84-80': '_80To84Years',
    '80-84': '_80To84Years',
    '+85': '_85OrMoreYears',
    '85+': '_85OrMoreYears',
}

MIFKAD_2008_MARITAL_COLS_1_14 = (
    (1, ''),
    (2, '_NeverMarried'),
    (3, '_MarriedAndNotSeparated'),
    (4, '_Divorced'),
    (5, '_Widowed'),
    (6, '_Separated'),
)

MIFKAD_2008_DIST_MAP = {
    'TOTAL': 'ISR',
    'Jerusalem District': 'DIST_1',
    'Northern District': 'DIST_2',
    'Haifa District': 'DIST_3',
    'Central District': 'DIST_4',
    'Tel Aviv District': 'DIST_5',
    'Southern District': 'DIST_6',
    'Judea and Samaria Area': 'DIST_7',
}

MIFKAD_2008_URBAN_RURAL_COLS = (
    (1, 'Grand totalTotal'),
    (2, 'Grand totalMales'),
    (3, 'Grand totalFemales'),
    (4, 'Urban localitiesTotal'),
    (5, 'Urban localitiesMales'),
    (6, 'Urban localitiesFemales'),
    (7, 'Rural localitiesTotal'),
    (8, 'Rural localitiesMales'),
    (9, 'Rural localitiesFemales'),
)

MIFKAD_2008_EMP_MARITAL_ROWS = {
    'TOTAL': '',
    'Never married': '_NeverMarried',
    'Married': '_MarriedAndNotSeparated',
    'Divorced': '_Divorced',
    'Widowed': '_Widowed',
}

MIFKAD_2008_EMP_AGE_COLS = (
    (1, ''),
    (2, '_15To24Years'),
    (3, '_25To29Years'),
    (4, '_30To34Years'),
    (5, '_35To39Years'),
    (6, '_40To44Years'),
    (7, '_45To49Years'),
    (8, '_50To54Years'),
    (9, '_55To59Years'),
    (10, '_60To64Years'),
    (11, '_65OrMoreYears'),
)


def parse_cbs_boardsgenerator_census_payload(
    payload: dict[str, Any],
    region_code: str,
    data_mode: str,
) -> list[dict[str, str]]:
    """Extracts 2008 Census subject rows from a boardsgenerator.cbs.gov.il GetCensusData payload."""
    rows: list[dict[str, str]] = []
    if not isinstance(payload, dict):
        return rows
    groups = payload.get('Groups')
    if not isinstance(groups, list):
        return rows
    for group in groups:
        if not isinstance(group, dict):
            continue
        raw_group_id = group.get('Id')
        raw_group_name = group.get('Name')
        group_id = '' if raw_group_id is None else str(raw_group_id).strip()
        group_name = ('' if raw_group_name is None else
                      str(raw_group_name).strip())
        subjects = group.get('Subjects')
        if not isinstance(subjects, list):
            continue
        for subj in subjects:
            if not isinstance(subj, dict):
                continue
            raw_subject_id = subj.get('Id')
            raw_subject_name = subj.get('Name')
            raw_val = subj.get('Value')
            subject_id = ('' if raw_subject_id is None else
                          str(raw_subject_id).strip())
            subject_name = ('' if raw_subject_name is None else
                            str(raw_subject_name).strip())
            val = '' if raw_val is None else str(raw_val).strip()
            if not subject_id or not val:
                continue
            rows.append({
                'region_code': region_code,
                'data_mode': data_mode,
                'group_id': group_id,
                'group_name': group_name,
                'subject_id': subject_id,
                'subject_name': subject_name,
                'value': val,
            })
    return rows


def _convert_yishuv_json_to_csvs(json_path: str, output_dir: str) -> None:
    """Converts cbs_yishuv_census_2008.json into the 3 regional 2008 Census CSVs."""
    if not os.path.exists(json_path):
        raise FileNotFoundError(
            f'Missing raw 2008 Census JSON file: {json_path}')
    with open(json_path, 'r', encoding='utf-8') as fp:
        records = json.load(fp)
    if not isinstance(records, list):
        raise RuntimeError(
            f'Expected list of records in 2008 Census JSON file: {json_path}')

    all_rows: list[dict[str, str]] = []
    for item in records:
        if not isinstance(item, dict):
            continue
        raw_region_code = item.get('region_code')
        raw_data_mode = item.get('data_mode')
        all_rows.extend(
            parse_cbs_boardsgenerator_census_payload(
                item.get('payload') or {},
                '' if raw_region_code is None else str(raw_region_code),
                '' if raw_data_mode is None else str(raw_data_mode),
            ))

    machoz_age: dict[str, dict[str, str]] = defaultdict(dict)
    nafa_age: dict[str, dict[str, str]] = defaultdict(dict)
    nafa_pop: dict[str, dict[str, str]] = defaultdict(dict)

    for row in all_rows:
        data_mode = row.get('data_mode', '').strip()
        region_code = row.get('region_code', '').strip()
        reg_key = CENSUS_2008_REGION_CODE_MAP.get(region_code, '')
        subject_id = row.get('subject_id', '').strip()
        raw_val = table_io._parse_number(row.get('value'))
        if not (data_mode and reg_key and subject_id and raw_val is not None):
            continue
        if raw_val < 0:
            logging.warning(
                'Skipping negative 2008 Census value for region_code=%s '
                'data_mode=%s subject_id=%s: %s',
                region_code,
                data_mode,
                subject_id,
                raw_val,
            )
            continue

        if subject_id in CENSUS_2008_AGE_SUBJECT_COL_MAP:
            col = CENSUS_2008_AGE_SUBJECT_COL_MAP[subject_id]
            if data_mode == 'Machoz':
                machoz_age[reg_key][col] = table_io._format_number(raw_val)
            elif data_mode == 'Nafa':
                nafa_age[reg_key][col] = table_io._format_number(raw_val)
            else:
                logging.warning(
                    'Skipping unexpected 2008 Census data_mode=%r for '
                    'region_code=%s subject_id=%s',
                    data_mode,
                    region_code,
                    subject_id,
                )

        if data_mode == 'Nafa' and subject_id in CENSUS_2008_POP_SUBJECT_COL_MAP:
            col = CENSUS_2008_POP_SUBJECT_COL_MAP[subject_id]
            nafa_pop[reg_key][col] = table_io._format_number(raw_val)

    age_fields = (
        'Region',
        'Year',
        'Those aged 15 and over – total',
        'Men aged 15 and over– total',
        'Women aged 15 and over– total',
        'Those aged 5 and over – total **',
        'Percentage of males aged 5 and over **',
        'Percentage of females aged 5 and over **',
        'Those aged 65+ – total **',
    )
    pop_fields = (
        'Region',
        'Year',
        'Population – total',
        'Males – total',
        'Females – total',
    )

    table_io._write_rows_atomically(
        os.path.join(output_dir, 'isr_agebracket_gender_aa1_2008.csv'),
        age_fields,
        [{
            'Region': reg,
            'Year': '2008',
            **cols
        } for reg, cols in sorted(machoz_age.items())],
    )
    table_io._write_rows_atomically(
        os.path.join(output_dir, 'isr_subdistrict_age_gender_2008.csv'),
        age_fields,
        [{
            'Region': reg,
            'Year': '2008',
            **cols
        } for reg, cols in sorted(nafa_age.items())],
    )
    table_io._write_rows_atomically(
        os.path.join(output_dir, 'isr_subdistrict_population_gender_2008.csv'),
        pop_fields,
        [{
            'Region': reg,
            'Year': '2008',
            **cols
        } for reg, cols in sorted(nafa_pop.items())],
    )


def _read_mifkad_table_rows(fpath: str) -> list[list[str]]:
    """Reads rows from a raw CBS Mifkad table (.xls/.xlsx binary or .csv text)."""
    if not os.path.exists(fpath):
        raise FileNotFoundError(f'Missing Mifkad table file: {fpath}')
    with open(fpath, 'rb') as fp:
        head = fp.read(8)
    if head.startswith(b'\xd0\xcf\x11\xe0') or head.startswith(b'PK\x03\x04'):
        import pandas as pd  # pylint: disable=import-outside-toplevel

        engine = 'openpyxl' if head.startswith(b'PK\x03\x04') else 'calamine'
        df = pd.read_excel(fpath, header=None, dtype=str,
                           engine=engine).fillna('')
        return [[str(c) for c in row] for row in df.values.tolist()]
    with open(fpath, 'r', encoding='utf-8-sig', errors='replace') as fp:
        return list(csv.reader(fp))


def _match_mifkad_row_label(
    row: list[str],
    mapping: dict[str, str],
    preferred_indices: tuple[int, ...],
) -> str | None:
    """Resolves a Mifkad row label against mapping using preferred indices, last non-empty cell, and row[0]."""
    candidates: list[str] = []
    for idx in preferred_indices:
        if 0 <= idx < len(row):
            cand = row[idx].strip()
            if cand:
                candidates.append(cand)
    for cell in reversed(row):
        cand = cell.strip()
        if cand:
            candidates.append(cand)
            break
    if row:
        cand = row[0].strip()
        if cand:
            candidates.append(cand)
    for cand in candidates:
        if cand in mapping:
            return mapping[cand]
    return None


def _convert_dem1_2_xls_to_csv(xls_path: str, dest_path: str) -> None:
    """Converts dem1_2.xls (in hundreds) into isr_urban_rural_gender_aa1_2008.csv."""
    headers = ['Region', 'Year'
              ] + [col_name for _, col_name in MIFKAD_2008_URBAN_RURAL_COLS]
    rows_by_reg: dict[str, list[str]] = {}
    for row in _read_mifkad_table_rows(xls_path):
        if len(row) < 10:
            continue
        reg = _match_mifkad_row_label(row, MIFKAD_2008_DIST_MAP, (10,))
        if not reg:
            continue
        vals: list[str] = []
        for col_idx, col_name in MIFKAD_2008_URBAN_RURAL_COLS:
            if reg == 'ISR' and col_name == 'Grand totalTotal':
                vals.append('')
                continue
            val = table_io._parse_number(row[col_idx])
            if val is not None and val < 0:
                logging.warning(
                    'Skipping negative value in %s for %s col=%s: %s',
                    xls_path,
                    reg,
                    col_name,
                    val,
                )
                vals.append('')
                continue
            vals.append('' if val is None else table_io._format_number(val))
        if any(vals):
            rows_by_reg[reg] = vals

    if not rows_by_reg:
        raise RuntimeError(f'No data rows extracted from {xls_path}')

    table_rows = [
        [reg, '2008'] + rows_by_reg[reg] for reg in sorted(rows_by_reg)
    ]
    table_io._write_table_atomically(dest_path, headers, table_rows)


def _convert_dem1_14_xls_to_csv(xls_path: str, dest_path: str) -> None:
    """Converts dem1_14.xls (in hundreds) into isr_age_maritalstatus_2008.csv."""
    # Canonical Data Commons StatVars (Count_Person_NeverMarried,
    # Count_Person_MarriedAndNotSeparated, Count_Person_Divorced,
    # Count_Person_Widowed, Count_Person_Separated) all specify
    # age: Years15Onwards. Subtracting the 0-14 row from the all-ages TOTAL row
    # yields the exact 15+ population (notably removing 2,052,460 children from
    # Never married: 36,684.4 - 20,524.6 = 16,159.8 hundreds = 1,615,980).
    age_order = (
        ('', '15+'),
        ('_0To14Years', '0-14'),
        ('_15To24Years', '15-24'),
        ('_25To34Years', '25-34'),
        ('_35To39Years', '35-39'),
        ('_40To44Years', '40-44'),
        ('_45To49Years', '45-49'),
        ('_50To54Years', '50-54'),
        ('_55To59Years', '55-59'),
        ('_60To64Years', '60-64'),
        ('_65To69Years', '65-69'),
        ('_70To74Years', '70-74'),
        ('_75To79Years', '75-79'),
        ('_80To84Years', '80-84'),
        ('_85OrMoreYears', '85+'),
    )
    marital_cols = (
        ('', 'Total'),
        ('_NeverMarried', 'Never married'),
        ('_MarriedAndNotSeparated', 'Married'),
        ('_Divorced', 'Divorced'),
        ('_Widowed', 'Widowed'),
        ('_Separated', 'Married but separated'),
    )

    raw_cells: dict[tuple[str, str], float] = {}
    invalid_child_cols: set[str] = set()
    for row in _read_mifkad_table_rows(xls_path):
        if len(row) < 7:
            continue
        age_suf = _match_mifkad_row_label(row, MIFKAD_2008_AGE_ROWS_1_14,
                                          (7, 0))
        if age_suf is None:
            continue
        for col_idx, marital_suf in MIFKAD_2008_MARITAL_COLS_1_14:
            if age_suf == '' and marital_suf == '':
                continue
            val = table_io._parse_number(row[col_idx])
            if val is None:
                continue
            if val < 0:
                logging.warning(
                    'Skipping negative cell (%s, %s) in %s: %s',
                    age_suf or 'TOTAL',
                    marital_suf or 'Total',
                    xls_path,
                    val,
                )
                if age_suf == '_0To14Years':
                    invalid_child_cols.add(marital_suf)
                continue
            raw_cells[(age_suf, marital_suf)] = val

    cell_map: dict[tuple[str, str], str] = {}
    for (age_suf, marital_suf), val in raw_cells.items():
        if age_suf != '':
            cell_map[(age_suf, marital_suf)] = table_io._format_number(val)
            continue
        if marital_suf in invalid_child_cols:
            logging.warning(
                'Skipping 15+ total for %s in %s due to negative 0-14 cell',
                marital_suf,
                xls_path,
            )
            continue
        child_val = raw_cells.get(('_0To14Years', marital_suf))
        if marital_suf == '_NeverMarried' and child_val is None:
            logging.warning(
                'Skipping 15+ Never married total in %s: missing 0-14 row '
                'needed to subtract children from all-ages total (%s)',
                xls_path,
                val,
            )
            continue
        if child_val is not None:
            if val < child_val:
                logging.warning(
                    'Skipping anomalous 15+ total for %s in %s: all-ages (%s) < 0-14 (%s)',
                    marital_suf,
                    xls_path,
                    val,
                    child_val,
                )
                continue
            cell_map[('',
                      marital_suf)] = table_io._format_number(val - child_val)
        else:
            cell_map[('', marital_suf)] = table_io._format_number(val)

    if not cell_map:
        raise RuntimeError(f'No data rows extracted from {xls_path}')

    headers = ['Year', 'Region', 'Age group'] + [m[1] for m in marital_cols]
    table_rows: list[list[str]] = []
    for age_suf, age_label in age_order:
        vals = [cell_map.get((age_suf, m_suf), '') for m_suf, _ in marital_cols]
        if any(vals):
            table_rows.append(['2008', 'ISR', age_label] + vals)
    table_io._write_table_atomically(dest_path, headers, table_rows)


def _convert_emp_xls_to_csv(
    xls_path: str,
    dest_path: str,
    gender_suf: str,
    is_female: bool,
) -> None:
    """Converts a Mifkad employment .xls table (in hundreds) into its 2D CSV."""
    marital_rows = (
        ('', 'סך הכל'),
        ('_NeverMarried', 'רווקה' if is_female else 'רווק'),
        ('_MarriedAndNotSeparated', 'נשואה' if is_female else 'נשוי'),
        ('_Divorced', 'גרושה' if is_female else 'גרוש'),
        ('_Widowed', 'אלמנה' if is_female else 'אלמן'),
    )
    age_cols = (
        ('', 'סך הכל'),
        ('_15To24Years', '24-15'),
        ('_25To29Years', '29-25'),
        ('_30To34Years', '34-30'),
        ('_35To39Years', '39-35'),
        ('_40To44Years', '44-40'),
        ('_45To49Years', '49-45'),
        ('_50To54Years', '54-50'),
        ('_55To59Years', '59-55'),
        ('_60To64Years', '64-60'),
        ('_65OrMoreYears', '+65'),
    )

    cell_map: dict[tuple[str, str], str] = {}
    widowed_15_39: str = ''
    for row in _read_mifkad_table_rows(xls_path):
        if len(row) < 12:
            continue
        marital_suf = _match_mifkad_row_label(row, MIFKAD_2008_EMP_MARITAL_ROWS,
                                              (12, 0))
        if marital_suf is None:
            continue
        for col_idx, age_suf in MIFKAD_2008_EMP_AGE_COLS:
            val = table_io._parse_number(row[col_idx])
            if val is None:
                continue
            if val < 0:
                logging.warning(
                    'Skipping negative employment cell (%s, %s) in %s: %s',
                    marital_suf or 'TOTAL',
                    age_suf or 'TOTAL',
                    xls_path,
                    val,
                )
                continue
            # CBS footnote R26 in lab4_14_1.xls (employed men) merges ages
            # 15-39 for widowed men into the 35-39 cell (2.1 hundreds = 210).
            if (gender_suf == '_Male' and marital_suf == '_Widowed' and
                    age_suf == '_35To39Years'):
                widowed_15_39 = table_io._format_number(val)
            else:
                cell_map[(marital_suf, age_suf)] = table_io._format_number(val)

    if gender_suf == '_Male' and widowed_15_39:
        overlapping = [
            age_suf for age_suf in ('_15To24Years', '_25To29Years',
                                    '_30To34Years')
            if ('_Widowed', age_suf) in cell_map
        ]
        if overlapping:
            raise RuntimeError(
                f'Unexpected widowed male 15-34 cells {overlapping} present '
                f'alongside CBS footnote R26 merged 15-39 cell in {xls_path}; '
                f'emitting both would double-count ages 15-34')

    if not cell_map and not widowed_15_39:
        raise RuntimeError(f'No data rows extracted from {xls_path}')

    headers = ['Year', 'Region', 'code'] + [a[1] for a in age_cols]
    table_rows: list[list[str]] = []
    for m_suf, m_label in marital_rows:
        vals = [cell_map.get((m_suf, a_suf), '') for a_suf, _ in age_cols]
        if gender_suf and m_suf == '' and vals and vals[0]:
            base_val = vals[0]
            vals[0] = ''
            row_vals = [''] * len(age_cols)
            row_vals[0] = base_val
            table_rows.append(['2008', 'ISR', 'מועסקים'] + row_vals)
        if any(vals):
            table_rows.append(['2008', 'ISR', m_label] + vals)
    if gender_suf == '_Male' and widowed_15_39:
        vals = [''] * len(age_cols)
        vals[0] = widowed_15_39
        table_rows.append(['2008', 'ISR', 'אלמן_15_39'] + vals)
    table_io._write_table_atomically(dest_path, headers, table_rows)
