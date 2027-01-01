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
"""Preprocesses downloaded RBI Handbook of Statistics on Indian States PDF.

When RBI publishes direct individual .xlsx tables (primary download path),
rbi_sdp_download.py saves them directly in source_files/ and this script
verifies they are present without modifying them.

When RBI publishes only a combined Handbook PDF (fallback download path, as
introduced with the 2025-26 edition), this script reads the saved PDF from
source_files/ and extracts all STATE DOMESTIC PRODUCT tables into multi-sheet
.xlsx workbooks matching RBI's native layout for stat_var_processor.py.

How to run:
    python3 rbi_sdp_preprocess.py
"""

from collections.abc import Sequence
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any

from absl import app
from absl import flags
from absl import logging
import openpyxl

_REPO_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from statvar_imports.india_rbistatedomesticproduct import rbi_sdp_split_parser
from statvar_imports.india_rbistatedomesticproduct import rbi_sdp_table_parser

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG_PATH = os.path.join(SCRIPT_DIR, 'config.json')

# Re-exported parser constants and helpers for callers and tests.
SDP_SECTION_KEYWORD = rbi_sdp_table_parser.SDP_SECTION_KEYWORD
YEAR_RE = rbi_sdp_table_parser.YEAR_RE
VAL_RE = rbi_sdp_table_parser.VAL_RE
TABLE_HEADER_RE = rbi_sdp_table_parser.TABLE_HEADER_RE
TOC_ENTRY_RE = rbi_sdp_table_parser.TOC_ENTRY_RE
TOC_START_ONLY_RE = rbi_sdp_table_parser.TOC_START_ONLY_RE
TOC_END_PAGE_RE = rbi_sdp_table_parser.TOC_END_PAGE_RE
CONTINUATION_SUFFIX_RE = rbi_sdp_table_parser.CONTINUATION_SUFFIX_RE
SECTION_HEADING_RE = rbi_sdp_table_parser.SECTION_HEADING_RE
TRAILING_CONJUNCTION_RE = rbi_sdp_table_parser.TRAILING_CONJUNCTION_RE
FOOTER_PREFIXES = rbi_sdp_table_parser.FOOTER_PREFIXES
TOC_NON_SECTION_WORDS = rbi_sdp_table_parser.TOC_NON_SECTION_WORDS
ROMAN_NUMERALS = rbi_sdp_table_parser.ROMAN_NUMERALS
SPLIT_X_RATIOS = rbi_sdp_table_parser.SPLIT_X_RATIOS

_flatten_page_rows = rbi_sdp_table_parser._flatten_page_rows
_is_section_heading = rbi_sdp_table_parser._is_section_heading
_is_valid_toc_table_num = rbi_sdp_table_parser._is_valid_toc_table_num
_extract_toc_page_number = rbi_sdp_table_parser._extract_toc_page_number
_is_trailing_page_number_line = (
    rbi_sdp_table_parser._is_trailing_page_number_line)
_is_body_stop_line = rbi_sdp_table_parser._is_body_stop_line
_is_trailing_section_divider_or_blank = (
    rbi_sdp_table_parser._is_trailing_section_divider_or_blank)
_build_expected_table_page_map = (
    rbi_sdp_table_parser._build_expected_table_page_map)
parse_toc_sdp_tables = rbi_sdp_table_parser.parse_toc_sdp_tables
parse_pdf_table_page = rbi_sdp_table_parser.parse_pdf_table_page
compute_split_x = rbi_sdp_table_parser.compute_split_x

_is_data_values_str = rbi_sdp_split_parser._is_data_values_str
_is_continuation_text = rbi_sdp_split_parser._is_continuation_text
_is_left_only_text_line = rbi_sdp_split_parser._is_left_only_text_line
_next_row_starts_wrapped_state = (
    rbi_sdp_split_parser._next_row_starts_wrapped_state)
_extract_row_vertical_metrics = (
    rbi_sdp_split_parser._extract_row_vertical_metrics)
_attach_nearby_fragments = rbi_sdp_split_parser._attach_nearby_fragments
_parse_split_body_rows_by_coords = (
    rbi_sdp_split_parser._parse_split_body_rows_by_coords)
parse_split_body_rows = rbi_sdp_split_parser.parse_split_body_rows


def _define_flags() -> None:
    """Defines command-line flags for the preprocessing script."""
    flags.DEFINE_string(
        'config_file',
        DEFAULT_CONFIG_PATH,
        'Path to JSON config file containing download_dir.',
    )
    flags.DEFINE_string(
        'input_dir',
        '',
        'Optional override for input directory containing downloaded source '
        'files (defaults to download_dir from config_file).',
    )
    flags.DEFINE_string(
        'output_dir',
        '',
        'Optional override for output directory for extracted .xlsx files '
        '(defaults to input_dir).',
    )
    flags.DEFINE_string(
        'pdf_path',
        '',
        'Optional explicit path to a Handbook PDF to extract (overrides '
        'automatic discovery in input_dir).',
    )


def sanitize_filename(name: str) -> str:
    """Normalizes dashes/whitespace and strips filesystem-unsafe characters."""
    normalized = name.replace('\u2013', '-').replace('\u2014', '-')
    cleaned = re.sub(r'[\\/*?:"<>|]', '', normalized)
    return re.sub(r'\s+', ' ', cleaned).strip()


def _publish_xlsx_directory(staged_dir: str, target_dir: str) -> list[str]:
    """Atomically replaces .xlsx files in target_dir with files from staged_dir."""
    staged_files = sorted(
        f for f in os.listdir(staged_dir) if f.lower().endswith('.xlsx'))
    if not staged_files:
        raise RuntimeError(
            f'Refusing to publish empty .xlsx staging directory: {staged_dir}')

    os.makedirs(target_dir, exist_ok=True)
    staged_set = set(staged_files)
    for existing in os.listdir(target_dir):
        if existing.lower().endswith('.xlsx') and existing not in staged_set:
            os.remove(os.path.join(target_dir, existing))

    published = []
    for filename in staged_files:
        src = os.path.join(staged_dir, filename)
        dst = os.path.join(target_dir, filename)
        os.replace(src, dst)
        published.append(dst)
    return published


def _parse_numeric_cell(value_str: str) -> str | int | float:
    """Converts Indian comma-formatted numbers while keeping '-' placeholders."""
    if value_str == '-':
        return '-'
    cleaned = value_str.replace(',', '')
    number = float(cleaned)
    if abs(number - round(number)) < 1e-6:
        return int(round(number))
    return number


def write_table_xlsx(
    table_num: int,
    page_entries: Sequence[tuple[int, dict[str, Any]]],
    out_dir: str,
) -> str:
    """Writes one multi-page SDP table to an .xlsx file matching RBI layout."""
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)

    first_parsed = page_entries[0][1]
    clean_subtitle = CONTINUATION_SUFFIX_RE.sub(
        '', first_parsed['subtitle']).strip()
    raw_name = f"{first_parsed['title']} {clean_subtitle}".replace(':', '')
    filename = f'{sanitize_filename(raw_name)}.xlsx'

    for idx, (_, parsed) in enumerate(page_entries):
        sheet_suffix = (ROMAN_NUMERALS[idx]
                        if idx < len(ROMAN_NUMERALS) else str(idx + 1))
        sheet = workbook.create_sheet(title=f'T_{table_num}({sheet_suffix})')
        sheet.append([])
        sheet.append([None, parsed['title']])
        sheet.append([None, parsed['subtitle']])
        sheet.append([None, parsed['unit']])
        sheet.append([None, 'State/Union Territory', parsed['base']])
        sheet.append([None, None] + list(parsed['years']))
        for state, val_tokens in parsed['rows']:
            converted = [_parse_numeric_cell(v) for v in val_tokens]
            sheet.append([None, state] + converted)

    out_path = os.path.join(out_dir, filename)
    fd, tmp_path = tempfile.mkstemp(dir=out_dir, suffix='.xlsx.tmp')
    os.close(fd)
    try:
        workbook.save(tmp_path)
        os.replace(tmp_path, out_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise
    return out_path


def _get_pdf_page_count(pdf_path: str) -> int | None:
    """Returns total page count of pdf_path via pypdf or pdfinfo, or None."""
    if not os.path.isfile(pdf_path):
        return None
    try:
        import pypdf

        reader = pypdf.PdfReader(pdf_path)
        return len(reader.pages)
    except ImportError:
        pass
    except Exception as exc:  # pylint: disable=broad-except
        logging.warning('pypdf failed to read page count for %s: %s', pdf_path,
                        exc)
    pdfinfo_bin = shutil.which('pdfinfo')
    if pdfinfo_bin:
        try:
            proc = subprocess.run(
                [pdfinfo_bin, pdf_path],
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
            match = re.search(r'^Pages:\s+(\d+)\s*$', proc.stdout, re.MULTILINE)
            if match:
                return int(match.group(1))
        except (OSError, subprocess.SubprocessError) as exc:
            logging.warning('pdfinfo failed for %s: %s', pdf_path, exc)
    return None


def _find_pdf_page_offset(
    tabula_module: Any,
    pdf_path: str,
    first_table_num: int,
    first_printed_page: int,
    total_pdf_pages: int | None = None,
) -> int:
    """Finds (pdf_page - printed_page) by locating the first SDP table header."""
    start_probe = max(1, first_printed_page)
    end_probe = first_printed_page + 40
    if total_pdf_pages is not None:
        end_probe = min(end_probe, total_pdf_pages)
    if end_probe < start_probe:
        raise RuntimeError(
            f'PDF {pdf_path} has only {total_pdf_pages} pages; cannot probe '
            f'from page {start_probe} for TABLE {first_table_num}')
    probe_pages = tabula_module.read_pdf(
        pdf_path,
        pages=f'{start_probe}-{end_probe}',
        stream=True,
        guess=False,
        output_format='json',
    )
    pattern = re.compile(rf'^TABLE\s+{first_table_num}\s*:', re.IGNORECASE)
    for pdf_page, page in enumerate(probe_pages, start=start_probe):
        for line in _flatten_page_rows(page.get('data', []))[:4]:
            if pattern.match(line):
                return pdf_page - first_printed_page
    raise RuntimeError(f'Could not locate TABLE {first_table_num} in PDF pages '
                       f'{start_probe}-{end_probe} of {pdf_path}')


def extract_sdp_tables_from_pdf(pdf_path: str, output_dir: str) -> list[str]:
    """Extracts all STATE DOMESTIC PRODUCT tables from the RBI Handbook PDF."""
    import tabula  # Imported lazily so primary Excel mode does not require it.

    total_pdf_pages = _get_pdf_page_count(pdf_path)
    toc_end = min(20, total_pdf_pages) if total_pdf_pages is not None else 20
    logging.info('Reading Table of Contents from %s (pages 1-%d)', pdf_path,
                 toc_end)
    toc_pages = tabula.read_pdf(
        pdf_path,
        pages=f'1-{toc_end}',
        stream=True,
        guess=False,
        output_format='json',
    )
    toc_tables, next_section_printed = parse_toc_sdp_tables(toc_pages)
    if not toc_tables:
        raise RuntimeError(
            f'No {SDP_SECTION_KEYWORD} tables found in TOC of {pdf_path}')

    expected_tnums = {tnum for tnum, _ in toc_tables}
    first_tnum, first_printed = toc_tables[0]
    last_tnum, last_printed = toc_tables[-1]
    offset = _find_pdf_page_offset(
        tabula,
        pdf_path,
        first_tnum,
        first_printed,
        total_pdf_pages=total_pdf_pages,
    )
    start_pdf = first_printed + offset
    if next_section_printed is not None:
        end_pdf = (next_section_printed - 1) + offset
    else:
        end_pdf = last_printed + offset + 4
        if total_pdf_pages is not None:
            end_pdf = min(end_pdf, total_pdf_pages)
    if end_pdf < start_pdf:
        raise RuntimeError(
            f'Invalid PDF page range {start_pdf}-{end_pdf} for {pdf_path}')
    expected_table_by_pdf_page, expected_pages_per_table = (
        _build_expected_table_page_map(toc_tables, next_section_printed, offset,
                                       end_pdf))
    logging.info(
        'Discovered %d SDP tables (%d..%d) in TOC; extracting PDF pages %d-%d '
        '(offset=%d)',
        len(toc_tables),
        min(expected_tnums),
        max(expected_tnums),
        start_pdf,
        end_pdf,
        offset,
    )

    pages = tabula.read_pdf(
        pdf_path,
        pages=f'{start_pdf}-{end_pdf}',
        stream=True,
        guess=False,
        output_format='json',
    )
    expected_total_pages = end_pdf - start_pdf + 1
    if next_section_printed is not None:
        if len(pages) != expected_total_pages:
            raise RuntimeError(
                f'PDF page extraction count mismatch for {pdf_path}: '
                f'requested {expected_total_pages} pages '
                f'({start_pdf}-{end_pdf}), got {len(pages)}')
    else:
        min_expected_pages = (last_printed + offset) - start_pdf + 1
        if len(pages) < min_expected_pages or len(pages) > expected_total_pages:
            raise RuntimeError(
                f'PDF page extraction count mismatch for {pdf_path}: '
                f'expected between {min_expected_pages} and '
                f'{expected_total_pages} pages ({start_pdf}-{end_pdf}), '
                f'got {len(pages)}')
        expected_pages_per_table[last_tnum] = ((start_pdf + len(pages) - 1) -
                                               (last_printed + offset) + 1)

    last_table_start_pdf = last_printed + offset
    saw_trailing_divider = False
    extracted: dict[int, list[tuple[int, dict[str, Any]]]] = {}
    retry_pages: list[tuple[int, list[list[dict[str, Any]]], dict[str,
                                                                  Any]]] = []
    for pno, page in zip(range(start_pdf, start_pdf + len(pages)), pages):
        raw_data = page.get('data', [])
        expected_tnum = expected_table_by_pdf_page[pno]
        parsed = parse_pdf_table_page(raw_data)
        if not parsed:
            if (expected_tnum == last_tnum and pno > last_table_start_pdf and
                    _is_trailing_section_divider_or_blank(raw_data)):
                saw_trailing_divider = True
                expected_pages_per_table[last_tnum] -= 1
                continue
            raise RuntimeError(
                f'Failed to parse PDF page {pno} (expected Table '
                f'{expected_tnum}) in {pdf_path}')
        if saw_trailing_divider:
            raise RuntimeError(
                f'Unexpected Table {parsed["table_num"]} on PDF page {pno} '
                f'after trailing section divider in {pdf_path}')
        if parsed['table_num'] != expected_tnum:
            raise RuntimeError(
                f'PDF page {pno} parsed as Table {parsed["table_num"]}, '
                f'expected Table {expected_tnum} in {pdf_path}')
        if parsed['unparsed']:
            retry_pages.append((pno, raw_data, parsed))
        else:
            extracted.setdefault(parsed['table_num'], []).append((pno, parsed))

    for pno, raw_data, parsed in retry_pages:
        solved = False
        tried_split_x: set[float] = set()
        attempt_errors: list[str] = []
        for ratio in SPLIT_X_RATIOS:
            split_x = compute_split_x(raw_data, ratio=ratio)
            if split_x in tried_split_x:
                continue
            tried_split_x.add(split_x)
            retry_result = tabula.read_pdf(
                pdf_path,
                pages=str(pno),
                stream=True,
                guess=False,
                columns=[split_x],
                output_format='json',
            )
            if not retry_result:
                attempt_errors.append(f'split_x={split_x:.1f}: empty result')
                continue
            try:
                rows, unparsed = parse_split_body_rows(
                    retry_result[0].get('data', []), parsed['years'])
            except RuntimeError as exc:
                logging.warning(
                    'Split pass failed on PDF page %d (Table %d) at '
                    'split_x=%.1f: %s',
                    pno,
                    parsed['table_num'],
                    split_x,
                    exc,
                )
                attempt_errors.append(f'split_x={split_x:.1f}: {exc}')
                continue
            if rows and not unparsed:
                logging.info(
                    'Resolved wrapped rows on PDF page %d (Table %d) using '
                    'split_x=%.1f (%d rows)',
                    pno,
                    parsed['table_num'],
                    split_x,
                    len(rows),
                )
                parsed['rows'] = rows
                parsed['unparsed'] = []
                extracted.setdefault(parsed['table_num'], []).append(
                    (pno, parsed))
                solved = True
                break
            attempt_errors.append(f'split_x={split_x:.1f}: unparsed={unparsed}')
        if not solved:
            raise RuntimeError(
                f'Failed to parse wrapped rows on PDF page {pno} '
                f'(Table {parsed["table_num"]}): ' + '; '.join(attempt_errors))

    missing_tables = sorted(expected_tnums - set(extracted))
    if missing_tables:
        raise RuntimeError(
            f'Incomplete PDF extraction from {pdf_path}: missing SDP table(s) '
            f'{missing_tables} (expected {len(expected_tnums)}, '
            f'extracted {len(extracted)})')

    for tnum, expected_count in sorted(expected_pages_per_table.items()):
        actual_count = len(extracted.get(tnum, []))
        if actual_count != expected_count:
            raise RuntimeError(
                f'Incomplete PDF extraction for Table {tnum} in {pdf_path}: '
                f'expected {expected_count} page(s), extracted {actual_count}')

    os.makedirs(output_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_dir) as staged_dir:
        for tnum in sorted(extracted):
            page_entries = sorted(extracted[tnum], key=lambda item: item[0])
            seen_years: set[str] = set()
            for pno, parsed in page_entries:
                if not parsed['rows']:
                    raise RuntimeError(
                        f'Table {tnum} page {pno} produced 0 data rows.')
                overlap = seen_years.intersection(parsed['years'])
                if overlap:
                    raise RuntimeError(
                        f'Table {tnum} page {pno} has duplicate year columns: '
                        f'{sorted(overlap)}')
                seen_years.update(parsed['years'])
            write_table_xlsx(tnum, page_entries, staged_dir)
        return _publish_xlsx_directory(staged_dir, output_dir)


def _list_files_with_suffix(directory: str, suffix: str) -> list[str]:
    """Returns sorted absolute file paths in directory matching suffix."""
    return sorted(
        os.path.join(directory, name)
        for name in os.listdir(directory)
        if name.lower().endswith(suffix) and
        os.path.isfile(os.path.join(directory, name)))


def preprocess_state_tables(
    config_path: str = DEFAULT_CONFIG_PATH,
    input_dir_override: str = '',
    output_dir_override: str = '',
    pdf_path_override: str = '',
) -> list[str]:
    """Converts a downloaded Handbook PDF into .xlsx workbooks if present.

    If direct .xlsx tables were already downloaded (no PDF present), verifies
    and returns them unchanged.
    """
    with open(config_path, 'r', encoding='utf-8') as config_file:
        config = json.load(config_file)

    if input_dir_override:
        input_dir = input_dir_override
    else:
        raw_dir = config['download_dir']
        input_dir = (raw_dir if os.path.isabs(raw_dir) else os.path.join(
            SCRIPT_DIR, raw_dir))
    output_dir = output_dir_override or input_dir

    if pdf_path_override:
        pdf_path = pdf_path_override
    else:
        if not os.path.isdir(input_dir):
            raise RuntimeError(f'Input directory does not exist: {input_dir}')
        pdf_files = _list_files_with_suffix(input_dir, '.pdf')
        if not pdf_files:
            existing_xlsx = _list_files_with_suffix(input_dir, '.xlsx')
            if not existing_xlsx:
                raise RuntimeError(
                    f'Neither Handbook PDF nor direct .xlsx files found in '
                    f'{input_dir}')
            if os.path.abspath(input_dir) != os.path.abspath(output_dir):
                os.makedirs(output_dir, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=output_dir) as staged_dir:
                    for src_path in existing_xlsx:
                        shutil.copy2(
                            src_path,
                            os.path.join(staged_dir,
                                         os.path.basename(src_path)))
                    published = _publish_xlsx_directory(staged_dir, output_dir)
                logging.info(
                    'No Handbook PDF in %s; published %d directly downloaded '
                    '.xlsx table(s) from %s to %s.',
                    input_dir,
                    len(published),
                    input_dir,
                    output_dir,
                )
                return published
            logging.info(
                'No Handbook PDF in %s; keeping %d directly downloaded .xlsx '
                'table(s) in %s.',
                input_dir,
                len(existing_xlsx),
                output_dir,
            )
            return existing_xlsx
        if len(pdf_files) > 1:
            pdf_files.sort(key=os.path.getmtime)
            logging.warning(
                'Multiple PDFs found in %s (%s); using most recent: %s',
                input_dir,
                pdf_files,
                pdf_files[-1],
            )
        pdf_path = pdf_files[-1]

    published = extract_sdp_tables_from_pdf(pdf_path, output_dir)
    logging.info(
        'Extracted and published %d SDP Excel table(s) from %s to %s',
        len(published),
        pdf_path,
        output_dir,
    )
    return published


def main(argv: Sequence[str]) -> None:
    if len(argv) > 1:
        raise app.UsageError('Unexpected positional arguments.')
    preprocess_state_tables(
        config_path=flags.FLAGS.config_file,
        input_dir_override=flags.FLAGS.input_dir,
        output_dir_override=flags.FLAGS.output_dir,
        pdf_path_override=flags.FLAGS.pdf_path,
    )
    logging.info('Preprocessing completed successfully.')


if __name__ == '__main__':
    _define_flags()
    app.run(main)
