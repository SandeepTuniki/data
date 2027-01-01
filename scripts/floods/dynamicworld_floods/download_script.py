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
"""Automated download script for DynamicWorld_Floods (S2 Level-13 Area_FloodEvent).

Downloads monthly flood extent GeoTIFF tiles directly from Google Earth Engine's
Dynamic World V1 catalog (`GOOGLE/DYNAMICWORLD/V1`) masked against permanent
water (`UMD/hansen/global_forest_change_2025_v1_13`), converts rasters into S2
Level-13 monthly CSVs (`scripts/earthengine/raster_to_csv.py`), caches monthly
rasters and completed annual SVObs in `gcs_folder/` to preserve prior years
across February year rollovers, and publishes a deterministic S2 Level-13 CSV
(`output/dynamic_world_flood_output.csv`) mapped directly by the static
`dynamic_world_flood_output.tmcf` matching the production `Area_FloodEvent`
schema, alongside `output/dynamic_world_flood_s2_places.mcf` for Spanner
`genmcf` place-existence validation.
"""

import csv
import datetime
import glob
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

from absl import app
from absl import flags
from absl import logging
import google.auth
from google.auth.transport.requests import Request as GoogleAuthRequest
import requests

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_SCRIPT_DIR)))
_UTIL_DIR = os.path.join(_REPO_ROOT, 'util')
_EE_SCRIPTS_DIR = os.path.join(_REPO_ROOT, 'scripts', 'earthengine')

for _path in (_REPO_ROOT, _UTIL_DIR, _EE_SCRIPTS_DIR, _SCRIPT_DIR):
    if _path not in sys.path:
        sys.path.append(_path)

import download_util_script  # pylint: disable=wrong-import-position

try:
    from . import s2_consolidation  # pylint: disable=wrong-import-position
except ImportError:
    import s2_consolidation  # pylint: disable=wrong-import-position

_DW_COLLECTION_ID = 'GOOGLE/DYNAMICWORLD/V1'
_DEFAULT_LAND_MASK_ASSET = 'UMD/hansen/global_forest_change_2025_v1_13'
_DEFAULT_BOUNDS = '-60,-180,84,180'
_DEFAULT_OUTPUT_DIR = os.path.join(_SCRIPT_DIR, 'input_files')
_DEFAULT_OUTPUT_CSV = os.path.join(_SCRIPT_DIR, 'output',
                                   'dynamic_world_flood_output.csv')
_DEFAULT_PLACES_MCF = os.path.join(_SCRIPT_DIR, 'output',
                                   'dynamic_world_flood_s2_places.mcf')
_DEFAULT_GCS_MOUNT_DIR = os.path.join(_SCRIPT_DIR, 'gcs_folder')
_DEFAULT_LEGACY_RASTER_GCS_PREFIX = (
    'gs://datcom-prod-imports/scripts/floods/raster_csv')
_LEGACY_RASTER_FILENAME_TEMPLATE = (
    'ee_image_dynamic_world-band_water-r_max-mask_land-s_1000-from_'
    '{month}-01-raster_csv.csv')
_DEFAULT_KG_CHECK_BATCH_SIZE = s2_consolidation._DEFAULT_KG_CHECK_BATCH_SIZE
_DEFAULT_KG_CHECK_WORKERS = s2_consolidation._DEFAULT_KG_CHECK_WORKERS
_S2_SVOBS_HEADER = s2_consolidation._S2_SVOBS_HEADER
_DEFAULT_SUBPROCESS_TIMEOUT_SECS = 3600

_atomic_write_path = s2_consolidation._atomic_write_path
_csv_has_data_rows = s2_consolidation._csv_has_data_rows
_is_nonempty_file = s2_consolidation._is_nonempty_file
_map_concurrent = s2_consolidation._map_concurrent
_write_s2_places_mcf = s2_consolidation._write_s2_places_mcf

_FLAGS = flags.FLAGS
_EE_INIT_LOCK = threading.Lock()
_THREAD_LOCAL = threading.local()


def _define_flags():
    flags.DEFINE_string(
        'start_date',
        '',
        'Start date (YYYY-MM-DD, inclusive) for Earth Engine Dynamic World query. '
        'Defaults to Jan 1 of the current YTD cycle (prior year Jan 1 in January).',
    )
    flags.DEFINE_string(
        'end_date',
        '',
        'End date (YYYY-MM-DD, exclusive) for Earth Engine Dynamic World query. '
        'Defaults to the first day of the current calendar month.',
    )
    flags.DEFINE_string(
        'bounds',
        _DEFAULT_BOUNDS,
        'Geographic bounding box "south,west,north,east" in degrees for Earth '
        'Engine GeoTIFF tiling.',
    )
    flags.DEFINE_float(
        'tile_size_deg',
        4.0,
        'Maximum tile width/height in degrees per Earth Engine getDownloadURL '
        'request so each tile completes well within HTTP size/timeout limits.',
    )
    flags.DEFINE_integer(
        'max_workers',
        10,
        'Maximum concurrent Earth Engine tile download workers.',
    )
    flags.DEFINE_integer(
        'scale',
        1000,
        'Spatial resolution in meters for Earth Engine GeoTIFF downloads.',
    )
    flags.DEFINE_float(
        'water_threshold',
        0.7,
        'Minimum Dynamic World water band probability to classify a flooded pixel.',
    )
    flags.DEFINE_string(
        'land_mask_asset',
        _DEFAULT_LAND_MASK_ASSET,
        'Hansen Global Forest Change Earth Engine asset for masking permanent water.',
    )
    flags.DEFINE_string(
        'ee_project',
        '',
        'GCP project ID with Earth Engine API enabled. Defaults to '
        'GOOGLE_CLOUD_PROJECT, ADC project, or datcom-import-automation-prod.',
    )
    flags.DEFINE_string(
        'output_dir',
        _DEFAULT_OUTPUT_DIR,
        'Local output directory where downloaded files and CSVs are saved.',
    )
    flags.DEFINE_string(
        'cache_dir',
        '',
        'Persistent directory (such as the executor-mounted gcs_folder) used to '
        'cache monthly raster CSVs and completed annual S2 SVObs CSVs across '
        'runs for global default bounds. Auto-uses ./gcs_folder if present.',
    )
    flags.DEFINE_string(
        'legacy_raster_gcs_prefix',
        _DEFAULT_LEGACY_RASTER_GCS_PREFIX,
        'Optional GCS prefix containing existing legacy monthly raster CSVs '
        '(used via object-only reads for global default bounds to bootstrap YTD '
        'months without re-downloading from Earth Engine).',
    )
    flags.DEFINE_bool(
        'carry_forward_prior_years',
        True,
        'Carry forward cached prior-year annual S2 SVObs CSVs from --cache_dir '
        'when running with global default bounds so February year rollovers do '
        'not delete prior years.',
    )
    flags.DEFINE_string(
        'consolidated_csv',
        _DEFAULT_OUTPUT_CSV,
        'Output path for the consolidated S2 SVObs CSV mapped by '
        'dynamic_world_flood_output.tmcf (relative paths resolve under '
        '--output_dir).',
    )
    flags.DEFINE_string(
        'places_mcf',
        _DEFAULT_PLACES_MCF,
        'Output path for the S2 Level-13 place node MCF (declares missing '
        'S2 cells and their Level-10 parent so import-tool existence checks '
        'pass without double-ingesting existing KG nodes). Set empty to disable.',
    )
    flags.DEFINE_bool(
        'filter_existing_kg_places',
        True,
        'Query Data Commons KG before writing --places_mcf so only '
        'S2CellLevel13 cells missing from other KG provenances (such as '
        'dc/base/Place) are emitted.',
    )
    flags.DEFINE_integer(
        'kg_check_batch_size',
        _DEFAULT_KG_CHECK_BATCH_SIZE,
        'Number of S2 cell DCIDs per Data Commons v2 node API existence batch.',
    )
    flags.DEFINE_integer(
        'kg_check_workers',
        _DEFAULT_KG_CHECK_WORKERS,
        'Maximum concurrent workers for Data Commons KG existence lookups.',
    )
    flags.DEFINE_bool(
        'convert_to_csv',
        True,
        'Convert downloaded GeoTIFFs locally into S2 Level-13 CSVs.',
    )
    flags.DEFINE_bool(
        'use_gcs_cache',
        True,
        'Reuse persistent monthly raster CSVs from --cache_dir (gcs_folder) '
        'and legacy prod GCS bootstrap when running with global default bounds.',
    )
    flags.DEFINE_bool(
        'skip_existing',
        False,
        'Reuse existing local intermediate GeoTIFF/raster_csv files in '
        '--output_dir instead of cleaning them at startup.',
    )
    flags.DEFINE_integer(
        'subprocess_timeout_secs',
        _DEFAULT_SUBPROCESS_TIMEOUT_SECS,
        'Timeout in seconds for raster_to_csv.py subprocesses.',
    )


def default_month_date_range(
    reference_date: Optional[datetime.date] = None,) -> Tuple[str, str]:
    """Returns (start_date, end_date) for the previous complete calendar month."""
    today = reference_date or datetime.date.today()
    first_of_current = today.replace(day=1)
    last_of_prev = first_of_current - datetime.timedelta(days=1)
    first_of_prev = last_of_prev.replace(day=1)
    return first_of_prev.strftime('%Y-%m-%d'), first_of_current.strftime(
        '%Y-%m-%d')


def default_ytd_date_range(
    reference_date: Optional[datetime.date] = None,) -> Tuple[str, str]:
    """Returns (start_date, end_date) covering complete YTD calendar months.

    In January, returns the full previous calendar year (Jan 1..Jan 1) so
    December's final refresh completes the prior year's annual dataset.
    """
    today = reference_date or datetime.date.today()
    first_of_current = today.replace(day=1)
    if first_of_current.month == 1:
        start = first_of_current.replace(year=first_of_current.year - 1,
                                         month=1)
    else:
        start = first_of_current.replace(month=1)
    return start.strftime('%Y-%m-%d'), first_of_current.strftime('%Y-%m-%d')


def _next_month_start(dt: datetime.date) -> datetime.date:
    if dt.month == 12:
        return datetime.date(dt.year + 1, 1, 1)
    return datetime.date(dt.year, dt.month + 1, 1)


def iter_month_ranges(
    start_date: str,
    end_date: str,
) -> List[Tuple[str, str]]:
    """Splits [start_date, end_date) into per-month (start, end) ISO strings."""
    start_dt = datetime.date.fromisoformat(start_date)
    end_dt = datetime.date.fromisoformat(end_date)
    if start_dt >= end_dt:
        raise ValueError(
            f'start_date ({start_date}) must be strictly before end_date ({end_date})'
        )
    ranges: List[Tuple[str, str]] = []
    cur = start_dt
    while cur < end_dt:
        nxt = min(end_dt, _next_month_start(cur.replace(day=1)))
        ranges.append((cur.strftime('%Y-%m-%d'), nxt.strftime('%Y-%m-%d')))
        cur = nxt
    return ranges


def parse_bounds(bounds_str: str) -> Tuple[float, float, float, float]:
    """Parses 'south,west,north,east' into validated float coordinates."""
    parts = [p.strip() for p in bounds_str.split(',') if p.strip()]
    if len(parts) != 4:
        raise ValueError(
            f'Expected "south,west,north,east" bounds, got: {bounds_str!r}')
    south, west, north, east = (float(p) for p in parts)
    if not (-90.0 <= south < north <= 90.0):
        raise ValueError(
            f'Invalid latitude bounds (require -90 <= south < north <= 90): '
            f'{bounds_str!r}')
    if not (-180.0 <= west < east <= 180.0):
        raise ValueError(
            f'Invalid longitude bounds (require -180 <= west < east <= 180): '
            f'{bounds_str!r}')
    return south, west, north, east


def _is_default_global_bounds(bounds_str: str) -> bool:
    """Returns True if bounds_str matches the default global bounding box."""
    return parse_bounds(bounds_str) == parse_bounds(_DEFAULT_BOUNDS)


def generate_tiles(
    south: float,
    west: float,
    north: float,
    east: float,
    tile_size_deg: float,
) -> List[Tuple[float, float, float, float]]:
    """Splits a bounding box into sub-tiles of at most tile_size_deg."""
    if tile_size_deg < 1e-4:
        raise ValueError(
            f'tile_size_deg must be at least 1e-4 to avoid infinite loops due '
            f'to rounding, got {tile_size_deg}')
    tiles: List[Tuple[float, float, float, float]] = []
    lat = south
    while lat < north - 1e-9:
        lat_top = min(north, round(lat + tile_size_deg, 6))
        lon = west
        while lon < east - 1e-9:
            lon_right = min(east, round(lon + tile_size_deg, 6))
            tiles.append((round(lat, 6), round(lon, 6), lat_top, lon_right))
            lon = lon_right
        lat = lat_top
    return tiles


def resolve_ee_project_and_credentials(explicit_project: str = ''):
    """Resolves ADC credentials and GCP billing/EE project ID."""
    creds, adc_project = google.auth.default(scopes=[
        'https://www.googleapis.com/auth/earthengine',
        'https://www.googleapis.com/auth/cloud-platform',
    ])
    creds.refresh(GoogleAuthRequest())
    project = (explicit_project or os.environ.get('GOOGLE_CLOUD_PROJECT', '') or
               adc_project or 'datcom-import-automation-prod')
    return creds, project


def init_earth_engine(explicit_project: str = ''):
    """Initializes the Earth Engine SDK with ADC credentials."""
    import ee  # pylint: disable=import-outside-toplevel

    with _EE_INIT_LOCK:
        creds, project = resolve_ee_project_and_credentials(explicit_project)
        logging.info('Initializing Earth Engine with project %s', project)
        ee.Initialize(credentials=creds, project=project)
        return ee


def build_dynamic_world_flood_image(
    ee_module,
    start_date: str,
    end_date: str,
    region_geometry,
    water_threshold: float = 0.7,
    land_mask_asset: str = _DEFAULT_LAND_MASK_ASSET,
):
    """Builds a binary non-permanent water image from GOOGLE/DYNAMICWORLD/V1."""
    dw_water = (ee_module.ImageCollection(_DW_COLLECTION_ID).filterDate(
        start_date, end_date).filterBounds(region_geometry).select('water').map(
            lambda img: img.gte(water_threshold).rename('water')).max())
    if land_mask_asset:
        land_mask = ee_module.Image(land_mask_asset).select('datamask').eq(1)
        dw_water = dw_water.updateMask(land_mask)
    # Unmask to 0 before exporting so masked ocean/dry pixels become 0.0
    # rather than -inf nodata, which scripts/earthengine/raster_to_csv.py
    # would otherwise process via `np.where(arr != 0)`.
    return dw_water.unmask(0).toFloat()


def _tile_has_flood_pixels(tif_path: str) -> bool:
    """Returns True if a GeoTIFF tile contains at least one flood pixel (>= 1)."""
    import numpy as np  # pylint: disable=import-outside-toplevel
    import rasterio  # pylint: disable=import-outside-toplevel

    with rasterio.open(tif_path) as src:
        band = src.read(1)
        return bool(np.any(np.isfinite(band) & (band >= 1.0)))


def _sanitize_url(url: str) -> str:
    parsed = urlparse(url)
    return f'{parsed.scheme}://{parsed.netloc}{parsed.path}'


def _get_http_session() -> requests.Session:
    """Returns a reusable per-thread requests.Session for tile downloads."""
    session = getattr(_THREAD_LOCAL, 'session', None)
    if session is None:
        session = requests.Session()
        _THREAD_LOCAL.session = session
    return session


def _download_with_util_atomic(
    url: str,
    target_path: str,
    headers: Optional[Dict[str, str]] = None,
    tries: int = 3,
    delay: int = 5,
    backoff: int = 2,
    session: Optional[requests.Session] = None,
) -> bool:
    """Downloads a URL via download_util_script and moves it atomically."""
    os.makedirs(os.path.dirname(target_path), exist_ok=True)
    http_session = session or _get_http_session()
    with tempfile.TemporaryDirectory(dir=os.path.dirname(target_path),
                                     prefix='.dw_dl_') as tmp_dir:
        ok = download_util_script.download_file(
            url=url,
            output_folder=tmp_dir,
            unzip=False,
            headers=headers,
            tries=tries,
            delay=delay,
            backoff=backoff,
            session=http_session,
        )
        if not ok:
            return False
        downloaded_files = [
            f for f in os.listdir(tmp_dir)
            if os.path.isfile(os.path.join(tmp_dir, f))
        ]
        if not downloaded_files:
            return False
        src_file = os.path.join(tmp_dir, downloaded_files[0])
        if os.path.getsize(src_file) == 0:
            logging.warning('Downloaded empty file for %s', target_path)
            return False
        os.replace(src_file, target_path)
        return True


def _format_tile_name(
    start_date: str,
    end_date: str,
    tile: Tuple[float, float, float, float],
) -> str:
    south, west, north, east = tile
    return f'dw_flood_{start_date}_{end_date}_{south}_{west}_{north}_{east}.tif'


def _download_single_tile(
    idx: int,
    total_tiles: int,
    tile: Tuple[float, float, float, float],
    geotiff_dir: str,
    start_date: str,
    end_date: str,
    scale: int,
    water_threshold: float,
    land_mask_asset: str,
    skip_existing: bool,
    retry_tries: int,
    retry_delay: int,
    retry_backoff: int,
    ee_module,
) -> Optional[str]:
    """Downloads one GeoTIFF tile or returns None if the tile has no flood pixels."""
    tile_path = os.path.join(geotiff_dir,
                             _format_tile_name(start_date, end_date, tile))
    if skip_existing and _is_nonempty_file(tile_path):
        if not _tile_has_flood_pixels(tile_path):
            os.remove(tile_path)
            return None
        logging.info('[%d/%d] Skipping existing tile: %s', idx, total_tiles,
                     tile_path)
        return tile_path

    t_south, t_west, t_north, t_east = tile
    region = ee_module.Geometry.Rectangle([t_west, t_south, t_east, t_north])
    image = build_dynamic_world_flood_image(
        ee_module=ee_module,
        start_date=start_date,
        end_date=end_date,
        region_geometry=region,
        water_threshold=water_threshold,
        land_mask_asset=land_mask_asset,
    )

    last_error = None
    url = ''
    current_delay = retry_delay
    for attempt in range(1, retry_tries + 1):
        try:
            url = image.getDownloadURL({
                'scale': scale,
                'crs': 'EPSG:4326',
                'region': region,
                'format': 'GEO_TIFF',
            })
            break
        except Exception as exc:  # pylint: disable=broad-except
            if 'no bands' in str(exc).lower():
                logging.debug(
                    '[%d/%d] No Dynamic World imagery for tile %s in [%s, %s); skipping.',
                    idx,
                    total_tiles,
                    tile,
                    start_date,
                    end_date,
                )
                return None
            last_error = exc
            logging.warning(
                'Tile %d/%d getDownloadURL attempt %d/%d failed: %s',
                idx,
                total_tiles,
                attempt,
                retry_tries,
                exc,
            )
            if attempt < retry_tries:
                time.sleep(current_delay)
                current_delay *= retry_backoff

    if not url:
        raise RuntimeError(
            f'Failed to get Earth Engine download URL for tile {tile}: {last_error}'
        )

    logging.info(
        '[%d/%d] Downloading tile %s from %s',
        idx,
        total_tiles,
        os.path.basename(tile_path),
        _sanitize_url(url),
    )
    if _download_with_util_atomic(
            url=url,
            target_path=tile_path,
            tries=retry_tries,
            delay=retry_delay,
            backoff=retry_backoff,
    ):
        if not _tile_has_flood_pixels(tile_path):
            logging.debug(
                '[%d/%d] Tile %s has no flood pixels; removing.',
                idx,
                total_tiles,
                os.path.basename(tile_path),
            )
            os.remove(tile_path)
            return None
        return tile_path
    raise RuntimeError(f'Download failed for Earth Engine tile {tile}')


def download_earthengine_tiles(
    output_dir: str,
    start_date: str,
    end_date: str,
    bounds_str: str,
    tile_size_deg: float = 4.0,
    scale: int = 1000,
    water_threshold: float = 0.7,
    land_mask_asset: str = _DEFAULT_LAND_MASK_ASSET,
    ee_project: str = '',
    skip_existing: bool = False,
    retry_tries: int = 3,
    retry_delay: int = 5,
    retry_backoff: int = 2,
    max_workers: int = 10,
    ee_module=None,
) -> List[str]:
    """Downloads GeoTIFF flood tiles directly from GOOGLE/DYNAMICWORLD/V1."""
    south, west, north, east = parse_bounds(bounds_str)
    tiles = generate_tiles(south, west, north, east, tile_size_deg)
    geotiff_dir = os.path.join(output_dir, 'geotiff')
    os.makedirs(geotiff_dir, exist_ok=True)

    if ee_module is None:
        ee_module = init_earth_engine(ee_project)

    def _download_tile_at(idx: int) -> Optional[str]:
        return _download_single_tile(
            idx=idx,
            total_tiles=len(tiles),
            tile=tiles[idx - 1],
            geotiff_dir=geotiff_dir,
            start_date=start_date,
            end_date=end_date,
            scale=scale,
            water_threshold=water_threshold,
            land_mask_asset=land_mask_asset,
            skip_existing=skip_existing,
            retry_tries=retry_tries,
            retry_delay=retry_delay,
            retry_backoff=retry_backoff,
            ee_module=ee_module,
        )

    tile_paths = _map_concurrent(
        _download_tile_at,
        range(1,
              len(tiles) + 1),
        max_workers,
    )
    return [path for path in tile_paths if path]


def _get_dc_client():
    """Returns a reusable per-thread DataCommonsClient for KG lookups."""
    return s2_consolidation._get_dc_client()


def _filter_missing_kg_s2_dcids(
    s2_cell_dcids: List[str],
    cache_dir: str = '',
    batch_size: int = _DEFAULT_KG_CHECK_BATCH_SIZE,
    max_workers: int = _DEFAULT_KG_CHECK_WORKERS,
) -> List[str]:
    """Filters out S2 cells already present in other Data Commons KG provenances."""
    return s2_consolidation._filter_missing_kg_s2_dcids(
        s2_cell_dcids,
        cache_dir=cache_dir,
        batch_size=batch_size,
        max_workers=max_workers,
        get_dc_client=_get_dc_client,
    )


def _consolidate_s2_svobs_csvs(
    csv_files: List[str],
    output_csv: str,
    places_mcf: str = '',
    filter_existing_kg_places: bool = False,
    cache_dir: str = '',
    kg_check_batch_size: int = _DEFAULT_KG_CHECK_BATCH_SIZE,
    kg_check_workers: int = _DEFAULT_KG_CHECK_WORKERS,
) -> int:
    """Merges monthly S2 Level-13 raster CSVs and annual SVObs CSVs deterministically."""
    return s2_consolidation._consolidate_s2_svobs_csvs(
        csv_files,
        output_csv,
        places_mcf=places_mcf,
        filter_existing_kg_places=filter_existing_kg_places,
        cache_dir=cache_dir,
        kg_check_batch_size=kg_check_batch_size,
        kg_check_workers=kg_check_workers,
        get_dc_client=_get_dc_client,
    )


def convert_geotiffs_to_raster_csv(
    geotiff_files: List[str],
    output_dir: str,
    start_date: str,
    subprocess_timeout: int = _DEFAULT_SUBPROCESS_TIMEOUT_SECS,
) -> Optional[str]:
    """Converts one month of GeoTIFF tiles into a single S2 Level-13 raster CSV."""
    if not geotiff_files:
        return None
    raster_dir = os.path.join(output_dir, 'raster_csv')
    os.makedirs(raster_dir, exist_ok=True)

    obs_month = start_date[:7]
    raster_script = os.path.join(_EE_SCRIPTS_DIR, 'raster_to_csv.py')
    raster_config_path = os.path.join(raster_dir, 'raster_filter_config.py')
    with open(raster_config_path, 'w', encoding='utf-8') as fh:
        fh.write(
            "{\n    'input_data_filter': {\n        'area': {'aggregate': 'max'},\n"
            "        'water': {'min': 1.0},\n    }\n}\n")

    raster_csv = os.path.join(raster_dir, f'dw_flood_{obs_month}.csv')
    geotiff_glob = os.path.join(
        os.path.dirname(geotiff_files[0]),
        f'dw_flood_{start_date}_*.tif',
    )
    subprocess.run(
        [
            sys.executable,
            raster_script,
            f'--input_geotiff={geotiff_glob}',
            f'--output_csv={raster_csv}',
            f'--output_date={obs_month}',
            f'--config={raster_config_path}',
            '--s2_level=13',
            '--output_mode=w',
        ],
        check=True,
        timeout=subprocess_timeout,
    )
    if _csv_has_data_rows(raster_csv):
        return raster_csv
    logging.info('Skipping header-only or empty raster CSV: %s', raster_csv)
    return None


def _copy_file_atomic(src_path: str, dst_path: str) -> None:
    """Copies src_path to dst_path atomically via a temp file in dst_path's dir."""
    with _atomic_write_path(dst_path) as tmp_path:
        shutil.copyfile(src_path, tmp_path)


def _try_download_gcs_object(gcs_uri: str, local_path: str) -> bool:
    """Downloads a single gs:// object atomically without bucket listing."""
    if not gcs_uri or not gcs_uri.startswith('gs://'):
        return False
    parsed = urlparse(gcs_uri)
    bucket_name = parsed.netloc
    blob_name = parsed.path.lstrip('/')
    if not bucket_name or not blob_name:
        return False

    os.makedirs(os.path.dirname(local_path), exist_ok=True)
    tmp_path = f'{local_path}.tmp.{os.getpid()}'
    try:
        from google.api_core import exceptions as gcp_exceptions  # pylint: disable=import-outside-toplevel
        from google.cloud import storage  # pylint: disable=import-outside-toplevel

        client = storage.Client()
        blob = client.bucket(bucket_name).blob(blob_name)
        blob.download_to_filename(tmp_path)
        if not _is_nonempty_file(tmp_path):
            return False
        os.replace(tmp_path, local_path)
        return True
    except gcp_exceptions.NotFound:
        logging.info('Legacy GCS raster CSV not found: %s', gcs_uri)
        return False
    except Exception as exc:  # pylint: disable=broad-except
        logging.warning(
            'Could not download legacy GCS raster CSV %s (%s); will download '
            'from Earth Engine.', gcs_uri, exc)
        return False
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _resolve_effective_cache_dir(explicit_cache_dir: str) -> str:
    """Returns explicit cache dir, or ./gcs_folder if mounted by executor."""
    if explicit_cache_dir:
        return os.path.abspath(explicit_cache_dir)
    if os.path.isdir(_DEFAULT_GCS_MOUNT_DIR):
        return _DEFAULT_GCS_MOUNT_DIR
    return ''


def _clean_local_intermediates(
    output_dir: str,
    places_mcf: str = '',
    output_csv: str = '',
) -> None:
    """Removes stale local intermediates and output artifacts before a fresh run."""
    for subdir in ('geotiff', 'raster_csv', 'events'):
        path = os.path.join(output_dir, subdir)
        if os.path.isdir(path):
            logging.info('Cleaning stale intermediate directory: %s', path)
            shutil.rmtree(path)
    if places_mcf and os.path.isfile(places_mcf):
        logging.info('Cleaning stale S2 places MCF: %s', places_mcf)
        os.remove(places_mcf)
    if output_csv and os.path.isfile(output_csv):
        logging.info('Cleaning stale consolidated SVObs CSV: %s', output_csv)
        os.remove(output_csv)


def resolve_or_download_month_raster_csv(
    output_dir: str,
    start_date: str,
    end_date: str,
    bounds_str: str = _DEFAULT_BOUNDS,
    tile_size_deg: float = 4.0,
    scale: int = 1000,
    water_threshold: float = 0.7,
    land_mask_asset: str = _DEFAULT_LAND_MASK_ASSET,
    ee_project: str = '',
    skip_existing: bool = False,
    use_gcs_cache: bool = True,
    max_workers: int = 10,
    convert_to_csv: bool = True,
    cache_dir: str = '',
    legacy_raster_gcs_prefix: str = _DEFAULT_LEGACY_RASTER_GCS_PREFIX,
    subprocess_timeout: int = _DEFAULT_SUBPROCESS_TIMEOUT_SECS,
    ee_module=None,
) -> Tuple[Optional[str], object]:
    """Resolves a month's S2-13 raster CSV from local/GCS cache or Earth Engine."""
    obs_month = start_date[:7]
    raster_dir = os.path.join(output_dir, 'raster_csv')
    local_raster_csv = os.path.join(raster_dir, f'dw_flood_{obs_month}.csv')
    use_global_cache = use_gcs_cache and _is_default_global_bounds(bounds_str)
    cached_raster_csv = (os.path.join(cache_dir, 'raster_csv',
                                      f'dw_flood_{obs_month}.csv') if
                         (use_global_cache and cache_dir) else '')

    if convert_to_csv:
        if skip_existing and _csv_has_data_rows(local_raster_csv):
            logging.info('Reusing existing local raster CSV for %s: %s',
                         obs_month, local_raster_csv)
            return local_raster_csv, ee_module

        if cached_raster_csv and _csv_has_data_rows(cached_raster_csv):
            logging.info('Reusing cached raster CSV for %s from %s', obs_month,
                         cached_raster_csv)
            _copy_file_atomic(cached_raster_csv, local_raster_csv)
            return local_raster_csv, ee_module

        if use_global_cache and legacy_raster_gcs_prefix:
            legacy_name = _LEGACY_RASTER_FILENAME_TEMPLATE.format(
                month=obs_month)
            legacy_uri = f'{legacy_raster_gcs_prefix.rstrip("/")}/{legacy_name}'
            if _try_download_gcs_object(legacy_uri, local_raster_csv):
                if _csv_has_data_rows(local_raster_csv):
                    logging.info('Bootstrapped raster CSV for %s from %s',
                                 obs_month, legacy_uri)
                    if cached_raster_csv:
                        _copy_file_atomic(local_raster_csv, cached_raster_csv)
                    return local_raster_csv, ee_module
                os.remove(local_raster_csv)

    if ee_module is None:
        ee_module = init_earth_engine(ee_project)

    tifs = download_earthengine_tiles(
        output_dir=output_dir,
        start_date=start_date,
        end_date=end_date,
        bounds_str=bounds_str,
        tile_size_deg=tile_size_deg,
        scale=scale,
        water_threshold=water_threshold,
        land_mask_asset=land_mask_asset,
        ee_project=ee_project,
        skip_existing=skip_existing,
        max_workers=max_workers,
        ee_module=ee_module,
    )
    if not convert_to_csv:
        return None, ee_module

    raster_csv = convert_geotiffs_to_raster_csv(
        geotiff_files=tifs,
        output_dir=output_dir,
        start_date=start_date,
        subprocess_timeout=subprocess_timeout,
    )
    if raster_csv and cached_raster_csv:
        _copy_file_atomic(raster_csv, cached_raster_csv)
        logging.info('Persisted raster CSV for %s to cache: %s', obs_month,
                     cached_raster_csv)
    return raster_csv, ee_module


def _persist_annual_s2_svobs(
    year: str,
    raster_csvs: List[str],
    cache_dir: str,
) -> Optional[str]:
    """Persists a year's consolidated S2 SVObs CSV to cache for rollover carry-forward."""
    if not cache_dir or not raster_csvs:
        return None
    cache_annual_dir = os.path.join(cache_dir, 'annual_svobs')
    os.makedirs(cache_annual_dir, exist_ok=True)
    dest = os.path.join(cache_annual_dir, f'dw_flood_s2_{year}.csv')
    _consolidate_s2_svobs_csvs(raster_csvs, dest)
    logging.info('Persisted annual S2 SVObs for %s to cache: %s', year, dest)
    return dest


def _extract_months_from_csv(csv_path: str) -> Set[str]:
    """Returns the set of YYYY-MM observation months present in csv_path."""
    if not _is_nonempty_file(csv_path):
        return set()
    months: Set[str] = set()
    with open(csv_path, 'r', encoding='utf-8', newline='') as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if not header:
            return set()
        date_idx = None
        for col_name in ('observationDate', 'date'):
            if col_name in header:
                date_idx = header.index(col_name)
                break
        if date_idx is None:
            return set()
        for row in reader:
            if len(row) > date_idx:
                month = row[date_idx].strip()[:7]
                if len(month) == 7 and month[4] == '-':
                    months.add(month)
    return months


def _collect_prior_year_s2_svobs_csvs(
    cache_dir: str,
    active_years: List[str],
) -> List[str]:
    """Returns cached prior-year annual CSVs plus any uncovered monthly raster CSVs.

    Inspects the actual YYYY-MM months present in each annual_svobs CSV so a
    partial annual snapshot (e.g., Jan-Nov if a January run failed after caching
    December's raster CSV) does not shadow uncovered months in raster_csv/.
    """
    if not cache_dir:
        return []
    active_set = set(active_years)
    carried: List[str] = []
    covered_months: Set[str] = set()
    cache_annual_dir = os.path.join(cache_dir, 'annual_svobs')
    for path in sorted(
            glob.glob(os.path.join(cache_annual_dir, 'dw_flood_s2_*.csv'))):
        basename = os.path.basename(path)
        year = basename.removeprefix('dw_flood_s2_').removesuffix('.csv')
        if year and year not in active_set:
            months = _extract_months_from_csv(path)
            if months:
                carried.append(path)
                covered_months.update(months)

    # Include any prior-year cached monthly raster CSV whose month is not
    # already covered by annual_svobs (handles both missing annual_svobs and
    # partial annual snapshots such as a failed January rollover).
    cache_raster_dir = os.path.join(cache_dir, 'raster_csv')
    for path in sorted(
            glob.glob(os.path.join(cache_raster_dir, 'dw_flood_????-??.csv'))):
        basename = os.path.basename(path)
        obs_month = basename.removeprefix('dw_flood_').removesuffix('.csv')
        year = obs_month[:4]
        if (year.isdigit() and year not in active_set and
                obs_month not in covered_months and _csv_has_data_rows(path)):
            carried.append(path)
    return carried


def main(_):
    start_default, end_default = default_ytd_date_range()
    is_default_ytd = not _FLAGS.start_date and not _FLAGS.end_date
    start_date = _FLAGS.start_date or start_default
    end_date = _FLAGS.end_date or end_default
    output_dir = os.path.abspath(_FLAGS.output_dir)
    consolidated_path = os.path.abspath(
        os.path.join(output_dir, _FLAGS.consolidated_csv))
    places_mcf = os.path.abspath(_FLAGS.places_mcf) if _FLAGS.places_mcf else ''
    cache_dir = _resolve_effective_cache_dir(_FLAGS.cache_dir)
    use_global_cache = _FLAGS.use_gcs_cache and _is_default_global_bounds(
        _FLAGS.bounds)
    effective_cache_dir = cache_dir if use_global_cache else ''

    month_ranges = iter_month_ranges(start_date, end_date)
    os.makedirs(output_dir, exist_ok=True)
    if not _FLAGS.skip_existing:
        _clean_local_intermediates(
            output_dir,
            places_mcf=places_mcf,
            output_csv=consolidated_path,
        )
    logging.info(
        'DynamicWorld_Floods download: start=%s, end=%s (%d months), '
        'bounds=%s, cache_dir=%s, use_gcs_cache=%s, skip_existing=%s, '
        'places_mcf=%s, out=%s',
        start_date,
        end_date,
        len(month_ranges),
        _FLAGS.bounds,
        cache_dir or '<none>',
        _FLAGS.use_gcs_cache,
        _FLAGS.skip_existing,
        places_mcf or '<disabled>',
        output_dir,
    )

    ee_module = None
    raster_csvs_by_year: Dict[str, List[str]] = {}

    for m_start, m_end in month_ranges:
        logging.info('Processing month window [%s, %s)', m_start, m_end)
        raster_csv, ee_module = resolve_or_download_month_raster_csv(
            output_dir=output_dir,
            start_date=m_start,
            end_date=m_end,
            bounds_str=_FLAGS.bounds,
            tile_size_deg=_FLAGS.tile_size_deg,
            scale=_FLAGS.scale,
            water_threshold=_FLAGS.water_threshold,
            land_mask_asset=_FLAGS.land_mask_asset,
            ee_project=_FLAGS.ee_project,
            skip_existing=_FLAGS.skip_existing,
            use_gcs_cache=_FLAGS.use_gcs_cache,
            max_workers=_FLAGS.max_workers,
            convert_to_csv=_FLAGS.convert_to_csv,
            cache_dir=cache_dir,
            legacy_raster_gcs_prefix=_FLAGS.legacy_raster_gcs_prefix,
            subprocess_timeout=_FLAGS.subprocess_timeout_secs,
            ee_module=ee_module,
        )
        if raster_csv:
            raster_csvs_by_year.setdefault(m_start[:4], []).append(raster_csv)

    if _FLAGS.convert_to_csv:
        all_svobs_csvs: List[str] = []
        active_years = sorted(raster_csvs_by_year.keys())
        for year in active_years:
            csv_list = raster_csvs_by_year[year]
            all_svobs_csvs.extend(csv_list)
            is_ytd_for_year = any(
                os.path.basename(p) == f'dw_flood_{year}-01.csv'
                for p in csv_list)
            if effective_cache_dir and is_default_ytd and is_ytd_for_year:
                _persist_annual_s2_svobs(year, csv_list, effective_cache_dir)

        if _FLAGS.carry_forward_prior_years and effective_cache_dir:
            prior_csvs = _collect_prior_year_s2_svobs_csvs(
                effective_cache_dir, active_years)
            if prior_csvs:
                logging.info('Carrying forward %d cached prior-year CSV(s): %s',
                             len(prior_csvs), prior_csvs)
                all_svobs_csvs = prior_csvs + all_svobs_csvs

        row_count = _consolidate_s2_svobs_csvs(
            all_svobs_csvs,
            consolidated_path,
            places_mcf=places_mcf,
            filter_existing_kg_places=_FLAGS.filter_existing_kg_places,
            cache_dir=effective_cache_dir,
            kg_check_batch_size=_FLAGS.kg_check_batch_size,
            kg_check_workers=_FLAGS.kg_check_workers,
        )
        if row_count == 0:
            raise RuntimeError(
                f'Consolidated S2 SVObs CSV {consolidated_path} has 0 rows')
        logging.info(
            'Wrote %d consolidated S2 Level-13 SVObs rows across %d months to %s',
            row_count,
            len(month_ranges),
            consolidated_path,
        )


if __name__ == '__main__':
    _define_flags()
    app.run(main)
