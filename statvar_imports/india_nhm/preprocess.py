# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Syncs staged HMIS Excel/HTML workbooks from GCS and normalizes them for StatVarProcessor.

MoHFW's HMIS portal (https://hmis.mohfw.gov.in/#!/standardReports) is geo-fenced
and serves reports interactively, so raw annual State-wise (.xls/.xlsx) and
District-wise (.xlsx/.xls) workbooks are downloaded manually from an India-based
network and staged verbatim under:
  gs://unresolved_mcf/india_nhm/raw_source_files/states/
  gs://unresolved_mcf/india_nhm/raw_source_files/districts/

This script:
1. Syncs the verbatim raw workbooks from GCS into local raw_files/{states,districts}/.
2. Parses multi-header HMIS tables across all available financial years dynamically.
3. Normalizes indicator headers into lowercase punctuation-free keys matching
   india_nhm_pvmap.csv so stat_var_processor.py performs all StatVar, scalingFactor,
   measurementMethod, and observationPeriod mappings.
4. Maps Indian Country/States/UTs via INDIA_STATE_ISO_CODES -> INDIA_ISO_TO_DCID
   and disambiguates Indian Districts by inferred/explicit state against
   india_nhm_lgd_districts.csv to emit canonical Data Commons DCIDs directly.
5. Atomically writes input_files/india_nhm_states.csv and input_files/india_nhm_districts.csv.
"""

from collections.abc import Callable
import csv
import os
import sys
import tempfile
from typing import Dict, List, Sequence, Set, Tuple

from absl import app
from absl import flags
from absl import logging

_MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(_MODULE_DIR))
_UTIL_DIR = os.path.join(_REPO_ROOT, 'util')
for _path in (_REPO_ROOT, _UTIL_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import file_util

from statvar_imports.india_nhm import geo_resolver
from statvar_imports.india_nhm import workbook_parser

# Public and test-facing re-exports from helper modules.
INDIA_STATE_ISO_CODES = geo_resolver.INDIA_STATE_ISO_CODES
INDIA_ISO_TO_DCID = geo_resolver.INDIA_ISO_TO_DCID
INDIA_ISO_TO_LGD_STATE_NAME = geo_resolver.INDIA_ISO_TO_LGD_STATE_NAME
LgdDistrictResolver = geo_resolver.LgdDistrictResolver
parse_fiscal_year_metadata = workbook_parser.parse_fiscal_year_metadata
normalize_indicator_key = workbook_parser.normalize_indicator_key
_parse_state_workbook = workbook_parser._parse_state_workbook
_parse_district_workbook = workbook_parser._parse_district_workbook

FLAGS = flags.FLAGS

_RESERVED_PVMAP_KEYS: Set[str] = {
    'PlaceKey',
    'Date',
    'Level:State',
    'Level:District',
}


def main(argv: Sequence[str]) -> None:
    del argv
    if not FLAGS.skip_gcs_sync:
        sync_raw_files_from_gcs(FLAGS.gcs_source_prefix, FLAGS.raw_dir)
    stats = process_all_workbooks(
        raw_dir=FLAGS.raw_dir,
        output_dir=FLAGS.output_dir,
        pv_map_path=FLAGS.pv_map_path,
        lgd_csv_path=FLAGS.lgd_csv_path,
    )
    logging.info('IndiaNHM preprocessing complete: %s', stats)


def process_all_workbooks(
    raw_dir: str,
    output_dir: str,
    pv_map_path: str,
    lgd_csv_path: str,
) -> Dict[str, int]:
    """Normalizes all State and District HMIS workbooks into StatVarProcessor input CSVs."""
    ordered_keys = load_target_indicator_keys(pv_map_path)
    target_key_set = set(ordered_keys)
    resolver = LgdDistrictResolver(lgd_csv_path)

    state_files = _discover_workbooks(os.path.join(raw_dir, 'states'))
    state_row_count, _ = _aggregate_and_write_level(
        level_name='state',
        workbooks=state_files,
        parse_workbook=lambda fp:
        (_parse_state_workbook(fp, target_key_set), 0),
        ordered_keys=ordered_keys,
        target_key_set=target_key_set,
        output_path=os.path.join(output_dir, 'india_nhm_states.csv'),
    )

    district_files = _discover_workbooks(os.path.join(raw_dir, 'districts'))
    district_row_count, total_excluded_subdistricts = (
        _aggregate_and_write_level(
            level_name='district',
            workbooks=district_files,
            parse_workbook=lambda fp: _parse_district_workbook(
                fp, target_key_set, resolver),
            ordered_keys=ordered_keys,
            target_key_set=target_key_set,
            output_path=os.path.join(output_dir, 'india_nhm_districts.csv'),
        ))

    return {
        'state_files': len(state_files),
        'state_rows': state_row_count,
        'district_files': len(district_files),
        'district_rows': district_row_count,
        'excluded_subdistrict_rows': total_excluded_subdistricts,
    }


def sync_raw_files_from_gcs(gcs_prefix: str,
                            local_raw_dir: str) -> Dict[str, int]:
    """Copies verbatim raw State and District HMIS workbooks from GCS to local_raw_dir."""
    counts: Dict[str, int] = {'states': 0, 'districts': 0}
    prefix = gcs_prefix.rstrip('/')
    for subdir in ('states', 'districts'):
        dst_dir = os.path.join(local_raw_dir, subdir)
        os.makedirs(dst_dir, exist_ok=True)
        matched: List[str] = []
        for ext in ('*.xls', '*.xlsx'):
            pattern = f'{prefix}/{subdir}/{ext}'
            matched.extend(file_util.file_get_matching(pattern))
        matched = sorted(set(matched))
        if not matched:
            raise FileNotFoundError(
                f'No raw .xls/.xlsx workbooks found under {prefix}/{subdir}/')
        for src_uri in matched:
            filename = os.path.basename(src_uri)
            dst_path = os.path.join(dst_dir, filename)
            logging.info('Copying %s -> %s', src_uri, dst_path)
            file_util.file_copy(src_uri, dst_path)
            counts[subdir] += 1
    logging.info(
        'Synced %d state and %d district raw workbooks from %s',
        counts['states'],
        counts['districts'],
        gcs_prefix,
    )
    return counts


def load_target_indicator_keys(pv_map_path: str) -> List[str]:
    """Loads ordered normalized HMIS indicator keys from india_nhm_pvmap.csv."""
    keys: List[str] = []
    seen: Set[str] = set()
    with open(pv_map_path, mode='r', encoding='utf-8', newline='') as f:
        reader = csv.reader(f)
        for row in reader:
            if not row:
                continue
            key = row[0].strip()
            if not key or key.startswith('#') or key in _RESERVED_PVMAP_KEYS:
                continue
            if key not in seen:
                keys.append(key)
                seen.add(key)
    if not keys:
        raise ValueError(f'No indicator keys found in PV map: {pv_map_path}')
    return keys


def _define_flags() -> None:
    """Defines CLI flags when preprocess.py is executed as a script."""
    flags.DEFINE_string(
        'gcs_source_prefix',
        'gs://unresolved_mcf/india_nhm/raw_source_files',
        'GCS prefix containing states/ and districts/ raw HMIS workbooks.',
    )
    flags.DEFINE_boolean(
        'skip_gcs_sync',
        False,
        'If true, skip copying raw workbooks from GCS and read directly from --raw_dir.',
    )
    flags.DEFINE_string(
        'raw_dir',
        os.path.join(_MODULE_DIR, 'raw_files'),
        'Local directory storing verbatim raw HMIS workbooks under states/ and districts/.',
    )
    flags.DEFINE_string(
        'output_dir',
        os.path.join(_MODULE_DIR, 'input_files'),
        'Directory where normalized CSVs for stat_var_processor.py are written.',
    )
    flags.DEFINE_string(
        'pv_map_path',
        os.path.join(_MODULE_DIR, 'india_nhm_pvmap.csv'),
        'Path to india_nhm_pvmap.csv used to determine target normalized HMIS indicator keys.',
    )
    flags.DEFINE_string(
        'lgd_csv_path',
        os.path.join(_MODULE_DIR, 'india_nhm_lgd_districts.csv'),
        'Path to the Local Government Directory (LGD) district crosswalk CSV.',
    )


def _discover_workbooks(directory: str) -> List[str]:
    """Returns sorted list of .xls/.xlsx files in directory."""
    if not os.path.isdir(directory):
        raise FileNotFoundError(
            f'Raw workbook directory does not exist: {directory}')
    files = [
        os.path.join(directory, name)
        for name in sorted(os.listdir(directory))
        if os.path.splitext(name)[1].lower() in (
            '.xls', '.xlsx') and not name.startswith('~$')
    ]
    if not files:
        raise FileNotFoundError(f'No .xls/.xlsx workbooks found in {directory}')
    return files


def _aggregate_and_write_level(
    level_name: str,
    workbooks: Sequence[str],
    parse_workbook: Callable[[str], Tuple[List[Dict[str, str]], int]],
    ordered_keys: Sequence[str],
    target_key_set: Set[str],
    output_path: str,
) -> Tuple[int, int]:
    """Parses, deduplicates, and atomically writes all workbooks for one level."""
    all_rows: List[Dict[str, str]] = []
    seen_keys: Set[Tuple[str, str]] = set()
    used_keys: Set[str] = set()
    total_excluded = 0
    for filepath in workbooks:
        file_rows, excluded_cnt = parse_workbook(filepath)
        total_excluded += excluded_cnt
        for row in file_rows:
            key = (row['PlaceKey'], row['Date'])
            if key in seen_keys:
                raise ValueError(
                    f'Duplicate {level_name} observation key {key} across files ({filepath})'
                )
            seen_keys.add(key)
            used_keys.update(col for col in row if col in target_key_set)
            all_rows.append(row)
    columns = ['Level', 'PlaceKey', 'Date'
              ] + [k for k in ordered_keys if k in used_keys]
    _atomic_write_csv(output_path, columns, all_rows)
    excluded_note = (
        f'; excluded {total_excluded} sub-district health zone rows'
        if level_name == 'district' else '')
    logging.info(
        'Wrote %d %s rows across %d workbooks (%d indicator columns%s) to %s',
        len(all_rows),
        level_name,
        len(workbooks),
        len(columns) - 3,
        excluded_note,
        output_path,
    )
    return len(all_rows), total_excluded


def _atomic_write_csv(
    output_path: str,
    fieldnames: Sequence[str],
    rows: Sequence[Dict[str, str]],
) -> None:
    """Writes rows atomically to output_path via a temporary file and os.replace."""
    output_dir = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(output_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=output_dir, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for row in rows:
                writer.writerow(row)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, output_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


if __name__ == '__main__':
    _define_flags()
    app.run(main)
