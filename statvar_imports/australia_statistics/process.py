#!/usr/bin/env python3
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
"""Preprocesses raw ABS SDMX CSVs and Excel workbooks into a unified staged CSV."""

from collections.abc import Iterator
import csv
import glob
import io
import os
import pathlib
import re
import tempfile
from typing import Any

from absl import app
from absl import flags
from absl import logging
import openpyxl
import xlrd

_MODULE_DIR = os.path.dirname(os.path.abspath(__file__))

_FLAGS = flags.FLAGS


def _define_flags() -> None:
    """Defines command-line flags for this script."""
    flags.DEFINE_string(
        'input_data',
        os.path.join(_MODULE_DIR, 'input_files/*'),
        'Comma-separated list or glob pattern of raw ABS input files.',
    )
    flags.DEFINE_string(
        'output_csv',
        os.path.join(_MODULE_DIR,
                     'staged_files/australia_statistics_staged_input.csv'),
        'Output path for the unified staged CSV file.',
    )


CSV_HEADER = [
    'observationDate',
    'indicatorCd',
    'regionCd',
    'value',
]

SDMX_REGION_CODES = {'AUS', '1', '2', '3', '4', '5', '6', '7', '8'}

STATE_NAMES = {
    'New South Wales',
    'Victoria',
    'Queensland',
    'South Australia',
    'Western Australia',
    'Tasmania',
    'Northern Territory',
    'Australian Capital Territory',
    'Capital Territory',
}

LF_MEASURES = {
    ('M3', '3'),
    ('M3', '1'),
    ('M3', '2'),
    ('M6', '3'),
    ('M6', '1'),
    ('M6', '2'),
    ('M13', '3'),
    ('M13', '1'),
    ('M13', '2'),
}

ERP_AGES = {
    'A04',
    'A59',
    'A10',
    'A15',
    'A20',
    'A25',
    'A30',
    'A35',
    'A40',
    'A45',
    'A50',
    'A55',
    'A60',
    'A65',
    'A70',
    'A75',
    'A80',
    '8599',
    'TOT',
}

HIST_AGE_LABELS = {
    '0-4',
    '0-4 years',
    '5-9',
    '5-9 years',
    '10-14',
    '10-14 years',
    '15-19',
    '15-19 years',
    '20-24',
    '20-24 years',
    '25-29',
    '25-29 years',
    '30-34',
    '30-34 years',
    '35-39',
    '35-39 years',
    '40-44',
    '40-44 years',
    '45-49',
    '45-49 years',
    '50-54',
    '50-54 years',
    '55-59',
    '55-59 years',
    '60-64',
    '60-64 years',
    '65-69',
    '65-69 years',
    '70-74',
    '70-74 years',
    '75-79',
    '75-79 years',
    '80-84',
    '80-84 years',
    '85 and over',
    '85 years and over',
    'Total',
}

HEALTH_CONDITIONS = {
    'Arthritis',
    'Asthma',
    'Cancer (including remission)',
    'Dementia (including Alzheimer\u2019s)',
    "Dementia (including Alzheimer's)",
    'Dementia (including Alzheimer)',
    'Diabetes (excluding gestational diabetes)',
    'Heart disease (including heart attack or angina)',
    'Kidney disease',
    'Lung condition (including COPD or emphysema)(d)',
    'Lung condition (including COPD or emphysema)(e)',
    'Mental health condition (including depression or anxiety)',
    'Stroke',
}

INCOME_LABELS = {
    'Lowest quintile',
    'Second quintile',
    'Third quintile',
    'Fourth quintile',
    'Highest quintile',
    '10th (P10)',
    '20th (P20)',
    '30th (P30)',
    '40th (P40)',
    '50th (P50)',
    '60th (P60)',
    '70th (P70)',
    '80th (P80)',
    '90th (P90)',
}

_CENSUS_2021_SEX_COLS = ((2, 'Males'), (3, 'Females'), (4, 'Persons'))

_RECENT_LE_TABLE_REGIONS = {
    1: 'NSW',
    2: 'VIC',
    3: 'QLD',
    4: 'SA',
    5: 'WA',
    6: 'TAS',
    7: 'NT',
    8: 'ACT',
    9: 'AUS',
}


def _cell_text(ws: Any, row: int, col: int) -> str:
    """Returns stripped text from an openpyxl worksheet cell."""
    return str(ws.cell(row, col).value or '').strip()


def _format_number(val: Any, precision: int = 4) -> str:
    """Formats numeric values cleanly without trailing zeroes."""
    f = float(val)
    if f.is_integer():
        return str(int(round(f)))
    return str(round(f, precision)).rstrip('0').rstrip('.')


def _make_row(
    observation_date: str,
    indicator_cd: str,
    region_cd: str,
    value: str,
) -> dict[str, str]:
    """Constructs a standardized input CSV row dictionary."""
    return {
        'observationDate': str(observation_date),
        'indicatorCd': str(indicator_cd),
        'regionCd': str(region_cd),
        'value': str(value),
    }


def parse_sdmx_labour_force_csv(csv_text: str) -> list[dict[str, str]]:
    """Extracts raw ABS SDMX Labour Force rows without scaling."""
    rows: list[dict[str, str]] = []
    reader = csv.DictReader(io.StringIO(csv_text))
    for r in reader:
        region = r.get('REGION', '').strip()
        measure = r.get('MEASURE', '').strip()
        sex = r.get('SEX', '').strip()
        period = r.get('TIME_PERIOD', '').strip()
        obs_val = r.get('OBS_VALUE', '').strip()
        if (not obs_val or region not in SDMX_REGION_CODES or
            (measure, sex) not in LF_MEASURES):
            continue
        indicator_cd = f'LF_{measure}_{sex}'
        if measure == 'M13':
            val_str = _format_number(float(obs_val), precision=1)
        else:
            val_str = obs_val
        rows.append(_make_row(period, indicator_cd, region, val_str))
    return rows


def parse_sdmx_erp_q_csv(csv_text: str) -> list[dict[str, str]]:
    """Extracts raw ABS SDMX Quarterly ERP rows (June Q2 annual reference)."""
    rows: list[dict[str, str]] = []
    reader = csv.DictReader(io.StringIO(csv_text))
    for r in reader:
        period = r.get('TIME_PERIOD', '').strip()
        if not period.endswith('-Q2'):
            continue
        year = period.split('-')[0]
        region = r.get('REGION', '').strip()
        sex = r.get('SEX', '').strip()
        age = r.get('AGE', '').strip()
        obs_val = r.get('OBS_VALUE', '').strip()
        if (not obs_val or region not in SDMX_REGION_CODES or
                sex not in ('1', '2', '3') or age not in ERP_AGES):
            continue
        if year == '2021' and (region == 'AUS' or age == 'TOT'):
            # 2021 national age-by-sex and state total counts are sourced from
            # the 2021 Census Population Data Summary workbook.
            continue
        indicator_cd = f'ERP_{sex}_{age}'
        val_str = str(int(round(float(obs_val))))
        rows.append(_make_row(year, indicator_cd, region, val_str))
    return rows


def _build_census_2021_sex_rows(
    ws: Any,
    row_idx: int,
    suffix: str,
    region: str,
) -> list[dict[str, str]]:
    """Builds 2021 Census Males/Females/Persons rows for one worksheet row."""
    rows: list[dict[str, str]] = []
    for col_idx, sex in _CENSUS_2021_SEX_COLS:
        val = ws.cell(row_idx, col_idx).value
        if val is not None:
            rows.append(
                _make_row('2021', f'POP_{sex}_{suffix}', region, str(int(val))))
    return rows


def parse_census_2021_population_xlsx(
    xlsx_bytes: bytes,) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Parses 2021 Census Population data summary.xlsx (Table 1 and Table 3)."""
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True)

    gender_rows: list[dict[str, str]] = []
    ws1 = wb['Table 1']
    for r in range(1, ws1.max_row + 1):
        state_name = _cell_text(ws1, r, 1)
        if state_name in STATE_NAMES:
            gender_rows.extend(
                _build_census_2021_sex_rows(ws1, r, 'Total', state_name))

    agegrp_rows: list[dict[str, str]] = []
    ws3 = wb['Table 3']
    for r in range(1, ws3.max_row + 1):
        age_lbl = _cell_text(ws3, r, 1)
        if age_lbl in HIST_AGE_LABELS:
            agegrp_rows.extend(
                _build_census_2021_sex_rows(ws3, r, age_lbl, 'AUS'))

    return gender_rows, agegrp_rows


def parse_historical_population_xls(
    xls_bytes: bytes,
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[dict[str, str]]]:
    """Parses ABS 3105065001ds0002_2019.xls historical population tables."""
    wb = xlrd.open_workbook(file_contents=xls_bytes)

    def _parse_sheet(sheet_name: str, region_cd: str) -> list[dict[str, str]]:
        sh = wb.sheet_by_name(sheet_name)
        years = {
            c: str(int(float(sh.cell_value(4, c))))
            for c in range(1, sh.ncols)
            if sh.cell_value(4, c) != ''
        }
        gender_lbl: str | None = None
        out: list[dict[str, str]] = []
        for r in range(5, sh.nrows):
            lbl = str(sh.cell_value(r, 0)).strip()
            if lbl in ('Males', 'Females', 'Persons'):
                gender_lbl = lbl
                continue
            if lbl in HIST_AGE_LABELS and gender_lbl is not None:
                indicator_cd = f'POP_{gender_lbl}_{lbl}'
                for c, yr in years.items():
                    val = sh.cell_value(r, c)
                    if val != '' and val is not None:
                        out.append(
                            _make_row(
                                yr,
                                indicator_cd,
                                region_cd,
                                str(int(round(float(val)))),
                            ))
        return out

    aus_all = _parse_sheet('Table 2.1', 'AUS')
    aus_1901_1985 = [r for r in aus_all if int(r['observationDate']) <= 1985]
    aus_1986_2016 = [r for r in aus_all if int(r['observationDate']) >= 1986]

    state_sheets = [
        ('Table 2.4', 'NSW'),
        ('Table 2.6', 'VIC'),
        ('Table 2.8', 'QLD'),
        ('Table 2.10', 'SA'),
        ('Table 2.12', 'WA'),
        ('Table 2.15', 'TAS'),
        ('Table 2.16', 'NT'),
        ('Table 2.17', 'ACT'),
    ]
    states_rows: list[dict[str, str]] = []
    for sname, reg_cd in state_sheets:
        states_rows.extend(_parse_sheet(sname, reg_cd))

    return aus_1901_1985, aus_1986_2016, states_rows


def parse_health_2021_xlsx(
    xlsx_bytes: bytes,) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Parses 2021 Census Health data summary.xlsx (Table 1 and Table 3)."""
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True)

    ws1 = wb['Table 1']
    col_ages: dict[int, str] = {}
    for c in range(2, 21):
        top = _cell_text(ws1, 11, c)
        bot = _cell_text(ws1, 12, c)
        combined = f'{top} {bot}'.strip()
        if combined.startswith('Total'):
            col_ages[c] = 'Total'
        elif combined in HIST_AGE_LABELS:
            col_ages[c] = combined

    national_rows: list[dict[str, str]] = []
    sec_gender: str | None = None
    for r in range(13, ws1.max_row + 1):
        sec_hdr = _cell_text(ws1, r, 2)
        if sec_hdr in ('MALES', 'FEMALES', 'PERSONS'):
            sec_gender = sec_hdr
            continue
        cond_lbl = _cell_text(ws1, r, 1)
        if cond_lbl in HEALTH_CONDITIONS and sec_gender is not None:
            for c, age_lbl in col_ages.items():
                val = ws1.cell(r, c).value
                if val is None:
                    continue
                if age_lbl == 'Total' and sec_gender == 'PERSONS':
                    continue
                indicator_cd = f'HEALTH_{sec_gender}_{age_lbl}_{cond_lbl}'
                national_rows.append(
                    _make_row('2021', indicator_cd, 'AUS', str(int(val))))

    ws3 = wb['Table 3']
    col_regions = {
        2: 'NSW',
        3: 'VIC',
        4: 'QLD',
        5: 'SA',
        6: 'WA',
        7: 'TAS',
        8: 'NT',
        9: 'ACT',
        10: 'AUS',
    }
    state_rows: list[dict[str, str]] = []
    for r in range(13, ws3.max_row + 1):
        cond_lbl = _cell_text(ws3, r, 1)
        if cond_lbl in HEALTH_CONDITIONS:
            indicator_cd = f'HEALTH_Total_{cond_lbl}'
            for c, reg_cd in col_regions.items():
                val = ws3.cell(r, c).value
                if val is not None:
                    state_rows.append(
                        _make_row('2021', indicator_cd, reg_cd, str(int(val))))

    return national_rows, state_rows


def parse_household_income_xlsx(xlsx_bytes: bytes) -> list[dict[str, str]]:
    """Parses ABS Household income and income distribution Table 1.1."""
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True)
    ws = wb['Table 1.1']
    col_years: dict[int, str] = {}
    for c in range(3, ws.max_column + 1):
        hdr = _cell_text(ws, 5, c)
        if hdr:
            norm = hdr.replace('\u2013', '-').replace('\u2014', '-')
            if '-' in norm:
                start_part, end_part = norm.split('-', 1)
                year = (start_part[:2] +
                        end_part if len(end_part) == 2 else end_part)
                col_years[c] = year

    rows: list[dict[str, str]] = []
    for r in range(6, ws.max_row + 1):
        lbl = _cell_text(ws, r, 1)
        if lbl == 'Income share':
            break
        if lbl in INCOME_LABELS:
            indicator_cd = f'INC_{lbl}'
            for c, yr in col_years.items():
                val = ws.cell(r, c).value
                if val is not None:
                    rows.append(
                        _make_row(
                            yr,
                            indicator_cd,
                            'AUS',
                            _format_number(val),
                        ))
    return rows


def parse_historical_life_expectancy_xls(
    xls_bytes: bytes,) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Parses ABS 3105065001ds0006_2019.xls (Tables 6.1, 6.2, and 6.6)."""
    wb = xlrd.open_workbook(file_contents=xls_bytes)

    sh1 = wb.sheet_by_name('Table 6.1')
    valid_places = {
        'NSW',
        'Vic.',
        'Qld',
        'SA',
        'WA',
        'Tas.',
        'NT',
        'ACT(a)',
        'Australia(b)',
    }
    state_rows: list[dict[str, str]] = []
    gender_lbl: str | None = None
    for r in range(5, sh1.nrows):
        lbl = str(sh1.cell_value(r, 0)).strip()
        if lbl in ('Males', 'Females'):
            gender_lbl = lbl
            continue
        if lbl in valid_places and gender_lbl is not None:
            indicator_cd = f'LE_{gender_lbl}_0'
            for c in range(10, sh1.ncols):
                col_hdr = str(sh1.cell_value(4, c)).strip()
                if not col_hdr or col_hdr == '1993-1995':
                    continue
                yr = (col_hdr.split('-')[1] if '-' in col_hdr else str(
                    int(float(col_hdr))))
                val = sh1.cell_value(r, c)
                if val != '' and val is not None:
                    state_rows.append(
                        _make_row(
                            yr,
                            indicator_cd,
                            lbl,
                            _format_number(val, precision=2),
                        ))

    age_rows: list[dict[str, str]] = []
    for sname, g_lbl in [('Table 6.2', 'Males'), ('Table 6.6', 'Females')]:
        sh = wb.sheet_by_name(sname)
        cols = {
            c: str(sh.cell_value(4, c)).strip().split('-')[1]
            for c in range(1, sh.ncols)
            if str(sh.cell_value(4, c)).strip()
        }
        for r in range(6, sh.nrows):
            age_v = sh.cell_value(r, 0)
            if not isinstance(age_v, (int, float)):
                continue
            age = int(round(age_v))
            if 1 <= age <= 99:
                indicator_cd = f'LE_{g_lbl}_{age}'
                for c, yr in cols.items():
                    val = sh.cell_value(r, c)
                    if val != '' and val is not None:
                        age_rows.append(
                            _make_row(
                                yr,
                                indicator_cd,
                                'AUS',
                                _format_number(val, precision=2),
                            ))

    return age_rows, state_rows


def _recent_le_sheet_name(sheet_names: set[str], idx: int) -> str:
    """Returns the preferred ABS Life Tables sheet name for a table index."""
    preferred = f'Table_1.{idx}'
    if preferred in sheet_names:
        return preferred
    return f'Table {idx}'


def _iter_recent_le_rows(
    file_bytes: bytes,
    ext: str,
) -> Iterator[tuple[str, int | float, Any, Any]]:
    """Yields (region_cd, age_v, male_ex, female_ex) from Life Tables sheets."""
    if ext == 'xls':
        wb = xlrd.open_workbook(file_contents=file_bytes)
        sheet_names = set(wb.sheet_names())
        for idx, reg_cd in _RECENT_LE_TABLE_REGIONS.items():
            sh = wb.sheet_by_name(_recent_le_sheet_name(sheet_names, idx))
            for r in range(6, sh.nrows):
                age_v = sh.cell_value(r, 0)
                if not isinstance(age_v, (int, float)):
                    continue
                male_ex = sh.cell_value(r, 4)
                female_ex = sh.cell_value(r, 8)
                yield (
                    reg_cd,
                    age_v,
                    None if male_ex == '' else male_ex,
                    None if female_ex == '' else female_ex,
                )
        return

    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
    sheet_names = set(wb.sheetnames)
    for idx, reg_cd in _RECENT_LE_TABLE_REGIONS.items():
        sh = wb[_recent_le_sheet_name(sheet_names, idx)]
        for r in range(6, sh.max_row + 1):
            age_v = sh.cell(r, 1).value
            if not isinstance(age_v, (int, float)):
                continue
            yield (
                reg_cd,
                age_v,
                sh.cell(r, 5).value,
                sh.cell(r, 9).value,
            )


def parse_recent_life_expectancy_workbook(
    file_bytes: bytes,
    ext: str,
    end_year: str,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Parses a recent ABS Life Tables workbook (3302055001DO001_YYYYYYYY)."""
    age_rows: list[dict[str, str]] = []
    state_rows: list[dict[str, str]] = []

    for reg_cd, age_v, male_ex, female_ex in _iter_recent_le_rows(
            file_bytes, ext):
        age = int(round(age_v))
        if age == 0:
            target_rows = state_rows
        elif reg_cd == 'AUS' and 1 <= age <= 99:
            target_rows = age_rows
        else:
            continue
        for gender, val in (('Males', male_ex), ('Females', female_ex)):
            if val is not None:
                target_rows.append(
                    _make_row(
                        end_year,
                        f'LE_{gender}_{age}',
                        reg_cd,
                        _format_number(val, precision=2),
                    ))

    return age_rows, state_rows


def _atomic_write_text(target_path: str, content: str) -> None:
    """Writes text content atomically to target_path via a temp file."""
    target_dir = os.path.dirname(os.path.abspath(target_path))
    os.makedirs(target_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix='.tmp_proc_',
        suffix=os.path.splitext(target_path)[1],
        dir=target_dir,
    )
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as f:
            f.write(content)
        if not (os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 0):
            raise RuntimeError(
                f'Atomic write failed: {tmp_path} is empty or missing.')
        os.replace(tmp_path, target_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _write_staged_csv(target_path: str, rows: list[dict[str, str]]) -> str:
    """Writes staged CSV rows to target_path and returns target_path."""
    if not rows:
        raise RuntimeError(f'No rows produced for staged file: {target_path}')
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_HEADER, lineterminator='\n')
    writer.writeheader()
    writer.writerows(rows)
    _atomic_write_text(target_path, buf.getvalue())
    return target_path


def _expand_input_files(input_data: str) -> list[str]:
    """Expands comma-separated paths or glob patterns into non-empty file paths."""
    files: list[str] = []
    for pattern in input_data.split(','):
        pattern = pattern.strip()
        if not pattern:
            continue
        matched = sorted(glob.glob(pattern))
        if matched:
            files.extend(matched)
        elif os.path.exists(pattern):
            files.append(pattern)
    valid_files = [
        p for p in set(files) if os.path.isfile(p) and os.path.getsize(p) > 0
    ]
    return sorted(valid_files, key=lambda p: -os.path.getsize(p))


def _collect_staged_rows(raw_files: list[str]) -> list[dict[str, str]]:
    """Extracts and returns all standardized rows from raw ABS source files."""
    by_name = {os.path.basename(p): p for p in raw_files}
    rows: list[dict[str, str]] = []

    # 1. Pass through already-standardized CSVs (e.g. test_data/sample_input.csv)
    for fname, fpath in sorted(by_name.items()):
        if fname.endswith('.csv') and fname not in (
                'abs_lf_sdmx.csv',
                'abs_erp_q_sdmx.csv',
        ):
            with open(fpath, 'r', encoding='utf-8-sig') as f:
                reader = csv.DictReader(f)
                if reader.fieldnames and 'observationDate' in reader.fieldnames:
                    for row in reader:
                        rows.append({
                            'observationDate': row.get('observationDate', ''),
                            'indicatorCd': row.get('indicatorCd', ''),
                            'regionCd': row.get('regionCd', ''),
                            'value': row.get('value', ''),
                        })

    # 2. Labour Force SDMX CSV
    if 'abs_lf_sdmx.csv' in by_name:
        lf_csv = pathlib.Path(
            by_name['abs_lf_sdmx.csv']).read_text(encoding='utf-8')
        rows.extend(parse_sdmx_labour_force_csv(lf_csv))

    # 3. 2021 Census Population Excel workbook
    if 'population_data_summary_2021.xlsx' in by_name:
        g_2021, a_2021 = parse_census_2021_population_xlsx(
            pathlib.Path(
                by_name['population_data_summary_2021.xlsx']).read_bytes())
        rows.extend(g_2021)
        rows.extend(a_2021)

    # 4. Historical Population (.xls) + Quarterly ERP SDMX (.csv)
    if 'historical_population_2016.xls' in by_name:
        p1, p2, p_states = parse_historical_population_xls(
            pathlib.Path(
                by_name['historical_population_2016.xls']).read_bytes())
        rows.extend(p1)
        rows.extend(p2)
        rows.extend(p_states)
    if 'abs_erp_q_sdmx.csv' in by_name:
        erp_csv = pathlib.Path(
            by_name['abs_erp_q_sdmx.csv']).read_text(encoding='utf-8')
        rows.extend(parse_sdmx_erp_q_csv(erp_csv))

    # 5. 2021 Census Health Conditions Excel workbook
    if 'health_data_summary_2021.xlsx' in by_name:
        nat_health, state_health = parse_health_2021_xlsx(
            pathlib.Path(by_name['health_data_summary_2021.xlsx']).read_bytes())
        rows.extend(nat_health)
        rows.extend(state_health)

    # 6. Historical + Recent Life Expectancy workbooks
    if 'historical_life_expectancy_2016.xls' in by_name:
        h_age, h_state = parse_historical_life_expectancy_xls(
            pathlib.Path(
                by_name['historical_life_expectancy_2016.xls']).read_bytes())
        rows.extend(h_age)
        rows.extend(h_state)

    le_pattern = re.compile(r'^life_expectancy_\d{4}(\d{4})\.(xlsx|xls)$')
    for fname in sorted(by_name.keys()):
        m = le_pattern.match(fname)
        if m:
            end_yr, ext = m.group(1), m.group(2)
            r_age, r_state = parse_recent_life_expectancy_workbook(
                pathlib.Path(by_name[fname]).read_bytes(), ext, end_yr)
            rows.extend(r_age)
            rows.extend(r_state)

    # 7. Weekly Household Income Excel workbook
    if 'household_income_2019_20.xlsx' in by_name:
        rows.extend(
            parse_household_income_xlsx(
                pathlib.Path(
                    by_name['household_income_2019_20.xlsx']).read_bytes()))

    return rows


def _run_pipeline(input_data: str, output_csv: str) -> None:
    raw_files = _expand_input_files(input_data)
    if not raw_files:
        raise RuntimeError(f'No input files matched: {input_data}')

    rows = _collect_staged_rows(raw_files)
    output_csv = os.path.abspath(output_csv)
    _write_staged_csv(output_csv, rows)
    logging.info('Staged %d rows from %d input files into %s', len(rows),
                 len(raw_files), output_csv)


def main(_) -> None:
    try:
        _run_pipeline(_FLAGS.input_data, _FLAGS.output_csv)
    except Exception as e:
        logging.error('%s', e, exc_info=True)
        raise


if __name__ == '__main__':
    _define_flags()
    app.run(main)
