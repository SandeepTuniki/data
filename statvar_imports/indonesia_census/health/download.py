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
"""Downloads Indonesia Census — 2. Health datasets from BPS WebAPI.

Covers the four Health sub-domains:
  1. Mortality (Life Expectancy by Regency/City & Gender, Infant Mortality Rate)
  2. Disease (Disease Cases by Type, Malaria Incidence, Tuberculosis Incidence,
     AIDS Cases & Deaths, Health Complaints)
  3. Risk Factors (Smoked Tobacco, Obesity by Urban/Rural, Obesity by Gender,
     Contraception Method)
  4. Utilization (Hospitals & Public Health Centers, Outpatient Treatment by
     Gender & Facility Type, Unmet Need of Health Services)

Uses the common Data Commons download utility (util/download_util.py) to query
the BPS WebAPI (https://webapi.bps.go.id/v1/api), archives raw JSON responses in
raw_files/, and serializes normalized CSV files into input_files/.
"""

import html
import json
import logging as std_logging
import os
import re
import sys
from typing import Any

from absl import app
from absl import flags
from absl import logging

_CODEDIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_CODEDIR, '../../..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)
_UTIL_DIR = os.path.join(_REPO_ROOT, 'util')
if _UTIL_DIR not in sys.path:
    sys.path.insert(1, _UTIL_DIR)

import download_util  # pylint: disable=wrong-import-position
import gcs_file  # pylint: disable=wrong-import-position

from statvar_imports.indonesia_census.health import table_formatters  # pylint: disable=wrong-import-position
from statvar_imports.indonesia_census.health.table_formatters import _CANONICAL_PLACE_ALIASES as _CANONICAL_PLACE_ALIASES  # pylint: disable=wrong-import-position
from statvar_imports.indonesia_census.health.table_formatters import _HTMLTableGridParser as _HTMLTableGridParser  # pylint: disable=wrong-import-position
from statvar_imports.indonesia_census.health.table_formatters import _write_csv_rows as _write_csv_rows  # pylint: disable=wrong-import-position
from statvar_imports.indonesia_census.health.table_formatters import clean_label as clean_label  # pylint: disable=wrong-import-position
from statvar_imports.indonesia_census.health.table_formatters import format_year_header as format_year_header  # pylint: disable=wrong-import-position
from statvar_imports.indonesia_census.health.table_formatters import normalize_numeric_cell as normalize_numeric_cell  # pylint: disable=wrong-import-position
from statvar_imports.indonesia_census.health.table_formatters import normalize_place_name as normalize_place_name  # pylint: disable=wrong-import-position
from statvar_imports.indonesia_census.health.table_formatters import process_aids_static_table as process_aids_static_table  # pylint: disable=wrong-import-position
from statvar_imports.indonesia_census.health.table_formatters import process_health_complaint_static_table as process_health_complaint_static_table  # pylint: disable=wrong-import-position
from statvar_imports.indonesia_census.health.table_formatters import process_outpatient_static_table as process_outpatient_static_table  # pylint: disable=wrong-import-position
from statvar_imports.indonesia_census.health.table_formatters import write_multi_turvar_csv as write_multi_turvar_csv  # pylint: disable=wrong-import-position
from statvar_imports.indonesia_census.health.table_formatters import write_single_turvar_csv as write_single_turvar_csv  # pylint: disable=wrong-import-position

DEFAULT_API_KEY_GCS_PATH = 'gs://unresolved_mcf/country/indonesia/config.json'

FLAGS = flags.FLAGS


def _define_flags() -> None:
    """Defines command-line flags for this script."""
    flags.DEFINE_string(
        'output_dir',
        os.path.join(_CODEDIR, 'input_files'),
        'Output directory for downloaded CSV files.',
    )
    flags.DEFINE_string(
        'raw_output_dir',
        '',
        'Directory path to save raw BPS WebAPI JSON responses '
        '(defaults to <parent of output_dir>/raw_files).',
    )
    flags.DEFINE_string(
        'domain',
        '0000',
        'BPS domain code (0000 for national/provincial).',
    )
    flags.DEFINE_string(
        'api_key',
        os.environ.get('BPS_API_KEY', ''),
        'BPS WebAPI key. Can also be provided via BPS_API_KEY env variable '
        'or --api_key_gcs_path.',
    )
    flags.DEFINE_string(
        'api_key_gcs_path',
        DEFAULT_API_KEY_GCS_PATH,
        'GCS or local JSON path containing {"bps_api_key": "..."} (or '
        '{"api_key": "..."}) used when --api_key / BPS_API_KEY is not set.',
    )
    flags.DEFINE_list(
        'datasets',
        None,
        'Optional comma-separated list of dataset keys to download. '
        'Defaults to downloading all Health datasets.',
    )


BPS_API_BASE = 'https://webapi.bps.go.id/v1/api'
MAX_YEARS_PER_REQUEST = 3

# Dynamic table configurations (BPS model/data endpoint) across the 4 Health
# sub-domains: Mortality, Disease, Risk Factors, and Utilization.
DYNAMIC_DATASETS = {
    # --- 1. Mortality ---
    'life_expectancy': {
        'category': 'mortality',
        'var_id': '455',
        'lang': 'eng',
        'filename': 'life_expectancy_by_regency_city_and_gender.csv',
        'title': 'Life Expectancy Rate By Regency/City and Gender (Year)',
        'place_col': 'Province',
        'multi_turvar': True,
        'include_title_row': False,
        'place_val_overrides': {
            '7502': 'Kab. Gorontalo',
        },
        'place_label_overrides': {
            'D I YOGYAKARTA': 'DI YOGYAKARTA',
        },
    },
    'infant_mortality_rate': {
        'category': 'mortality',
        'var_id': '1584',
        'lang': 'eng',
        'filename': 'infant_mortality_rate_by_province.csv',
        'title': 'Infant Mortality Rate (IMR) Per 1000 Live Births by Province',
        'place_col': 'Province',
        'multi_turvar': False,
        'title_col_offset': 0,
    },
    # --- 2. Disease ---
    'disease_cases': {
        'category': 'disease',
        'var_id': '42',
        'lang': 'eng',
        'filename': 'disease_cases_by_province.csv',
        'title': None,
        'place_col': 'Provinsi',
        'multi_turvar': True,
        'include_title_row': False,
    },
    'malaria_incidence': {
        'category': 'disease',
        'var_id': '1393',
        'lang': 'eng',
        'filename': 'malaria_incidence_per_1000_population.csv',
        'title': 'Malaria Incidence per 1,000 population',
        'place_col': 'Province',
        'multi_turvar': False,
        'title_col_offset': 0,
    },
    'tuberculosis_incidence': {
        'category': 'disease',
        'var_id': '1763',
        'lang': 'eng',
        'filename': 'tuberculosis_incidence_per_100000_population.csv',
        'title': 'Tuberculosis Incidence per 100,000 population',
        'place_col': 'Province',
        'multi_turvar': False,
        'title_col_offset': 0,
        'place_label_overrides': {
            'Incident': 'INDONESIA'
        },
    },
    # --- 3. Risk Factors ---
    'smoked_tobacco': {
        'category': 'risk_factors',
        'var_id': '1435',
        'lang': 'eng',
        'filename': 'smoked_tobacco_by_province.csv',
        'title': ('Percentage of Population Aged 15 Years and Older Who Smoked '
                  'Tobacco by Province (Percent)'),
        'place_col': 'Province',
        'multi_turvar': False,
        'title_col_offset': 1,
    },
    'obesity_by_urban_rural': {
        'category': 'risk_factors',
        'var_id': '1481',
        'lang': 'eng',
        'filename': 'obesity_prevalence_by_urban_rural.csv',
        'title':
            ('Prevalence of Obesity Among Population Aged 18 Years and Older'),
        'place_col': 'Classification',
        'multi_turvar': False,
        'title_col_offset': 0,
    },
    'obesity_by_gender': {
        'category': 'risk_factors',
        'var_id': '1781',
        'lang': 'eng',
        'filename': 'obesity_prevalence_by_gender.csv',
        'title':
            ('Prevalence of Obesity Among Population Aged 18 Years and Older '
             'by Sex'),
        'place_col': 'Sex',
        'multi_turvar': False,
        'title_col_offset': 0,
    },
    'contraception_method': {
        'category': 'risk_factors',
        'var_id': '218',
        'lang': 'eng',
        'filename': 'contraception_method_by_province.csv',
        'title': ('Percentage of Married Women Aged 15-49 Years Old Currently '
                  'Using Contraception Method (Percent)'),
        'place_col': 'Province',
        'multi_turvar': False,
        'title_col_offset': 1,
    },
    # --- 4. Utilization ---
    'hospitals_and_health_centers': {
        'category': 'utilization',
        'var_id': '232',
        'lang': 'eng',
        'filename': 'hospitals_and_public_health_centers_by_province.csv',
        'title': None,
        'place_col': 'Provinsi',
        'multi_turvar': True,
        'include_title_row': False,
    },
    'unmet_need_health_services': {
        'category': 'utilization',
        'var_id': '1402',
        'lang': 'eng',
        'filename': 'unmet_need_of_health_services_by_province.csv',
        'title': 'Unmet Need of Health Services by Province (Percent)',
        'place_col': 'Province',
        'multi_turvar': False,
        'title_col_offset': 0,
    },
}

# Static table configurations (BPS model/statictable endpoint).
STATIC_DATASETS = {
    'aids_cases': {
        'category': 'disease',
        'table_id': '1569',
        'lang': 'ind',
        'filename': 'aids_cases_by_province.csv',
    },
    'health_complaint': {
        'category': 'disease',
        'table_id': '1617',
        'lang': 'ind',
        'filename': 'health_complaint_by_province.csv',
    },
    'outpatient_treatment': {
        'category': 'utilization',
        'table_id': '1620',
        'lang': 'ind',
        'male_filename': 'outpatient_treatment_male_by_province.csv',
        'female_filename': 'outpatient_treatment_female_by_province.csv',
    },
}

_SINGLE_STATIC_WRITERS = {
    'aids_cases': process_aids_static_table,
    'health_complaint': process_health_complaint_static_table,
}


def redact_api_key(text: Any, api_key: str = '') -> str:
    """Redacts any embedded BPS WebAPI key from URLs or error messages."""
    redacted = re.sub(r'/key/[^/\s]+/?', '/key/<REDACTED>/', str(text))
    if api_key and api_key.strip():
        redacted = redacted.replace(api_key.strip(), '<REDACTED>')
    return redacted


class _RedactApiKeyFilter(std_logging.Filter):
    """Logging filter that redacts the BPS WebAPI key from log records."""

    def __init__(self, api_key: str = ''):
        super().__init__()
        self._api_key = api_key

    def filter(self, record: std_logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_api_key(record.msg, self._api_key)
        if isinstance(record.args, tuple):
            record.args = tuple(
                redact_api_key(arg, self._api_key) if isinstance(arg, str
                                                                ) else arg
                for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {
                k: (redact_api_key(v, self._api_key) if isinstance(v, str) else
                    v) for k, v in record.args.items()
            }
        return True


def _request_bps_json(url: str, api_key: str = '') -> Any:
    """Calls download_util.request_url while redacting api_key from logs."""
    redact_filter = _RedactApiKeyFilter(api_key)
    loggers = [std_logging.getLogger(), logging.get_absl_logger()]
    handlers = []
    for lgr in loggers:
        lgr.addFilter(redact_filter)
        for hdlr in lgr.handlers:
            hdlr.addFilter(redact_filter)
            handlers.append(hdlr)
    try:
        return download_util.request_url(url=url, output='json')
    except Exception as exc:
        raise RuntimeError(
            f'Failed to request BPS WebAPI URL {redact_api_key(url, api_key)}: '
            f'{redact_api_key(exc, api_key)}') from None
    finally:
        for hdlr in handlers:
            hdlr.removeFilter(redact_filter)
        for lgr in loggers:
            lgr.removeFilter(redact_filter)


def _read_config_text(path: str) -> str:
    """Reads text content from a GCS URI or local file path."""
    if path.startswith('gs://'):
        gcs_file.init()
        with gcs_file.GcsFile(path, 'r') as f:
            return f.read().decode('utf-8').strip()
    if os.path.exists(path):
        with open(path, 'r', encoding='utf-8') as f:
            return f.read().strip()
    return ''


def _load_api_key_from_path(
    api_key_gcs_path: str,) -> tuple[str, Exception | None]:
    """Loads the BPS WebAPI key from a JSON file in GCS or local disk."""
    candidates = []
    local_batch_cfg = '/tmp/gcs/statvar_imports/indonesia_census/config.json'
    if os.path.exists(local_batch_cfg):
        candidates.append(local_batch_cfg)
    if api_key_gcs_path and api_key_gcs_path.strip():
        candidates.append(api_key_gcs_path.strip())

    last_error: Exception | None = None
    for path in candidates:
        try:
            raw = _read_config_text(path)
            if not raw:
                continue
            payload = json.loads(raw)
            if isinstance(payload, dict):
                val = payload.get('bps_api_key') or payload.get('api_key')
                if isinstance(val, str) and val.strip():
                    return val.strip(), None
        except Exception as exc:  # pylint: disable=broad-except
            last_error = exc
            logging.warning('Unable to load BPS API key from %s: %s', path,
                            redact_api_key(exc))
    return '', last_error


def resolve_api_key(
    api_key: str = '',
    api_key_gcs_path: str = DEFAULT_API_KEY_GCS_PATH,
) -> str:
    """Resolves BPS WebAPI key from explicit arg, env var, or GCS config."""
    key = (api_key or os.environ.get('BPS_API_KEY', '')).strip()
    if key:
        return key
    fallback_key, last_error = _load_api_key_from_path(api_key_gcs_path)
    if fallback_key:
        return fallback_key
    msg = (
        'BPS WebAPI key is required. Set the BPS_API_KEY environment variable, '
        'pass --api_key, or provide --api_key_gcs_path.')
    if last_error is not None:
        raise ValueError(msg) from last_error
    raise ValueError(msg)


def _save_raw_json(raw_output_path: str | None, payload: Any) -> None:
    """Atomically writes raw BPS WebAPI JSON payload to disk."""
    if not raw_output_path:
        return
    with table_formatters._atomic_write(raw_output_path) as tmp_f:
        json.dump(payload, tmp_f, ensure_ascii=False, indent=2)


def fetch_available_years(domain: str,
                          var_id: str,
                          api_key: str,
                          lang: str = 'eng') -> list[dict]:
    """Fetches all available period (th) records for a given BPS variable ID."""
    years = []
    page = 1
    total_pages = 1

    while page <= total_pages:
        url = (f'{BPS_API_BASE}/list/model/th/domain/{domain}/var/{var_id}/'
               f'lang/{lang}/page/{page}/key/{api_key}/')
        resp = _request_bps_json(url=url, api_key=api_key)
        if not resp or resp.get('status') != 'OK' or 'data' not in resp:
            raise RuntimeError(
                f'Failed to fetch available years for var {var_id} (page {page}):'
                f' {redact_api_key(resp, api_key)}')
        pagination, items = resp['data']
        total_pages = int(pagination.get('pages', 1))
        years.extend(items)
        page += 1

    years.sort(key=lambda item: int(item['th_id']))
    return years


def fetch_dynamic_table(
    domain: str,
    var_id: str,
    api_key: str,
    lang: str = 'eng',
    place_label_overrides: dict | None = None,
    place_val_overrides: dict | None = None,
    raw_output_path: str | None = None,
) -> tuple[list[str], list[str], list[str], dict]:
    """Fetches all years of data for a BPS dynamic variable in 3-year batches.

  Args:
    domain: BPS domain code (e.g. '0000').
    var_id: BPS variable ID.
    api_key: BPS WebAPI key.
    lang: Language code ('eng' or 'ind').
    place_label_overrides: Optional mapping to rename specific vervar labels.
    place_val_overrides: Optional mapping to rename specific vervar codes (val).
    raw_output_path: Optional file path to archive the raw JSON responses.

  Returns:
    A tuple of (places, categories, year_labels, data_map) where:
      - places: Ordered list of cleaned vervar place/row labels.
      - categories: Ordered list of cleaned turvar category labels.
      - year_labels: Ordered list of year strings (e.g. ['2015', '2016']).
      - data_map: Dict mapping (place_label, category_label, year_label) -> val.
  """
    available_years = fetch_available_years(domain, var_id, api_key, lang=lang)
    if not available_years:
        raise RuntimeError(f'No available years found for var_id={var_id}')

    places_seen: dict[str, None] = {}
    categories_seen: dict[str, None] = {}
    years_seen: dict[str, None] = {}
    data_map: dict[tuple[str, str, str], Any] = {}
    raw_chunks = []
    overrides = place_label_overrides or {}
    val_overrides = {str(k): v for k, v in (place_val_overrides or {}).items()}

    for i in range(0, len(available_years), MAX_YEARS_PER_REQUEST):
        batch = available_years[i:i + MAX_YEARS_PER_REQUEST]
        th_param = ';'.join(str(item['th_id']) for item in batch)
        url = (f'{BPS_API_BASE}/list/model/data/domain/{domain}/var/{var_id}/'
               f'th/{th_param}/lang/{lang}/key/{api_key}/')
        resp = _request_bps_json(url=url, api_key=api_key)
        if not resp or resp.get('status') != 'OK':
            raise RuntimeError(
                f'Failed to fetch data for var {var_id} (th={th_param}): '
                f'{redact_api_key(resp, api_key)}')
        raw_chunks.append({'th': th_param, 'response': resp})

        var_list = resp.get('var') or []
        if not var_list:
            raise RuntimeError(f'Missing var metadata for var {var_id}: '
                               f'{redact_api_key(resp, api_key)}')
        vid = var_list[0]['val']
        vervar_list = resp.get('vervar') or []
        turvar_list = resp.get('turvar') or [{'val': '0', 'label': ''}]
        tahun_list = sorted(resp.get('tahun') or [],
                            key=lambda x: int(x['val']))
        turtahun_list = resp.get('turtahun') or [{'val': '0', 'label': ''}]
        tt_val = turtahun_list[0]['val']
        datacontent = resp.get('datacontent') or {}

        for ty in tahun_list:
            years_seen[clean_label(ty.get('label', ''))] = None
        for tv in turvar_list:
            categories_seen[clean_label(tv.get('label', ''))] = None

        for vv in vervar_list:
            vv_val = str(vv.get('val', '')).strip()
            raw_place = clean_label(vv.get('label', ''))
            overridden_place = val_overrides.get(
                vv_val, overrides.get(raw_place, raw_place))
            place_label = normalize_place_name(overridden_place)
            places_seen[place_label] = None

            for tv in turvar_list:
                tv_val = tv['val']
                cat_label = clean_label(tv.get('label', ''))
                for ty in tahun_list:
                    y_label = clean_label(ty.get('label', ''))
                    cell_key = f"{vv['val']}{vid}{tv_val}{ty['val']}{tt_val}"
                    val = datacontent.get(cell_key)
                    cell_tuple = (place_label, cat_label, y_label)
                    if val is not None:
                        data_map[cell_tuple] = val
                    else:
                        data_map.setdefault(cell_tuple, '')

    _save_raw_json(
        raw_output_path,
        {
            'var_id': var_id,
            'domain': domain,
            'available_years': available_years,
            'chunks': raw_chunks,
        },
    )
    return list(places_seen), list(categories_seen), list(years_seen), data_map


def fetch_static_table_grid(
    domain: str,
    table_id: str,
    api_key: str,
    lang: str = 'ind',
    raw_output_path: str | None = None,
) -> list[list[str]]:
    """Fetches a BPS static table and parses its HTML table into a 2D grid."""
    url = (f'{BPS_API_BASE}/view/domain/{domain}/model/statictable/'
           f'lang/{lang}/id/{table_id}/key/{api_key}/')
    resp = _request_bps_json(url=url, api_key=api_key)
    if not resp or resp.get('status') != 'OK' or 'data' not in resp:
        raise RuntimeError(f'Failed to fetch static table {table_id}: '
                           f'{redact_api_key(resp, api_key)}')
    _save_raw_json(raw_output_path, resp)
    raw_html = html.unescape(resp['data'].get('table', ''))
    parser = _HTMLTableGridParser()
    parser.feed(raw_html)
    return parser.to_grid()


def _write_static_dataset(
    key: str,
    cfg: dict[str, Any],
    grid: list[list[str]],
    output_dir: str,
) -> list[str]:
    """Formats and writes a parsed static table grid to its output CSV(s)."""
    if key in _SINGLE_STATIC_WRITERS:
        out_path = os.path.join(output_dir, cfg['filename'])
        _SINGLE_STATIC_WRITERS[key](grid, out_path)
        return [out_path]
    if key == 'outpatient_treatment':
        male_path = os.path.join(output_dir, cfg['male_filename'])
        female_path = os.path.join(output_dir, cfg['female_filename'])
        process_outpatient_static_table(grid, male_path, female_path)
        return [male_path, female_path]
    return []


def _validate_selected_datasets(
    selected_datasets: list[str] | None,) -> set[str] | None:
    """Normalizes and validates an optional dataset selection filter."""
    if not selected_datasets:
        return None
    selected = {s.strip() for s in selected_datasets if s and s.strip()}
    valid_keys = set(DYNAMIC_DATASETS) | set(STATIC_DATASETS)
    unknown_keys = sorted(selected - valid_keys)
    if unknown_keys:
        raise ValueError(f'Unknown dataset key(s): {", ".join(unknown_keys)}. '
                         f'Valid keys: {", ".join(sorted(valid_keys))}')
    return selected


def download_all_health_datasets(
    output_dir: str,
    domain: str,
    api_key: str,
    selected_datasets: list[str] | None = None,
    raw_output_dir: str | None = None,
) -> list[str]:
    """Downloads all (or selected) Indonesia Census Health datasets to CSV."""
    selected = _validate_selected_datasets(selected_datasets)
    os.makedirs(output_dir, exist_ok=True)
    if raw_output_dir is None:
        raw_output_dir = os.path.join(
            os.path.dirname(os.path.abspath(output_dir)), 'raw_files')
    if raw_output_dir:
        os.makedirs(raw_output_dir, exist_ok=True)

    written_files = []

    for key, cfg in DYNAMIC_DATASETS.items():
        if selected is not None and key not in selected:
            continue
        logging.info(
            'Downloading dynamic dataset %s (var_id=%s, category=%s)...',
            key,
            cfg['var_id'],
            cfg['category'],
        )
        raw_json_path = (os.path.join(raw_output_dir, cfg['filename'].replace(
            '.csv', '.json')) if raw_output_dir else None)
        places, categories, years, data_map = fetch_dynamic_table(
            domain=domain,
            var_id=cfg['var_id'],
            api_key=api_key,
            lang=cfg.get('lang', 'eng'),
            place_label_overrides=cfg.get('place_label_overrides'),
            place_val_overrides=cfg.get('place_val_overrides'),
            raw_output_path=raw_json_path,
        )
        output_path = os.path.join(output_dir, cfg['filename'])
        if cfg.get('multi_turvar'):
            write_multi_turvar_csv(
                output_path=output_path,
                title=cfg.get('title'),
                place_col=cfg['place_col'],
                places=places,
                categories=categories,
                years=years,
                data_map=data_map,
                include_title_row=cfg.get('include_title_row', False),
            )
        else:
            write_single_turvar_csv(
                output_path=output_path,
                title=cfg['title'],
                place_col=cfg['place_col'],
                places=places,
                categories=categories,
                years=years,
                data_map=data_map,
                title_col_offset=cfg.get('title_col_offset', 0),
            )
        written_files.append(output_path)

    for key, cfg in STATIC_DATASETS.items():
        if selected is not None and key not in selected:
            continue
        logging.info(
            'Downloading static dataset %s (table_id=%s, category=%s)...',
            key,
            cfg['table_id'],
            cfg['category'],
        )
        raw_json_name = cfg.get('filename',
                                f'{key}.csv').replace('.csv', '.json')
        raw_json_path = (os.path.join(raw_output_dir, raw_json_name)
                         if raw_output_dir else None)
        grid = fetch_static_table_grid(
            domain=domain,
            table_id=cfg['table_id'],
            api_key=api_key,
            lang=cfg.get('lang', 'ind'),
            raw_output_path=raw_json_path,
        )
        written_files.extend(_write_static_dataset(key, cfg, grid, output_dir))

    return written_files


def main(argv):
    if len(argv) > 1:
        raise app.UsageError('Too many command-line arguments.')
    api_key = resolve_api_key(FLAGS.api_key, FLAGS.api_key_gcs_path)
    raw_dir = FLAGS.raw_output_dir or os.path.join(
        os.path.dirname(os.path.abspath(FLAGS.output_dir)), 'raw_files')

    files = download_all_health_datasets(
        output_dir=FLAGS.output_dir,
        domain=FLAGS.domain,
        api_key=api_key,
        selected_datasets=FLAGS.datasets,
        raw_output_dir=raw_dir,
    )
    logging.info('Successfully generated %d Health CSV files.', len(files))


if __name__ == '__main__':
    _define_flags()
    app.run(main)
