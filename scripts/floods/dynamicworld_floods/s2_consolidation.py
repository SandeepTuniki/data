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
"""S2 Level-13 SVObs consolidation, KG place filtering, and shared I/O helpers."""

from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent import futures
import contextlib
import csv
import os
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple, TypeVar

from absl import logging

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_SCRIPT_DIR)))
_UTIL_DIR = os.path.join(_REPO_ROOT, 'util')

_PROVENANCE_DCID = 'dc/base/DynamicWorld_Floods'
_KG_CACHE_FILENAME = 'known_kg_s2_cells.txt'
_DEFAULT_KG_CHECK_BATCH_SIZE = 1000
_DEFAULT_KG_CHECK_WORKERS = 8
_S2_SVOBS_HEADER = [
    'observationAbout',
    'observationDate',
    'observationPeriod',
    'area',
]

_THREAD_LOCAL = threading.local()

_T = TypeVar('_T')
_R = TypeVar('_R')


def _is_nonempty_file(path: str) -> bool:
    """Returns True if path exists as a file with non-zero byte size."""
    return bool(path) and os.path.isfile(path) and os.path.getsize(path) > 0


def _csv_has_data_rows(csv_path: str) -> bool:
    """Returns True if csv_path exists and has at least one non-header row."""
    if not _is_nonempty_file(csv_path):
        return False
    with open(csv_path, 'r', encoding='utf-8', newline='') as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if not header:
            return False
        return next(reader, None) is not None


@contextlib.contextmanager
def _atomic_write_path(target_path: str) -> Iterator[str]:
    """Yields a PID-suffixed temp path and atomically replaces target_path."""
    parent_dir = os.path.dirname(target_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    tmp_path = f'{target_path}.tmp.{os.getpid()}'
    try:
        yield tmp_path
        os.replace(tmp_path, target_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _map_concurrent(
    worker_fn: Callable[[_T], _R],
    items: Sequence[_T],
    max_workers: int,
) -> List[_R]:
    """Applies worker_fn over items sequentially or via ThreadPoolExecutor in order."""
    if not items:
        return []
    workers = max(1, min(max_workers, len(items)))
    if workers == 1:
        return [worker_fn(item) for item in items]
    results: Dict[int, _R] = {}
    with futures.ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_idx = {
            executor.submit(worker_fn, item): idx
            for idx, item in enumerate(items)
        }
        for future in futures.as_completed(future_to_idx):
            results[future_to_idx[future]] = future.result()
    return [results[idx] for idx in range(len(items))]


def _first_nonempty(
    row: Mapping[str, Optional[str]],
    *keys: str,
    default: str = '',
) -> str:
    """Returns the first truthy value among keys in row, stripped, or default."""
    for key in keys:
        value = row.get(key)
        if value:
            return value.strip()
    return default


def _normalize_s2_dcid(place_id: str) -> str:
    """Ensures S2 cell IDs carry the dcid: prefix matching prod flood-svobs.tmcf."""
    cleaned = place_id.strip()
    if cleaned.startswith('s2CellId/'):
        return f'dcid:{cleaned}'
    return cleaned


def _get_dc_client():
    """Returns a reusable per-thread DataCommonsClient for KG lookups."""
    if _UTIL_DIR not in sys.path:
        sys.path.append(_UTIL_DIR)
    import dc_api_wrapper  # pylint: disable=import-outside-toplevel

    client = getattr(_THREAD_LOCAL, 'dc_client', None)
    if client is None:
        client = dc_api_wrapper.get_datacommons_client()
        _THREAD_LOCAL.dc_client = client
    return client


def _load_known_kg_s2_cells(cache_dir: str) -> Set[str]:
    """Loads cached external-KG S2 cell DCIDs from cache_dir if present."""
    if not cache_dir:
        return set()
    cache_path = os.path.join(cache_dir, _KG_CACHE_FILENAME)
    if not os.path.isfile(cache_path):
        return set()
    known: Set[str] = set()
    with open(cache_path, 'r', encoding='utf-8') as fh:
        for line in fh:
            dcid = _normalize_s2_dcid(line)
            if dcid:
                known.add(dcid)
    return known


def _save_known_kg_s2_cells(cache_dir: str, known_dcids: Set[str]) -> None:
    """Persists external-KG S2 cell DCIDs atomically to cache_dir."""
    if not cache_dir:
        return
    cache_path = os.path.join(cache_dir, _KG_CACHE_FILENAME)
    with _atomic_write_path(cache_path) as tmp_path, open(
            tmp_path, 'w', encoding='utf-8') as fh:
        for dcid in sorted(known_dcids):
            fh.write(f'{dcid}\n')


def _query_kg_existing_s2_batch(
    batch_bare_dcids: List[str],
    retry_tries: int = 4,
    retry_delay: int = 2,
    retry_backoff: int = 2,
    get_dc_client: Optional[Callable[[], Any]] = None,
) -> Set[str]:
    """Returns normalized DCIDs in batch already defined in external KG provenances."""
    client_factory = get_dc_client or _get_dc_client
    current_delay = retry_delay
    last_error = None
    for attempt in range(1, retry_tries + 1):
        try:
            client = client_factory()
            resp = client.node.fetch(
                node_dcids=batch_bare_dcids,
                expression='->typeOf',
                all_pages=True,
            )
            data = resp.to_dict().get('data', {})
            existing: Set[str] = set()
            for bare_dcid in batch_bare_dcids:
                nodes = (data.get(bare_dcid,
                                  {}).get('arcs', {}).get('typeOf',
                                                          {}).get('nodes', []))
                if any(
                        node.get('provenanceId') != _PROVENANCE_DCID
                        for node in nodes):
                    existing.add(_normalize_s2_dcid(bare_dcid))
            return existing
        except Exception as exc:  # pylint: disable=broad-except
            last_error = exc
            logging.warning(
                'KG existence lookup batch (%d dcids) attempt %d/%d failed: %s',
                len(batch_bare_dcids),
                attempt,
                retry_tries,
                exc,
            )
            if attempt < retry_tries:
                time.sleep(current_delay)
                current_delay *= retry_backoff
    raise RuntimeError(
        f'Failed KG existence lookup after {retry_tries} attempts: {last_error}'
    ) from last_error


def _filter_missing_kg_s2_dcids(
    s2_cell_dcids: List[str],
    cache_dir: str = '',
    batch_size: int = _DEFAULT_KG_CHECK_BATCH_SIZE,
    max_workers: int = _DEFAULT_KG_CHECK_WORKERS,
    get_dc_client: Optional[Callable[[], Any]] = None,
) -> List[str]:
    """Filters out S2 cells already present in other Data Commons KG provenances."""
    unique_set = {_normalize_s2_dcid(d) for d in s2_cell_dcids if d}
    if not unique_set:
        return []

    known_existing = _load_known_kg_s2_cells(cache_dir)
    uncached = unique_set - known_existing
    cached_hits = len(unique_set) - len(uncached)
    to_query = [d.removeprefix('dcid:') for d in sorted(uncached)]

    newly_existing: Set[str] = set()
    if to_query:
        size = max(1, batch_size)
        batches = [to_query[i:i + size] for i in range(0, len(to_query), size)]

        def _query_batch(batch: List[str]) -> Set[str]:
            return _query_kg_existing_s2_batch(batch,
                                               get_dc_client=get_dc_client)

        for found in _map_concurrent(_query_batch, batches, max_workers):
            newly_existing.update(found)

    if newly_existing:
        known_existing.update(newly_existing)
        _save_known_kg_s2_cells(cache_dir, known_existing)

    missing = sorted(uncached - newly_existing)
    logging.info(
        'Filtered S2 place nodes against KG: total=%d, existing_in_kg=%d '
        '(cached=%d, queried_existing=%d), emitting_missing=%d',
        len(unique_set),
        len(unique_set) - len(missing),
        cached_hits,
        len(newly_existing),
        len(missing),
    )
    return missing


def _write_s2_places_mcf(
    s2_cell_dcids: List[str],
    output_mcf: str,
) -> int:
    """Writes S2 cell place nodes with Level-10 containedInPlace atomically."""
    import s2sphere  # pylint: disable=import-outside-toplevel

    unique_dcids = sorted({_normalize_s2_dcid(d) for d in s2_cell_dcids if d})
    with _atomic_write_path(output_mcf) as tmp_path, open(
            tmp_path, 'w', encoding='utf-8') as fh:
        for dcid in unique_dcids:
            token = dcid.removeprefix('dcid:').removeprefix('s2CellId/')
            try:
                cell_id = s2sphere.CellId(int(token, 16))
            except ValueError as exc:
                raise ValueError(f'Invalid S2 cell DCID: {dcid!r}') from exc
            if not cell_id.is_valid():
                raise ValueError(f'Invalid S2 cell DCID: {dcid!r}')
            level = cell_id.level()
            cell_hex = f'{cell_id.id():#018x}'
            lines = [
                f'Node: dcid:s2CellId/{cell_hex}',
                f'typeOf: dcid:S2CellLevel{level}',
            ]
            if level > 10:
                parent_hex = f'{cell_id.parent(10).id():#018x}'
                lines.append(f'containedInPlace: dcid:s2CellId/{parent_hex}')
            lines.append(f'name: "Level {level} S2 Cell {cell_hex}"')
            fh.write('\n'.join(lines) + '\n\n')
    return len(unique_dcids)


def _consolidate_s2_svobs_csvs(
    csv_files: List[str],
    output_csv: str,
    places_mcf: str = '',
    filter_existing_kg_places: bool = False,
    cache_dir: str = '',
    kg_check_batch_size: int = _DEFAULT_KG_CHECK_BATCH_SIZE,
    kg_check_workers: int = _DEFAULT_KG_CHECK_WORKERS,
    get_dc_client: Optional[Callable[[], Any]] = None,
) -> int:
    """Merges monthly S2 Level-13 raster CSVs and annual SVObs CSVs deterministically.

    Accepts either raw raster_to_csv.py CSVs (`s2CellId`, `date`, `area`) or
    already-consolidated annual SVObs CSVs (`observationAbout`, `observationDate`,
    `observationPeriod`, `area`). Logs a warning on identical duplicates and
    raises ValueError on conflicting duplicates. When `places_mcf` is provided,
    also writes `S2CellLevel13` place nodes for all unique observed S2 cells.
    """
    seen_rows: Dict[Tuple[str, str, str], str] = {}
    rows_out: List[List[str]] = []
    duplicate_count = 0

    for csv_file in sorted(csv_files):
        if not _csv_has_data_rows(csv_file):
            continue
        with open(csv_file, 'r', encoding='utf-8', newline='') as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                place = _normalize_s2_dcid(
                    _first_nonempty(row, 'observationAbout', 's2CellId'))
                obs_date = _first_nonempty(row, 'observationDate', 'date')
                obs_period = _first_nonempty(row,
                                             'observationPeriod',
                                             default='P1M')
                area = _first_nonempty(row, 'area')
                if not all((place, obs_date, area)):
                    continue
                key = (place, obs_date, obs_period)
                if key in seen_rows:
                    if seen_rows[key] != area:
                        logging.error(
                            'Conflicting duplicate S2 SVObs key %s in %s: '
                            'existing=%s vs new=%s',
                            key,
                            csv_file,
                            seen_rows[key],
                            area,
                        )
                        raise ValueError(
                            f'Conflicting duplicate S2 SVObs for key {key}: '
                            f'{seen_rows[key]} vs {area}')
                    duplicate_count += 1
                    continue
                seen_rows[key] = area
                rows_out.append([place, obs_date, obs_period, area])

    if duplicate_count:
        logging.warning(
            'Skipped %d identical duplicate S2 SVObs row(s) while consolidating %s',
            duplicate_count,
            output_csv,
        )

    rows_out.sort(key=lambda r: (r[1], r[0], r[2]))
    with _atomic_write_path(output_csv) as tmp_path, open(tmp_path,
                                                          'w',
                                                          encoding='utf-8',
                                                          newline='') as fh:
        writer = csv.writer(fh)
        writer.writerow(_S2_SVOBS_HEADER)
        writer.writerows(rows_out)

    if places_mcf and rows_out:
        place_dcids = [k[0] for k in seen_rows]
        if filter_existing_kg_places:
            place_dcids = _filter_missing_kg_s2_dcids(
                place_dcids,
                cache_dir=cache_dir,
                batch_size=kg_check_batch_size,
                max_workers=kg_check_workers,
                get_dc_client=get_dc_client,
            )
        place_count = _write_s2_places_mcf(place_dcids, places_mcf)
        logging.info('Wrote %d unique S2 place nodes to %s', place_count,
                     places_mcf)
    return len(rows_out)
