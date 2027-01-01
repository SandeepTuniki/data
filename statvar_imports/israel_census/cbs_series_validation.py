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
"""Pure CSV parsing, header alignment, and completeness validation for CBS Series API data."""

import csv
from dataclasses import dataclass
import io
import math
import os
import re
import sys

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPT_DIR, '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

CBS_SERIES_API_URL = 'https://apis.cbs.gov.il/series/data/path'

# Official CBS Time-Series DataBank paths on apis.cbs.gov.il:
# - 2,1,1,1: Population -> Population, by Population Group -> Population De Jure -> At End of Period
# - 2,3,1:   Population -> Live-Births and Deaths -> By Population Group
# - 4,2,1:   Health -> Mortality rates, by causes of death -> Data by select causes
CBS_SERIES_POPULATION_PATH_ID = '2,1,1,1'
CBS_SERIES_VITAL_STATS_PATH_ID = '2,3,1'
CBS_SERIES_CAUSE_OF_DEATH_PATH_ID = '4,2,1'

CBS_RAW_SERIES_FILES = {
    CBS_SERIES_POPULATION_PATH_ID: 'cbs_series_2_1_1_1.csv',
    CBS_SERIES_VITAL_STATS_PATH_ID: 'cbs_series_2_3_1.csv',
    CBS_SERIES_CAUSE_OF_DEATH_PATH_ID: 'cbs_series_4_2_1.csv',
}

CBS_SERIES_MIN_ANNUAL_ROWS: dict[str, dict[str, int]] = {
    CBS_SERIES_POPULATION_PATH_ID: {
        '3700': 77,
        '3701': 77,
        '3702': 45,
        '3703': 31,
        '3704': 31,
    },
    CBS_SERIES_VITAL_STATS_PATH_ID: {
        '3729': 29,
        '3747': 29,
        '3751': 28,
        '3752': 28,
        '3755': 28,
        '3759': 29,
        '3762': 29,
    },
    CBS_SERIES_CAUSE_OF_DEATH_PATH_ID: {
        # 70001 has 71 historical rows (1950-2022 excluding 2019 and one
        # missing year); the other 11 Jewish-and-Others series have 72 rows.
        '70001': 71,
        **{
            str(sid): 72 for sid in (*range(70002, 70007), *range(70008, 70014))
        },
        **{
            str(sid): 52 for sid in (*range(70015, 70021), *range(70022, 70028))
        },
        # 24 is the exact historical floor (1998-2022 excluding empty 2019)
        # for the 12 Arab cause-of-death series.
        **{
            str(sid): 24 for sid in (*range(70136, 70142), *range(70143, 70149))
        },
    },
}

CBS_SERIES_REQUIRED_EARLIEST_YEARS: dict[str, dict[str, str]] = {
    CBS_SERIES_POPULATION_PATH_ID: {
        '3700': '1949',
        '3701': '1949',
        '3702': '1949',
        '3703': '1995',
        '3704': '1995',
    },
    CBS_SERIES_VITAL_STATS_PATH_ID: {
        '3729': '1996',
        '3747': '1996',
        '3751': '1996',
        '3752': '1996',
        '3755': '1996',
        '3759': '1996',
        '3762': '1996',
    },
    CBS_SERIES_CAUSE_OF_DEATH_PATH_ID: {
        **{
            str(sid): '1950' for sid in (*range(70001, 70007), *range(
                                             70008, 70014))
        },
        **{
            str(sid): '1970' for sid in (*range(70015, 70021), *range(
                                             70022, 70028))
        },
        **{
            str(sid): '1998' for sid in (*range(70136, 70142), *range(
                                             70143, 70149))
        },
    },
}

# Known historical CBS API year gaps excluded from contiguous-year checks
# (CBS omits 2019 across all 36 cause-of-death series, which preprocess.py
# restores via _CBS_2019_CAUSE_OF_DEATH_FALLBACK, and omits 2017 for 70001).
CBS_SERIES_ALLOWED_YEAR_GAPS: dict[str, dict[str, frozenset[str]]] = {
    CBS_SERIES_CAUSE_OF_DEATH_PATH_ID: {
        '70001': frozenset({'2017', '2019'}),
        **{
            str(sid): frozenset({'2019'}) for sid in (
                *range(70002, 70007),
                *range(70008, 70014),
                *range(70015, 70021),
                *range(70022, 70028),
                *range(70136, 70142),
                *range(70143, 70149),
            )
        },
    },
}

CBS_SERIES_YEAR_PARITY_PAIRS: dict[str, tuple[tuple[str, str], ...]] = {
    CBS_SERIES_POPULATION_PATH_ID: (
        ('3700', '3701'),
        ('3700', '3702'),
        ('3701', '3702'),
        ('3703', '3704'),
    ),
}

_CBS_SERIES_MIN_UNIQUE_IDS = {
    CBS_SERIES_POPULATION_PATH_ID: 5,
    CBS_SERIES_VITAL_STATS_PATH_ID: 7,
    CBS_SERIES_CAUSE_OF_DEATH_PATH_ID: 36,
}

_CBS_MISSING_TOKENS = frozenset({'-', '..', '...', '*'})
_ANNUAL_TIME_PERIOD_RE = re.compile(r'^[0-9]{4}(?:-01)?$')


@dataclass(frozen=True, slots=True)
class _CompletenessSpec:
    req_annual_rows: dict[str, int]
    req_earliest_years: dict[str, str]
    req_allowed_gaps: dict[str, frozenset[str]]
    req_parity_pairs: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class _CompletenessReport:
    incomplete: dict[str, tuple[int, int]]
    missing_earliest: dict[str, tuple[str | None, str]]
    missing_contiguous: dict[str, list[str]]
    parity_mismatches: dict[tuple[str, str], dict[str, list[str]]]

    @property
    def is_complete(self) -> bool:
        return (not self.incomplete and not self.missing_earliest and
                not self.missing_contiguous and not self.parity_mismatches)


@dataclass(frozen=True, slots=True)
class _ParsedPage:
    header_row: list[str]
    header_names: list[str]
    obs_val_idx: int | None
    sids: set[str]
    explicit_annual: dict[str, set[str]]
    blank_annual: dict[str, set[str]]
    subannual_blank_sids: set[str]
    rows_by_key: dict[tuple[str, str, str], tuple[list[str], bool]]
    unkeyed_rows: list[list[str]]
    has_page_current: bool
    page_current: int
    page_last: int | None
    page_total_items: int | None


class _PageIntColumn:
    """Tracks a positive ASCII integer pagination column across CSV rows."""

    def __init__(self, idx: int | None) -> None:
        self._idx = idx
        self.values: set[int] = set()
        self._saw_nonempty = False
        self._saw_blank = False
        self._invalid = False

    def observe(self, row: list[str]) -> None:
        if self._idx is None:
            return
        raw = _cell(row, self._idx)
        if not raw:
            self._saw_blank = True
            return
        self._saw_nonempty = True
        if _is_ascii_digits(raw) and int(raw) >= 1:
            self.values.add(int(raw))
        else:
            self._invalid = True

    def is_invalid(self) -> bool:
        return (self._invalid or len(self.values) > 1 or
                (self._saw_nonempty and self._saw_blank))

    def single_value(self) -> int | None:
        return next(iter(self.values)) if self.values else None


def _is_ascii_digits(value: str) -> bool:
    """Returns True if value consists solely of ASCII decimal digits."""
    return bool(value) and value.isascii() and value.isdigit()


def _parse_annual_year(time_period: str) -> str | None:
    """Returns 4-digit ASCII year if time_period matches YYYY or YYYY-01, else None."""
    if _ANNUAL_TIME_PERIOD_RE.fullmatch(time_period):
        return time_period[:4]
    return None


def _is_subannual_period(time_period: str) -> bool:
    """Returns True if time_period is YYYY-<suffix> with suffix != '01' (e.g., 2024-02, 2024-Q2)."""
    return (len(time_period) >= 6 and _is_ascii_digits(time_period[:4]) and
            time_period[4] == '-' and time_period[5:] != '01')


def _is_valid_numeric_obs(val: str) -> bool:
    """Returns True if val parses as a finite non-negative numeric observation."""
    cleaned = val.replace(',', '').strip()
    if not cleaned or cleaned in _CBS_MISSING_TOKENS:
        return False
    try:
        parsed = float(cleaned)
    except ValueError:
        return False
    return math.isfinite(parsed) and parsed >= 0


def _effective_annual_years(
    sid: str,
    explicit_by_sid: dict[str, set[str]],
    blank_by_sid: dict[str, set[str]],
    subannual_blank_sids: set[str],
) -> set[str]:
    """Returns distinct annual years for sid, excluding blank-unit rows if sid has sub-annual periods."""
    years = set(explicit_by_sid.get(sid, ()))
    if sid not in subannual_blank_sids:
        years |= blank_by_sid.get(sid, set())
    return years


def _effective_annual_count(
    sid: str,
    explicit_by_sid: dict[str, set[str]],
    blank_by_sid: dict[str, set[str]],
    subannual_blank_sids: set[str],
) -> int:
    """Counts distinct annual years for sid, excluding blank-unit rows if sid has sub-annual periods."""
    return len(
        _effective_annual_years(sid, explicit_by_sid, blank_by_sid,
                                subannual_blank_sids))


def _find_incomplete_annual_rows(
    req_annual_rows: dict[str, int],
    explicit_by_sid: dict[str, set[str]],
    blank_by_sid: dict[str, set[str]],
    subannual_blank_sids: set[str],
) -> dict[str, tuple[int, int]]:
    """Returns {sid: (actual_count, min_required)} for series below their annual row floor."""
    incomplete: dict[str, tuple[int, int]] = {}
    for sid, req_cnt in req_annual_rows.items():
        actual_cnt = _effective_annual_count(sid, explicit_by_sid, blank_by_sid,
                                             subannual_blank_sids)
        if actual_cnt < req_cnt:
            incomplete[sid] = (actual_cnt, req_cnt)
    return incomplete


def _find_missing_earliest_years(
    req_earliest_years: dict[str, str],
    explicit_by_sid: dict[str, set[str]],
    blank_by_sid: dict[str, set[str]],
    subannual_blank_sids: set[str],
) -> dict[str, tuple[str | None, str]]:
    """Returns {sid: (actual_earliest, required_year)} when required_year is absent."""
    missing: dict[str, tuple[str | None, str]] = {}
    for sid, req_year in req_earliest_years.items():
        years = _effective_annual_years(sid, explicit_by_sid, blank_by_sid,
                                        subannual_blank_sids)
        if req_year not in years:
            missing[sid] = (min(years) if years else None, req_year)
    return missing


def _find_missing_contiguous_years(
    req_earliest_years: dict[str, str],
    allowed_year_gaps: dict[str, frozenset[str]],
    explicit_by_sid: dict[str, set[str]],
    blank_by_sid: dict[str, set[str]],
    subannual_blank_sids: set[str],
) -> dict[str, list[str]]:
    """Returns {sid: [missing_years]} for non-allowed gaps from required earliest year through max(years)."""
    missing_gaps: dict[str, list[str]] = {}
    for sid, req_earliest in req_earliest_years.items():
        years = _effective_annual_years(sid, explicit_by_sid, blank_by_sid,
                                        subannual_blank_sids)
        if not years:
            continue
        start_year = int(req_earliest)
        end_year = max(int(y) for y in years)
        if end_year < start_year:
            continue
        allowed = allowed_year_gaps.get(sid, frozenset())
        expected = {
            str(y)
            for y in range(start_year, end_year + 1)
            if str(y) not in allowed
        }
        missing = sorted(expected - years)
        if missing:
            missing_gaps[sid] = missing
    return missing_gaps


def _find_parity_mismatches(
    parity_pairs: tuple[tuple[str, str], ...],
    explicit_by_sid: dict[str, set[str]],
    blank_by_sid: dict[str, set[str]],
    subannual_blank_sids: set[str],
) -> dict[tuple[str, str], dict[str, list[str]]]:
    """Returns mismatched year sets through min(max(years_a), max(years_b)) for paired CBS series."""
    mismatches: dict[tuple[str, str], dict[str, list[str]]] = {}
    for sid_a, sid_b in parity_pairs:
        years_a = _effective_annual_years(sid_a, explicit_by_sid, blank_by_sid,
                                          subannual_blank_sids)
        years_b = _effective_annual_years(sid_b, explicit_by_sid, blank_by_sid,
                                          subannual_blank_sids)
        if not years_a or not years_b:
            mismatches[(sid_a, sid_b)] = {
                f'only_{sid_a}': sorted(years_a - years_b),
                f'only_{sid_b}': sorted(years_b - years_a),
            }
            continue
        max_common_year = min(max(years_a), max(years_b))
        shared_a = {y for y in years_a if y <= max_common_year}
        shared_b = {y for y in years_b if y <= max_common_year}
        if not shared_a or shared_a != shared_b:
            mismatches[(sid_a, sid_b)] = {
                f'only_{sid_a}': sorted(shared_a - shared_b),
                f'only_{sid_b}': sorted(shared_b - shared_a),
            }
    return mismatches


def _evaluate_completeness(
    spec: _CompletenessSpec,
    explicit_by_sid: dict[str, set[str]],
    blank_by_sid: dict[str, set[str]],
    subannual_blank_sids: set[str],
) -> _CompletenessReport:
    """Runs all annual-row, earliest-year, contiguous-year, and parity checks."""
    return _CompletenessReport(
        incomplete=_find_incomplete_annual_rows(spec.req_annual_rows,
                                                explicit_by_sid, blank_by_sid,
                                                subannual_blank_sids),
        missing_earliest=_find_missing_earliest_years(spec.req_earliest_years,
                                                      explicit_by_sid,
                                                      blank_by_sid,
                                                      subannual_blank_sids),
        missing_contiguous=_find_missing_contiguous_years(
            spec.req_earliest_years,
            spec.req_allowed_gaps,
            explicit_by_sid,
            blank_by_sid,
            subannual_blank_sids,
        ),
        parity_mismatches=_find_parity_mismatches(spec.req_parity_pairs,
                                                  explicit_by_sid, blank_by_sid,
                                                  subannual_blank_sids),
    )


def _strip_trailing_blank_lines(chunk: bytes) -> bytes:
    """Removes trailing blank lines while ensuring a single trailing newline."""
    lines = chunk.splitlines(keepends=True)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return b''
    out = b''.join(lines)
    if not out.endswith(b'\n'):
        out += b'\n'
    return out


def _extend_header_columns(
    target_header: list[str],
    target_names: list[str],
    incoming_header: list[str],
    incoming_names: list[str],
) -> int:
    """Appends any newly seen columns to target_header and returns count added."""
    existing = set(target_names)
    added = 0
    for raw_col, norm_col in zip(incoming_header, incoming_names, strict=True):
        if norm_col not in existing:
            target_header.append(raw_col)
            target_names.append(norm_col)
            existing.add(norm_col)
            added += 1
    return added


def _sync_header(
    target_header: list[str],
    target_names: list[str],
    incoming_header: list[str],
    incoming_names: list[str],
    existing_rows: list[list[str]],
) -> bool:
    """Initializes or extends target_header, padding existing_rows; returns True if headers drifted."""
    if not target_header:
        target_header.extend(incoming_header)
        target_names.extend(incoming_names)
        return False
    if incoming_names == target_names:
        return False
    added = _extend_header_columns(target_header, target_names, incoming_header,
                                   incoming_names)
    if added:
        for row in existing_rows:
            row.extend([''] * added)
    return True


def _align_row_to_header(
    row: list[str],
    source_names: list[str],
    target_names: list[str],
) -> list[str]:
    """Aligns a parsed CSV row from source_names order into target_names order."""
    if source_names == target_names and len(row) == len(target_names):
        return list(row)
    col_map = {
        name: (row[i] if i < len(row) else '')
        for i, name in enumerate(source_names)
    }
    return [col_map.get(name, '') for name in target_names]


def _serialize_csv_rows(header_row: list[str], rows: list[list[str]]) -> bytes:
    """Serializes parsed CSV header and rows using csv.writer."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator='\n')
    writer.writerow(header_row)
    writer.writerows(rows)
    return buf.getvalue().encode('utf-8')


def _cell(row: list[str], idx: int | None) -> str:
    """Returns stripped cell text at idx, or '' if missing."""
    if idx is None or idx >= len(row):
        return ''
    return row[idx].strip()


def _parse_series_page(
    content: bytes,
    page: int,
) -> tuple[_ParsedPage | None, str | None]:
    """Parses one CBS Series CSV page into buffered data or returns a failure code."""
    prefix = content.lstrip()[:16].lower()
    if (not content or prefix.startswith((b'<!doctype', b'<html')) or
            b'obs_time_period' not in content.splitlines()[0]):
        return None, 'invalid_csv'
    text = content.decode('utf-8-sig', errors='replace')
    reader = csv.reader(io.StringIO(text))
    header_row = next(reader, None)
    if not header_row:
        return None, 'empty_header'

    header_names = [name.strip() for name in header_row]
    col_index = {name: i for i, name in enumerate(header_names)}
    sid_idx = col_index.get('id', col_index.get('series_id'))
    tname_idx = col_index.get('time_name')
    tunit_idx = col_index.get('time_unit')
    tperiod_idx = col_index.get('obs_time_period')
    obs_val_idx = col_index.get('obs_value')
    cur_col = _PageIntColumn(col_index.get('page_current_page'))
    last_col = _PageIntColumn(col_index.get('page_last_page'))
    total_col = _PageIntColumn(col_index.get('page_total_items'))

    page_sids: set[str] = set()
    page_explicit_annual: dict[str, set[str]] = {}
    page_blank_annual: dict[str, set[str]] = {}
    page_subannual_blank_sids: set[str] = set()
    page_rows_by_key: dict[tuple[str, str, str], tuple[list[str], bool]] = {}
    page_unkeyed_rows: list[list[str]] = []

    for row in reader:
        if not row or not any(cell.strip() for cell in row):
            continue
        cur_col.observe(row)
        last_col.observe(row)
        total_col.observe(row)
        sid = _cell(row, sid_idx)
        if not sid:
            page_unkeyed_rows.append(list(row))
            continue
        page_sids.add(sid)
        t_name = _cell(row, tname_idx) or _cell(row, tunit_idx)
        t_period = _cell(row, tperiod_idx)
        has_val = _is_valid_numeric_obs(_cell(row, obs_val_idx))
        if t_name == '' and _is_subannual_period(t_period):
            page_subannual_blank_sids.add(sid)
        year = _parse_annual_year(t_period)
        if year is not None and has_val:
            if t_name == 'Year':
                page_explicit_annual.setdefault(sid, set()).add(year)
            elif t_name == '':
                page_blank_annual.setdefault(sid, set()).add(year)
        row_key = (sid, t_name, t_period)
        existing = page_rows_by_key.get(row_key)
        if existing is None or has_val:
            page_rows_by_key[row_key] = (list(row), has_val)

    if last_col.is_invalid():
        return None, 'invalid_page_last'
    if cur_col.is_invalid():
        return None, 'invalid_page_current'
    if total_col.is_invalid():
        return None, 'invalid_page_total_items'
    if not page_sids:
        return None, 'no_series_rows'

    page_current = cur_col.single_value()
    return (
        _ParsedPage(
            header_row=header_row,
            header_names=header_names,
            obs_val_idx=obs_val_idx,
            sids=page_sids,
            explicit_annual=page_explicit_annual,
            blank_annual=page_blank_annual,
            subannual_blank_sids=page_subannual_blank_sids,
            rows_by_key=page_rows_by_key,
            unkeyed_rows=page_unkeyed_rows,
            has_page_current=page_current is not None,
            page_current=page_current if page_current is not None else page,
            page_last=last_col.single_value(),
            page_total_items=total_col.single_value(),
        ),
        None,
    )
