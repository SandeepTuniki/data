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
"""Runs stat_var_processor.py concurrently over normalized CSV shards and merges outputs.

Works around tools/statvar_importer/stat_var_processor.py:parallel_process()
blocking serially on each shard (task.get() inside submission loop) and avoids
redundant GCS downloads of --existing_statvar_mcf across worker processes by
staging remote MCFs locally once before fanning out.
"""

import concurrent.futures
import contextlib
import csv
import glob
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Dict, List, Optional, Set, Tuple
import zlib

from absl import app
from absl import flags
from absl import logging

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPT_DIR, '..', '..', '..'))
for _path in (_REPO_ROOT, os.path.join(_REPO_ROOT, 'util'),
              os.path.join(_REPO_ROOT, 'tools', 'statvar_importer')):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import file_util

from statvar_imports.us_census.economic_census import output_merger

FLAGS = flags.FLAGS

_SVP_SCRIPT = os.path.join(_REPO_ROOT, 'tools', 'statvar_importer',
                           'stat_var_processor.py')

CENSUS_DIVISIONS = output_merger.CENSUS_DIVISIONS
merge_shard_csvs = output_merger.merge_shard_csvs
merge_shard_tmcf = output_merger.merge_shard_tmcf
merge_shard_counters = output_merger.merge_shard_counters
merge_outputs_by_division = output_merger.merge_outputs_by_division
finalize_statvar_and_schema_mcfs = (
    output_merger.finalize_statvar_and_schema_mcfs)
_validate_merged_counters = output_merger._validate_merged_counters
_format_worker_error = output_merger._format_worker_error
_load_existing_dcids = output_merger._load_existing_dcids
_extract_division_from_shard_path = (
    output_merger._extract_division_from_shard_path)
_dedup_mcf_blocks_to_file = output_merger._dedup_mcf_blocks_to_file
_validate_statvar_dcids = output_merger._validate_statvar_dcids


def _define_flags() -> None:
    """Defines CLI flags for parallel StatVar Processor execution."""
    flags.DEFINE_string(
        'input_glob',
        os.path.join(_SCRIPT_DIR, 'input_files', 'shards', '*.csv'),
        'Glob pattern or comma-separated paths of normalized input CSV shards.',
    )
    flags.DEFINE_string(
        'pv_map',
        os.path.join(_SCRIPT_DIR, 'us_economic_census_pvmap.csv'),
        'Path(s) to PV map CSV file(s) passed to stat_var_processor.py.',
    )
    flags.DEFINE_string(
        'config_file',
        os.path.join(_SCRIPT_DIR, 'us_economic_census_metadata.csv'),
        'Path to config/metadata CSV file passed to stat_var_processor.py.',
    )
    flags.DEFINE_string(
        'existing_statvar_mcf',
        'gs://unresolved_mcf/scripts/statvar/stat_vars.mcf',
        'Comma-separated existing StatVar MCF paths (local or gs://).',
    )
    flags.DEFINE_string(
        'output_path',
        os.path.join(_SCRIPT_DIR, 'output', 'us_economic_census'),
        'Output file prefix for merged or per-division .csv/.tmcf and shared '
        '_stat_vars.mcf.',
    )
    flags.DEFINE_string(
        'output_counters',
        os.path.join(_SCRIPT_DIR, 'counters',
                     'us_economic_census_counters.csv'),
        'Path to merged counters CSV file.',
    )
    flags.DEFINE_integer(
        'workers',
        0,
        'Max parallel stat_var_processor.py worker processes (0 = auto).',
    )
    flags.DEFINE_integer(
        'max_rows_per_shard',
        60000,
        'Maximum data rows per worker shard before splitting by LOCATION_DCID '
        'hash to prevent large-state stragglers (0 disables splitting).',
    )
    flags.DEFINE_boolean(
        'shard_output_by_division',
        True,
        'If True, emit deterministic per-US-Census-Division .csv and .tmcf '
        'files (<output_path>_<division>.csv/.tmcf) matching manifest.json '
        'import_inputs so genmcf, differ, and validation run per shard.',
    )
    flags.DEFINE_integer(
        'log_level',
        0,
        'Log level forwarded to stat_var_processor.py.',
    )
    flags.DEFINE_integer(
        'log_every_n',
        10000,
        'Log sampling interval forwarded to stat_var_processor.py.',
    )


_POP_TYPE_RE = re.compile(r'^populationType:\s*(?:dcid:|dcs:)?(\S+)',
                          re.MULTILINE)
_DC_NAMESPACE_RE = re.compile(r'^(?:dcid|dcs):')


def _strip_dc_namespace(value: str) -> str:
    """Strips optional dcid:/dcs: prefix from a Data Commons identifier."""
    cleaned = value.strip().strip('"\'')
    return _DC_NAMESPACE_RE.sub('', cleaned)


def _extract_pvmap_population_types(pv_map: str) -> Set[str]:
    """Extracts all populationType values declared across PV map CSV files."""
    pop_types: Set[str] = set()
    for path in output_merger.split_csv_arg(pv_map):
        if not os.path.exists(path):
            continue
        with open(path, 'r', encoding='utf-8', newline='') as fp:
            for row in csv.reader(fp):
                if not row or row[0].strip().startswith('#'):
                    continue
                for idx in range(1, len(row) - 1, 2):
                    if row[idx].strip() == 'populationType':
                        val = _strip_dc_namespace(row[idx + 1])
                        if val and '{' not in val:
                            pop_types.add(val)
    return pop_types


def _filter_mcf_by_population_types(
        src_path: str, dst_path: str,
        population_types: Set[str]) -> Tuple[int, int]:
    """Filters an MCF file to nodes matching population_types (or non-SV nodes).

    Preserves every node whose populationType is in population_types and any
    node without a populationType property, dropping unrelated StatVars so each
    SVP worker loads a compact MCF in ~2s instead of ~50s.
    """
    kept = 0
    total = 0

    with open(dst_path, 'w', encoding='utf-8') as fout:
        for text in output_merger.iter_mcf_blocks(src_path):
            total += 1
            match = _POP_TYPE_RE.search(text)
            if match is None or match.group(1).strip('"\'') in population_types:
                fout.write(text)
                if not text.endswith('\n\n'):
                    fout.write('\n')
                kept += 1
    return kept, total


def _resolve_input_shards(input_glob: str) -> List[str]:
    """Expands comma-separated globs/paths into a sorted list of shard files."""
    shards: List[str] = []
    for pattern in output_merger.split_csv_arg(input_glob):
        shards.extend(glob.glob(os.path.join(_SCRIPT_DIR, pattern)))
    shards = sorted(set(shards))
    if not shards:
        raise FileNotFoundError(
            f'No input CSV shards matched --input_glob={input_glob!r}')
    return shards


def _balance_shards(
    shards: List[str],
    work_dir: str,
    max_rows_per_shard: int = 60000,
) -> List[str]:
    """Splits oversized shards by LOCATION_DCID hash and sorts largest-first.

    Partitioning by LOCATION_DCID keeps all rows for a (year, place) in the
    same sub-shard so StatVar Processor duplicate/conflict checks stay intact.
    """
    balanced: List[Tuple[int, str]] = []
    split_dir = os.path.join(work_dir, 'split_shards')

    for shard_path in shards:
        with open(shard_path, 'r', encoding='utf-8', newline='') as fp:
            header_line = fp.readline()
            if not header_line:
                continue
            row_count = sum(1 for _ in fp)
        if row_count == 0:
            continue
        if max_rows_per_shard <= 0 or row_count <= max_rows_per_shard:
            balanced.append((row_count, shard_path))
            continue

        num_parts = math.ceil(row_count / max_rows_per_shard)
        os.makedirs(split_dir, exist_ok=True)
        stem = os.path.splitext(os.path.basename(shard_path))[0]
        part_paths = [
            os.path.join(split_dir, f'{stem}_p{idx:02d}.csv')
            for idx in range(num_parts)
        ]
        part_counts = [0] * num_parts
        with contextlib.ExitStack() as stack:
            part_fps = [
                stack.enter_context(
                    open(path, 'w', encoding='utf-8', newline=''))
                for path in part_paths
            ]
            for part_fp in part_fps:
                part_fp.write(header_line)
            header_cols = next(csv.reader([header_line]))
            loc_idx = (header_cols.index('LOCATION_DCID')
                       if 'LOCATION_DCID' in header_cols else 1)
            with open(shard_path, 'r', encoding='utf-8', newline='') as fp:
                fp.readline()
                for line in fp:
                    cols = next(csv.reader([line]))
                    key = cols[loc_idx] if loc_idx < len(cols) else line
                    part_idx = zlib.crc32(key.encode('utf-8')) % num_parts
                    part_fps[part_idx].write(line)
                    part_counts[part_idx] += 1

        for count, part_path in zip(part_counts, part_paths):
            if count > 0:
                balanced.append((count, part_path))
            elif os.path.exists(part_path):
                os.remove(part_path)

    # Largest-processing-time-first scheduling minimizes parallel tail latency.
    balanced.sort(key=lambda item: (-item[0], item[1]))
    return [path for _, path in balanced]


def _stage_existing_statvar_mcfs(
    existing_mcf: str,
    staging_dir: str,
    population_types: Optional[Set[str]] = None,
) -> str:
    """Downloads remote gs:// MCFs once and pre-filters to relevant pop types."""
    staged_paths: List[str] = []
    for idx, path in enumerate(output_merger.split_csv_arg(existing_mcf)):
        if path.startswith('gs://'):
            local_name = f'existing_statvars_{idx}_{os.path.basename(path)}'
            local_path = os.path.join(staging_dir, local_name)
            logging.info('Staging remote %s locally to %s...', path, local_path)
            file_util.file_copy(path, local_path)
            src_path = local_path
        else:
            src_path = os.path.join(_SCRIPT_DIR, path)

        if population_types and os.path.exists(src_path):
            filtered_name = (
                f'filtered_existing_statvars_{idx}_{os.path.basename(src_path)}'
            )
            filtered_path = os.path.join(staging_dir, filtered_name)
            kept, total = _filter_mcf_by_population_types(
                src_path, filtered_path, population_types)
            logging.info(
                'Filtered %s to %d/%d nodes matching populationTypes %s',
                os.path.basename(src_path),
                kept,
                total,
                sorted(population_types),
            )
            if src_path.startswith(staging_dir) and src_path != filtered_path:
                os.remove(src_path)
            staged_paths.append(filtered_path)
        else:
            staged_paths.append(src_path)
    return ','.join(staged_paths)


def _create_worker_config(config_file: str, work_dir: str) -> str:
    """Creates a worker metadata CSV that defers DC API filtering to Pass 2.

    Parallel shard workers still resolve existing StatVar DCIDs locally via
    --existing_statvar_mcf while disabling per-shard DC API lookups
    (output_only_new_statvars and generate_schema_mcf, which run once in Pass 2
    on the deduplicated StatVar union). Also disables resolve_places (places are
    pre-resolved in download.py), reconcile_nodes (canonical DCIDs come from
    --existing_statvar_mcf and the PV map; running reconciliation after Pass 1
    CSVs are written could desync CSV variableMeasured values), and spell_check
    (diagnostic-only), and clears dc_api_key/maps_api_key so
    stat_var_processor.py:setup_config() does not re-enable resolve_places=True.
    """
    worker_cfg = os.path.join(work_dir, 'worker_metadata.csv')
    with open(config_file, 'r', encoding='utf-8') as src:
        content = src.read()
    if content and not content.endswith('\n'):
        content += '\n'
    overrides = ('reconcile_nodes,False\n'
                 'output_only_new_statvars,False\n'
                 'generate_schema_mcf,False\n'
                 'spell_check,False\n'
                 'resolve_places,False\n'
                 'dc_api_key,""\n'
                 'maps_api_key,""\n')
    with open(worker_cfg, 'w', encoding='utf-8') as dst:
        dst.write(content + overrides)
    return worker_cfg


_PASS1_SUBPROCESS_SCRIPT = r"""
import json
import os
import runpy
import sys

repo_root, svp_script, extra_naics_path = sys.argv[1:4]
svp_args = sys.argv[4:]
for p in (repo_root, os.path.join(repo_root, 'util'),
          os.path.join(repo_root, 'tools', 'statvar_importer')):
    if p not in sys.path:
        sys.path.insert(0, p)

if extra_naics_path and os.path.exists(extra_naics_path):
    with open(extra_naics_path, 'r', encoding='utf-8') as fp:
        extra_codes = json.load(fp)
    if extra_codes:
        import naics_codes
        for code in extra_codes:
            naics_codes.NAICS_CODES.setdefault(code, code)

sys.argv = [svp_script, *svp_args]
runpy.run_path(svp_script, run_name='__main__')
"""


def _collect_unmapped_naics_codes(shard_paths: List[str]) -> List[str]:
    """Finds NAICS codes in input shards missing from util/naics_codes.py.

    Economic Census publishes 7- and 8-digit sub-industry NAICS codes that are
    not in util/naics_codes.py (which maps only 2-6 digit codes). Registering
    those codes in Pass 1 worker memory lets statvar_dcid_generator emit clean
    NAICS<code> DCIDs instead of raising TypeError and falling back to '/'
    DCIDs, without modifying shared util/ files.
    """
    import naics_codes

    known_codes = naics_codes.NAICS_CODES
    unmapped: Set[str] = set()
    for path in shard_paths:
        with open(path, 'r', encoding='utf-8', newline='') as fp:
            reader = csv.reader(fp)
            header = next(reader, None)
            if not header:
                continue
            naics_idx = header.index('NAICS') if 'NAICS' in header else 2
            for row in reader:
                if naics_idx >= len(row):
                    continue
                code = row[naics_idx].strip()
                if code and code not in known_codes:
                    unmapped.add(code)
    return sorted(unmapped)


def _run_svp_for_shard(
    shard_path: str,
    shard_out_prefix: str,
    shard_counters_path: str,
    pv_map: str,
    config_file: str,
    existing_statvar_mcf: str,
    worker_cwd: Optional[str] = None,
    log_level: int = 0,
    log_every_n: int = 10000,
    extra_naics_path: str = '',
) -> Tuple[str, str, str]:
    """Runs stat_var_processor.py on a single CSV shard."""
    svp_args = [
        f'--input_data={shard_path}',
        f'--pv_map={pv_map}',
        f'--config_file={config_file}',
        f'--output_path={shard_out_prefix}',
        f'--output_counters={shard_counters_path}',
        f'--log_level={log_level}',
        f'--log_every_n={log_every_n}',
    ]
    if existing_statvar_mcf:
        svp_args.append(f'--existing_statvar_mcf={existing_statvar_mcf}')

    if extra_naics_path:
        cmd = [
            sys.executable,
            '-c',
            _PASS1_SUBPROCESS_SCRIPT,
            _REPO_ROOT,
            _SVP_SCRIPT,
            extra_naics_path,
            *svp_args,
        ]
    else:
        cmd = [sys.executable, _SVP_SCRIPT, *svp_args]

    # Strip DC_API_KEY/MAPS_API_KEY in Pass 1 worker env so config_flags.py
    # never auto-enables resolve_places=True; Pass 2 keeps full env for API use.
    worker_env = {
        key: val
        for key, val in os.environ.items()
        if key not in ('DC_API_KEY', 'MAPS_API_KEY')
    }

    run_cwd = worker_cwd or _SCRIPT_DIR
    os.makedirs(run_cwd, exist_ok=True)
    shard_name = os.path.basename(shard_path)
    logging.info('Starting SVP worker for shard %s', shard_name)
    start_time = time.monotonic()
    result = subprocess.run(
        cmd,
        cwd=run_cwd,
        env=worker_env,
        capture_output=True,
        text=True,
        check=False,
    )
    elapsed = time.monotonic() - start_time
    if result.returncode != 0:
        tail = _format_worker_error(result.stderr, result.stdout)
        raise RuntimeError(
            f'stat_var_processor.py failed for shard {shard_path} '
            f'(exit code {result.returncode} after {elapsed:.1f}s):\n{tail}')
    logging.info('Finished SVP worker for shard %s in %.1fs', shard_name,
                 elapsed)
    return shard_path, shard_out_prefix, shard_counters_path


def run_parallel_svp(
    input_glob: str,
    pv_map: str,
    config_file: str,
    existing_statvar_mcf: str,
    output_path: str,
    output_counters: str,
    workers: int = 0,
    max_rows_per_shard: int = 60000,
    shard_output_by_division: bool = True,
    log_level: int = 0,
    log_every_n: int = 10000,
) -> Dict[str, int]:
    """Executes SVP concurrently across all input shards and merges outputs."""
    shards = _resolve_input_shards(input_glob)
    if not os.path.isabs(pv_map):
        pv_map = ','.join(
            os.path.join(_SCRIPT_DIR, p)
            for p in output_merger.split_csv_arg(pv_map))
    config_file = os.path.join(_SCRIPT_DIR, config_file)
    output_path = os.path.join(_SCRIPT_DIR, output_path)
    output_counters = os.path.join(_SCRIPT_DIR, output_counters)

    output_dir = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(output_dir, exist_ok=True)
    work_dir = tempfile.mkdtemp(prefix='.svp_shards_', dir=output_dir)

    try:
        work_shards = _balance_shards(shards,
                                      work_dir,
                                      max_rows_per_shard=max_rows_per_shard)
        if not work_shards:
            raise RuntimeError(
                f'All input shards matching {input_glob!r} were empty.')
        max_workers = workers if workers > 0 else min(os.cpu_count() or 1, 16)
        max_workers = min(max_workers, len(work_shards))

        pop_types = _extract_pvmap_population_types(pv_map)
        staged_existing_mcf = _stage_existing_statvar_mcfs(
            existing_statvar_mcf, work_dir, population_types=pop_types)
        worker_config_file = _create_worker_config(config_file, work_dir)
        unmapped_naics = _collect_unmapped_naics_codes(shards)
        extra_naics_path = ''
        if unmapped_naics:
            extra_naics_path = os.path.join(work_dir, 'extra_naics.json')
            with open(extra_naics_path, 'w', encoding='utf-8') as fp:
                json.dump(unmapped_naics, fp)
            logging.info(
                'Registered %d unmapped NAICS code(s) for Pass 1 DCID '
                'generation (sample: %s).',
                len(unmapped_naics),
                unmapped_naics[:5],
            )
        logging.info(
            'Running stat_var_processor.py on %d balanced shard(s) (from %d '
            'input shard(s)) with %d worker(s)...',
            len(work_shards),
            len(shards),
            max_workers,
        )

        futures = {}
        executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_workers)
        try:
            for shard_path in work_shards:
                shard_stem = os.path.splitext(os.path.basename(shard_path))[0]
                shard_out_prefix = os.path.join(work_dir, shard_stem)
                shard_counters_path = os.path.join(
                    work_dir, f'{shard_stem}_counters.csv')
                worker_cwd = os.path.join(work_dir, f'cwd_{shard_stem}')
                fut = executor.submit(
                    _run_svp_for_shard,
                    shard_path=shard_path,
                    shard_out_prefix=shard_out_prefix,
                    shard_counters_path=shard_counters_path,
                    pv_map=pv_map,
                    config_file=worker_config_file,
                    existing_statvar_mcf=staged_existing_mcf,
                    worker_cwd=worker_cwd,
                    log_level=log_level,
                    log_every_n=log_every_n,
                    extra_naics_path=extra_naics_path,
                )
                futures[fut] = (shard_path, shard_stem, shard_out_prefix,
                                shard_counters_path)

            completed: List[Tuple[str, str, str]] = []
            for fut in concurrent.futures.as_completed(futures):
                completed.append(fut.result())
        except Exception:
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            executor.shutdown(wait=True)

        completed.sort(key=lambda item: item[0])
        shard_sv_mcfs = [
            f'{prefix}_stat_vars.mcf' for _, prefix, _ in completed
        ]
        shard_counters = [cpath for _, _, cpath in completed]

        output_sv_mcf = f'{output_path}_stat_vars.mcf'
        output_schema_mcf = f'{output_path}_stat_vars_schema.mcf'

        if shard_output_by_division:
            division_rows = merge_outputs_by_division(completed, output_path)
            total_rows = sum(division_rows.values())
            output_desc = (f'{len(division_rows)} US Census Division shard(s) '
                           f'under {output_path}_*.csv')
        else:
            shard_csvs = [
                f'{prefix}.csv' for _, prefix, _ in completed
                if os.path.exists(f'{prefix}.csv')
            ]
            shard_tmcfs = [(os.path.basename(prefix), f'{prefix}.tmcf')
                           for _, prefix, _ in completed
                           if os.path.exists(f'{prefix}.tmcf')]
            if not shard_tmcfs:
                raise RuntimeError('No shard TMCF outputs were produced.')
            output_csv = f'{output_path}.csv'
            output_tmcf = f'{output_path}.tmcf'
            output_stem = os.path.basename(output_path)
            total_rows = merge_shard_csvs(shard_csvs, output_csv)
            merge_shard_tmcf(shard_tmcfs[0][1], shard_tmcfs[0][0], output_tmcf,
                             output_stem)
            output_desc = output_csv

        num_sv_nodes, num_schema_nodes = finalize_statvar_and_schema_mcfs(
            shard_sv_mcfs=shard_sv_mcfs,
            staged_existing_mcf=staged_existing_mcf,
            output_sv_mcf=output_sv_mcf,
            output_schema_mcf=output_schema_mcf,
            work_dir=work_dir,
        )
        merged_counters = merge_shard_counters(shard_counters, output_counters)

        logging.info(
            'Merged %d SVObs rows into %s (%d new StatVars, %d schema nodes).',
            total_rows,
            output_desc,
            num_sv_nodes,
            num_schema_nodes,
        )
        _validate_merged_counters(merged_counters)
        return merged_counters
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def main(_):
    run_parallel_svp(
        input_glob=FLAGS.input_glob,
        pv_map=FLAGS.pv_map,
        config_file=FLAGS.config_file,
        existing_statvar_mcf=FLAGS.existing_statvar_mcf,
        output_path=FLAGS.output_path,
        output_counters=FLAGS.output_counters,
        workers=FLAGS.workers,
        max_rows_per_shard=FLAGS.max_rows_per_shard,
        shard_output_by_division=FLAGS.shard_output_by_division,
        log_level=FLAGS.log_level,
        log_every_n=FLAGS.log_every_n,
    )


if __name__ == '__main__':
    _define_flags()
    app.run(main)
