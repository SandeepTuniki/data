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
"""Shared credential-free KOSIS CSV export helper for South Korea imports.

Downloads raw, unmodified UTF-8 CSV exports from the Korean Statistical
Information Service (KOSIS) web table viewer without an API key, dynamically
discovering published annual years from ``statHtmlContent.do``.

Why ``requests.Session`` is used instead of ``util/download_util.py`` or
``util/download_util_script.py``:
  1. KOSIS's CSV export workflow (``statHtml.do`` -> ``statHtmlContent.do`` ->
     ``treeInfo.do`` -> ``downGrid.do`` -> ``downNormal.do``) requires a
     persistent session cookie jar across sequential requests.
  2. Its POST endpoints require ``application/x-www-form-urlencoded`` form
     bodies (``data=...``), whereas ``util/download_util.py:request_url()`` is
     stateless and sends POST payloads as JSON (``json=params``), and
     ``util/download_util_script.py`` only supports GET and HEAD requests.
"""

import collections
from collections.abc import Mapping, Sequence
import csv
import datetime
from email import utils as email_utils
import io
import json
import math
import os
import re
import sys
import tempfile
import time
from typing import Any

from absl import flags
import requests

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_DIR = os.path.abspath(os.path.join(_SCRIPT_DIR, '../..'))
if _REPO_DIR not in sys.path:
    sys.path.insert(0, _REPO_DIR)

from statvar_imports.southkorea_statistics import kosis_metadata
from util import log_util
from util import redaction

KOSIS_BASE_URL = kosis_metadata.KOSIS_BASE_URL
STAT_HTML_URL = f'{KOSIS_BASE_URL}/statHtml.do'
STAT_HTML_CONTENT_URL = kosis_metadata.STAT_HTML_CONTENT_URL
TREE_INFO_URL = kosis_metadata.TREE_INFO_URL
DOWN_GRID_URL = f'{KOSIS_BASE_URL}/downGrid.do'
DOWN_NORMAL_URL = f'{KOSIS_BASE_URL}/downNormal.do'

MAX_CHUNK_YEARS = 5
DEFAULT_CHUNK_YEARS = 4
DEFAULT_TIMEOUT_SECS = 60
DEFAULT_MAX_RETRIES = 4
DEFAULT_RETRY_DELAY_SECS = 2.0
DEFAULT_RETRY_BACKOFF = 2.0
MAX_RETRY_AFTER_SECS = 120.0
_MAX_ERROR_PAYLOAD_CHARS = 500

_TRANSIENT_STATUS_CODES = frozenset({408, 429})
_RETRY_AFTER_STATUS_CODES = frozenset({429, 503})
_YEAR_RE = kosis_metadata._YEAR_RE
_CDEN_YEAR_RE = re.compile(r'^Y(\d{4})\s+(\d{4})$')
_HTML_PREFIX_RE = re.compile(r'^\s*<(?:!doctype|html|head|body|script)\b',
                             re.IGNORECASE)

_DEFAULT_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36',
    'Referer': STAT_HTML_CONTENT_URL,
    'X-Requested-With': 'XMLHttpRequest',
}

ClassSelection = kosis_metadata.ClassSelection
TableSpec = kosis_metadata.TableSpec
TableMetadata = kosis_metadata.TableMetadata
KosisDownloadError = kosis_metadata.KosisDownloadError
_KosisContentParser = kosis_metadata._KosisContentParser
parse_table_metadata = kosis_metadata.parse_table_metadata
parse_tree_info_entries = kosis_metadata.parse_tree_info_entries
apply_class_selection = kosis_metadata.apply_class_selection


class _TransientKosisError(KosisDownloadError):
    """Raised for transient HTTP or transport errors eligible for retry."""


_RETRYABLE_EXCEPTIONS = (
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
    _TransientKosisError,
)


def _is_transient_status(status_code: int) -> bool:
    return status_code in _TRANSIENT_STATUS_CODES or 500 <= status_code < 600


def _redact_mapping(values: Mapping[str, Any] | None) -> dict[str, Any]:
    if not values:
        return {}
    redacted = redaction.redact_http_params(dict(values))
    return dict(redacted) if isinstance(redacted, Mapping) else {}


def _response_url_fields(response: requests.Response | None) -> dict[str, Any]:
    """Returns redacted final URL and redirect chain URLs for ``response``."""
    if response is None:
        return {'final_url': None, 'redirect_urls': []}
    raw_url = getattr(response, 'url', None)
    final_url = (redaction.redact_url(raw_url)
                 if isinstance(raw_url, str) and raw_url else None)
    raw_history = getattr(response, 'history', None)
    redirect_urls: list[str] = []
    if isinstance(raw_history,
                  Sequence) and not isinstance(raw_history, (str, bytes)):
        for hop in raw_history:
            hop_url = getattr(hop, 'url', None)
            if isinstance(hop_url, str) and hop_url:
                redirect_urls.append(redaction.redact_url(hop_url))
    return {'final_url': final_url, 'redirect_urls': redirect_urls}


def _format_redirect_note(safe_url: str, url_fields: Mapping[str, Any]) -> str:
    final_url = url_fields.get('final_url')
    redirect_urls = url_fields.get('redirect_urls') or []
    if redirect_urls or (final_url and final_url != safe_url):
        return f' (final_url={final_url}, redirects={redirect_urls})'
    return ''


def _parse_retry_after(response: requests.Response | None) -> float | None:
    """Parses a bounded ``Retry-After`` delay (seconds) on HTTP 429 or 503."""
    if response is None or response.status_code not in _RETRY_AFTER_STATUS_CODES:
        return None
    headers = getattr(response, 'headers', None)
    if not isinstance(headers, Mapping):
        return None
    raw = headers.get('Retry-After')
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value:
        return None
    try:
        delay = float(value)
    except ValueError:
        try:
            retry_dt = email_utils.parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
        if retry_dt.tzinfo is None:
            retry_dt = retry_dt.replace(tzinfo=datetime.timezone.utc)
        delay = (retry_dt -
                 datetime.datetime.now(datetime.timezone.utc)).total_seconds()
    if not math.isfinite(delay):
        return None
    return min(max(delay, 0.0), MAX_RETRY_AFTER_SECS)


def _extract_year_token(cell: str) -> str | None:
    """Returns a 4-digit year from ``'2025'`` or ``dataOpt=cden`` ``'Y2025 2025'``."""
    stripped = cell.strip()
    if _YEAR_RE.match(stripped):
        return stripped
    match = _CDEN_YEAR_RE.match(stripped)
    if match and match.group(1) == match.group(2):
        return match.group(1)
    return None


def create_session() -> requests.Session:
    """Creates a ``requests.Session`` with KOSIS viewer headers."""
    session = requests.Session()
    session.headers.update(_DEFAULT_HEADERS)
    return session


def request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    *,
    params: Mapping[str, Any] | None = None,
    data: Mapping[str, Any] | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECS,
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_delay: float = DEFAULT_RETRY_DELAY_SECS,
    retry_backoff: float = DEFAULT_RETRY_BACKOFF,
) -> requests.Response:
    """Executes an HTTP request with structured logging and bounded retries."""
    if max_retries < 1:
        raise ValueError(f'max_retries must be >= 1, got {max_retries}')
    method_upper = method.upper()
    safe_url = redaction.redact_url(url)
    safe_params = _redact_mapping(params)
    safe_body = _redact_mapping(data)

    last_error: Exception | None = None
    last_url_fields: dict[str, Any] = {'final_url': None, 'redirect_urls': []}
    for attempt in range(1, max_retries + 1):
        status_code: int | None = None
        response: requests.Response | None = None
        try:
            response = session.request(
                method_upper,
                url,
                params=params,
                data=data,
                timeout=timeout,
            )
            status_code = response.status_code
            url_fields = _response_url_fields(response)
            last_url_fields = url_fields
            body_bytes = len(response.content)
            if _is_transient_status(status_code):
                redirect_note = _format_redirect_note(safe_url, url_fields)
                raise _TransientKosisError(
                    f'Transient HTTP {status_code} for {method_upper} '
                    f'{safe_url}{redirect_note}')
            if not response.ok:
                log_util.log_struct(
                    'ERROR',
                    'KOSIS HTTP request failed with non-retryable status',
                    {
                        'url': safe_url,
                        **url_fields,
                        'method': method_upper,
                        'query_params': safe_params,
                        'request_body': safe_body,
                        'status_code': status_code,
                        'status': 'failure',
                        'attempt': attempt,
                        'max_retries': max_retries,
                        'response_bytes': body_bytes,
                    },
                )
                response.raise_for_status()
            log_util.log_struct(
                'INFO',
                'KOSIS HTTP request succeeded',
                {
                    'url': safe_url,
                    **url_fields,
                    'method': method_upper,
                    'query_params': safe_params,
                    'request_body': safe_body,
                    'status_code': status_code,
                    'status': 'success',
                    'attempt': attempt,
                    'max_retries': max_retries,
                    'response_bytes': body_bytes,
                },
            )
            return response
        except _RETRYABLE_EXCEPTIONS as exc:
            last_error = exc
            err_resp = (response if response is not None else getattr(
                exc, 'response', None))
            err_status = (status_code if status_code is not None else getattr(
                err_resp, 'status_code', None))
            err_url_fields = _response_url_fields(err_resp)
            last_url_fields = err_url_fields
            will_retry = attempt < max_retries
            retry_after = _parse_retry_after(err_resp) if will_retry else None
            backoff_delay = (retry_delay * (retry_backoff**(attempt - 1)) if
                             (will_retry and retry_delay > 0) else 0.0)
            sleep_secs = (max(backoff_delay, retry_after)
                          if retry_after is not None else backoff_delay)
            log_labels: dict[str, Any] = {
                'url': safe_url,
                **err_url_fields,
                'method': method_upper,
                'query_params': safe_params,
                'request_body': safe_body,
                'status_code': err_status,
                'status': 'retry' if will_retry else 'failure',
                'attempt': attempt,
                'max_retries': max_retries,
                'error_type': type(exc).__name__,
                'error': redaction.redact_text(str(exc)),
            }
            if retry_after is not None:
                log_labels['retry_after_secs'] = retry_after
            log_util.log_struct(
                'WARNING' if will_retry else 'ERROR',
                'KOSIS HTTP request encountered transient error',
                log_labels,
            )
            if will_retry and sleep_secs > 0:
                time.sleep(sleep_secs)
        except requests.exceptions.RequestException as exc:
            if not isinstance(exc, requests.exceptions.HTTPError):
                err_resp = response if response is not None else exc.response
                err_status = (status_code if status_code is not None else
                              getattr(err_resp, 'status_code', None))
                err_url_fields = _response_url_fields(err_resp)
                log_util.log_struct(
                    'ERROR',
                    'KOSIS HTTP request failed with non-retryable error',
                    {
                        'url': safe_url,
                        **err_url_fields,
                        'method': method_upper,
                        'query_params': safe_params,
                        'request_body': safe_body,
                        'status_code': err_status,
                        'status': 'failure',
                        'attempt': attempt,
                        'max_retries': max_retries,
                        'error_type': type(exc).__name__,
                        'error': redaction.redact_text(str(exc)),
                    },
                )
            raise

    redirect_note = ('' if isinstance(last_error, _TransientKosisError) else
                     _format_redirect_note(safe_url, last_url_fields))
    safe_error = redaction.redact_text(str(last_error))
    raise KosisDownloadError(
        f'Exhausted {max_retries} attempts for {method_upper} '
        f'{safe_url}{redirect_note}: {safe_error}') from last_error


def select_and_chunk_years(
    available_years: Sequence[int],
    start_year: int,
    end_year: int | None = None,
    chunk_size: int = DEFAULT_CHUNK_YEARS,
) -> list[list[int]]:
    """Filters published years to [start_year, end_year] and splits in chunks."""
    if not 1 <= chunk_size <= MAX_CHUNK_YEARS:
        raise ValueError(f'chunk_size must be between 1 and {MAX_CHUNK_YEARS}, '
                         f'got {chunk_size}.')
    if end_year is not None and end_year < start_year:
        raise ValueError(
            f'end_year ({end_year}) must be >= start_year ({start_year}).')

    selected = sorted({
        year for year in available_years
        if year >= start_year and (end_year is None or year <= end_year)
    })
    if not selected:
        raise KosisDownloadError(f'No published years found in range '
                                 f'[{start_year}, {end_year or "latest"}]; '
                                 f'available={sorted(set(available_years))}.')

    return [
        selected[i:i + chunk_size] for i in range(0, len(selected), chunk_size)
    ]


def validate_csv_bytes(
    content: bytes,
    spec: TableSpec,
    expected_years: Sequence[int],
    content_type: str = '',
) -> tuple[int, int]:
    """Validates a raw KOSIS CSV export and returns ``(row_count, col_count)``.

    Rejects empty payloads, HTML soft-error pages, invalid UTF-8, malformed CSV
    quoting (``strict=True``), unexpected header depth/labels, ragged rows,
    missing requested years, and column/row counts below the configured floors
    (which catch silent mid-year or trailing-row truncation by KOSIS's export
    cell/column limit).
    """
    if not content:
        raise KosisDownloadError(
            f'Table {spec.tbl_id} ({expected_years}): empty CSV response '
            f'from {DOWN_NORMAL_URL}.')
    if 'text/html' in content_type.lower():
        raise KosisDownloadError(
            f'Table {spec.tbl_id} ({expected_years}): unexpected HTML '
            f'Content-Type {content_type!r} from {DOWN_NORMAL_URL}.')
    try:
        text = content.decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise KosisDownloadError(
            f'Table {spec.tbl_id} ({expected_years}): CSV response is not '
            f'valid UTF-8.') from exc

    if _HTML_PREFIX_RE.match(text):
        raise KosisDownloadError(
            f'Table {spec.tbl_id} ({expected_years}): received HTML error '
            f'body instead of CSV from {DOWN_NORMAL_URL}.')

    try:
        rows = [
            row for row in csv.reader(io.StringIO(text), strict=True) if row
        ]
    except csv.Error as exc:
        raise KosisDownloadError(
            f'Table {spec.tbl_id} ({expected_years}): malformed CSV response: '
            f'{redaction.redact_text(str(exc))}.') from exc
    if len(rows) <= spec.header_rows:
        raise KosisDownloadError(
            f'Table {spec.tbl_id} ({expected_years}): expected more than '
            f'{spec.header_rows} header rows, got {len(rows)}.')

    lead_count = len(spec.expected_leading_headers)
    min_cols = lead_count + spec.min_data_cols
    col_count = len(rows[0])
    if col_count < min_cols:
        raise KosisDownloadError(
            f'Table {spec.tbl_id} ({expected_years}): expected >= {min_cols} '
            f'columns, got {col_count}.')

    for row_idx in range(spec.header_rows):
        row = rows[row_idx]
        actual_lead = tuple(cell.strip() for cell in row[:lead_count])
        if len(row
              ) != col_count or actual_lead != spec.expected_leading_headers:
            raise KosisDownloadError(
                f'Table {spec.tbl_id} ({expected_years}): unexpected header '
                f'row {row_idx}: {row[:lead_count + 2]!r} (expected '
                f'{spec.expected_leading_headers!r}, width={col_count}).')

    if rows[spec.header_rows][0].strip() == spec.expected_leading_headers[0]:
        raise KosisDownloadError(
            f'Table {spec.tbl_id} ({expected_years}): header depth exceeds '
            f'expected {spec.header_rows} rows.')

    for row_idx, row in enumerate(rows[spec.header_rows:],
                                  start=spec.header_rows):
        if len(row) != col_count:
            raise KosisDownloadError(
                f'Table {spec.tbl_id} ({expected_years}): ragged CSV row '
                f'{row_idx} has {len(row)} columns, expected {col_count}.')

    data_row_count = len(rows) - spec.header_rows
    if data_row_count < spec.min_data_rows:
        raise KosisDownloadError(
            f'Table {spec.tbl_id} ({expected_years}): expected >= '
            f'{spec.min_data_rows} data rows, got {data_row_count}.')

    if spec.year_col_index is None:
        year_cells = rows[0][lead_count:]
    else:
        year_cells = [
            row[spec.year_col_index] for row in rows[spec.header_rows:]
        ]
    year_counts = collections.Counter(
        token for cell in year_cells
        if (token := _extract_year_token(cell)) is not None)
    missing_years = [
        str(year) for year in expected_years if str(year) not in year_counts
    ]
    if missing_years:
        raise KosisDownloadError(
            f'Table {spec.tbl_id} ({expected_years}): CSV export missing '
            f'requested years {missing_years}; present={sorted(year_counts)}.')

    if spec.year_col_index is None:
        short_years = {
            str(year): year_counts[str(year)]
            for year in expected_years
            if year_counts[str(year)] < spec.min_cols_per_year
        }
        if short_years:
            raise KosisDownloadError(
                f'Table {spec.tbl_id} ({expected_years}): CSV export has fewer '
                f'than {spec.min_cols_per_year} columns for years '
                f'{short_years} (possible mid-year truncation).')
    else:
        short_years = {
            str(year): year_counts[str(year)]
            for year in expected_years
            if year_counts[str(year)] < spec.min_rows_per_year
        }
        if short_years:
            raise KosisDownloadError(
                f'Table {spec.tbl_id} ({expected_years}): CSV export has fewer '
                f'than {spec.min_rows_per_year} rows for years '
                f'{short_years} (possible trailing-row truncation).')

    return len(rows), col_count


def _count_rows_by_year(content: bytes,
                        spec: TableSpec) -> collections.Counter[str]:
    """Counts data rows per year for an already-validated row-axis CSV."""
    if spec.year_col_index is None:
        raise ValueError(f'Table {spec.tbl_id}: _count_rows_by_year requires '
                         'year_col_index to be set.')
    text = content.decode('utf-8-sig')
    rows = [row for row in csv.reader(io.StringIO(text), strict=True) if row]
    return collections.Counter(
        token for row in rows[spec.header_rows:]
        if (token := _extract_year_token(row[spec.year_col_index])) is not None)


def _build_export_form_data(
    spec: TableSpec,
    metadata: TableMetadata,
    class_codes: Mapping[str, Sequence[str]],
    years: Sequence[int],
) -> dict[str, str]:
    prd_value = 'Y,' + ','.join(str(year) for year in years) + ',@'
    field_list: list[dict[str, str]] = [{
        'targetId': 'PRD',
        'targetValue': '',
        'prdValue': prd_value,
    }]
    for item_id in metadata.item_ids:
        field_list.append({
            'targetId': 'ITM_ID',
            'targetValue': item_id,
            'prdValue': '',
        })

    class_all_arr: list[dict[str, str]] = []
    for idx, cid in enumerate(metadata.class_ids, start=1):
        class_all_arr.append({'objVarId': cid, 'ovlSn': str(idx)})
        for code in class_codes[cid]:
            field_list.append({
                'targetId': f'OV_L{idx}_ID',
                'targetValue': code,
                'prdValue': '',
            })

    form_data = dict(metadata.form_data)
    form_data.update({
        'rowAxis': spec.row_axis or metadata.row_axis,
        'colAxis': spec.col_axis or metadata.col_axis,
        'dataOpt': spec.data_opt or spec.language,
        'fieldList': json.dumps(field_list),
        'classAllArr': json.dumps(class_all_arr),
        'tableType': 'standard',
        'reqCellCnt': '50000',
        'periodCo': '99',
        'downGridFileType': 'csv',
        'downGridCsvType': 'UTF-8',
        'downGridCsv': 'Y',
        'downSort': 'asc',
        'pointType': 'original',
        'smblYn': 'N',
        'expDash': 'Y',
        'view': 'csv',
        'viewKind': '2',
        'viewSubKind': '2_3',
    })
    return form_data


def _needs_tree_info(
    metadata: TableMetadata,
    selections: Mapping[str, ClassSelection],
    tbl_id: str,
) -> bool:
    needs_tree = False
    for cid in metadata.class_ids:
        selection = selections.get(cid)
        default_codes = metadata.default_class_codes.get(cid, ())
        if selection is not None and selection.codes:
            if any(code not in default_codes for code in selection.codes):
                needs_tree = True
        elif selection is not None and selection.required_levels():
            for lvl in sorted(selection.required_levels()):
                if (cid, lvl) not in metadata.class_level_counts:
                    raise KosisDownloadError(
                        f'Table {tbl_id}: missing classLvlObj count for '
                        f'({cid!r}, level {lvl}).')
                expected = metadata.class_level_counts[(cid, lvl)]
                present = len(
                    metadata.default_class_by_level.get((cid, lvl), ()))
                if present < expected or (expected == 0 and present == 0):
                    needs_tree = True
        else:
            if cid not in metadata.class_level_totals:
                raise KosisDownloadError(
                    f'Table {tbl_id}: missing classLvlObj total for '
                    f'classification {cid!r}.')
            if len(default_codes) < metadata.class_level_totals[cid]:
                needs_tree = True
    return needs_tree


def _resolve_class_codes(
    session: requests.Session,
    spec: TableSpec,
    metadata: TableMetadata,
    request_kwargs: Mapping[str, Any],
) -> dict[str, list[str]]:
    selections = dict(spec.class_selections)
    unknown = sorted(set(selections) - set(metadata.class_ids))
    if unknown:
        raise KosisDownloadError(
            f'Table {spec.tbl_id}: class_selections references unknown '
            f'class_ids {unknown}; available={metadata.class_ids}.')
    if (spec.batch_class_id is not None and
            spec.batch_class_id not in metadata.class_ids):
        raise KosisDownloadError(
            f'Table {spec.tbl_id}: batch_class_id {spec.batch_class_id!r} '
            f'not in available class_ids {metadata.class_ids}.')

    entries: dict[str, list[tuple[int | None, str]]] = {
        cid: list(metadata.default_class_entries.get(cid, ()))
        for cid in metadata.class_ids
    }
    if _needs_tree_info(metadata, selections, spec.tbl_id):
        default_cls_arr = [{
            'objVarId': cid,
            'data': lvl_codes,
            'classType': lvl,
            'classLvlCnt': len(lvl_codes),
        } for (cid, lvl), lvl_codes in metadata.default_class_by_level.items()]
        class_all_arr = [{
            'objVarId': cid,
            'ovlSn': str(idx),
        } for idx, cid in enumerate(metadata.class_ids, start=1)]
        class_set = [{
            'objVarId': cid,
            'ovlSn': str(idx),
            'visible': 'true',
        } for idx, cid in enumerate(metadata.class_ids, start=1)]

        tree_form = dict(metadata.form_data)
        tree_form.update({
            'defaultItmArr': json.dumps([{
                'data': metadata.default_item_ids
            }]),
            'defaultClassArr': json.dumps(default_cls_arr),
            # KOSIS expects the parameter spelled "defaulPeriodArr" (no "t").
            'defaulPeriodArr': json.dumps({'Y': metadata.default_period_years}),
            'classAllArr': json.dumps(class_all_arr),
            'classSet': json.dumps(class_set),
            'rowAxis': metadata.row_axis,
            'colAxis': metadata.col_axis,
        })
        response = request_with_retry(session,
                                      'POST',
                                      TREE_INFO_URL,
                                      data=tree_form,
                                      **request_kwargs)
        entries = parse_tree_info_entries(
            response.content.decode('utf-8', errors='replace'),
            metadata.class_ids,
            entries,
            metadata.class_level_totals,
            spec.tbl_id,
        )

    return {
        cid:
            apply_class_selection(entries[cid], selections.get(cid), cid,
                                  spec.tbl_id) for cid in metadata.class_ids
    }


def _iter_class_batches(
    spec: TableSpec,
    class_codes: Mapping[str, Sequence[str]],
) -> list[tuple[str, dict[str, list[str]]]]:
    """Splits ``spec.batch_class_id`` into bounded batches with file suffixes."""
    base = {cid: list(codes) for cid, codes in class_codes.items()}
    if spec.batch_class_id is None or spec.batch_size is None:
        return [('', base)]
    target_codes = base[spec.batch_class_id]
    batches: list[tuple[str, dict[str, list[str]]]] = []
    for part_idx, start in enumerate(range(0, len(target_codes),
                                           spec.batch_size),
                                     start=1):
        batch_map = dict(base)
        batch_map[spec.batch_class_id] = target_codes[start:start +
                                                      spec.batch_size]
        batches.append((f'_p{part_idx:02d}', batch_map))
    return batches


def _download_chunk_bytes(
    session: requests.Session,
    spec: TableSpec,
    metadata: TableMetadata,
    class_codes: Mapping[str, Sequence[str]],
    years: Sequence[int],
    request_kwargs: Mapping[str, Any],
) -> tuple[bytes, int, int]:
    export_form = _build_export_form_data(spec, metadata, class_codes, years)
    grid_resp = request_with_retry(session,
                                   'POST',
                                   DOWN_GRID_URL,
                                   data=export_form,
                                   **request_kwargs)
    try:
        grid_payload = json.loads(grid_resp.content.decode('utf-8-sig'))
    except (UnicodeDecodeError, ValueError) as exc:
        raise KosisDownloadError(
            f'Table {spec.tbl_id} ({list(years)}): {DOWN_GRID_URL} returned '
            f'non-JSON response (bytes={len(grid_resp.content)}).') from exc

    file_token = (grid_payload.get('file')
                  if isinstance(grid_payload, Mapping) else None)
    if not isinstance(file_token, str) or not file_token.strip():
        payload_for_log = redaction.redact_dict(grid_payload)
        safe_payload = redaction.redact_text(repr(payload_for_log))
        if len(safe_payload) > _MAX_ERROR_PAYLOAD_CHARS:
            safe_payload = (
                f'{safe_payload[:_MAX_ERROR_PAYLOAD_CHARS]}...(truncated)')
        raise KosisDownloadError(
            f'Table {spec.tbl_id} ({list(years)}): {DOWN_GRID_URL} response '
            f'missing "file" token: {safe_payload}.')

    download_form = dict(export_form)
    download_form['file'] = file_token
    csv_resp = request_with_retry(session,
                                  'POST',
                                  DOWN_NORMAL_URL,
                                  data=download_form,
                                  **request_kwargs)
    content_type = str(csv_resp.headers.get('Content-Type', '') or '')
    row_count, col_count = validate_csv_bytes(csv_resp.content, spec, years,
                                              content_type)
    return csv_resp.content, row_count, col_count


def _publish_table_chunks(
    output_dir: str,
    table_name: str,
    staged_chunks: Sequence[tuple[str, bytes]],
) -> list[str]:
    """Atomically writes all chunks for one table and removes stale chunks."""
    if not staged_chunks:
        raise ValueError(
            f'Table {table_name}: staged_chunks must be non-empty.')
    os.makedirs(output_dir, exist_ok=True)
    temp_paths: list[tuple[str, str]] = []
    try:
        for filename, content in staged_chunks:
            with tempfile.NamedTemporaryFile(
                    dir=output_dir,
                    prefix=f'.tmp_{table_name}_',
                    suffix='.csv',
                    delete=False,
            ) as tmp_file:
                temp_paths.append(
                    (tmp_file.name, os.path.join(output_dir, filename)))
                tmp_file.write(content)

        published: list[str] = []
        while temp_paths:
            tmp_path, final_path = temp_paths[0]
            os.replace(tmp_path, final_path)
            temp_paths.pop(0)
            published.append(final_path)
    finally:
        for tmp_path, _ in temp_paths:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    # Remove superseded chunks from prior runs (for example when a new year
    # turns *_2025_2026.csv into *_2025_2027.csv, or batch counts change) so
    # globbing never reads overlapping years or rows twice.
    keep_names = {filename for filename, _ in staged_chunks}
    chunk_re = re.compile(
        rf'^{re.escape(table_name)}_\d{{4}}_\d{{4}}(?:_p\d+)?\.csv$')
    for existing in sorted(os.listdir(output_dir)):
        if chunk_re.match(existing) and existing not in keep_names:
            stale_path = os.path.join(output_dir, existing)
            os.unlink(stale_path)
            log_util.log_struct(
                'INFO',
                'Removed superseded KOSIS chunk CSV',
                {
                    'table': table_name,
                    'path': stale_path
                },
            )
    return published


def _validate_year_options(
    spec: TableSpec,
    *,
    end_year: int | None,
    chunk_size: int,
) -> int | None:
    """Validates ``chunk_size`` and ``end_year`` and returns effective end year."""
    if not 1 <= chunk_size <= MAX_CHUNK_YEARS:
        raise ValueError(f'chunk_size must be between 1 and {MAX_CHUNK_YEARS}, '
                         f'got {chunk_size}.')
    effective_end_year = spec.fixed_end_year
    if end_year is not None:
        effective_end_year = (end_year if effective_end_year is None else min(
            effective_end_year, end_year))
    if (effective_end_year is not None and
            effective_end_year < spec.start_year):
        raise ValueError(
            f'Table {spec.tbl_id}: end_year ({effective_end_year}) must be '
            f'>= start_year ({spec.start_year}).')
    return effective_end_year


def download_table(
    spec: TableSpec,
    output_dir: str,
    *,
    session: requests.Session | None = None,
    end_year: int | None = None,
    chunk_size: int = DEFAULT_CHUNK_YEARS,
    timeout: int = DEFAULT_TIMEOUT_SECS,
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_delay: float = DEFAULT_RETRY_DELAY_SECS,
    retry_backoff: float = DEFAULT_RETRY_BACKOFF,
) -> list[str]:
    """Downloads all year/class chunks for one KOSIS table as raw CSV files."""
    effective_end_year = _validate_year_options(spec,
                                                end_year=end_year,
                                                chunk_size=chunk_size)
    request_kwargs = {
        'timeout': timeout,
        'max_retries': max_retries,
        'retry_delay': retry_delay,
        'retry_backoff': retry_backoff,
    }

    server_type = 'service_en' if spec.language == 'en' else 'service'
    owns_session = session is None
    active_session = create_session() if owns_session else session
    try:
        request_with_retry(
            active_session,
            'GET',
            STAT_HTML_URL,
            params={
                'orgId': spec.org_id,
                'tblId': spec.tbl_id,
                'vw_cd': spec.view_code,
                'list_id': spec.list_id,
                'language': spec.language,
                'conn_path': spec.view_code,
            },
            **request_kwargs,
        )
        content_resp = request_with_retry(
            active_session,
            'POST',
            STAT_HTML_CONTENT_URL,
            data={
                'orgId': spec.org_id,
                'tblId': spec.tbl_id,
                'vwCd': spec.view_code,
                'dbUser': 'NSI.',
                'language': spec.language,
                'conn_path': spec.view_code,
                'list_id': spec.list_id,
                'serverType': server_type,
                'dataOpt': spec.language,
            },
            **request_kwargs,
        )
        metadata = parse_table_metadata(
            content_resp.content.decode('utf-8', errors='replace'),
            spec.tbl_id,
        )
        chunks = select_and_chunk_years(
            metadata.available_years,
            start_year=spec.start_year,
            end_year=effective_end_year,
            chunk_size=chunk_size,
        )
        class_codes = _resolve_class_codes(active_session, spec, metadata,
                                           request_kwargs)
        batches = _iter_class_batches(spec, class_codes)

        log_util.log_struct(
            'INFO',
            'Resolved KOSIS table metadata',
            {
                'table': spec.name,
                'tbl_id': spec.tbl_id,
                'available_min_year': metadata.available_years[0],
                'available_max_year': metadata.available_years[-1],
                'selected_min_year': chunks[0][0],
                'selected_max_year': chunks[-1][-1],
                'chunk_count': len(chunks),
                'batch_count': len(batches),
                'class_counts': {
                    cid: len(vals) for cid, vals in class_codes.items()
                },
            },
        )

        staged_chunks: list[tuple[str, bytes]] = []
        for years in chunks:
            chunk_year_totals: collections.Counter[str] = collections.Counter()
            for suffix, batch_codes in batches:
                content, row_count, col_count = _download_chunk_bytes(
                    active_session, spec, metadata, batch_codes, years,
                    request_kwargs)
                if spec.min_total_rows_per_year is not None:
                    chunk_year_totals.update(_count_rows_by_year(content, spec))
                filename = f'{spec.name}_{years[0]}_{years[-1]}{suffix}.csv'
                staged_chunks.append((filename, content))
                log_util.log_struct(
                    'INFO',
                    'Downloaded and validated KOSIS CSV chunk',
                    {
                        'table': spec.name,
                        'tbl_id': spec.tbl_id,
                        'filename': filename,
                        'years': years,
                        'rows': row_count,
                        'cols': col_count,
                        'bytes': len(content),
                    },
                )
            if spec.min_total_rows_per_year is not None:
                short_totals = {
                    str(year): chunk_year_totals[str(year)] for year in years if
                    chunk_year_totals[str(year)] < spec.min_total_rows_per_year
                }
                if short_totals:
                    raise KosisDownloadError(
                        f'Table {spec.tbl_id} ({years}): combined CSV batches '
                        f'have fewer than {spec.min_total_rows_per_year} rows '
                        f'for years {short_totals} (possible truncation).')
    finally:
        if owns_session:
            active_session.close()

    return _publish_table_chunks(output_dir, spec.name, staged_chunks)


def download_all(
    output_dir: str,
    *,
    tables: Sequence[TableSpec],
    import_label: str,
    end_year: int | None = None,
    chunk_size: int = DEFAULT_CHUNK_YEARS,
    timeout: int = DEFAULT_TIMEOUT_SECS,
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_delay: float = DEFAULT_RETRY_DELAY_SECS,
    retry_backoff: float = DEFAULT_RETRY_BACKOFF,
) -> list[str]:
    """Downloads all configured KOSIS tables for one import."""
    if not 1 <= chunk_size <= MAX_CHUNK_YEARS:
        raise ValueError(f'chunk_size must be between 1 and {MAX_CHUNK_YEARS}, '
                         f'got {chunk_size}.')
    for spec in tables:
        _validate_year_options(spec, end_year=end_year, chunk_size=chunk_size)
    written: list[str] = []
    for spec in tables:
        written.extend(
            download_table(
                spec,
                output_dir,
                end_year=end_year,
                chunk_size=chunk_size,
                timeout=timeout,
                max_retries=max_retries,
                retry_delay=retry_delay,
                retry_backoff=retry_backoff,
            ))
    log_util.log_struct(
        'INFO',
        f'Completed all KOSIS {import_label} downloads',
        {
            'output_dir': output_dir,
            'table_count': len(tables),
            'file_count': len(written),
        },
    )
    return written


def resolve_output_dir(script_dir: str, raw_output_dir: str) -> str:
    """Resolves ``raw_output_dir`` relative to ``script_dir`` if not absolute."""
    if os.path.isabs(raw_output_dir):
        return raw_output_dir
    return os.path.abspath(os.path.join(script_dir, raw_output_dir))


def define_common_flags(
    default_chunk_years: int = DEFAULT_CHUNK_YEARS,
    flag_values: flags.FlagValues | None = None,
) -> None:
    """Registers shared CLI flags; call only under ``if __name__ == '__main__'``."""
    fv = flags.FLAGS if flag_values is None else flag_values
    flags.DEFINE_string(
        'output_dir',
        'source_files',
        'Directory for raw downloaded KOSIS CSV files (relative to the '
        'download script directory if not absolute).',
        flag_values=fv,
    )
    flags.DEFINE_integer(
        'end_year',
        None,
        'Optional inclusive maximum year to download. Defaults to the latest '
        'year published on KOSIS for each table (capped by fixed_end_year for '
        'archived tables).',
        lower_bound=1900,
        flag_values=fv,
    )
    flags.DEFINE_integer(
        'chunk_years',
        default_chunk_years,
        f'Number of years per KOSIS CSV export request (1..{MAX_CHUNK_YEARS}).',
        lower_bound=1,
        upper_bound=MAX_CHUNK_YEARS,
        flag_values=fv,
    )
    flags.DEFINE_integer(
        'timeout_secs',
        DEFAULT_TIMEOUT_SECS,
        'Per-request HTTP timeout in seconds.',
        lower_bound=1,
        flag_values=fv,
    )
    flags.DEFINE_integer(
        'max_retries',
        DEFAULT_MAX_RETRIES,
        'Maximum attempts per HTTP request for transient failures.',
        lower_bound=1,
        flag_values=fv,
    )
    flags.DEFINE_float(
        'retry_delay_secs',
        DEFAULT_RETRY_DELAY_SECS,
        'Initial backoff delay in seconds between retries.',
        lower_bound=0.0,
        flag_values=fv,
    )
    flags.DEFINE_float(
        'retry_backoff',
        DEFAULT_RETRY_BACKOFF,
        'Exponential backoff multiplier between retries.',
        lower_bound=1.0,
        flag_values=fv,
    )
    flags.DEFINE_bool(
        'enable_cloud_logging',
        True,
        'Enable structured Google Cloud logging when running on GCP.',
        flag_values=fv,
    )
