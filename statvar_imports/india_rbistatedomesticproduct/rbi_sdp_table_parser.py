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
"""TOC and un-split table-page parsing helpers for the RBI Handbook PDF."""

from collections.abc import Sequence
import re
from typing import Any

SDP_SECTION_KEYWORD = 'STATE DOMESTIC PRODUCT'

YEAR_RE = re.compile(r'^\d{4}-\d{2}$')
VAL_RE = re.compile(r'^(?:-|-?\d[\d,]*(?:\.\d+)?)$')
TABLE_HEADER_RE = re.compile(r'^TABLE\s+(\d+)\s*:\s*(.+)$', re.IGNORECASE)
TOC_ENTRY_RE = re.compile(r'^(\d+)\s+.+?\s+(\d{1,4})$')
TOC_START_ONLY_RE = re.compile(r'^(\d+)\s+\S')
TOC_END_PAGE_RE = re.compile(r'(?:^|\s)(\d{1,4})$')
CONTINUATION_SUFFIX_RE = re.compile(r'\s*\((?:Contd\.|Concld\.|Continued)\)',
                                    re.IGNORECASE)
SECTION_HEADING_RE = re.compile(r'^[A-Z][A-Z\s&/-]{4,}$')
TRAILING_CONJUNCTION_RE = re.compile(r'(?:[&,-]|\band)\s*$', re.IGNORECASE)

FOOTER_PREFIXES = (
    'Note',
    'Source',
    '(Continued)',
    '(Concld.)',
    '-:',
    '- :',
    '*:',
    '#:',
    '@:',
)
TOC_NON_SECTION_WORDS = (
    'TABLE',
    'CONTENTS',
    'TIME PERIOD',
    'FROM',
    'PAGE',
    'TITLE',
)
ROMAN_NUMERALS = ('i', 'ii', 'iii', 'iv', 'v', 'vi', 'vii', 'viii', 'ix', 'x')
SPLIT_X_RATIOS = (0.35, 0.25, 0.45)


def _flatten_page_rows(page_data: list[list[dict[str, Any]]]) -> list[str]:
    """Joins non-empty cell texts on each row of a tabula JSON page."""
    lines = []
    for row in page_data:
        line = ' '.join(
            cell.get('text', '').strip()
            for cell in row
            if cell.get('text', '').strip())
        if line:
            lines.append(line)
    return lines


def _is_section_heading(text: str) -> bool:
    """Returns True if text is an uppercase section heading, not boilerplate."""
    stripped = text.strip()
    upper = stripped.upper()
    return (bool(SECTION_HEADING_RE.fullmatch(stripped)) and
            not any(w in upper for w in TOC_NON_SECTION_WORDS))


def _is_valid_toc_table_num(table_num: int, prev_table_num: int | None) -> bool:
    """Validates a TOC table number against year bounds and monotonic order."""
    if not 1 <= table_num < 1900:
        return False
    if prev_table_num is not None:
        return prev_table_num < table_num <= prev_table_num + 5
    return True


def _extract_toc_page_number(line: str, min_page: int = 1) -> int | None:
    """Extracts a trailing TOC printed page number, rejecting 4-digit years."""
    end_match = TOC_END_PAGE_RE.search(line)
    if not end_match:
        return None
    page_num = int(end_match.group(1))
    if page_num < min_page or page_num >= 1900:
        return None
    return page_num


def _parse_toc_line(
    line: str,
    prev_tnum: int | None,
    min_page: int,
    pending_table_num: int | None,
) -> tuple[tuple[int, int] | None, int | None, str | None]:
    """Advances one non-heading TOC line.

    Returns (resolved_entry, new_pending_table_num, conflict_table_num).
    When conflict_table_num is not None, a valid later table started while
    pending_table_num was still unresolved.
    """
    if pending_table_num is not None:
        start_match = TOC_START_ONLY_RE.match(line)
        if (start_match and _is_valid_toc_table_num(int(start_match.group(1)),
                                                    pending_table_num)):
            return None, pending_table_num, start_match.group(1)
        page_num = _extract_toc_page_number(line, min_page=min_page)
        if page_num is not None:
            return (pending_table_num, page_num), None, None
        return None, pending_table_num, None

    match = TOC_ENTRY_RE.match(line)
    if (match and _is_valid_toc_table_num(int(match.group(1)), prev_tnum) and
            min_page <= int(match.group(2)) < 1900):
        return (int(match.group(1)), int(match.group(2))), None, None
    start_match = TOC_START_ONLY_RE.match(line)
    if start_match and _is_valid_toc_table_num(int(start_match.group(1)),
                                               prev_tnum):
        return None, int(start_match.group(1)), None
    return None, None, None


def parse_toc_sdp_tables(
    toc_pages: Sequence[dict[str, Any]],
) -> tuple[list[tuple[int, int]], int | None]:
    """Parses TOC pages to discover SDP (table_number, printed_page) pairs.

    Args:
        toc_pages: List of tabula JSON page dicts covering the PDF front matter.

    Returns:
        Tuple of:
          - List of (table_number, printed_start_page) under STATE DOMESTIC
            PRODUCT.
          - Starting printed page of the first table in the following section,
            or None if SDP is the last section.
    """
    in_contents = False
    state = 'BEFORE'
    sdp_tables: list[tuple[int, int]] = []
    pending_table_num: int | None = None

    for page in toc_pages:
        for line in _flatten_page_rows(page.get('data', [])):
            upper = line.upper()
            if re.search(r'\bCONTENTS\b', upper):
                in_contents = True
                continue
            if not in_contents:
                continue

            if state == 'BEFORE':
                if upper.strip() == SDP_SECTION_KEYWORD:
                    state = 'IN_SDP'
                continue

            if _is_section_heading(line):
                if state == 'IN_SDP':
                    if SDP_SECTION_KEYWORD in upper:
                        continue
                    if pending_table_num is not None:
                        raise RuntimeError(
                            f'Unresolved TOC entry for SDP Table '
                            f'{pending_table_num} before section heading '
                            f'{line!r}.')
                    state = 'AFTER'
                elif pending_table_num is not None:
                    return sdp_tables, None
                continue

            prev_tnum = sdp_tables[-1][0] if sdp_tables else None
            min_page = (sdp_tables[-1][1] + 1) if sdp_tables else 1
            entry, pending_table_num, conflict = _parse_toc_line(
                line, prev_tnum, min_page, pending_table_num)
            if conflict is not None:
                if state == 'IN_SDP':
                    raise RuntimeError(f'Unresolved TOC entry for SDP Table '
                                       f'{pending_table_num} before Table '
                                       f'{conflict} ({line!r}).')
                return sdp_tables, None
            if entry is not None:
                if state == 'IN_SDP':
                    sdp_tables.append(entry)
                else:
                    return sdp_tables, entry[1]

    if state == 'IN_SDP' and pending_table_num is not None:
        raise RuntimeError(
            f'Unresolved TOC entry for SDP Table {pending_table_num}: '
            f'missing printed start page before end of TOC.')

    return sdp_tables, None


def _is_trailing_page_number_line(lines: Sequence[str], idx: int) -> bool:
    """Returns True if lines[idx] is a pure-digit footer with no data after."""
    if not re.fullmatch(r'\d+', lines[idx]):
        return False
    return all(
        later.startswith(FOOTER_PREFIXES) or bool(re.fullmatch(r'\d+', later))
        for later in lines[idx + 1:])


def _is_body_stop_line(
    lines: Sequence[str],
    idx: int,
    expected_count: int,
) -> bool:
    """Returns True if lines[idx] is a footer or terminating page number."""
    line = lines[idx]
    if line.startswith(FOOTER_PREFIXES):
        return True
    return bool(re.fullmatch(
        r'\d+', line)) and (expected_count > 1 or
                            _is_trailing_page_number_line(lines, idx))


def parse_pdf_table_page(
    page_data: list[list[dict[str, Any]]],) -> dict[str, Any] | None:
    """Parses one PDF table page's headers and data rows (un-split pass)."""
    non_empty = _flatten_page_rows(page_data)
    if not non_empty:
        return None

    header_match = TABLE_HEADER_RE.match(non_empty[0])
    if not header_match:
        return None

    table_num = int(header_match.group(1))
    title_parts = [non_empty[0]]
    subtitle = ''
    unit = ''
    base = ''
    year_idx: int | None = None
    years: list[str] = []

    for idx, line in enumerate(non_empty[:12]):
        if idx > 0 and not subtitle:
            if '(' in line and ('PRICES' in line.upper() or 'CONCLD'
                                in line.upper() or 'CONTD' in line.upper()):
                subtitle = line
            elif not line.startswith('(') and 'Base' not in line and not all(
                    YEAR_RE.match(t) for t in line.split()):
                # Handle wrapped multi-line table titles.
                if 'State/Union' not in line:
                    title_parts.append(line)
        if 'Base:' in line or 'Base :' in line:
            base = line.strip()
        if line.startswith('(') and any(
                k in line for k in ('₹', 'Lakh', 'Crore', 'Rupee')):
            unit = line.strip()
        tokens = line.split()
        if tokens and all(YEAR_RE.match(t) for t in tokens):
            year_idx = idx
            years = tokens
            break

    if year_idx is None:
        return None

    title = ' '.join(title_parts).replace('\u2013', '-').replace('\u2014', '-')
    rows: list[tuple[str, list[str]]] = []
    unparsed: list[str] = []

    body_lines = non_empty[year_idx + 1:]
    for idx, line in enumerate(body_lines):
        if _is_body_stop_line(body_lines, idx, len(years)):
            break
        if re.fullmatch(r'\d+', line):
            unparsed.append(line)
            continue
        tokens = line.split()
        val_tokens = tokens[-len(years):]
        state_tokens = tokens[:-len(years)]
        if len(tokens) > len(years) and all(
                VAL_RE.match(v) for v in val_tokens):
            rows.append((' '.join(state_tokens), val_tokens))
        else:
            unparsed.append(line)

    return {
        'table_num': table_num,
        'title': title,
        'subtitle': subtitle,
        'unit': unit,
        'base': base,
        'years': years,
        'rows': rows,
        'unparsed': unparsed,
    }


def compute_split_x(
    raw_page_data: list[list[dict[str, Any]]],
    ratio: float = 0.35,
) -> float:
    """Computes an X boundary separating the state column from numeric values."""
    state_right: float | None = None
    year_left: float | None = None
    for row in raw_page_data[:12]:
        for cell in row:
            text = cell.get('text', '').strip()
            if not text:
                continue
            if 'State/Union' in text:
                state_right = float(cell['left']) + float(cell['width'])
            first_tok = text.split()[0]
            if YEAR_RE.match(first_tok):
                cand_left = float(cell['left'])
                if year_left is None or cand_left < year_left:
                    year_left = cand_left
    if state_right is not None and year_left is not None and year_left > state_right:
        return round(state_right + (year_left - state_right) * ratio, 1)
    return 160.0


def _is_trailing_section_divider_or_blank(
    page_data: list[list[dict[str, Any]]],) -> bool:
    """Returns True if a page is blank or a standalone section title divider."""
    lines = _flatten_page_rows(page_data)
    if not lines:
        return True
    return len(lines) == 1 and _is_section_heading(lines[0])


def _build_expected_table_page_map(
    toc_tables: Sequence[tuple[int, int]],
    next_section_printed: int | None,
    offset: int,
    end_pdf: int,
) -> tuple[dict[int, int], dict[int, int]]:
    """Maps each PDF page in the SDP span to its expected table number."""
    expected_table_by_pdf_page: dict[int, int] = {}
    expected_pages_per_table: dict[int, int] = {}
    for idx, (tnum, printed_start) in enumerate(toc_tables):
        table_start_pdf = printed_start + offset
        if idx + 1 < len(toc_tables):
            next_printed = toc_tables[idx + 1][1]
            if next_printed <= printed_start:
                raise RuntimeError(
                    f'Non-increasing TOC printed pages: Table {tnum} '
                    f'({printed_start}) followed by Table '
                    f'{toc_tables[idx + 1][0]} ({next_printed})')
            table_end_pdf = next_printed - 1 + offset
        else:
            if (next_section_printed is not None and
                    next_section_printed <= printed_start):
                raise RuntimeError(
                    f'Next section printed page ({next_section_printed}) '
                    f'does not follow last SDP Table {tnum} ({printed_start})')
            table_end_pdf = end_pdf
        expected_pages_per_table[tnum] = table_end_pdf - table_start_pdf + 1
        for pno in range(table_start_pdf, table_end_pdf + 1):
            expected_table_by_pdf_page[pno] = tnum
    return expected_table_by_pdf_page, expected_pages_per_table
