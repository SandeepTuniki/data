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
"""Runs YAPF formatting checks without scanning non-Python data files.

`yapf -r .` calls `IsPythonFile()` on every non-`.py` file in the repository
to look for Python shebangs, reading hundreds of megabytes of CSV, MCF, JSON,
and Excel data files into memory on every run. It also submits files to its
worker pool in arbitrary `os.walk` order, so slow files queued late stall the
end of a parallel run.

This wrapper keeps `.yapfignore` as the single source of truth for exclusions,
collects only `.py`/`.pyi` files, schedules the largest files first, and
delegates formatting directly to `yapf.FormatFiles`.

Usage (from the repo root):
  python3 tools/lint/yapf_lint.py                  # Check the whole repo.
  python3 tools/lint/yapf_lint.py --in-place       # Format the whole repo.
  python3 tools/lint/yapf_lint.py util/ scripts/   # Check specific paths.
"""

import argparse
from collections.abc import Callable, Iterable, Sequence
import fnmatch
import os
import re
import sys
import time

import yapf
from yapf.yapflib import errors as yapf_errors

PYTHON_EXTENSIONS = frozenset({'.py', '.pyi'})
DEFAULT_STYLE = 'google'

_REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def parse_ignore_patterns(lines: Iterable[str]) -> tuple[str, ...]:
    """Parses `.yapfignore` lines into normalized fnmatch patterns."""
    patterns: list[str] = []
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        if stripped.startswith('./'):
            raise ValueError(
                f'path in .yapfignore should not start with ./: {stripped}')
        normalized = stripped.rstrip('/' + os.sep)
        if normalized:
            patterns.append(normalized)
    return tuple(patterns)


def load_ignore_patterns(root_dir: str) -> tuple[str, ...]:
    """Loads exclude patterns from `<root_dir>/.yapfignore` if it exists."""
    yapfignore_path = os.path.join(root_dir, '.yapfignore')
    if not (os.path.isfile(yapfignore_path) and
            os.access(yapfignore_path, os.R_OK)):
        return ()
    with open(yapfignore_path, 'r', encoding='utf-8') as fp:
        return parse_ignore_patterns(fp)


def _normalize_rel_path(rel_path: str) -> str:
    """Normalizes a relative path to POSIX separators without leading `./`."""
    path = rel_path.replace(os.sep, '/').lstrip('/')
    while path.startswith('./'):
        path = path[2:]
    return path


def _compile_ignore_patterns(patterns: Sequence[str]) -> re.Pattern[str] | None:
    if not patterns:
        return None
    return re.compile('|'.join(
        fnmatch.translate(os.path.normcase(pattern)) for pattern in patterns))


def _matches_compiled(
    rel_path: str,
    matcher: re.Pattern[str] | None,
    *,
    check_ancestors: bool = True,
) -> bool:
    if matcher is None:
        return False
    norm = _normalize_rel_path(rel_path)
    if not norm or norm == '.':
        return False
    norm = os.path.normcase(norm)
    if not check_ancestors:
        return matcher.match(norm) is not None

    parts = norm.split('/')
    prefix = ''
    for part in parts:
        prefix = f'{prefix}/{part}' if prefix else part
        if matcher.match(prefix) is not None:
            return True
    return False


def is_ignored(rel_path: str, patterns: Sequence[str]) -> bool:
    """Returns whether `rel_path` or any of its parent dirs matches `patterns`."""
    return _matches_compiled(rel_path, _compile_ignore_patterns(patterns))


def is_python_extension(path: str) -> bool:
    """Returns whether `path` has a `.py` or `.pyi` extension."""
    return os.path.splitext(path)[1] in PYTHON_EXTENSIONS


def sort_largest_first(
    paths: Sequence[str],
    size_of: Callable[[str], int],
) -> list[str]:
    """Orders files by descending byte size (largest-first parallel scheduling)."""
    return sorted(paths, key=lambda path: (-size_of(path), path))


def _safe_file_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _is_outside_dir(rel_path: str) -> bool:
    return (os.path.isabs(rel_path) or rel_path == '..' or
            rel_path.startswith('..' + os.sep))


def _to_repo_relative(path: str, root_dir: str) -> str:
    abs_root = os.path.abspath(root_dir)
    abs_path = os.path.abspath(path)
    try:
        return os.path.relpath(abs_path, abs_root)
    except ValueError:
        return abs_path


def _to_invocation_path(abs_path: str, cwd: str) -> str:
    """Returns a relative path when under `cwd` for concise YAPF diff headers."""
    abs_cwd = os.path.abspath(cwd)
    try:
        rel = os.path.relpath(abs_path, abs_cwd)
    except ValueError:
        return abs_path
    if _is_outside_dir(rel):
        return abs_path
    return rel


def discover_python_files(
    paths: Sequence[str],
    root_dir: str = _REPO_ROOT,
    ignore_patterns: Sequence[str] | None = None,
    cwd: str | None = None,
) -> list[str]:
    """Finds `.py`/`.pyi` files under `paths`, pruning `.yapfignore` matches."""
    if ignore_patterns is None:
        ignore_patterns = load_ignore_patterns(root_dir)
    if cwd is None:
        cwd = os.getcwd()

    matcher = _compile_ignore_patterns(ignore_patterns)
    discovered: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add_if_included(abs_file: str, *, check_ancestors: bool) -> None:
        if abs_file in seen:
            return
        rel = _to_repo_relative(abs_file, root_dir)
        if not _is_outside_dir(rel) and _matches_compiled(
                rel, matcher, check_ancestors=check_ancestors):
            return
        seen.add(abs_file)
        discovered.append((_to_invocation_path(abs_file, cwd), abs_file))

    for raw_path in paths:
        abs_path = os.path.abspath(raw_path)
        if os.path.isfile(abs_path):
            _add_if_included(abs_path, check_ancestors=True)
            continue
        if not os.path.isdir(abs_path):
            raise FileNotFoundError(f'{raw_path}: no such file or directory')

        rel_start = _to_repo_relative(abs_path, root_dir)
        if not _is_outside_dir(rel_start) and _matches_compiled(
                rel_start, matcher, check_ancestors=True):
            continue

        for dirpath, dirnames, filenames in os.walk(abs_path):
            kept_dirs: list[str] = []
            for dirname in sorted(dirnames):
                child_dir = os.path.join(dirpath, dirname)
                rel_dir = _to_repo_relative(child_dir, root_dir)
                if _is_outside_dir(rel_dir) or not _matches_compiled(
                        rel_dir, matcher, check_ancestors=False):
                    kept_dirs.append(dirname)
            dirnames[:] = kept_dirs

            for filename in sorted(filenames):
                if not is_python_extension(filename):
                    continue
                _add_if_included(os.path.join(dirpath, filename),
                                 check_ancestors=False)

    abs_by_invocation = dict(discovered)
    return sort_largest_first(
        [inv_path for inv_path, _ in discovered],
        lambda inv_path: _safe_file_size(abs_by_invocation[inv_path]),
    )


def run(
    paths: Sequence[str],
    *,
    in_place: bool = False,
    style: str = DEFAULT_STYLE,
    root_dir: str = _REPO_ROOT,
    formatter: Callable[..., bool] | None = None,
) -> int:
    """Checks or formats Python files with YAPF and prints a summary."""
    start = time.monotonic()
    target_paths = tuple(paths) if paths else (root_dir,)

    try:
        files = discover_python_files(target_paths, root_dir=root_dir)
    except (FileNotFoundError, ValueError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1

    if not files:
        duration = time.monotonic() - start
        if in_place:
            print(f'Formatted 0 files ({duration:.1f}s).')
        else:
            print(f'Checked 0 files, 0 failed ({duration:.1f}s).')
        return 0

    format_fn = formatter if formatter is not None else yapf.FormatFiles
    try:
        changed = format_fn(
            files,
            lines=None,
            style_config=style,
            in_place=in_place,
            print_diff=not in_place,
            parallel=len(files) > 1,
        )
    except yapf_errors.YapfError as exc:
        duration = time.monotonic() - start
        print(f'yapf: {exc}', file=sys.stderr)
        print(f'ERROR: YAPF failed ({duration:.1f}s).', file=sys.stderr)
        return 1

    duration = time.monotonic() - start
    if in_place:
        print(f'Formatted {len(files)} files ({duration:.1f}s).')
        return 0
    if not changed:
        print(f'Checked {len(files)} files, 0 failed ({duration:.1f}s).')
        return 0

    print(
        f'Checked {len(files)} files, formatting errors found ({duration:.1f}s).'
    )
    print(
        'ERROR: Fix formatting errors by running ./run_tests.sh -f',
        file=sys.stderr,
    )
    return 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='Run YAPF formatting checks on Python files.')
    parser.add_argument(
        '-i',
        '--in-place',
        action='store_true',
        help='Format files in place instead of printing diffs.',
    )
    parser.add_argument(
        '--style',
        default=DEFAULT_STYLE,
        help=f'YAPF style name or config file (default: {DEFAULT_STYLE}).',
    )
    parser.add_argument(
        'paths',
        nargs='*',
        help='Files or directories to check (default: repo root).',
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(sys.argv[1:] if argv is
                                      None else list(argv))
    return run(args.paths, in_place=args.in_place, style=args.style)


if __name__ == '__main__':
    sys.exit(main())
