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
"""Downloads and merges MoSPI eSankhyiki National Accounts Statistics (NAS) data.

Queries the official unauthenticated MoSPI NAS JSON REST API
(https://api.mospi.gov.in/api/nas/getNasData) across annual national GDP (ic=5),
national sectoral GVA (ic=1), state-level GSDP (ic=23), and state-level GSDP
growth rate (ic=26), saves unmodified raw JSON responses to raw_source/, loads
the 9 unmodified legacy 2026-02-02 production CSVs staged in GCS (repairing the
GSDP_CONSTANT.csv Ladakh/Puducherry misattribution bug in memory and preserving
Assam, Haryana, Ladakh, and Nagaland omitted by ic=23/ic=26), merges live API
records on top, and atomically writes the 5 tidy input CSVs under input_files/
for stat_var_processor.py.
"""

from decimal import Decimal
from decimal import InvalidOperation
import io
import json
import os
import ssl
import sys
import tempfile
import time
from typing import Any

from absl import app
from absl import flags
from absl import logging
from google.api_core import exceptions as gcs_exceptions
from google.cloud import storage
import pandas as pd
import requests
from requests.adapters import HTTPAdapter

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPT_DIR, '..', '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from statvar_imports.india_mospi.india_national_accounts_statistics import baseline_merge

DEFAULT_API_URL = 'https://api.mospi.gov.in/api/nas/getNasData'
DEFAULT_GCS_BASELINE_DIR = 'gs://unresolved_mcf/india_mospi/economy/baseline'
DEFAULT_PLACES_CSV = baseline_merge.DEFAULT_PLACES_CSV
DEFAULT_RAW_SOURCE_DIR = os.path.join(_SCRIPT_DIR, 'raw_source')
DEFAULT_INPUT_DIR = os.path.join(_SCRIPT_DIR, 'input_files')

CRORE_SCALE = baseline_merge.CRORE_SCALE
LADAKH_DCID = baseline_merge.LADAKH_DCID
PUDUCHERRY_DCID = baseline_merge.PUDUCHERRY_DCID

_GCS_CLIENT: storage.Client | None = None

MAX_PAGE_SIZE = 200
BASE_YEAR_2011_12 = baseline_merge.BASE_YEAR_2011_12
FREQUENCY_ANNUAL = 1
FREQUENCY_ANNUAL_LABEL = 'Annual'
SERIES_CURRENT = baseline_merge.SERIES_CURRENT

INDICATOR_GVA = 1
INDICATOR_GDP = 5
INDICATOR_GSDP = 23
INDICATOR_GSDP_GROWTH = 26

GDP_COLUMNS = baseline_merge.GDP_COLUMNS
GDP_KEY_COLUMNS = ['base_year', 'series', 'year', 'revision']

GVA_COLUMNS = baseline_merge.GVA_COLUMNS
GVA_KEY_COLUMNS = ['base_year', 'series', 'year', 'revision', 'industry']

GSDP_COLUMNS = baseline_merge.GSDP_COLUMNS
GSDP_KEY_COLUMNS = ['base_year', 'series', 'year', 'state']

VALUE_COLUMNS = baseline_merge.VALUE_COLUMNS

# Revisions matching existing MeasurementMethodEnum values in production schema.
GDP_ALLOWED_REVISIONS = frozenset({
    'First Advance Estimates',
    'Second Revised Estimates',
})
GVA_STANDARD_REVISIONS = frozenset({
    'First Advance Estimates',
    'Second Advance Estimates',
    'Provisional Estimates',
    'Second Revised Estimates',
})
GVA_THIRD_REVISED_REVISION = 'Third Revised Estimates'

# Top-level GVA industries explicitly mapped in india_nas_gva_pvmap.csv.
GVA_ALLOWED_INDUSTRIES = frozenset({
    'Agriculture, Livestock, Forestry and Fishing',
    'Mining and Quarrying',
    'Manufacturing',
    'Electricity, Gas, Water Supply & Other Utility Services',
    'Construction',
    'Trade, Hotels, Transport, Communication & Services Related to Broadcasting',
    'Financial, Real Estate & Professional Services',
    'Public Administration, Defence & Other Services',
    'Trade, Repair, Hotels and Restaurants',
    'Transport, Storage, Communication & Services Related to Broadcasting',
    'Financial Services',
    'Real Estate, Ownership of Dwelling & Professional Services',
    'Public Administration and Defence',
    'Other Services',
    'Total Gross Value Added',
})
_GVA_INDUSTRY_CANONICAL_MAP: dict[str, str] = {
    name.lower(): name for name in GVA_ALLOWED_INDUSTRIES
}

_ALLOWED_CRORE_UNITS = frozenset({'₹ crore', 'rs. crore', 'crore'})
_ALLOWED_PERCENT_UNITS = frozenset({'%', 'percent', 'percentage'})
_NON_NUMERIC_PLACEHOLDERS = baseline_merge.NON_NUMERIC_PLACEHOLDERS
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

METHOD_TO_REVISION = baseline_merge.METHOD_TO_REVISION
HEADLINE_METHODS = baseline_merge.HEADLINE_METHODS

FLAGS = flags.FLAGS


def _define_flags() -> None:
    """Defines command-line flags for this download script."""
    flags.DEFINE_string(
        'nas_api_url',
        DEFAULT_API_URL,
        'MoSPI eSankhyiki NAS getNasData REST API endpoint.',
        allow_override=True,
    )
    flags.DEFINE_string(
        'nas_gcs_baseline_dir',
        DEFAULT_GCS_BASELINE_DIR,
        'GCS URI (or local directory) containing the 9 unmodified 20260202 legacy baseline CSVs.',
        allow_override=True,
    )
    flags.DEFINE_string(
        'nas_places_csv',
        DEFAULT_PLACES_CSV,
        'Path to india_nas_places.csv mapping place names to Wikidata DCIDs.',
        allow_override=True,
    )
    flags.DEFINE_string(
        'nas_raw_source_dir',
        DEFAULT_RAW_SOURCE_DIR,
        'Directory where unmodified raw API JSON payloads are written.',
        allow_override=True,
    )
    flags.DEFINE_string(
        'nas_input_dir',
        DEFAULT_INPUT_DIR,
        'Destination directory for merged tidy input CSVs.',
        allow_override=True,
    )
    flags.DEFINE_integer(
        'nas_page_size',
        MAX_PAGE_SIZE,
        'Records per API page (MoSPI enforces <= 200).',
        allow_override=True,
    )
    flags.DEFINE_integer(
        'nas_timeout_seconds',
        30,
        'Per-request HTTP timeout in seconds.',
        allow_override=True,
    )
    flags.DEFINE_integer(
        'nas_max_retries',
        3,
        'Maximum retry attempts for transient HTTP/network errors.',
        allow_override=True,
    )
    flags.DEFINE_float(
        'nas_retry_delay_seconds',
        5.0,
        'Initial backoff delay in seconds between retries.',
        allow_override=True,
    )
    flags.DEFINE_float(
        'nas_retry_backoff',
        2.0,
        'Exponential backoff multiplier between retry attempts.',
        allow_override=True,
    )
    flags.DEFINE_bool(
        'nas_skip_live_api',
        False,
        'If true, skip live MoSPI API calls and write staged baselines only.',
        allow_override=True,
    )
    flags.DEFINE_bool(
        'nas_skip_baseline',
        False,
        'If true, skip loading GCS baselines (local debugging only; drops '
        'states omitted by ic=23/ic=26 such as Assam, Haryana, Ladakh, Nagaland).',
        allow_override=True,
    )


class _LegacyTLSAdapter(HTTPAdapter):
    """HTTPS adapter enabling OpenSSL OP_LEGACY_SERVER_CONNECT for api.mospi.gov.in.

    Keeps full certificate and hostname verification enabled while allowing
    legacy TLS renegotiation required by MoSPI's upstream TLS terminator.
    """

    @staticmethod
    def _build_ssl_context() -> ssl.SSLContext:
        ctx = ssl.create_default_context()
        ctx.options |= getattr(ssl, 'OP_LEGACY_SERVER_CONNECT', 0x4)
        return ctx

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> Any:
        kwargs['ssl_context'] = self._build_ssl_context()
        return super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, *args: Any, **kwargs: Any) -> Any:
        kwargs['ssl_context'] = self._build_ssl_context()
        return super().proxy_manager_for(*args, **kwargs)


def create_session() -> requests.Session:
    """Creates a requests.Session configured for MoSPI eSankhyiki HTTPS calls."""
    session = requests.Session()
    session.mount('https://', _LegacyTLSAdapter())
    return session


_clean_str = baseline_merge.clean_str
_clean_optional_str = baseline_merge.clean_optional_str
_clean_numeric_str = baseline_merge.clean_numeric_str


def _fetch_page(
    session: requests.Session,
    api_url: str,
    params: dict[str, Any],
    timeout_seconds: int = 30,
    max_retries: int = 3,
    retry_delay_seconds: float = 5.0,
    retry_backoff: float = 2.0,
) -> dict[str, Any]:
    """Fetches one JSON page from MoSPI NAS API with bounded retries."""
    delay = retry_delay_seconds
    for attempt in range(1, max_retries + 1):
        logging.info('GET %s params=%s (attempt %d/%d)', api_url, params,
                     attempt, max_retries)
        try:
            response = session.get(api_url,
                                   params=params,
                                   timeout=timeout_seconds)
            logging.info('GET %s params=%s -> HTTP %d', api_url, params,
                         response.status_code)
            if response.status_code in _RETRYABLE_STATUS_CODES:
                raise requests.HTTPError(
                    f'Retryable HTTP {response.status_code} from {api_url} '
                    f'params={params}',
                    response=response,
                )
            response.raise_for_status()
            try:
                payload = response.json()
            except ValueError as exc:
                raise RuntimeError(
                    f'Non-JSON response (possible soft 404/error page) from '
                    f'{api_url} params={params}: {response.text[:200]!r}'
                ) from exc
            if not isinstance(payload, dict):
                raise ValueError(
                    f'Expected JSON object from {api_url} params={params}, '
                    f'got {type(payload).__name__}')
            if payload.get('statusCode') is False:
                raise RuntimeError(
                    f'MoSPI NAS API returned statusCode=False for {api_url} '
                    f"params={params}: {payload.get('msg')}")
            return payload
        except (requests.Timeout, requests.ConnectionError) as exc:
            if attempt >= max_retries:
                raise RuntimeError(
                    f'Exhausted {max_retries} attempts fetching {api_url} '
                    f'params={params}') from exc
            logging.warning(
                'Transient network error on GET %s params=%s (%s); '
                'retrying in %.1fs', api_url, params, exc, delay)
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status not in _RETRYABLE_STATUS_CODES or attempt >= max_retries:
                raise
            logging.warning(
                'Transient HTTP %s on GET %s params=%s; retrying in %.1fs',
                status, api_url, params, delay)
        time.sleep(delay)
        delay *= retry_backoff
    raise RuntimeError(f'Unreachable retry state for {api_url} params={params}')


def fetch_paginated_indicator(
    session: requests.Session,
    api_url: str,
    query_params: dict[str, Any],
    page_size: int = MAX_PAGE_SIZE,
    timeout_seconds: int = 30,
    max_retries: int = 3,
    retry_delay_seconds: float = 5.0,
    retry_backoff: float = 2.0,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetches all pages for one MoSPI NAS indicator query.

    Returns:
        Tuple of (all_records, raw_page_payloads).
    """
    if page_size <= 0 or page_size > MAX_PAGE_SIZE:
        raise ValueError(
            f'page_size must be in 1..{MAX_PAGE_SIZE}, got {page_size}')

    all_records: list[dict[str, Any]] = []
    raw_pages: list[dict[str, Any]] = []
    page = 1
    total_pages = 1
    expected_total_records: int | None = None

    while page <= total_pages:
        params = dict(query_params)
        params.update({
            'Format': 'JSON',
            'limit': page_size,
            'page': page,
        })
        payload = _fetch_page(
            session=session,
            api_url=api_url,
            params=params,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            retry_delay_seconds=retry_delay_seconds,
            retry_backoff=retry_backoff,
        )
        raw_pages.append(payload)

        records = payload.get('data')
        meta = payload.get('meta_data')
        if not isinstance(records, list) or not isinstance(meta, dict):
            raise RuntimeError(
                f'Malformed MoSPI NAS payload for {query_params} page {page}: '
                'missing data or meta_data')

        raw_page = meta.get('page')
        try:
            returned_page = int(raw_page)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(
                f'Malformed MoSPI NAS meta_data.page ({raw_page!r}) for '
                f'{query_params} on requested page {page}') from exc
        if returned_page != page:
            raise RuntimeError(
                f'MoSPI NAS API returned page {returned_page} when page '
                f'{page} was requested for {query_params}')

        if expected_total_records is None:
            expected_total_records = int(meta.get('totalRecords', 0))
            total_pages = int(meta.get('totalPages', 0))
            if expected_total_records <= 0 or total_pages <= 0:
                raise RuntimeError(
                    f'MoSPI NAS API returned zero records for {query_params}: '
                    f'meta_data={meta}')
            logging.info(
                'MoSPI NAS API query=%s reported totalRecords=%d across %d pages',
                query_params, expected_total_records, total_pages)

        if not records:
            raise RuntimeError(
                f'MoSPI NAS API returned empty data list for {query_params} '
                f'on page {page}/{total_pages}')

        all_records.extend(records)
        page += 1

    if expected_total_records is not None and len(
            all_records) != expected_total_records:
        raise RuntimeError(
            f'Fetched record count ({len(all_records)}) does not match '
            f'meta_data.totalRecords ({expected_total_records}) for '
            f'query={query_params}')

    logging.info('Fetched %d records across %d pages for query=%s',
                 len(all_records), len(raw_pages), query_params)
    return all_records, raw_pages


def _require_fields(item: dict[str, Any], required: tuple[str, ...],
                    context: str) -> None:
    missing = [col for col in required if col not in item]
    if missing:
        raise RuntimeError(
            f'MoSPI NAS {context} record missing required fields {missing}: '
            f'{item}')


def _validate_record_metadata(
    item: dict[str, Any],
    context: str,
    expect_crore_unit: bool,
) -> None:
    """Validates series, frequency, quarter, and unit before scaling/emission."""
    series = _clean_str(item.get('series'))
    if series != SERIES_CURRENT:
        raise ValueError(f'Unexpected MoSPI {context} series {series!r}; '
                         f'expected {SERIES_CURRENT!r}: {item}')
    frequency = _clean_str(item.get('frequency'))
    if frequency.lower() != FREQUENCY_ANNUAL_LABEL.lower():
        raise ValueError(f'Unexpected MoSPI {context} frequency {frequency!r}; '
                         f'expected {FREQUENCY_ANNUAL_LABEL!r}: {item}')
    quarter = _clean_optional_str(item.get('quarter'))
    if quarter:
        raise ValueError(
            f'Unexpected non-empty quarter {quarter!r} in annual MoSPI '
            f'{context} record: {item}')
    unit = _clean_str(item.get('unit'))
    if expect_crore_unit:
        allowed_units, expected_desc = _ALLOWED_CRORE_UNITS, 'Crore'
    else:
        allowed_units, expected_desc = _ALLOWED_PERCENT_UNITS, 'Percent'
    if unit.lower() not in allowed_units:
        raise ValueError(
            f'Unexpected MoSPI {context} unit {unit!r}; '
            f'expected {expected_desc} ({sorted(allowed_units)}): {item}')


def normalize_gdp_records(records: list[dict[str, Any]]) -> pd.DataFrame:
    """Filters and normalizes annual national GDP records (ic=5) to raw INR."""
    required = ('base_year', 'series', 'year', 'indicator', 'frequency',
                'revision', 'current_price', 'constant_price', 'unit')
    rows: list[dict[str, str]] = []
    for item in records:
        _require_fields(item, required, 'GDP')
        if _clean_str(item.get('base_year')) != BASE_YEAR_2011_12:
            continue
        revision = _clean_str(item.get('revision'))
        if revision not in GDP_ALLOWED_REVISIONS:
            continue
        cur_raw = _clean_numeric_str(item.get('current_price'))
        const_raw = _clean_numeric_str(item.get('constant_price'))
        if not cur_raw and not const_raw:
            continue
        _validate_record_metadata(item, 'GDP', expect_crore_unit=True)
        cur = crore_to_inr_str(cur_raw)
        const = crore_to_inr_str(const_raw)
        rows.append({
            'base_year': _clean_str(item.get('base_year')),
            'series': _clean_str(item.get('series')),
            'year': _clean_str(item.get('year')),
            'indicator': _clean_str(item.get('indicator')),
            'frequency': _clean_str(item.get('frequency')),
            'revision': revision,
            'current_price': cur,
            'constant_price': const,
            'unit': 'INR',
        })
    return pd.DataFrame(rows, columns=GDP_COLUMNS, dtype=str)


def normalize_gva_records(
    records: list[dict[str, Any]],) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Filters and splits annual GVA records (ic=1) into standard & ThirdRevised (raw INR).

    Explicitly excludes sub-industry rows (subindustry != null) and
    institutional-sector breakdown rows (institutional_sector != null) to avoid
    duplicate observations against top-level industry rows, and rejects any
    unmapped top-level industry so it can never silently emit onto Total GVA.
    """
    required = ('base_year', 'series', 'year', 'indicator', 'frequency',
                'revision', 'industry', 'current_price', 'constant_price',
                'unit')
    standard_rows: list[dict[str, str]] = []
    third_revised_rows: list[dict[str, str]] = []

    for item in records:
        _require_fields(item, required, 'GVA')
        if _clean_str(item.get('base_year')) != BASE_YEAR_2011_12:
            continue
        industry = _clean_optional_str(item.get('industry'))
        subindustry = _clean_optional_str(item.get('subindustry'))
        institutional_sector = _clean_optional_str(
            item.get('institutional_sector'))
        if not industry or subindustry or institutional_sector:
            continue

        revision = _clean_str(item.get('revision'))
        if (revision not in GVA_STANDARD_REVISIONS and
                revision != GVA_THIRD_REVISED_REVISION):
            continue

        canonical_industry = _GVA_INDUSTRY_CANONICAL_MAP.get(industry.lower())
        if canonical_industry is None:
            raise ValueError(
                f'Unmapped MoSPI GVA industry {industry!r} '
                f'(year={item.get("year")!r}, revision={revision!r}); '
                'update india_nas_gva_pvmap.csv and GVA_ALLOWED_INDUSTRIES')

        cur_raw = _clean_numeric_str(item.get('current_price'))
        const_raw = _clean_numeric_str(item.get('constant_price'))
        if not cur_raw and not const_raw:
            continue
        _validate_record_metadata(item, 'GVA', expect_crore_unit=True)
        cur = crore_to_inr_str(cur_raw)
        const = crore_to_inr_str(const_raw)

        row = {
            'base_year': _clean_str(item.get('base_year')),
            'series': _clean_str(item.get('series')),
            'year': _clean_str(item.get('year')),
            'indicator': _clean_str(item.get('indicator')),
            'frequency': _clean_str(item.get('frequency')),
            'revision': revision,
            'industry': canonical_industry,
            'current_price': cur,
            'constant_price': const,
            'unit': 'INR',
        }
        if revision in GVA_STANDARD_REVISIONS:
            standard_rows.append(row)
        else:
            third_revised_rows.append(row)

    return (
        pd.DataFrame(standard_rows, columns=GVA_COLUMNS, dtype=str),
        pd.DataFrame(third_revised_rows, columns=GVA_COLUMNS, dtype=str),
    )


def normalize_gsdp_records(
    records: list[dict[str, Any]],
    context: str,
    place_name_map: dict[str, str] | None = None,
    scale_crore_to_inr: bool | None = None,
) -> pd.DataFrame:
    """Normalizes state-level GSDP (ic=23, raw INR) or GSDP Growth Rate (ic=26, %)."""
    required = ('base_year', 'series', 'year', 'indicator', 'frequency',
                'state', 'current_price', 'constant_price', 'unit')
    if scale_crore_to_inr is None:
        scale_crore_to_inr = (context == 'GSDP')
    lowercase_map = ({
        k.lower(): v for k, v in place_name_map.items()
    } if place_name_map else {})
    rows: list[dict[str, str]] = []
    for item in records:
        _require_fields(item, required, context)
        if _clean_str(item.get('base_year')) != BASE_YEAR_2011_12:
            continue
        state = _clean_str(item.get('state'))
        if not state:
            continue
        if lowercase_map:
            canonical_state = lowercase_map.get(state.lower())
            if canonical_state is None:
                raise ValueError(
                    f'Unmapped MoSPI {context} state name {state!r}; '
                    'add its verified Wikidata DCID to india_nas_places.csv')
            state = canonical_state
        cur_raw = _clean_numeric_str(item.get('current_price'))
        const_raw = _clean_numeric_str(item.get('constant_price'))
        if not cur_raw and not const_raw:
            continue
        _validate_record_metadata(item,
                                  context,
                                  expect_crore_unit=scale_crore_to_inr)
        if scale_crore_to_inr:
            cur = crore_to_inr_str(cur_raw)
            const = crore_to_inr_str(const_raw)
        else:
            cur = cur_raw
            const = const_raw
        indicator = _clean_str(item.get('indicator'))
        if scale_crore_to_inr and indicator.lower() == 'gsdp':
            indicator = 'Gross State Domestic Product'
        rows.append({
            'base_year': _clean_str(item.get('base_year')),
            'series': _clean_str(item.get('series')),
            'year': _clean_str(item.get('year')),
            'indicator': indicator,
            'frequency': _clean_str(item.get('frequency')),
            'state': state,
            'current_price': cur,
            'constant_price': const,
            'unit': 'INR' if scale_crore_to_inr else '%',
        })
    return pd.DataFrame(rows, columns=GSDP_COLUMNS, dtype=str)


def crore_to_inr_str(value_str: str) -> str:
    """Scales a ₹ Crore string by 1e7 to exact INR without IEEE-754 float drift."""
    text = value_str.strip()
    if not text:
        return ''
    try:
        inr = Decimal(text) * CRORE_SCALE
    except InvalidOperation as exc:
        raise ValueError(f'Invalid numeric Crore value: {value_str!r}') from exc
    if inr == 0:
        return '0'
    normalized = format(inr.normalize(), 'f')
    if '.' in normalized:
        normalized = normalized.rstrip('0').rstrip('.')
    return normalized


def _get_gcs_client() -> storage.Client:
    """Lazily initializes a shared GCS client."""
    global _GCS_CLIENT
    if _GCS_CLIENT is None:
        _GCS_CLIENT = storage.Client()
    return _GCS_CLIENT


def _read_csv_if_exists(path: str) -> pd.DataFrame | None:
    """Reads a CSV from GCS (object-level read) or local disk; returns None if absent."""
    if path.startswith('gs://'):
        bucket_name, blob_name = path[5:].split('/', 1)
        client = _get_gcs_client()
        blob = client.bucket(bucket_name).blob(blob_name)
        try:
            raw_bytes = blob.download_as_bytes()
        except gcs_exceptions.NotFound:
            return None
        return pd.read_csv(io.BytesIO(raw_bytes),
                           dtype=str,
                           keep_default_na=False)
    if not os.path.exists(path):
        return None
    return pd.read_csv(path, dtype=str, keep_default_na=False)


# Re-exported legacy baseline & merge helpers (defined in baseline_merge.py).
end_year_to_fiscal_year = baseline_merge.end_year_to_fiscal_year
load_dcid_to_place_name = baseline_merge.load_dcid_to_place_name
load_place_name_canonicalizer = baseline_merge.load_place_name_canonicalizer
convert_gdp_prod_dfs = baseline_merge.convert_gdp_prod_dfs
convert_gva_prod_dfs = baseline_merge.convert_gva_prod_dfs
repair_gsdp_constant_ladakh_bug = baseline_merge.repair_gsdp_constant_ladakh_bug
convert_gsdp_prod_dfs = baseline_merge.convert_gsdp_prod_dfs
merge_records = baseline_merge.merge_records


def load_legacy_baselines(
    baseline_dir: str,
    places_csv: str = DEFAULT_PLACES_CSV,
) -> dict[str, pd.DataFrame]:
    """Loads the 9 unmodified 20260202 legacy CSVs from GCS or local disk."""
    return baseline_merge.load_legacy_baselines(
        baseline_dir,
        places_csv=places_csv,
        read_csv_fn=_read_csv_if_exists,
    )


def write_text_atomically(content: str,
                          output_file: str,
                          prefix: str = '.nas_tmp_',
                          suffix: str = '') -> None:
    """Writes UTF-8 text content atomically via temp file + os.replace."""
    output_dir = os.path.dirname(os.path.abspath(output_file))
    os.makedirs(output_dir, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w',
                                         encoding='utf-8',
                                         newline='',
                                         dir=output_dir,
                                         prefix=prefix,
                                         suffix=suffix,
                                         delete=False) as tmp_file:
            tmp_path = tmp_file.name
            tmp_file.write(content)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, output_file)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def write_csv_atomically(df: pd.DataFrame, output_file: str) -> None:
    """Writes DataFrame to output_file atomically via temp file + os.replace."""
    write_text_atomically(
        df.to_csv(index=False),
        output_file,
        prefix='.nas_csv_tmp_',
        suffix='.csv',
    )
    logging.info('Wrote %d merged rows atomically to %s', len(df), output_file)


def _save_raw_json(raw_source_dir: str, filename: str, api_url: str,
                   query_params: dict[str, Any],
                   raw_pages: list[dict[str, Any]]) -> None:
    """Persists unmodified API JSON page responses for audit and attribution."""
    envelope = {
        'endpoint': api_url,
        'query_params': query_params,
        'pages': raw_pages,
    }
    output_file = os.path.join(raw_source_dir, filename)
    write_text_atomically(
        json.dumps(envelope, ensure_ascii=False, indent=2),
        output_file,
        prefix='.nas_raw_tmp_',
    )
    logging.info('Saved raw API JSON (%d pages) to %s', len(raw_pages),
                 output_file)


def run_download(
    api_url: str = DEFAULT_API_URL,
    gcs_baseline_dir: str = DEFAULT_GCS_BASELINE_DIR,
    places_csv: str = DEFAULT_PLACES_CSV,
    raw_source_dir: str = DEFAULT_RAW_SOURCE_DIR,
    input_dir: str = DEFAULT_INPUT_DIR,
    page_size: int = MAX_PAGE_SIZE,
    timeout_seconds: int = 30,
    max_retries: int = 3,
    retry_delay_seconds: float = 5.0,
    retry_backoff: float = 2.0,
    skip_live_api: bool = False,
    skip_baseline: bool = False,
) -> dict[str, pd.DataFrame]:
    """Executes legacy baseline load, live MoSPI NAS API fetch, merge, and atomic writes."""
    if skip_live_api and skip_baseline:
        raise ValueError(
            'Cannot skip both live API and baseline; at least one source is required.'
        )

    stream_specs: list[tuple[str, list[str], list[str]]] = [
        ('india_nas_gdp.csv', GDP_COLUMNS, GDP_KEY_COLUMNS),
        ('india_nas_gva.csv', GVA_COLUMNS, GVA_KEY_COLUMNS),
        ('india_nas_gva_third_revised.csv', GVA_COLUMNS, GVA_KEY_COLUMNS),
        ('india_nas_gsdp.csv', GSDP_COLUMNS, GSDP_KEY_COLUMNS),
        ('india_nas_gsdp_growth.csv', GSDP_COLUMNS, GSDP_KEY_COLUMNS),
    ]

    if skip_baseline:
        baselines: dict[str, pd.DataFrame | None] = {
            filename: None for filename, _, _ in stream_specs
        }
    else:
        baselines = dict(load_legacy_baselines(gcs_baseline_dir, places_csv))

    live_dfs: dict[str, pd.DataFrame | None] = {
        filename: None for filename, _, _ in stream_specs
    }

    if not skip_live_api:
        place_name_map = load_place_name_canonicalizer(places_csv)
        with create_session() as session:
            gdp_query = {
                'series': SERIES_CURRENT,
                'base_year': BASE_YEAR_2011_12,
                'frequency_code': FREQUENCY_ANNUAL,
                'indicator_code': INDICATOR_GDP,
            }
            gdp_records, gdp_pages = fetch_paginated_indicator(
                session=session,
                api_url=api_url,
                query_params=gdp_query,
                page_size=page_size,
                timeout_seconds=timeout_seconds,
                max_retries=max_retries,
                retry_delay_seconds=retry_delay_seconds,
                retry_backoff=retry_backoff,
            )
            _save_raw_json(raw_source_dir, 'nas_gdp_2011_12.json', api_url,
                           gdp_query, gdp_pages)
            live_dfs['india_nas_gdp.csv'] = normalize_gdp_records(gdp_records)

            gva_query = {
                'series': SERIES_CURRENT,
                'base_year': BASE_YEAR_2011_12,
                'frequency_code': FREQUENCY_ANNUAL,
                'indicator_code': INDICATOR_GVA,
            }
            gva_records, gva_pages = fetch_paginated_indicator(
                session=session,
                api_url=api_url,
                query_params=gva_query,
                page_size=page_size,
                timeout_seconds=timeout_seconds,
                max_retries=max_retries,
                retry_delay_seconds=retry_delay_seconds,
                retry_backoff=retry_backoff,
            )
            _save_raw_json(raw_source_dir, 'nas_gva_2011_12.json', api_url,
                           gva_query, gva_pages)
            gva_std_df, gva_third_df = normalize_gva_records(gva_records)
            live_dfs['india_nas_gva.csv'] = gva_std_df
            live_dfs['india_nas_gva_third_revised.csv'] = gva_third_df

            gsdp_query = {
                'series': SERIES_CURRENT,
                'base_year': BASE_YEAR_2011_12,
                'frequency_code': FREQUENCY_ANNUAL,
                'indicator_code': INDICATOR_GSDP,
            }
            gsdp_records, gsdp_pages = fetch_paginated_indicator(
                session=session,
                api_url=api_url,
                query_params=gsdp_query,
                page_size=page_size,
                timeout_seconds=timeout_seconds,
                max_retries=max_retries,
                retry_delay_seconds=retry_delay_seconds,
                retry_backoff=retry_backoff,
            )
            _save_raw_json(raw_source_dir, 'nas_gsdp_2011_12.json', api_url,
                           gsdp_query, gsdp_pages)
            live_dfs['india_nas_gsdp.csv'] = normalize_gsdp_records(
                gsdp_records,
                'GSDP',
                place_name_map=place_name_map,
                scale_crore_to_inr=True,
            )

            gsdp_growth_query = {
                'series': SERIES_CURRENT,
                'base_year': BASE_YEAR_2011_12,
                'frequency_code': FREQUENCY_ANNUAL,
                'indicator_code': INDICATOR_GSDP_GROWTH,
            }
            gsdp_growth_records, gsdp_growth_pages = fetch_paginated_indicator(
                session=session,
                api_url=api_url,
                query_params=gsdp_growth_query,
                page_size=page_size,
                timeout_seconds=timeout_seconds,
                max_retries=max_retries,
                retry_delay_seconds=retry_delay_seconds,
                retry_backoff=retry_backoff,
            )
            _save_raw_json(raw_source_dir, 'nas_gsdp_growth_2011_12.json',
                           api_url, gsdp_growth_query, gsdp_growth_pages)
            live_dfs['india_nas_gsdp_growth.csv'] = normalize_gsdp_records(
                gsdp_growth_records,
                'GSDP Growth Rate',
                place_name_map=place_name_map,
                scale_crore_to_inr=False,
            )

    results: dict[str, pd.DataFrame] = {}
    for filename, cols, key_cols in stream_specs:
        merged = merge_records(
            baseline_df=baselines[filename],
            live_df=live_dfs[filename],
            columns=cols,
            key_columns=key_cols,
        )
        if merged.empty:
            raise RuntimeError(
                f'Merged output for {filename} is empty after baseline/API merge.'
            )
        write_csv_atomically(merged, os.path.join(input_dir, filename))
        results[filename] = merged

    return results


def main(argv: list[str]) -> None:
    if len(argv) > 1:
        raise app.UsageError(f'Unexpected positional arguments: {argv[1:]}')
    run_download(
        api_url=FLAGS.nas_api_url,
        gcs_baseline_dir=FLAGS.nas_gcs_baseline_dir,
        places_csv=FLAGS.nas_places_csv,
        raw_source_dir=FLAGS.nas_raw_source_dir,
        input_dir=FLAGS.nas_input_dir,
        page_size=FLAGS.nas_page_size,
        timeout_seconds=FLAGS.nas_timeout_seconds,
        max_retries=FLAGS.nas_max_retries,
        retry_delay_seconds=FLAGS.nas_retry_delay_seconds,
        retry_backoff=FLAGS.nas_retry_backoff,
        skip_live_api=FLAGS.nas_skip_live_api,
        skip_baseline=FLAGS.nas_skip_baseline,
    )


if __name__ == '__main__':
    _define_flags()
    app.run(main)
