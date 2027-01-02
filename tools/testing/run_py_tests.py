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
"""Per-file parallel pytest runner for Python unit tests."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from concurrent import futures
from dataclasses import dataclass
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from typing import TextIO

_REPO_ROOT = Path(__file__).resolve().parents[2]
_EXCLUDED_DIR_NAMES = frozenset({
    '.git',
    '.env',
    '.venv',
    '__pycache__',
    'node_modules',
})
_EXCLUDED_PREFIXES = (
    'import-automation/helper/',
    'import-automation/validator/',
)
_EXCLUDED_FILES = frozenset({
    'statvar_imports/statvar_imports_test.py',
})
_DEFAULT_TIMEOUT_SECONDS = 180.0
_MAX_DEFAULT_WORKERS = 8
_ENV_WORKERS = 'PY_TEST_WORKERS'
_PYTEST_NO_TESTS_COLLECTED = 5

# Checked-in allowlist of `*_test.py` files skipped during directory/full-repo
# discovery. Each entry maps a repo-relative POSIX path to a concise reason.
# Stale entries (files that no longer exist) fail full-repo runs.
SKIPPED_TESTS: dict[str, str] = {
    # Zero-test files (pytest exit code 5).
    'import-automation/executor/import_test.py':
        'Manual integration script, defines no tests',
    'import-automation/workflow/import_dag_e2e_test.py':
        'Cloud Build E2E DAG script, defines no unit tests',
    'scripts/india_edm/IndiaEnergy_Coal/preprocess_test.py':
        'Empty test file (0 tests)',
    'scripts/us_epa/air_emissions_inventory/common/unitest_common_methods_test.py':
        'Shared test helper base class misnamed *_test.py (0 tests)',

    # Timeout / hangs.
    'scripts/earthengine/events_pipeline_test.py':
        'Hangs / exceeds per-file timeout',

    # Previously orphaned tests requiring live network or external auth.
    'scripts/biomedical/pharmgkb/drug_gene_relations/conversion/generate_conversion_files_test.py':
        'Bare sibling import and live ebi.ac.uk request at import time',
    'scripts/earthengine/earthengine_image_test.py':
        'Bare sibling import and requires Earth Engine auth (ee.Initialize)',
    'scripts/us_census/acs5yr/subject_tables/common/datacommons_api_wrappers/datacommons_wrappers_test.py':
        'Bare sibling import and live api.datacommons.org/v2/node calls',
    'scripts/us_census/api_utils/download_utils_test.py':
        'Live httpbin.org requests',
    'scripts/us_epa/superfund/site_and_funding_status/process_sites_test.py':
        'Live api.datacommons.org/v2/resolve calls',
    'scripts/who/gho/import_data_test.py':
        'Bare sibling import and live ghoapi.azureedge.net requests',

    # Previously orphaned tests requiring optional dependencies not in requirements_all.txt.
    'scripts/rff/historical_weather_variability/4km/preprocess_4km_test.py':
        'Requires osgeo/GDAL (not in requirements_all.txt)',
    'scripts/rff/projected_weather_variability/preprocess_forecast_test.py':
        'Requires osgeo/GDAL (not in requirements_all.txt)',

    # Previously orphaned tests with pre-existing bitrot, missing fixtures, or pandas 3 incompatibility.
    'scripts/biomedical/proteinAtlas/parse_protein_atlas_test.py':
        'Bare sibling import and read_csv(squeeze=...) removed in pandas 2.0',
    'scripts/fires/firms/process_test.py':
        'References removed earthengine.raster_to_csv._DEFAULT_CONFIG',
    'scripts/glims/rgi/process_test.py':
        'Unsorted directory listing breaks CSV row-order assertion',
    'scripts/us_census/acs5yr/subject_tables/S1603/process_test.py':
        'Missing test fixture testdata/alabama.zip',
    'scripts/us_census/pep/pep_by_asrh/preprocess_test.py':
        'Uses read_table(delim_whitespace=...), removed in pandas 3.0',
    'scripts/us_nces/demographics/public_school/process_test.py':
        'Stale expected CSV row-order/output assertion',
    'scripts/us_nces/demographics/school_district/process_test.py':
        'Stale expected CSV row-order/output assertion',

    # Previously orphaned tests with bare sibling imports, CWD assumptions, or sys.argv parsing.
    'import-automation/executor/scripts/generate_provisional_nodes_test.py':
        'Bare sibling import (needs import-automation/executor/scripts on sys.path)',
    'import-automation/executor/scripts/manifest_to_mcf_test.py':
        'Bare sibling import (needs import-automation/executor/scripts on sys.path)',
    'scripts/biomedical/NCBI_Assembly/Summary_Report/scripts/process_test.py':
        'Bare sibling import and sys.argv flag parsing incompatible with pytest',
    'scripts/biomedical/organismSpecies/parse_species_test.py':
        'Bare sibling import (parse_species)',
    'scripts/biomedical/proteinInteractionEBI/parse_ebi_test.py':
        'Short import (needs scripts/biomedical on sys.path)',
    'scripts/biomedical/proteinInteractionMINT/parse_mint_test.py':
        'Bare sibling import (parse_mint)',
    'scripts/census_county_business_patterns/censuscountybusinesspatterns_test.py':
        'Bare sibling import (cbp_co)',
    'scripts/datacommons/place_cohorts/generate_cohort_set_test.py':
        'Reads relative testdata/expected.mcf assuming cwd is file directory',
    'scripts/earthengine/process_events_test.py':
        'Bare util import (file_util) and missing testdata fixture',
    'scripts/earthengine/raster_to_csv_test.py':
        'Bare sibling import (raster_to_csv)',
    'scripts/earthengine/utils_test.py':
        'Bare sibling import (utils)',
    'scripts/eurostat/regional_statistics_by_nuts/life_expectancy/preprocess_test.py':
        'Bare sibling import (preprocess)',
    'scripts/oecd/regional_demography/other_files/utils_test.py':
        'Bare sibling import and relative path assuming cwd is other_files/',
    'scripts/us_cdc/cdc_standardized_precipitation/parse_precipitation_index_test.py':
        'Bare sibling import (parse_precipitation_index)',
    'scripts/us_cdc/heat_related_illness/preprocess_test.py':
        'Bare sibling import (preprocess)',
    'scripts/us_cdc/non_infectious_diseases/process_test.py':
        'Bare sibling import (process)',
    'scripts/us_epa/air_emissions_inventory/county/process_test.py':
        'Imports common.unitest_common_methods but file has _test.py suffix',
    'tools/agentic_import/generate_custom_dc_config_test.py':
        'Bare sibling import (generate_custom_dc_config)',
}


@dataclass(frozen=True, slots=True)
class TestResult:
    """Outcome of running a single test file in a subprocess."""

    path: str
    status: str  # 'PASS', 'FAIL', or 'TIMEOUT'
    returncode: int | None
    elapsed: float
    output: str = ''


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    args = _parse_args(argv)
    try:
        workers = resolve_workers(args.workers, os.environ.get(_ENV_WORKERS))
    except ValueError as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 2
    if args.timeout <= 0:
        print(f'ERROR: --timeout must be positive, got {args.timeout}',
              file=sys.stderr)
        return 2

    if not args.targets:
        stale = validate_skipped_tests(_REPO_ROOT, SKIPPED_TESTS)
        if stale:
            print(
                'ERROR: SKIPPED_TESTS contains paths that no longer exist:\n' +
                '\n'.join(f'  - {p}' for p in stale),
                file=sys.stderr,
            )
            return 1

    try:
        to_run, skipped = discover_test_files(_REPO_ROOT, args.targets,
                                              SKIPPED_TESTS)
    except ValueError as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 2

    if not to_run and not skipped:
        scope = ', '.join(args.targets) if args.targets else str(_REPO_ROOT)
        print(f'ERROR: No *_test.py files found for: {scope}', file=sys.stderr)
        return 1

    start_time = time.perf_counter()
    results = run_test_files(_REPO_ROOT,
                             to_run,
                             workers=workers,
                             timeout=args.timeout)
    total_elapsed = time.perf_counter() - start_time

    failures = sorted(
        (r for r in results if r.status != 'PASS'),
        key=lambda r: r.path,
    )
    passed = len(results) - len(failures)
    if failures:
        print(_format_failure_report(failures))

    print(f'Summary: {passed} passed, {len(failures)} failed, '
          f'{len(skipped)} skipped (allowlisted) in {total_elapsed:.1f}s')
    return 1 if failures else 0


def resolve_workers(
    cli_workers: int | None,
    env_value: str | None = None,
    cpu_count: int | None = None,
) -> int:
    """Resolves worker count from CLI arg, env var, or CPU count."""
    if cli_workers is not None:
        if cli_workers < 1:
            raise ValueError(f'--workers must be >= 1, got {cli_workers}')
        return cli_workers

    if env_value is not None and env_value.strip():
        try:
            parsed = int(env_value.strip())
        except ValueError as exc:
            raise ValueError(
                f'{_ENV_WORKERS} must be a positive integer, got {env_value!r}'
            ) from exc
        if parsed < 1:
            raise ValueError(f'{_ENV_WORKERS} must be >= 1, got {env_value!r}')
        return parsed

    cpus = cpu_count if cpu_count is not None else (os.cpu_count() or 1)
    return max(1, min(_MAX_DEFAULT_WORKERS, cpus))


def validate_skipped_tests(
    repo_root: Path,
    skipped_tests: Mapping[str, str],
) -> list[str]:
    """Returns sorted allowlist paths that no longer exist on disk."""
    return sorted(rel_path for rel_path in skipped_tests
                  if not (repo_root / rel_path).is_file())


def discover_test_files(
    repo_root: Path,
    targets: Sequence[str],
    skipped_tests: Mapping[str, str],
) -> tuple[list[str], list[str]]:
    """Discovers `*_test.py` files under `targets` (or `repo_root` if empty).

    Explicitly targeted files always run (even if listed in `skipped_tests`).
    Directory and full-repo discovery skip excluded trees and `skipped_tests`.

    Returns:
      Tuple of sorted POSIX relative path lists: `(to_run, skipped)`.
    """
    resolved_root = repo_root.resolve()
    search_targets = targets if targets else ('.',)
    to_run: set[str] = set()
    skipped: set[str] = set()

    for raw_target in search_targets:
        candidate = Path(raw_target)
        if not candidate.is_absolute():
            candidate = resolved_root / candidate
        resolved = candidate.resolve()
        if not resolved.exists():
            raise ValueError(f'Target path does not exist: {raw_target}')
        if not resolved.is_relative_to(resolved_root):
            raise ValueError(f'Target path is outside repo root: {raw_target}')

        if resolved.is_file():
            rel = resolved.relative_to(resolved_root).as_posix()
            to_run.add(rel)
            skipped.discard(rel)
            continue

        for rel in _walk_test_files(resolved_root, resolved):
            if rel in to_run:
                continue
            if rel in skipped_tests:
                skipped.add(rel)
            else:
                to_run.add(rel)

    return sorted(to_run), sorted(skipped)


def run_test_files(
    repo_root: Path,
    rel_paths: Sequence[str],
    *,
    workers: int,
    timeout: float,
    stream: TextIO = sys.stdout,
) -> list[TestResult]:
    """Runs each test file in an isolated subprocess across a worker pool."""
    total = len(rel_paths)
    if total == 0:
        return []

    active_procs: set[subprocess.Popen[bytes]] = set()
    active_procs_lock = threading.Lock()
    stop_event = threading.Event()
    pool_size = min(workers, total)

    executor = futures.ThreadPoolExecutor(max_workers=pool_size)
    results: list[TestResult] = []
    try:
        future_map = {
            executor.submit(
                run_test_file,
                repo_root,
                rel_path,
                timeout,
                active_procs=active_procs,
                active_procs_lock=active_procs_lock,
                stop_event=stop_event,
            ):
                rel_path for rel_path in rel_paths
        }
        completed = 0
        width = len(str(total))
        for future in futures.as_completed(future_map):
            result = future.result()
            results.append(result)
            completed += 1
            stream.write(_format_status_line(completed, total, width, result))
            stream.flush()
    except BaseException:
        stop_event.set()
        with active_procs_lock:
            procs_to_kill = list(active_procs)
        for proc in procs_to_kill:
            _kill_process_group(proc)
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    else:
        executor.shutdown(wait=True)

    return results


def run_test_file(
    repo_root: Path,
    rel_path: str,
    timeout: float,
    *,
    active_procs: set[subprocess.Popen[bytes]] | None = None,
    active_procs_lock: threading.Lock | None = None,
    stop_event: threading.Event | None = None,
) -> TestResult:
    """Runs one `*_test.py` file in a fresh pytest subprocess."""
    if stop_event is not None and stop_event.is_set():
        return TestResult(rel_path, 'FAIL', None, 0.0, 'Cancelled')

    command = [
        sys.executable,
        '-m',
        'pytest',
        '-q',
        '--tb=short',
        rel_path,
    ]
    start_time = time.perf_counter()
    proc = subprocess.Popen(
        command,
        cwd=repo_root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    if active_procs is not None and active_procs_lock is not None:
        with active_procs_lock:
            active_procs.add(proc)
            cancelled = stop_event is not None and stop_event.is_set()
        if cancelled:
            _kill_process_group(proc)

    timed_out = False
    try:
        output_bytes, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_group(proc)
        try:
            output_bytes, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            output_bytes = b''
    except BaseException:
        _kill_process_group(proc)
        proc.wait()
        raise
    finally:
        if active_procs is not None and active_procs_lock is not None:
            with active_procs_lock:
                active_procs.discard(proc)

    elapsed = time.perf_counter() - start_time
    output = output_bytes.decode('utf-8', errors='replace')
    if timed_out:
        return TestResult(rel_path, 'TIMEOUT', proc.returncode, elapsed, output)
    status = 'PASS' if proc.returncode == 0 else 'FAIL'
    return TestResult(rel_path, status, proc.returncode, elapsed, output)


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description='Run Python *_test.py files in parallel pytest subprocesses.'
    )
    parser.add_argument(
        'targets',
        nargs='*',
        help='Optional test files or directories to run (defaults to repo).',
    )
    parser.add_argument(
        '--workers',
        type=int,
        default=None,
        help=
        ('Max parallel test subprocesses '
         f'(defaults to ${_ENV_WORKERS} or min({_MAX_DEFAULT_WORKERS}, CPUs)).'
        ),
    )
    parser.add_argument(
        '--timeout',
        type=float,
        default=_DEFAULT_TIMEOUT_SECONDS,
        help=
        f'Per-file timeout in seconds (default: {_DEFAULT_TIMEOUT_SECONDS:.0f}).',
    )
    return parser.parse_args(argv)


def _walk_test_files(repo_root: Path, start_dir: Path) -> list[str]:
    """Walks `start_dir` returning repo-relative POSIX paths of `*_test.py`."""
    discovered: list[str] = []
    for dirpath, dirnames, filenames in os.walk(start_dir):
        current = Path(dirpath)
        rel_dir = current.relative_to(repo_root)
        rel_dir_prefix = '' if rel_dir == Path(
            '.') else rel_dir.as_posix() + '/'
        if _is_excluded_path(rel_dir_prefix):
            dirnames[:] = []
            continue

        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            if dirname.startswith('.') or dirname in _EXCLUDED_DIR_NAMES:
                continue
            if _is_excluded_path(rel_dir_prefix + dirname + '/'):
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in sorted(filenames):
            if not filename.endswith('_test.py'):
                continue
            rel_file = rel_dir_prefix + filename
            if rel_file in _EXCLUDED_FILES or _is_excluded_path(rel_file):
                continue
            discovered.append(rel_file)
    return discovered


def _is_excluded_path(rel_posix: str) -> bool:
    return any(rel_posix.startswith(prefix) for prefix in _EXCLUDED_PREFIXES)


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    """Terminates a subprocess and any children in its process group."""
    if hasattr(os, 'killpg'):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


def _format_status_line(
    completed: int,
    total: int,
    width: int,
    result: TestResult,
) -> str:
    detail = ''
    if result.status == 'FAIL':
        if result.returncode == _PYTEST_NO_TESTS_COLLECTED:
            detail = ' (exit 5: no tests collected)'
        else:
            detail = f' (exit {result.returncode})'
    return (f'[{completed:{width}d}/{total}] {result.status:<7} '
            f'{result.elapsed:5.1f}s  {result.path}{detail}\n')


def _format_failure_report(failures: Sequence[TestResult]) -> str:
    sections = ['\n=== FAILURES ===']
    for result in failures:
        header = (f'\n--- {result.status}: {result.path} '
                  f'(exit {result.returncode}, {result.elapsed:.1f}s) ---')
        sections.append(header)
        body = result.output.rstrip()
        if body:
            sections.append(body)
    sections.append('')
    return '\n'.join(sections)


if __name__ == '__main__':
    raise SystemExit(main())
