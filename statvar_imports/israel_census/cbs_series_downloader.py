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
"""Paginated downloader and cross-attempt merger for CBS Series API CSV datasets."""

from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
import os
import sys

from absl import logging
import requests

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPT_DIR, '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from statvar_imports.israel_census import cbs_http  # pylint: disable=wrong-import-position
from statvar_imports.israel_census import cbs_series_validation  # pylint: disable=wrong-import-position
from util import redaction  # pylint: disable=wrong-import-position


@dataclass
class _SeriesFetchState:
    unique_sids: set[str] = field(default_factory=set)
    explicit_annual_by_sid: dict[str, set[str]] = field(default_factory=dict)
    blank_annual_by_sid: dict[str, set[str]] = field(default_factory=dict)
    subannual_blank_sids: set[str] = field(default_factory=set)
    merged_header: list[str] = field(default_factory=list)
    merged_header_names: list[str] = field(default_factory=list)
    merged_rows_by_key: dict[tuple[str, str, str],
                             tuple[list[str],
                                   bool]] = field(default_factory=dict)
    completed_pages: set[int] = field(default_factory=set)
    known_last_page: int | None = None
    known_total_items: int | None = None
    effective_min_unique: int = 1
    min_required_pages: int = 1
    saw_unbounded_end: bool = False
    has_unclosed_unbounded_attempt: bool = False
    effective_page_target: int | None = None
    merged_report: cbs_series_validation._CompletenessReport | None = None


@dataclass
class _AttemptState:
    page_contents: list[bytes] = field(default_factory=list)
    header: list[str] = field(default_factory=list)
    header_names: list[str] = field(default_factory=list)
    headers_match: bool = True
    had_key_upgrade: bool = False
    rows: list[list[str]] = field(default_factory=list)
    row_index_by_key: dict[tuple[str, str, str],
                           int] = field(default_factory=dict)
    key_has_val: dict[tuple[str, str, str], bool] = field(default_factory=dict)
    sids: set[str] = field(default_factory=set)
    explicit_annual: dict[str, set[str]] = field(default_factory=dict)
    blank_annual: dict[str, set[str]] = field(default_factory=dict)
    subannual_blank_sids: set[str] = field(default_factory=set)
    last_page: int | None = None
    total_items: int | None = None
    committed_unbounded: bool = False
    complete: bool = False


def _log_page_parse_failure(
    reason: str,
    *,
    path_id: str,
    page: int,
    attempt: int,
    safe_url: str,
    safe_params: dict[str, object],
    status_code: int | None,
    raw_path: str | None,
) -> None:
    """Logs the warning corresponding to a _parse_series_page failure code."""
    if reason == 'invalid_csv':
        logging.warning(
            'Invalid or empty CSV returned from %s params=%s status=%s '
            'raw=%s on attempt %d',
            safe_url,
            safe_params,
            status_code,
            raw_path,
            attempt,
        )
    elif reason == 'empty_header':
        logging.warning(
            'Empty CSV header from %s params=%s status=%s raw=%s on attempt %d',
            safe_url,
            safe_params,
            status_code,
            raw_path,
            attempt,
        )
    elif reason == 'invalid_page_last':
        logging.warning(
            'Invalid or conflicting page_last_page for id=%s page=%d on attempt %d',
            path_id,
            page,
            attempt,
        )
    elif reason == 'invalid_page_current':
        logging.warning(
            'Invalid or conflicting page_current_page for id=%s page=%d on attempt %d',
            path_id,
            page,
            attempt,
        )
    elif reason == 'invalid_page_total_items':
        logging.warning(
            'Invalid or conflicting page_total_items for id=%s page=%d on attempt %d',
            path_id,
            page,
            attempt,
        )
    else:
        logging.warning(
            'No series rows returned from %s params=%s status=%s raw=%s '
            'on attempt %d',
            safe_url,
            safe_params,
            status_code,
            raw_path,
            attempt,
        )


def _validate_page_guards(
    parsed: cbs_series_validation._ParsedPage,
    state: _SeriesFetchState,
    attempt_state: _AttemptState,
    *,
    path_id: str,
    page: int,
    page_size: int,
    enforce_total_items: bool,
    attempt: int,
) -> bool:
    """Validates pagination monotonicity, item counts, and progress before committing a page."""
    if parsed.has_page_current and parsed.page_current != page:
        logging.warning(
            'CBS Series CSV pagination mismatch for id=%s: requested page=%d got page_current_page=%d (attempt %d)',
            path_id,
            page,
            parsed.page_current,
            attempt,
        )
        return False
    if parsed.page_last is not None and parsed.page_current > parsed.page_last:
        logging.warning(
            'CBS Series CSV pagination invalid for id=%s: page_current_page=%d > page_last_page=%d (attempt %d)',
            path_id,
            parsed.page_current,
            parsed.page_last,
            attempt,
        )
        return False
    if (attempt_state.last_page is not None and
            parsed.page_last != attempt_state.last_page):
        logging.warning(
            'CBS Series CSV page_last_page changed mid-attempt for id=%s: '
            'expected %d got %s on page=%d (attempt %d)',
            path_id,
            attempt_state.last_page,
            parsed.page_last,
            page,
            attempt,
        )
        return False
    if (parsed.page_last is not None and state.known_last_page is not None and
            parsed.page_last < state.known_last_page):
        logging.warning(
            'CBS Series CSV page_last_page shrank below prior known_last_page '
            'for id=%s: got %d < %d on page=%d (attempt %d)',
            path_id,
            parsed.page_last,
            state.known_last_page,
            page,
            attempt,
        )
        return False
    if (attempt_state.total_items is not None and
            parsed.page_total_items != attempt_state.total_items):
        logging.warning(
            'CBS Series CSV page_total_items changed mid-attempt for id=%s: '
            'expected %d got %s on page=%d (attempt %d)',
            path_id,
            attempt_state.total_items,
            parsed.page_total_items,
            page,
            attempt,
        )
        return False
    if (parsed.page_total_items is not None and
            state.known_total_items is not None and
            parsed.page_total_items < state.known_total_items):
        logging.warning(
            'CBS Series CSV page_total_items shrank below prior known_total_items '
            'for id=%s: got %d < %d on page=%d (attempt %d)',
            path_id,
            parsed.page_total_items,
            state.known_total_items,
            page,
            attempt,
        )
        if enforce_total_items:
            return False
    if (parsed.page_total_items is not None and
            len(attempt_state.sids | parsed.sids) > parsed.page_total_items):
        logging.warning(
            'CBS Series CSV returned %d unique series > page_total_items=%d '
            'for id=%s page=%d (attempt %d)',
            len(attempt_state.sids | parsed.sids),
            parsed.page_total_items,
            path_id,
            page,
            attempt,
        )
        return False
    page_has_new_or_upgraded = any(rk not in attempt_state.key_has_val or
                                   (hv and not attempt_state.key_has_val[rk])
                                   for rk, (_,
                                            hv) in parsed.rows_by_key.items())
    if page > 1 and not page_has_new_or_upgraded:
        logging.warning(
            'CBS Series CSV pagination returned 0 new rows for id=%s page=%d (attempt %d)',
            path_id,
            page,
            attempt,
        )
        return False
    expected_min_pages = max(state.known_last_page or 1,
                             state.min_required_pages)
    if (parsed.page_last is None and len(parsed.sids) < page_size and
            page < expected_min_pages):
        logging.warning(
            'CBS Series CSV returned short page %d (< %d series) without '
            'page_last_page while expecting at least %d pages for id=%s (attempt %d)',
            page,
            page_size,
            expected_min_pages,
            path_id,
            attempt,
        )
        return False
    return True


def _merge_page_rows(
    parsed: cbs_series_validation._ParsedPage,
    state: _SeriesFetchState,
    attempt_state: _AttemptState,
) -> None:
    """Merges a validated page's rows into both cross-attempt and per-attempt buffers."""
    cbs_series_validation._sync_header(
        state.merged_header,
        state.merged_header_names,
        parsed.header_row,
        parsed.header_names,
        [row for row, _ in state.merged_rows_by_key.values()],
    )
    merged_obs_idx = (state.merged_header_names.index('obs_value')
                      if 'obs_value' in state.merged_header_names else None)
    for row_key, (page_row, has_val) in parsed.rows_by_key.items():
        existing = state.merged_rows_by_key.get(row_key)
        aligned_row = cbs_series_validation._align_row_to_header(
            page_row, parsed.header_names, state.merged_header_names)
        if existing is None:
            state.merged_rows_by_key[row_key] = (aligned_row, has_val)
        elif has_val:
            prev_row, prev_has_val = existing
            prev_obs = cbs_series_validation._cell(prev_row, merged_obs_idx)
            new_obs = cbs_series_validation._cell(page_row, parsed.obs_val_idx)
            if prev_has_val and prev_obs != new_obs:
                logging.warning(
                    'Updating CBS Series row %s across retry attempts: %r -> %r',
                    row_key,
                    prev_obs,
                    new_obs,
                )
            state.merged_rows_by_key[row_key] = (aligned_row, True)

    if cbs_series_validation._sync_header(
            attempt_state.header,
            attempt_state.header_names,
            parsed.header_row,
            parsed.header_names,
            attempt_state.rows,
    ):
        attempt_state.headers_match = False
    for row_key, (page_row, has_val) in parsed.rows_by_key.items():
        aligned_attempt_row = cbs_series_validation._align_row_to_header(
            page_row, parsed.header_names, attempt_state.header_names)
        if row_key not in attempt_state.key_has_val:
            attempt_state.key_has_val[row_key] = has_val
            attempt_state.row_index_by_key[row_key] = len(attempt_state.rows)
            attempt_state.rows.append(aligned_attempt_row)
        elif has_val:
            attempt_state.had_key_upgrade = True
            attempt_state.key_has_val[row_key] = True
            attempt_state.rows[
                attempt_state.row_index_by_key[row_key]] = aligned_attempt_row
    for unkeyed_row in parsed.unkeyed_rows:
        attempt_state.rows.append(
            cbs_series_validation._align_row_to_header(
                unkeyed_row, parsed.header_names, attempt_state.header_names))


def _commit_page(
    parsed: cbs_series_validation._ParsedPage,
    content: bytes,
    state: _SeriesFetchState,
    attempt_state: _AttemptState,
    *,
    path_id: str,
    page: int,
    attempt: int,
) -> None:
    """Commits a validated page into attempt and cross-attempt state."""
    if parsed.page_last is not None:
        if attempt_state.last_page is None:
            attempt_state.last_page = parsed.page_last
        state.known_last_page = (max(state.known_last_page, parsed.page_last)
                                 if state.known_last_page is not None else
                                 parsed.page_last)
        state.min_required_pages = max(state.min_required_pages,
                                       state.known_last_page)
    else:
        attempt_state.committed_unbounded = True
    if parsed.page_total_items is not None:
        if attempt_state.total_items is None:
            attempt_state.total_items = parsed.page_total_items
        state.known_total_items = (
            max(state.known_total_items, parsed.page_total_items)
            if state.known_total_items is not None else parsed.page_total_items)
        if parsed.page_last == 1 and len(parsed.sids) < parsed.page_total_items:
            logging.warning(
                'CBS Series CSV returned %d unique series < page_total_items=%d '
                'on single-page response for id=%s (attempt %d)',
                len(parsed.sids),
                parsed.page_total_items,
                path_id,
                attempt,
            )

    attempt_state.sids.update(parsed.sids)
    state.unique_sids.update(parsed.sids)
    attempt_state.subannual_blank_sids.update(parsed.subannual_blank_sids)
    state.subannual_blank_sids.update(parsed.subannual_blank_sids)
    for sid, periods in parsed.explicit_annual.items():
        attempt_state.explicit_annual.setdefault(sid, set()).update(periods)
        state.explicit_annual_by_sid.setdefault(sid, set()).update(periods)
    for sid, periods in parsed.blank_annual.items():
        attempt_state.blank_annual.setdefault(sid, set()).update(periods)
        state.blank_annual_by_sid.setdefault(sid, set()).update(periods)

    _merge_page_rows(parsed, state, attempt_state)
    state.completed_pages.add(page)
    if page == 1:
        attempt_state.page_contents.append(content)
    else:
        raw_lines = content.splitlines(keepends=True)
        if len(raw_lines) > 1:
            attempt_state.page_contents.append(b''.join(raw_lines[1:]))


def _is_merged_pages_complete(
    state: _SeriesFetchState,) -> tuple[bool, int | None]:
    """Returns (merged_pages_complete, effective_page_target) from pagination latches."""
    target_last_page = max(state.known_last_page or 0, state.min_required_pages)
    if (state.known_last_page is not None and
            state.min_required_pages <= state.known_last_page):
        effective_target: int | None = state.known_last_page
    elif state.min_required_pages > 1:
        effective_target = state.min_required_pages
    else:
        effective_target = 1 if state.saw_unbounded_end else None

    if state.has_unclosed_unbounded_attempt:
        return False, effective_target
    all_pages_present = all(
        p in state.completed_pages for p in range(1, target_last_page + 1))
    if (state.known_last_page is not None and
            state.min_required_pages <= state.known_last_page):
        return all_pages_present, effective_target
    return state.saw_unbounded_end and all_pages_present, effective_target


def _try_finalize_attempt(
    attempt_state: _AttemptState,
    state: _SeriesFetchState,
    spec: cbs_series_validation._CompletenessSpec,
    *,
    enforce_total_items: bool,
    expected_min: int,
    dest_path: str,
) -> int | None:
    """Writes dest_path and returns byte count if attempt or merged state is complete."""
    if attempt_state.complete:
        state.has_unclosed_unbounded_attempt = False
    elif attempt_state.committed_unbounded:
        state.has_unclosed_unbounded_attempt = True

    state.effective_min_unique = (max(expected_min, state.known_total_items or
                                      0)
                                  if enforce_total_items else expected_min)
    attempt_report = cbs_series_validation._evaluate_completeness(
        spec,
        attempt_state.explicit_annual,
        attempt_state.blank_annual,
        attempt_state.subannual_blank_sids,
    )
    if (attempt_state.complete and
            len(attempt_state.sids) >= state.effective_min_unique and
            attempt_report.is_complete):
        if (len(attempt_state.page_contents) == 1 and
                not attempt_state.had_key_upgrade):
            raw_bytes = attempt_state.page_contents[0]
        elif attempt_state.headers_match and not attempt_state.had_key_upgrade:
            raw_bytes = b''.join(
                cbs_series_validation._strip_trailing_blank_lines(c)
                for c in attempt_state.page_contents)
        else:
            raw_bytes = cbs_series_validation._serialize_csv_rows(
                attempt_state.header, attempt_state.rows)
        cbs_http._write_bytes_atomically(dest_path, raw_bytes)
        return len(raw_bytes)

    state.merged_report = cbs_series_validation._evaluate_completeness(
        spec,
        state.explicit_annual_by_sid,
        state.blank_annual_by_sid,
        state.subannual_blank_sids,
    )
    merged_pages_complete, state.effective_page_target = (
        _is_merged_pages_complete(state))
    if (merged_pages_complete and
            len(state.unique_sids) >= state.effective_min_unique and
            state.merged_report.is_complete):
        raw_bytes = cbs_series_validation._serialize_csv_rows(
            state.merged_header,
            [row for row, _ in state.merged_rows_by_key.values()],
        )
        cbs_http._write_bytes_atomically(dest_path, raw_bytes)
        return len(raw_bytes)
    return None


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
    api_url: str = cbs_series_validation.CBS_SERIES_API_URL,
) -> int:
    """Downloads raw CSV data from apis.cbs.gov.il/series/data/path and writes it unmodified to dest_path."""
    sess = session or cbs_http._get_session()
    raw_dir = cbs_http._resolve_raw_responses_dir(raw_responses_dir,
                                                  dest_path=dest_path)
    safe_url = redaction.redact_url(api_url)
    safe_path_token = cbs_http._sanitize_filename_token(path_id)
    expected_min = (min_unique_series if min_unique_series is not None else
                    cbs_series_validation._CBS_SERIES_MIN_UNIQUE_IDS.get(
                        path_id, 1))
    req_annual_rows = (min_annual_rows if min_annual_rows is not None else
                       cbs_series_validation.CBS_SERIES_MIN_ANNUAL_ROWS.get(
                           path_id, {}))
    spec = cbs_series_validation._CompletenessSpec(
        req_annual_rows=req_annual_rows,
        req_earliest_years=(
            required_earliest_years if required_earliest_years is not None else
            cbs_series_validation.CBS_SERIES_REQUIRED_EARLIEST_YEARS.get(
                path_id, {})),
        req_allowed_gaps=(
            allowed_year_gaps if allowed_year_gaps is not None
            else cbs_series_validation.CBS_SERIES_ALLOWED_YEAR_GAPS.get(
                path_id, {})),
        req_parity_pairs=(
            paired_series_year_parity if paired_series_year_parity is not None
            else cbs_series_validation.CBS_SERIES_YEAR_PARITY_PAIRS.get(
                path_id, ())),
    )
    # Only hard-gate on page_total_items when no explicit consumed-series
    # requirements exist; otherwise gate on the required consumed series so
    # flaky or retired unused CBS series cannot fail a complete import.
    enforce_total_items = not req_annual_rows
    delay = (retry_delay if retry_delay is not None else
             (2.0 if session is None else 0.0))
    max_attempts = 6 if session is None else 3

    state = _SeriesFetchState(effective_min_unique=expected_min)
    last_err: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        cbs_http._clear_session_cookies(sess)
        attempt_state = _AttemptState()
        page = 1
        while page <= max_pages:
            params = {
                'id': path_id,
                'Page': page,
                'PageSize': page_size,
                'format': 'csv',
                'download': 'true',
                'lang': 'en',
            }
            safe_params = redaction.redact_http_params(params)
            raw_stem = (
                f'cbs_series_{safe_path_token}_attempt{attempt}_page{page}')
            response, raw_path, status_code, err = cbs_http._get_and_archive(
                sess,
                api_url,
                params=params,
                raw_dir=raw_dir,
                raw_stem=raw_stem,
                default_ext='csv',
                attempt=attempt,
                error_label='CBS Series CSV request failed',
            )
            if err is not None:
                last_err = err
                break
            content = response.content
            logging.info(
                'HTTP GET %s params=%s status=%s (%d bytes, raw=%s, attempt %d)',
                safe_url,
                safe_params,
                status_code,
                len(content),
                raw_path,
                attempt,
            )
            parsed, parse_err = cbs_series_validation._parse_series_page(
                content, page)
            if parsed is None:
                _log_page_parse_failure(
                    parse_err or 'no_series_rows',
                    path_id=path_id,
                    page=page,
                    attempt=attempt,
                    safe_url=safe_url,
                    safe_params=safe_params,
                    status_code=status_code,
                    raw_path=raw_path,
                )
                break
            if not _validate_page_guards(
                    parsed,
                    state,
                    attempt_state,
                    path_id=path_id,
                    page=page,
                    page_size=page_size,
                    enforce_total_items=enforce_total_items,
                    attempt=attempt,
            ):
                break
            _commit_page(
                parsed,
                content,
                state,
                attempt_state,
                path_id=path_id,
                page=page,
                attempt=attempt,
            )
            if parsed.page_last is not None:
                effective_last = max(parsed.page_last, state.known_last_page or
                                     parsed.page_last, state.min_required_pages)
                if page >= effective_last:
                    attempt_state.complete = True
                    break
                state.saw_unbounded_end = False
            elif len(parsed.sids) < page_size:
                attempt_state.complete = True
                state.saw_unbounded_end = True
                break
            else:
                state.saw_unbounded_end = False
                state.min_required_pages = max(state.min_required_pages,
                                               page + 1)
            page += 1
        else:
            logging.warning(
                'CBS Series CSV pagination exceeded max_pages=%d for id=%s (attempt %d)',
                max_pages,
                path_id,
                attempt,
            )

        byte_count = _try_finalize_attempt(
            attempt_state,
            state,
            spec,
            enforce_total_items=enforce_total_items,
            expected_min=expected_min,
            dest_path=dest_path,
        )
        if byte_count is not None:
            return byte_count

        report = state.merged_report
        assert report is not None
        logging.warning(
            'CBS Series CSV for id=%s returned %d/%d series '
            '(incomplete=%s, missing_earliest=%s, missing_contiguous=%s, '
            'parity_mismatches=%s, complete_pages=%s/%s) on attempt %d; retrying...',
            path_id,
            len(state.unique_sids),
            state.effective_min_unique,
            report.incomplete,
            report.missing_earliest,
            report.missing_contiguous,
            report.parity_mismatches,
            sorted(state.completed_pages),
            state.effective_page_target,
            attempt,
        )
        if attempt < max_attempts:
            cbs_http._sleep_backoff(delay, attempt)

    report = state.merged_report
    reason = (
        f'returned only {len(state.unique_sids)}/{state.effective_min_unique} series'
        if len(state.unique_sids) < state.effective_min_unique else
        f'incomplete ({len(state.unique_sids)}/{state.effective_min_unique} series)'
    )
    raise RuntimeError(
        f'CBS Series CSV for id={path_id} from {safe_url} {reason} '
        f'(incomplete={report.incomplete if report else {}}, '
        f'missing_earliest={report.missing_earliest if report else {}}, '
        f'missing_contiguous={report.missing_contiguous if report else {}}, '
        f'parity_mismatches={report.parity_mismatches if report else {}}, '
        f'complete_pages={sorted(state.completed_pages)}/{state.effective_page_target}, '
        f'raw_responses_dir={raw_dir}) '
        f'after {max_attempts} attempts') from last_err


def fetch_cbs_series_datasets_raw(
    output_dir: str,
    session: requests.Session | None = None,
    raw_responses_dir: str | None = None,
    *,
    fetch_fn: Callable[..., int] | None = None,
    api_url: str = cbs_series_validation.CBS_SERIES_API_URL,
) -> list[str]:
    """Downloads all 3 raw CBS Series API CSV datasets into output_dir."""
    raw_dir = cbs_http._resolve_raw_responses_dir(raw_responses_dir,
                                                  output_dir=output_dir)
    paths: list[str] = []
    for path_id, filename in cbs_series_validation.CBS_RAW_SERIES_FILES.items():
        dest_path = os.path.join(output_dir, filename)
        if fetch_fn is not None:
            byte_count = fetch_fn(
                path_id=path_id,
                dest_path=dest_path,
                session=session,
                raw_responses_dir=raw_dir,
            )
        else:
            byte_count = fetch_cbs_series_raw_csv(
                path_id=path_id,
                dest_path=dest_path,
                session=session,
                raw_responses_dir=raw_dir,
                api_url=api_url,
            )
        logging.info(
            'Downloaded raw CBS Series CSV id=%s (%d bytes) to %s',
            path_id,
            byte_count,
            dest_path,
        )
        paths.append(dest_path)
    return paths
