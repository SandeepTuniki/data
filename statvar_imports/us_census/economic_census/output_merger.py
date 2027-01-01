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
"""Merges parallel StatVar Processor shard outputs and finalizes Pass 2 MCFs."""

from collections import OrderedDict
import contextlib
import csv
import json
import os
import re
import subprocess
import sys
from typing import Dict, Iterator, List, Optional, Set, Tuple

from absl import logging

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPT_DIR, '..', '..', '..'))
for _path in (_REPO_ROOT, os.path.join(_REPO_ROOT, 'util'),
              os.path.join(_REPO_ROOT, 'tools', 'statvar_importer')):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from mcf_file_util import write_mcf_nodes

from statvar_imports.us_census.economic_census.download import CENSUS_DIVISIONS
from statvar_imports.us_census.economic_census.download import get_division_for_geo

_FATAL_ERROR_COUNTERS = (
    'error-statvar-with-dup-svobs',
    'error-mismatched-svobs',
    'dropped-svobs-invalid',
    'dropped-svobs-unresolved-place',
    'dropped-svobs-unresolved-date',
    'dropped-svobs-with-invalid-statvar',
)
_FATAL_ERROR_SUFFIXES = tuple(f'_{name}' for name in _FATAL_ERROR_COUNTERS)

_NODE_DCID_RE = re.compile(r'^Node:\s*(?:dcid:|dcs:)?(\S+)', re.MULTILINE)
_LEGACY_SHARD_RE = re.compile(r'^\d{4}_([A-Za-z0-9]+?)(?:_p\d+)?$')


def split_csv_arg(value: str) -> List[str]:
    """Splits a comma-separated argument into stripped non-empty entries."""
    if not value:
        return []
    return [item.strip() for item in value.split(',') if item.strip()]


def iter_mcf_blocks(path: str) -> Iterator[str]:
    """Yields blank-line-delimited non-empty MCF text blocks from path."""
    with open(path, 'r', encoding='utf-8') as fp:
        block: List[str] = []
        for line in fp:
            if not line.strip():
                if block:
                    yield ''.join(block)
                    block = []
            else:
                block.append(line)
        if block:
            yield ''.join(block)


def merge_outputs_by_division(
    completed: List[Tuple[str, str, str]],
    output_path: str,
) -> Dict[str, int]:
    """Merges completed worker outputs into per-US-Census-Division CSV + TMCF.

    Args:
        completed: Sorted list of (shard_path, shard_out_prefix, counters_path).
        output_path: Output prefix (e.g. '.../output/us_economic_census').

    Returns:
        Ordered dict mapping division ID -> merged SVObs row count.
    """
    div_csvs: Dict[str, List[str]] = {}
    div_tmcfs: Dict[str, List[Tuple[str, str]]] = {}

    for shard_path, prefix, _ in completed:
        division = _extract_division_from_shard_path(shard_path)
        csv_path = f'{prefix}.csv'
        tmcf_path = f'{prefix}.tmcf'
        if os.path.exists(csv_path):
            div_csvs.setdefault(division, []).append(csv_path)
        if os.path.exists(tmcf_path):
            div_tmcfs.setdefault(division, []).append(
                (os.path.basename(prefix), tmcf_path))

    if not div_csvs:
        raise RuntimeError('No shard CSV outputs were produced.')

    output_stem = os.path.basename(output_path)
    division_order = [div for div in CENSUS_DIVISIONS if div in div_csvs]
    division_rows: Dict[str, int] = OrderedDict()

    for division in division_order:
        if division not in div_tmcfs:
            raise RuntimeError(
                f'No shard TMCF outputs were produced for division {division}.')
        div_prefix = f'{output_path}_{division}'
        div_csv = f'{div_prefix}.csv'
        div_tmcf = f'{div_prefix}.tmcf'
        div_stem = f'{output_stem}_{division}'
        rows = merge_shard_csvs(div_csvs[division], div_csv)
        first_stem, first_tmcf = div_tmcfs[division][0]
        merge_shard_tmcf(first_tmcf, first_stem, div_tmcf, div_stem)
        division_rows[division] = rows
        logging.info(
            'Division %s: merged %d shard(s) -> %s (%d SVObs rows).',
            division,
            len(div_csvs[division]),
            div_csv,
            rows,
        )

    return division_rows


def merge_shard_csvs(shard_csvs: List[str], output_csv: str) -> int:
    """Concatenates shard CSVs atomically with a single verified header."""
    if not shard_csvs:
        raise RuntimeError('No shard CSV outputs were produced.')

    expected_header: Optional[str] = None
    data_rows = 0

    with _atomic_output_path(output_csv) as tmp_csv:
        with open(tmp_csv, 'w', encoding='utf-8', newline='') as out_fp:
            for csv_path in sorted(shard_csvs):
                with open(csv_path, 'r', encoding='utf-8', newline='') as in_fp:
                    header = in_fp.readline()
                    if not header:
                        continue
                    if expected_header is None:
                        expected_header = header
                        out_fp.write(header)
                    elif header != expected_header:
                        raise ValueError(
                            f'Header mismatch in shard {csv_path}: '
                            f'{header!r} != {expected_header!r}')
                    for line in in_fp:
                        out_fp.write(line)
                        data_rows += 1
        if expected_header is None:
            raise RuntimeError('All shard CSV files were empty.')

    return data_rows


def merge_shard_tmcf(shard_tmcf_path: str, shard_stem: str, output_tmcf: str,
                     output_stem: str) -> None:
    """Rewrites one shard TMCF to match output_stem and publishes atomically."""
    with open(shard_tmcf_path, 'r', encoding='utf-8') as fp:
        content = fp.read()
    merged = _rewrite_tmcf_table_name(content, shard_stem, output_stem)
    with _atomic_output_path(output_tmcf) as tmp_tmcf:
        with open(tmp_tmcf, 'w', encoding='utf-8', newline='\n') as fp:
            fp.write(merged)


def merge_shard_counters(counter_paths: List[str],
                         output_counters: str) -> Dict[str, int]:
    """Aggregates integer counters across shard counter CSV files."""
    totals: Dict[str, int] = {}
    for path in sorted(counter_paths):
        if not os.path.exists(path):
            continue
        with open(path, 'r', encoding='utf-8', newline='') as fp:
            reader = csv.reader(fp)
            for row in reader:
                if len(row) < 2:
                    continue
                key = row[0].strip()
                raw_val = row[1].strip()
                if not key or key.lower() in ('counter', 'key'):
                    continue
                try:
                    num = float(raw_val)
                except ValueError:
                    continue
                # Skip per-file processing rate metrics when summing across shards.
                if 'rate' in key or 'remaining_time' in key:
                    continue
                totals[key] = totals.get(key, 0) + int(round(num))

    ordered = OrderedDict(sorted(totals.items()))
    with _atomic_output_path(output_counters) as tmp_counters:
        with open(tmp_counters, 'w', encoding='utf-8', newline='') as fp:
            writer = csv.writer(fp)
            writer.writerow(['counter', 'count'])
            for key, value in ordered.items():
                writer.writerow([key, value])
    return ordered


def finalize_statvar_and_schema_mcfs(
    shard_sv_mcfs: List[str],
    staged_existing_mcf: str,
    output_sv_mcf: str,
    output_schema_mcf: str,
    work_dir: str,
) -> Tuple[int, int]:
    """Pass 2: dedups StatVars across shards, filters existing once, emits schema.

    Running drop_existing_mcf_nodes() and generate_schema_nodes() once in an
    isolated subprocess on the deduplicated StatVar union avoids both N-way DC
    API rate-limiting across parallel shard workers and absl flag collisions
    with config_flags.py.
    """
    non_empty = [
        p for p in sorted(shard_sv_mcfs)
        if os.path.exists(p) and os.path.getsize(p) > 0
    ]
    if not non_empty:
        _write_nodes_atomically({}, output_sv_mcf, '')
        _write_nodes_atomically({}, output_schema_mcf, '')
        return 0, 0

    existing_dcids = _load_existing_dcids(staged_existing_mcf)
    candidate_mcf = os.path.join(work_dir, 'deduped_candidate_stat_vars.mcf')
    total_unique, num_candidates = _dedup_mcf_blocks_to_file(
        non_empty, candidate_mcf, exclude_dcids=existing_dcids)
    logging.info(
        'Pass 2: %d unique StatVars across %d shard(s); %d matched staged '
        'existing MCF, %d candidate new StatVars to verify via DC API.',
        total_unique,
        len(non_empty),
        total_unique - num_candidates,
        num_candidates,
    )
    if num_candidates == 0:
        _write_nodes_atomically({}, output_sv_mcf, '')
        _write_nodes_atomically({}, output_schema_mcf, '')
        return 0, 0

    _validate_statvar_dcids(_load_existing_dcids(candidate_mcf))

    pass2_cwd = os.path.join(work_dir, 'cwd_pass2')
    os.makedirs(pass2_cwd, exist_ok=True)
    result = subprocess.run(
        [
            sys.executable,
            '-c',
            _PASS2_SUBPROCESS_SCRIPT,
            _REPO_ROOT,
            candidate_mcf,
            output_sv_mcf,
            output_schema_mcf,
            str(len(non_empty)),
        ],
        cwd=pass2_cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        tail = _format_worker_error(result.stderr, result.stdout)
        raise RuntimeError(f'Pass 2 StatVar/schema finalization failed '
                           f'(exit code {result.returncode}):\n{tail}')

    summary_line = ''
    for line in reversed(result.stdout.splitlines()):
        stripped = line.strip()
        if stripped.startswith('{') and stripped.endswith('}'):
            summary_line = stripped
            break
    if not summary_line:
        raise RuntimeError(f'Pass 2 finalization did not emit summary JSON. '
                           f'stdout={result.stdout[-500:]!r}')
    counts = json.loads(summary_line)
    return int(counts['num_sv']), int(counts['num_schema'])


@contextlib.contextmanager
def _atomic_output_path(output_path: str) -> Iterator[str]:
    """Yields a sibling temp path and atomically replaces output_path on success."""
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    tmp_path = f'{output_path}.tmp'
    try:
        yield tmp_path
        os.replace(tmp_path, output_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _format_worker_error(stderr: str, stdout: str, max_lines: int = 40) -> str:
    """Extracts the relevant error tail, stripping Counters.__del__ shutdown noise."""
    raw = stderr or stdout or ''
    lines = raw.splitlines()
    # Trim noisy Python interpreter shutdown tracebacks from util/counters.py.
    cleaned: List[str] = []
    skip_del_tb = False
    for line in lines:
        if line.startswith('Exception ignored in: <function Counters.__del__'):
            skip_del_tb = True
            continue
        if skip_del_tb:
            if line.startswith(
                ('Traceback ', '  File ', 'KeyError: \'psutil\'')):
                continue
            skip_del_tb = False
        cleaned.append(line)
    return '\n'.join(cleaned[-max_lines:])


def _validate_statvar_dcids(dcids: Set[str]) -> None:
    """Raises RuntimeError if any newly generated StatVar DCID contains '/'."""
    bad = sorted(
        dcid for dcid in dcids if '/' in dcid and not dcid.startswith('dc/'))
    if bad:
        raise RuntimeError(
            f'Generated {len(bad)} malformed StatVar DCID(s) containing "/": '
            f'{bad[:5]}')


def _rewrite_tmcf_table_name(tmcf_content: str, old_stem: str,
                             new_stem: str) -> str:
    """Rewrites shard-specific table references in a TMCF to the merged stem."""
    escaped = re.escape(old_stem)
    rewritten = re.sub(rf'\bE:{escaped}->E0\b', f'E:{new_stem}->E0',
                       tmcf_content)
    rewritten = re.sub(rf'\bC:{escaped}->', f'C:{new_stem}->', rewritten)
    return rewritten


def _validate_merged_counters(counters: Dict[str, int]) -> None:
    """Raises RuntimeError if fatal SVP error counters are non-zero."""
    failures = [
        f'{key}={value}' for key, value in counters.items() if value > 0 and
        (key in _FATAL_ERROR_COUNTERS or key.endswith(_FATAL_ERROR_SUFFIXES))
    ]
    if failures:
        raise RuntimeError(
            'StatVar Processor reported fatal error/drop counters: ' +
            ', '.join(sorted(failures)))


def _write_nodes_atomically(nodes: Dict[str, dict], output_mcf: str,
                            header: str) -> int:
    """Writes MCF nodes atomically or removes output_mcf if empty."""
    if not nodes:
        if os.path.exists(output_mcf):
            os.remove(output_mcf)
        return 0
    with _atomic_output_path(output_mcf) as tmp_mcf:
        write_mcf_nodes(
            node_dicts=[nodes],
            filename=tmp_mcf,
            mode='w',
            sort=True,
            header=header,
        )
    return len(nodes)


def _load_existing_dcids(staged_existing_mcf: str) -> Set[str]:
    """Collects all Node DCIDs already present in staged_existing_mcf files."""
    existing: Set[str] = set()
    for path in split_csv_arg(staged_existing_mcf):
        if not os.path.exists(path):
            continue
        with open(path, 'r', encoding='utf-8') as fp:
            for match in _NODE_DCID_RE.finditer(fp.read()):
                existing.add(match.group(1).strip('"\''))
    return existing


def _dedup_mcf_blocks_to_file(
    mcf_paths: List[str],
    dst_path: str,
    exclude_dcids: Optional[Set[str]] = None,
) -> Tuple[int, int]:
    """Streams MCF files and writes unique non-excluded Node blocks to dst_path.

    Deduplicating raw MCF blocks by Node DCID before calling load_mcf_nodes()
    avoids re-parsing ~1.4M redundant StatVar definitions across 90+ shards.
    Returns (total_unique_dcids, written_candidate_dcids).
    """
    seen: Set[str] = set()
    written = 0
    excluded = exclude_dcids or set()

    with open(dst_path, 'w', encoding='utf-8') as out_fp:
        for path in sorted(mcf_paths):
            for text in iter_mcf_blocks(path):
                match = _NODE_DCID_RE.search(text)
                if not match:
                    continue
                dcid = match.group(1).strip('"\'')
                if not dcid or dcid in seen:
                    continue
                seen.add(dcid)
                if dcid in excluded:
                    continue
                out_fp.write(text)
                if not text.endswith('\n\n'):
                    out_fp.write('\n')
                written += 1
    return len(seen), written


def _extract_division_from_shard_path(shard_path: str) -> str:
    """Extracts the canonical US Census Division ID from a shard filename.

    Supports both year-independent '{division}__{geo}[_pNN].csv' shards and
    year-prefixed '{year}_{geo}[_pNN].csv' shards.
    """
    stem = os.path.splitext(os.path.basename(shard_path))[0]
    if '__' in stem:
        division = stem.split('__', 1)[0]
        if division in CENSUS_DIVISIONS:
            return division
        raise ValueError(
            f'Unknown US Census Division prefix {division!r} in shard '
            f'{shard_path!r}')
    match = _LEGACY_SHARD_RE.match(stem)
    if match:
        return get_division_for_geo(match.group(1))
    raise ValueError(
        f'Cannot determine US Census Division for shard path {shard_path!r}')


_PASS2_SUBPROCESS_SCRIPT = r"""
import datetime
import json
import os
import sys

repo_root, candidate_mcf, output_sv_mcf, output_schema_mcf, num_shards = sys.argv[1:6]
for p in (repo_root, os.path.join(repo_root, 'util'),
          os.path.join(repo_root, 'tools', 'statvar_importer')):
    if p not in sys.path:
        sys.path.insert(0, p)

from counters import Counters
from mcf_file_util import load_mcf_nodes
from mcf_file_util import write_mcf_nodes
from mcf_filter import drop_existing_mcf_nodes
from schema.schema_generator import generate_schema_nodes


def write_atomically(nodes, path, header):
    if not nodes:
        if os.path.exists(path):
            os.remove(path)
        return 0
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f'{path}.tmp'
    try:
        write_mcf_nodes(node_dicts=[nodes], filename=tmp, mode='w', sort=True,
                        header=header)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    return len(nodes)


raw_nodes = load_mcf_nodes([candidate_mcf])
candidates = {
    dcid: pvs
    for dcid, pvs in raw_nodes.items()
    if dcid and any(not prop.startswith('#') for prop in pvs)
}
diff_config = {
    'ignore_property': [
        'constraintProperties', 'memberOf', 'member', 'provenance',
        'relevantVariable', 'name', 'nameWithLanguage', 'description',
        'descriptionUrl', 'definition',
    ],
    'output_nodes_with_additions': True,
}
new_sv_nodes = (drop_existing_mcf_nodes(candidates, diff_config, Counters())
                if candidates else {})
schema_nodes = (generate_schema_nodes(
    new_sv_nodes, '', '', {'generate_provisional_schema': True})
                if new_sv_nodes else {})

ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
sv_hdr = f'# Merged {len(new_sv_nodes)} new StatVar node(s) from {num_shards} shard(s) on {ts}\n'
schema_hdr = f'# Generated {len(schema_nodes)} schema node(s) from {len(new_sv_nodes)} new StatVars on {ts}\n'
num_sv = write_atomically(new_sv_nodes, output_sv_mcf, sv_hdr)
num_schema = write_atomically(schema_nodes, output_schema_mcf, schema_hdr)
print(json.dumps({'num_sv': num_sv, 'num_schema': num_schema}))
"""
