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
"""HTML grid parsing, value normalization, and CSV writers for BPS Health."""

from collections.abc import Callable, Iterator
import contextlib
import csv
import html
from html.parser import HTMLParser
import os
import re
import tempfile
from typing import Any, TextIO

from absl import logging

_FOOTNOTE_PREFIXES = ('catatan', 'sumber', 'note', 'source')
_MISSING_NUMERIC_SENTINELS = ('-', '--', '–', '—', '...', 'n.a', 'N/A', 'NA')

_CANONICAL_PLACE_ALIASES = {
    'kep. bangka belitung': 'Kepulauan Bangka Belitung',
    'kep bangka belitung': 'Kepulauan Bangka Belitung',
    'kep. riau': 'Kepulauan Riau',
    'kep riau': 'Kepulauan Riau',
    'd i yogyakarta': 'DI YOGYAKARTA',
    'd.i. yogyakarta': 'DI YOGYAKARTA',
}


def format_year_header(year: str) -> str:
    """Formats a 4-digit year string as a non-numeric PVMap column header."""
    cleaned = str(year).strip()
    if re.fullmatch(r'\d{4}', cleaned):
        return f'Year {cleaned}'
    return cleaned


def _parse_span(value: Any) -> int:
    """Parses an HTML rowspan or colspan attribute, defaulting to 1."""
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 1


class _HTMLTableGridParser(HTMLParser):
    """Parses an HTML <table> into a 2D list of strings expanding spans."""

    def __init__(self):
        super().__init__()
        self.rows = []
        self._in_row = False
        self._in_cell = False
        self._current_row = []
        self._current_cell_parts = []
        self._current_colspan = 1
        self._current_rowspan = 1

    def handle_starttag(self, tag, attrs):
        tag_lower = tag.lower()
        if tag_lower == 'tr':
            self._in_row = True
            self._current_row = []
        elif tag_lower in ('td', 'th') and self._in_row:
            self._in_cell = True
            self._current_cell_parts = []
            attr_dict = dict(attrs)
            self._current_colspan = _parse_span(attr_dict.get('colspan', 1))
            self._current_rowspan = _parse_span(attr_dict.get('rowspan', 1))

    def handle_data(self, data):
        if self._in_cell:
            self._current_cell_parts.append(data)

    def handle_endtag(self, tag):
        tag_lower = tag.lower()
        if tag_lower in ('td', 'th') and self._in_cell:
            text = ' '.join(''.join(self._current_cell_parts).split())
            self._current_row.append(
                (text, self._current_rowspan, self._current_colspan))
            self._in_cell = False
        elif tag_lower == 'tr' and self._in_row:
            if self._current_row:
                self.rows.append(self._current_row)
            self._in_row = False

    def to_grid(self) -> list[list[str]]:
        """Expands rowspans and colspans into a rectangular 2D string grid."""
        grid = {}
        max_row = len(self.rows)
        max_col = 0
        for r_idx, row in enumerate(self.rows):
            c_idx = 0
            for text, rowspan, colspan in row:
                while (r_idx, c_idx) in grid:
                    c_idx += 1
                for dr in range(rowspan):
                    for dc in range(colspan):
                        target_r = r_idx + dr
                        target_c = c_idx + dc
                        grid[(target_r, target_c)] = text
                        max_row = max(max_row, target_r + 1)
                        max_col = max(max_col, target_c + 1)
                c_idx += colspan
        return [[grid.get((r, c), '')
                 for c in range(max_col)]
                for r in range(max_row)]


def clean_label(raw_label: str) -> str:
    """Strips HTML tags, unescapes HTML entities, and normalizes whitespace."""
    if raw_label is None:
        return ''
    unescaped = html.unescape(str(raw_label))
    no_tags = re.sub(r'<[^>]+>', '', unescaped)
    return ' '.join(no_tags.split())


def normalize_numeric_cell(val: str) -> str:
    """Normalizes Indonesian-formatted numeric cells in BPS static HTML tables.

    Assumes Indonesian locale formatting in BPS static HTML tables, where dots
    or spaces separate thousands and commas separate decimals (e.g. '1.234,56',
    '4.969' -> '4969', '2 727' -> '2727', '12,34' -> '12.34').
    """
    cleaned = val.strip()
    if cleaned in _MISSING_NUMERIC_SENTINELS:
        return ''
    # Handle Indonesian thousands separators (dots or spaces) and decimal commas:
    # Case 1: Dot or space thousands separator(s) with optional comma decimal
    # (e.g. '1.234,56', '4.969', '2 727', '2 727,5').
    if re.fullmatch(r'-?\d{1,3}(?:[.\s]\d{3})+(?:,\d+)?', cleaned):
        return re.sub(r'[.\s]', '', cleaned).replace(',', '.')
    # Case 2: Comma decimal separator without thousands separators (e.g. '12,34').
    if re.fullmatch(r'-?\d+,\d+', cleaned):
        return cleaned.replace(',', '.')
    return cleaned


def normalize_place_name(place: str) -> str:
    """Normalizes abbreviated BPS place labels to canonical names."""
    cleaned = ' '.join(str(place).split())
    alias = _CANONICAL_PLACE_ALIASES.get(cleaned.lower())
    if alias:
        return alias
    return cleaned


@contextlib.contextmanager
def _atomic_write(output_path: str,
                  *,
                  newline: str | None = None) -> Iterator[TextIO]:
    """Yields a temp UTF-8 file and atomically replaces output_path on exit."""
    parent_dir = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(parent_dir, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w',
                                         newline=newline,
                                         encoding='utf-8',
                                         dir=parent_dir,
                                         suffix='.tmp',
                                         delete=False) as tmp_f:
            tmp_path = tmp_f.name
            yield tmp_f
        os.replace(tmp_path, output_path)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _write_csv_rows(output_path: str, rows: list[list[Any]]) -> None:
    """Atomically writes rows to a UTF-8 CSV file."""
    with _atomic_write(output_path, newline='') as tmp_f:
        csv.writer(tmp_f).writerows(rows)


def write_single_turvar_csv(
    output_path: str,
    title: str,
    place_col: str,
    places: list[str],
    categories: list[str],
    years: list[str],
    data_map: dict,
    title_col_offset: int = 0,
) -> None:
    """Writes a single-category dynamic BPS dataset to CSV."""
    cat_label = categories[0] if categories else ''
    year_headers = [format_year_header(y) for y in years]
    if title_col_offset == 1 and years:
        title_row = ['', title] + [''] * (len(years) - 1)
    else:
        title_row = [title] + [''] * len(years)
    rows = [title_row, [place_col] + year_headers]
    for place in places:
        row = [place] + [
            data_map.get((place, cat_label, year), '') for year in years
        ]
        rows.append(row)
    _write_csv_rows(output_path, rows)
    logging.info('Wrote %s (%d places, %d years)', output_path, len(places),
                 len(years))


def write_multi_turvar_csv(
    output_path: str,
    title: str | None,
    place_col: str,
    places: list[str],
    categories: list[str],
    years: list[str],
    data_map: dict,
    include_title_row: bool = False,
) -> None:
    """Writes a multi-category dynamic BPS dataset to CSV."""
    year_headers = [format_year_header(y) for y in years]
    cat_cols = [cat for cat in categories for _ in years]
    if include_title_row and title:
        rows = [
            [title] + [''] * len(cat_cols),
            [place_col] + cat_cols,
            [''] + year_headers * len(categories),
        ]
    else:
        rows = [
            [''] + cat_cols,
            [place_col] + year_headers * len(categories),
        ]

    for place in places:
        row = [place]
        for cat in categories:
            for year in years:
                row.append(data_map.get((place, cat, year), ''))
        rows.append(row)
    _write_csv_rows(output_path, rows)
    logging.info(
        'Wrote %s (%d places, %d categories, %d years)',
        output_path,
        len(places),
        len(categories),
        len(years),
    )


def _find_header_row(
    grid: list[list[str]],
    start_idx: int,
    end_idx: int,
    predicate: Callable[[list[str]], bool],
) -> int:
    """Returns the first row index whose non-empty data cols satisfy predicate."""
    for idx in range(start_idx, end_idx):
        non_empty = [c.strip() for c in grid[idx][1:] if c.strip()]
        if non_empty and predicate(non_empty):
            return idx
    return -1


def _extract_static_data_rows(
    rows: list[list[str]],
    *,
    place_transform: Callable[[str], str] | None = None,
    keep_indices: list[int] | None = None,
) -> list[list[str]]:
    """Extracts normalized place/value rows, stopping at footnote markers."""
    data_rows = []
    for row in rows:
        if not row or not row[0].strip():
            continue
        place = row[0].strip()
        if place.lower().startswith(_FOOTNOTE_PREFIXES):
            break
        if place_transform is not None:
            place = place_transform(place)
        place = normalize_place_name(place)
        raw_cells = row[1:]
        if keep_indices is None:
            cleaned_vals = [normalize_numeric_cell(c) for c in raw_cells]
        else:
            cleaned_vals = [
                normalize_numeric_cell(raw_cells[idx] if idx <
                                       len(raw_cells) else '')
                for idx in keep_indices
            ]
        if any(cleaned_vals):
            data_rows.append([place] + cleaned_vals)
    return data_rows


def process_aids_static_table(grid: list[list[str]], output_path: str) -> None:
    """Formats BPS static table 1569 (AIDS cases & deaths by province) to CSV."""
    if len(grid) < 4:
        raise RuntimeError('Unexpected grid layout for AIDS static table 1569')

    # Locate the metric category header row (first row with non-empty cells in
    # columns 1+ where at least one cell is not a 4-digit year).
    metric_idx = _find_header_row(
        grid,
        1,
        len(grid) - 1,
        lambda cols: not all(re.match(r'^\d{4}', c) for c in cols),
    )
    if metric_idx == -1:
        raise RuntimeError(
            'Could not find the metric category header row in AIDS static table 1569'
        )

    metric_row = ['Provinsi'] + [cell.strip() for cell in grid[metric_idx][1:]]
    year_row = ['']
    for cell in grid[metric_idx + 1][1:]:
        # Strip trailing footnote digits such as '2008 2' -> '2008'.
        match = re.match(r'^(\d{4})', cell.strip())
        year_val = match.group(1) if match else cell.strip()
        year_row.append(format_year_header(year_val))

    data_rows = _extract_static_data_rows(
        grid[metric_idx + 2:],
        place_transform=lambda p: 'INDONESIA' if p.lower() == 'jumlah' else p,
    )
    _write_csv_rows(output_path, [metric_row, year_row] + data_rows)
    logging.info('Wrote %s (%d rows)', output_path, len(data_rows))


def process_health_complaint_static_table(grid: list[list[str]],
                                          output_path: str) -> None:
    """Formats BPS static table 1617 (Health Complaints by province) to CSV."""
    if len(grid) < 5:
        raise RuntimeError(
            'Unexpected grid layout for Health Complaint static table 1617')

    # Locate the year header row (first row with 4-digit years in columns 1+).
    year_idx = _find_header_row(
        grid,
        1,
        len(grid) - 2,
        lambda cols: all(re.match(r'^\d{4}$', c) for c in cols),
    )
    if year_idx == -1:
        raise RuntimeError(
            'Could not find the year header row in Health Complaint static table 1617'
        )

    year_row = ['P R O V I N S I'
               ] + [format_year_header(c.strip()) for c in grid[year_idx][1:]]
    raw_genders = [
        c.strip().replace('LAKI-LAKI', 'LAKILAKI')
        for c in grid[year_idx + 1][1:]
    ]
    raw_areas = [
        re.sub(r'\s*\+\s*', '+', c.strip()) for c in grid[year_idx + 2][1:]
    ]
    if len(raw_genders) != len(raw_areas):
        raise RuntimeError(
            'Mismatched gender/area header column counts in Health Complaint '
            f'static table 1617: {len(raw_genders)} genders vs '
            f'{len(raw_areas)} areas')
    metric_row = [''] + [
        f'{gender} {area}'.strip()
        for gender, area in zip(raw_genders, raw_areas)
    ]

    data_rows = _extract_static_data_rows(grid[year_idx + 3:])
    _write_csv_rows(output_path, [year_row, metric_row] + data_rows)
    logging.info('Wrote %s (%d rows)', output_path, len(data_rows))


def _split_outpatient_sections(
        grid: list[list[str]]) -> dict[str, list[list[str]]]:
    """Extracts the first male and first female row blocks from table 1620."""
    sections: dict[str, list[list[str]]] = {}
    current_rows: list[list[str]] | None = None
    for row in grid:
        if not row:
            continue
        first_col = row[0].strip()
        upper_first = first_col.upper()
        if 'PENDUDUK LAKI-LAKI' in upper_first:
            current_rows = []
            sections.setdefault('male', current_rows)
            continue
        if 'PENDUDUK PEREMPUAN' in upper_first:
            current_rows = []
            sections.setdefault('female', current_rows)
            continue
        if current_rows is None:
            continue
        if first_col.lower().startswith(_FOOTNOTE_PREFIXES):
            current_rows = None
            continue
        if any(cell.strip() for cell in row):
            current_rows.append(row)
    return sections


def process_outpatient_static_table(grid: list[list[str]],
                                    male_output_path: str,
                                    female_output_path: str) -> None:
    """Splits BPS static table 1620 (Outpatient Treatment) into Male & Female CSVs."""
    sections = _split_outpatient_sections(grid)
    if 'male' not in sections or 'female' not in sections:
        raise RuntimeError(
            'Expected both Male and Female sections in static table 1620')

    targets = (
        ('male', 'PENDUDUK LAKI-LAKI', male_output_path),
        ('female', 'PENDUDUK PEREMPUAN', female_output_path),
    )
    for gender, gender_label, out_path in targets:
        sec_rows = sections[gender]
        if len(sec_rows) < 3:
            raise RuntimeError(
                f'Insufficient rows in {gender} section of table 1620')
        raw_years = [c.strip() for c in sec_rows[0][1:]]
        raw_facilities = [c.strip() for c in sec_rows[1][1:]]
        if len(raw_years) != len(raw_facilities):
            raise RuntimeError(
                f'Mismatched header lengths in {gender} section of '
                f'table 1620: {len(raw_years)} years vs '
                f'{len(raw_facilities)} facilities')
        # Exclude redundant 'Jumlah' (100.00% total) columns in 2009-2014.
        keep_indices = [
            idx for idx, fac in enumerate(raw_facilities)
            if fac.lower() != 'jumlah'
        ]
        year_row = ['Provinsi'] + [
            format_year_header(raw_years[idx]) for idx in keep_indices
        ]
        facility_row = [gender_label
                       ] + [raw_facilities[idx] for idx in keep_indices]
        data_rows = _extract_static_data_rows(
            sec_rows[2:],
            place_transform=lambda p: 'Indonesia'
            if p.replace(' ', '').upper() == 'INDONESIA' else p,
            keep_indices=keep_indices,
        )
        _write_csv_rows(out_path, [year_row, facility_row] + data_rows)
        logging.info('Wrote %s (%d rows)', out_path, len(data_rows))
