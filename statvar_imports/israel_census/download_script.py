# Copyright 2026 Google LLC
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
"""Downloads raw Israel CBS datasets from apis.cbs.gov.il and boardsgenerator.cbs.gov.il into input_files/.

Uses requests.Session directly instead of util/download_util.py because CBS
endpoints require per-attempt cookie clearing, retrying WAF HTTP 403 responses,
saving raw HTTP error/partial responses to input_files/raw_responses/ before
validation checks, and cross-attempt CSV merging. All logged URLs, query
parameters, and error messages are scrubbed with util/redaction.
"""

import argparse
from concurrent import futures
import json
import logging as py_logging  # pylint: disable=unused-import # noqa: F401
import os
import sys
import time  # pylint: disable=unused-import # noqa: F401
from typing import Any

from absl import logging
import requests

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPT_DIR, '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from statvar_imports.israel_census import cbs_http  # pylint: disable=wrong-import-position
from statvar_imports.israel_census import cbs_series_downloader  # pylint: disable=wrong-import-position
from statvar_imports.israel_census import cbs_series_validation  # pylint: disable=wrong-import-position
from util import redaction  # pylint: disable=wrong-import-position

# Re-exported HTTP helpers and session state (preserving exact object identity).
RAW_RESPONSES_SUBDIR = cbs_http.RAW_RESPONSES_SUBDIR
_THREAD_LOCAL = cbs_http._THREAD_LOCAL
_SESSIONS_LOCK = cbs_http._SESSIONS_LOCK
_CREATED_SESSIONS = cbs_http._CREATED_SESSIONS
_SESSION_GENERATION = cbs_http._SESSION_GENERATION
_get_session = cbs_http._get_session
_close_sessions = cbs_http._close_sessions
_install_redacting_filter = cbs_http._install_redacting_filter
_resolve_raw_responses_dir = cbs_http._resolve_raw_responses_dir
_extract_response_status_code = cbs_http._extract_response_status_code
_extract_raw_response_bytes = cbs_http._extract_raw_response_bytes
_raw_response_extension = cbs_http._raw_response_extension
_sanitize_filename_token = cbs_http._sanitize_filename_token
_save_raw_response = cbs_http._save_raw_response
_write_bytes_atomically = cbs_http._write_bytes_atomically
_is_non_retryable_http_error = cbs_http._is_non_retryable_http_error
_clear_session_cookies = cbs_http._clear_session_cookies
_sleep_backoff = cbs_http._sleep_backoff
_get_and_archive = cbs_http._get_and_archive

# Re-exported CBS Series constants and validation helpers.
CBS_SERIES_API_URL = cbs_series_validation.CBS_SERIES_API_URL
CBS_SERIES_POPULATION_PATH_ID = cbs_series_validation.CBS_SERIES_POPULATION_PATH_ID
CBS_SERIES_VITAL_STATS_PATH_ID = cbs_series_validation.CBS_SERIES_VITAL_STATS_PATH_ID
CBS_SERIES_CAUSE_OF_DEATH_PATH_ID = (
    cbs_series_validation.CBS_SERIES_CAUSE_OF_DEATH_PATH_ID)
CBS_RAW_SERIES_FILES = cbs_series_validation.CBS_RAW_SERIES_FILES
CBS_SERIES_MIN_ANNUAL_ROWS = cbs_series_validation.CBS_SERIES_MIN_ANNUAL_ROWS
CBS_SERIES_REQUIRED_EARLIEST_YEARS = (
    cbs_series_validation.CBS_SERIES_REQUIRED_EARLIEST_YEARS)
CBS_SERIES_ALLOWED_YEAR_GAPS = cbs_series_validation.CBS_SERIES_ALLOWED_YEAR_GAPS
CBS_SERIES_YEAR_PARITY_PAIRS = cbs_series_validation.CBS_SERIES_YEAR_PARITY_PAIRS
_CBS_SERIES_MIN_UNIQUE_IDS = cbs_series_validation._CBS_SERIES_MIN_UNIQUE_IDS
_CBS_MISSING_TOKENS = cbs_series_validation._CBS_MISSING_TOKENS
_ANNUAL_TIME_PERIOD_RE = cbs_series_validation._ANNUAL_TIME_PERIOD_RE
_is_ascii_digits = cbs_series_validation._is_ascii_digits
_parse_annual_year = cbs_series_validation._parse_annual_year
_is_subannual_period = cbs_series_validation._is_subannual_period
_is_valid_numeric_obs = cbs_series_validation._is_valid_numeric_obs
_effective_annual_years = cbs_series_validation._effective_annual_years
_effective_annual_count = cbs_series_validation._effective_annual_count
_find_incomplete_annual_rows = cbs_series_validation._find_incomplete_annual_rows
_find_missing_earliest_years = cbs_series_validation._find_missing_earliest_years
_find_missing_contiguous_years = (
    cbs_series_validation._find_missing_contiguous_years)
_find_parity_mismatches = cbs_series_validation._find_parity_mismatches
_strip_trailing_blank_lines = cbs_series_validation._strip_trailing_blank_lines
_extend_header_columns = cbs_series_validation._extend_header_columns
_align_row_to_header = cbs_series_validation._align_row_to_header
_serialize_csv_rows = cbs_series_validation._serialize_csv_rows

# Official CBS BoardsGenerator 2008 Census endpoint (boardsgenerator.cbs.gov.il)
CBS_BOARDSGENERATOR_CENSUS_URL = (
    'https://boardsgenerator.cbs.gov.il/Handlers/WebParts/YishuvHandler.ashx')
CBS_RAW_YISHUV_CENSUS_JSON = 'cbs_yishuv_census_2008.json'

CBS_CENSUS_2008_REGIONS = (
    ('999', 'Machoz'),
    ('1', 'Machoz'),
    ('2', 'Machoz'),
    ('3', 'Machoz'),
    ('4', 'Machoz'),
    ('5', 'Machoz'),
    ('6', 'Machoz'),
    ('7', 'Machoz'),
    ('21', 'Nafa'),
    ('24', 'Nafa'),
    ('29', 'Nafa'),
    ('31', 'Nafa'),
    ('32', 'Nafa'),
    ('41', 'Nafa'),
    ('42', 'Nafa'),
    ('43', 'Nafa'),
    ('44', 'Nafa'),
    ('61', 'Nafa'),
    ('62', 'Nafa'),
)

# Official CBS 2008 Census Table Generator (Mifkad) tables on boardsgenerator.cbs.gov.il
CBS_MIFKAD_BASE_URL = (
    'https://boardsgenerator.cbs.gov.il/Resources/Mifkad/tables')
CBS_MIFKAD_2008_TABLES = (
    'dem1_2.xls',
    'dem1_14.xls',
    'lab4_14.xls',
    'lab4_14_1.xls',
    'lab4_14_2.xls',
)
CBS_MIFKAD_2008_REMOTE_NAMES = {
    'lab4_14_1.xls': 'lab4_14a.xls',
    'lab4_14_2.xls': 'lab4_14b.xls',
}

_EXCEL_MAGIC_PREFIXES = (b'\xd0\xcf\x11\xe0', b'PK\x03\x04')
_CENSUS_EXPECTED_SUBJECT_IDS: dict[str, frozenset[str]] = {
    'Machoz':
        frozenset({'218', '219', '220', '221', '222', '223', '224'}),
    'Nafa':
        frozenset(
            {'18', '19', '20', '218', '219', '220', '221', '222', '223',
             '224'}),
}
_ALL_CENSUS_EXPECTED_SUBJECT_IDS = frozenset().union(
    *_CENSUS_EXPECTED_SUBJECT_IDS.values())


def _is_valid_census_groups_payload(
    candidate: Any,
    data_mode: str | None = None,
) -> bool:
    """Returns True if payload has a non-empty list of dict Groups containing all expected census subject IDs with finite non-negative numeric Values."""
    if not isinstance(candidate, dict):
        return False
    groups = candidate.get('Groups')
    if not isinstance(groups, list) or not groups:
        return False
    required_ids = _CENSUS_EXPECTED_SUBJECT_IDS.get(
        data_mode or '', _CENSUS_EXPECTED_SUBJECT_IDS['Machoz'])
    valid_ids: set[str] = set()
    for group in groups:
        if not isinstance(group, dict):
            return False
        subjects = group.get('Subjects')
        if subjects is None:
            continue
        if not isinstance(subjects, list) or not all(
                isinstance(s, dict) for s in subjects):
            return False
        for subj in subjects:
            raw_id = subj.get('Id')
            raw_val = subj.get('Value')
            if raw_id is None or raw_val is None:
                continue
            sid = str(raw_id).strip()
            if (sid in _ALL_CENSUS_EXPECTED_SUBJECT_IDS and
                    _is_valid_numeric_obs(str(raw_val))):
                valid_ids.add(sid)
    return valid_ids >= required_ids


def fetch_cbs_series_raw_csv(
    path_id: str,
    dest_path: str,
    session: requests.Session | None = None,
    page_size: int = 100,
    min_unique_series: int | None = None,
    min_annual_rows: dict[str, int] | None = None,
    required_earliest_years: dict[str, str] | None = None,
    allowed_year_gaps: dict[str, frozenset[str]] | None = None,
    paired_series_year_parity: tuple[tuple[str, str], ...] | None = None,
    max_pages: int = 50,
    retry_delay: float | None = None,
    raw_responses_dir: str | None = None,
) -> int:
    """Downloads raw CSV data from apis.cbs.gov.il/series/data/path and writes it unmodified to dest_path."""
    return cbs_series_downloader.fetch_cbs_series_raw_csv(
        path_id=path_id,
        dest_path=dest_path,
        session=session,
        page_size=page_size,
        min_unique_series=min_unique_series,
        min_annual_rows=min_annual_rows,
        required_earliest_years=required_earliest_years,
        allowed_year_gaps=allowed_year_gaps,
        paired_series_year_parity=paired_series_year_parity,
        max_pages=max_pages,
        retry_delay=retry_delay,
        raw_responses_dir=raw_responses_dir,
        api_url=CBS_SERIES_API_URL,
    )


def fetch_cbs_series_datasets_raw(
    output_dir: str,
    session: requests.Session | None = None,
    raw_responses_dir: str | None = None,
) -> list[str]:
    """Downloads all 3 raw CBS Series API CSV datasets into output_dir."""
    return cbs_series_downloader.fetch_cbs_series_datasets_raw(
        output_dir=output_dir,
        session=session,
        raw_responses_dir=raw_responses_dir,
        fetch_fn=fetch_cbs_series_raw_csv,
    )


def fetch_cbs_boardsgenerator_census_raw_json(
    output_dir: str,
    session: requests.Session | None = None,
    retry_delay: float | None = None,
    raw_responses_dir: str | None = None,
) -> str:
    """Downloads raw 2008 Census regional JSON payloads from boardsgenerator.cbs.gov.il."""
    sess = session or _get_session()
    raw_dir = _resolve_raw_responses_dir(raw_responses_dir,
                                         output_dir=output_dir)
    safe_url = redaction.redact_url(CBS_BOARDSGENERATOR_CENSUS_URL)
    delay = (retry_delay if retry_delay is not None else
             (2.0 if session is None else 0.0))
    records: list[dict[str, Any]] = []
    for region_code, data_mode in CBS_CENSUS_2008_REGIONS:
        params = {
            'mode': 'GetCensusData',
            'id': region_code,
            'dataMode': data_mode,
            'language': 'English',
            'rova': '',
            'tatRova': '',
        }
        safe_params = redaction.redact_http_params(params)
        safe_mode_token = _sanitize_filename_token(data_mode)
        safe_region_token = _sanitize_filename_token(region_code)
        payload: dict[str, Any] | None = None
        last_err: Exception | None = None
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            _clear_session_cookies(sess)
            raw_stem = (f'cbs_yishuv_census_2008_{safe_mode_token}_'
                        f'{safe_region_token}_attempt{attempt}')
            response, raw_path, status_code, err = _get_and_archive(
                sess,
                CBS_BOARDSGENERATOR_CENSUS_URL,
                params=params,
                raw_dir=raw_dir,
                raw_stem=raw_stem,
                default_ext='json',
                attempt=attempt,
                error_label='BoardsGenerator GetCensusData failed',
                log_raw_on_request_error=True,
            )
            if err is not None:
                last_err = err
            else:
                try:
                    candidate = response.json()
                except (ValueError, requests.RequestException) as json_err:
                    last_err = json_err
                    logging.warning(
                        'BoardsGenerator GetCensusData failed for GET %s '
                        'params=%s status=%s raw=%s on attempt %d: %s',
                        safe_url,
                        safe_params,
                        status_code if status_code is not None else 'error',
                        raw_path,
                        attempt,
                        redaction.redact_text(str(json_err)),
                    )
                else:
                    if _is_valid_census_groups_payload(candidate,
                                                       data_mode=data_mode):
                        logging.info(
                            'HTTP GET %s params=%s status=%s (success, raw=%s, '
                            'attempt %d)',
                            safe_url,
                            safe_params,
                            status_code,
                            raw_path,
                            attempt,
                        )
                        payload = candidate
                        break
                    logging.warning(
                        'BoardsGenerator GetCensusData returned empty or malformed '
                        'Groups for GET %s params=%s status=%s raw=%s on attempt %d',
                        safe_url,
                        safe_params,
                        status_code,
                        raw_path,
                        attempt,
                    )
            if attempt < max_attempts:
                _sleep_backoff(delay, attempt)
        if payload is None:
            raise RuntimeError(
                f'No valid 2008 Census JSON returned from {safe_url} '
                f'for region_code={region_code} data_mode={data_mode} '
                f'(raw_responses_dir={raw_dir})') from last_err
        records.append({
            'region_code': region_code,
            'data_mode': data_mode,
            'payload': payload,
        })

    dest_path = os.path.join(output_dir, CBS_RAW_YISHUV_CENSUS_JSON)
    raw_json_bytes = json.dumps(records, ensure_ascii=False,
                                indent=2).encode('utf-8')
    _write_bytes_atomically(dest_path, raw_json_bytes)
    logging.info(
        'Downloaded raw 2008 Census regional JSON (%d bytes) to %s',
        len(raw_json_bytes),
        dest_path,
    )
    return dest_path


def fetch_cbs_mifkad_table_raw(
    xls_name: str,
    dest_path: str,
    session: requests.Session | None = None,
    retry_delay: float | None = None,
    raw_responses_dir: str | None = None,
) -> int:
    """Downloads a raw 2008 Census Mifkad .xls table from boardsgenerator.cbs.gov.il."""
    sess = session or _get_session()
    raw_dir = _resolve_raw_responses_dir(raw_responses_dir, dest_path=dest_path)
    delay = (retry_delay if retry_delay is not None else
             (2.0 if session is None else 0.0))
    remote_name = CBS_MIFKAD_2008_REMOTE_NAMES.get(xls_name, xls_name)
    url = f'{CBS_MIFKAD_BASE_URL}/{remote_name}'
    safe_url = redaction.redact_url(url)
    safe_params = redaction.redact_http_params({})
    xls_stem = _sanitize_filename_token(
        os.path.splitext(os.path.basename(xls_name))[0])
    last_err: Exception | None = None
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        _clear_session_cookies(sess)
        raw_stem = f'cbs_mifkad_{xls_stem}_attempt{attempt}'
        response, raw_path, status_code, err = _get_and_archive(
            sess,
            url,
            raw_dir=raw_dir,
            raw_stem=raw_stem,
            default_ext='xls',
            attempt=attempt,
            error_label='XLS request failed',
        )
        if err is not None:
            last_err = err
        else:
            content = response.content
            if content and content.startswith(_EXCEL_MAGIC_PREFIXES):
                logging.info(
                    'HTTP GET %s params=%s status=%s (success, %d bytes, '
                    'raw=%s, attempt %d)',
                    safe_url,
                    safe_params,
                    status_code,
                    len(content),
                    raw_path,
                    attempt,
                )
                _write_bytes_atomically(dest_path, content)
                return len(content)
            logging.warning(
                'Invalid XLS response (missing Excel magic bytes) for GET %s '
                'params=%s status=%s raw=%s on attempt %d',
                safe_url,
                safe_params,
                status_code,
                raw_path,
                attempt,
            )
        if attempt < max_attempts:
            _sleep_backoff(delay, attempt)
    raise RuntimeError(f'Downloaded invalid or empty XLS file from {safe_url} '
                       f'(raw_responses_dir={raw_dir})') from last_err


def _is_managed_raw_input_filename(filename: str) -> bool:
    """Returns True if filename matches CBS raw input naming patterns managed by download_all."""
    return ((filename.startswith('cbs_') and filename.endswith(
        ('.csv', '.json'))) or filename.endswith(('.xls', '.xlsx')))


def download_all(output_dir: str, max_workers: int = 3) -> list[str]:
    """Downloads all raw CBS Series CSVs, 2008 Census JSON, and 5 Mifkad XLS files into output_dir."""
    os.makedirs(output_dir, exist_ok=True)
    raw_responses_dir = os.path.join(output_dir, RAW_RESPONSES_SUBDIR)
    if (os.path.realpath(output_dir) != os.path.realpath(_SCRIPT_DIR) and
            os.path.isdir(raw_responses_dir) and
            not os.path.islink(raw_responses_dir)):
        for existing_name in os.listdir(raw_responses_dir):
            existing_path = os.path.join(raw_responses_dir, existing_name)
            if os.path.isfile(existing_path):
                os.remove(existing_path)
    os.makedirs(raw_responses_dir, exist_ok=True)

    expected_filenames = (set(CBS_RAW_SERIES_FILES.values()) |
                          {CBS_RAW_YISHUV_CENSUS_JSON} |
                          set(CBS_MIFKAD_2008_TABLES))

    downloaded_paths: list[str] = []
    try:
        downloaded_paths.extend(
            fetch_cbs_series_datasets_raw(
                output_dir,
                raw_responses_dir=raw_responses_dir,
            ))

        with futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            xls_futures = {
                executor.submit(
                    fetch_cbs_mifkad_table_raw,
                    xls_name,
                    os.path.join(output_dir, xls_name),
                    raw_responses_dir=raw_responses_dir,
                ):
                    xls_name for xls_name in CBS_MIFKAD_2008_TABLES
            }

            for future in futures.as_completed(xls_futures):
                xls_name = xls_futures[future]
                dest_path = os.path.join(output_dir, xls_name)
                byte_count = future.result()
                logging.info(
                    'Downloaded CBS Mifkad XLS %s (%d bytes) to %s',
                    xls_name,
                    byte_count,
                    dest_path,
                )
                downloaded_paths.append(dest_path)

        downloaded_paths.append(
            fetch_cbs_boardsgenerator_census_raw_json(
                output_dir,
                raw_responses_dir=raw_responses_dir,
            ))
    finally:
        _close_sessions()

    if os.path.realpath(output_dir) == os.path.realpath(_SCRIPT_DIR):
        logging.warning(
            'Refusing to run stale-file cleanup in script directory: %s',
            output_dir,
        )
    else:
        for existing_name in os.listdir(output_dir):
            existing_path = os.path.join(output_dir, existing_name)
            if (existing_name not in expected_filenames and
                    _is_managed_raw_input_filename(existing_name) and
                    os.path.isfile(existing_path)):
                logging.info('Removing stale input file: %s', existing_path)
                os.remove(existing_path)

    return sorted(downloaded_paths)


def main(argv: list[str] | None = None) -> None:
    logging.set_verbosity(logging.INFO)
    _install_redacting_filter()
    parser = argparse.ArgumentParser(
        description='Downloads raw Israel CBS files into input_files/.')
    parser.add_argument(
        '--output_dir',
        default=os.path.join(_SCRIPT_DIR, 'input_files'),
        help='Directory where raw CBS input files will be downloaded.',
    )
    parser.add_argument(
        '--max_workers',
        type=int,
        default=3,
        help='Maximum number of concurrent download threads.',
    )
    args = parser.parse_args(argv)
    download_all(args.output_dir, max_workers=args.max_workers)


if __name__ == '__main__':
    main()
