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
"""Metadata dataclasses, HTML/tree parsers, and class selection for KOSIS."""

from collections.abc import Mapping, Sequence
import dataclasses
from html.parser import HTMLParser
import re

KOSIS_BASE_URL = 'https://kosis.kr/statHtml'
STAT_HTML_CONTENT_URL = f'{KOSIS_BASE_URL}/statHtmlContent.do'
TREE_INFO_URL = f'{KOSIS_BASE_URL}/treeInfo.do'

_YEAR_RE = re.compile(r'^\d{4}$')
_DEFAULT_CLASS_ID_RE = re.compile(r'var\s+defaultClassId\s*=\s*"([^"]+)"')
_DEFAULT_TEMP_CLASS_RE = re.compile(r'defaultTempClass\.push\("([^"]+)"\)')
_CLASS_LVL_RE = re.compile(r'classLvlObj\.objVarId\s*=\s*"([^"]+)";\s*'
                           r'classLvlObj\.lvl\s*=\s*"([^"]+)";\s*'
                           r'classLvlObj\.lvlCnt\s*=\s*"(\d+)"')
_DEFAULT_TEMP_ITEM_RE = re.compile(r'defaultTempItem\.push\("([^"]+)"\)')
_ITEM_ID_RE = re.compile(
    r'targetId\s*=\s*"ITM_ID";\s*obj\.targetValue\s*=\s*"([^"]+)"')
_DEFAULT_ROW_RE = re.compile(r'defaultRowList\.push\("([^"]+)"\)')
_DEFAULT_COL_RE = re.compile(r'defaultColList\.push\("([^"]+)"\)')
_DEFAULT_PERIOD_Y_RE = re.compile(r'defaultPeriodArr\.Y\s*=\s*\[([^\]]+)\]')
_TREE_BLOCK_SPLIT_RE = re.compile(
    r'var\s+tempClassArr\s*=\s*new\s+Array(?:\(\))?\s*;')
_TREE_ENTRY_RE = re.compile(r'obj\.lvlInfo\s*=\s*"(\d+)";\s*'
                            r'obj\.value\s*=\s*"([^"]+)"\s*\+\s*"@"')
_TREE_CODE_RE = re.compile(r'obj\.value\s*=\s*"([^"]+)"\s*\+\s*"@"')


@dataclasses.dataclass(frozen=True)
class ClassSelection:
    """Selection filter for one KOSIS classification dimension.

    Attributes:
      levels: Hierarchy levels to include in full (for example ``(1, 2)``).
      extra_level_prefixes: Additional ``(level, code_prefixes)`` pairs to
        include alongside ``levels`` (for example keeping level-3 subdivisions
        only under selected 2-digit metropolitan prefixes).
      codes: Explicit allowlist of classification codes. Mutually exclusive with
        ``levels`` and ``extra_level_prefixes``.
    """

    levels: tuple[int, ...] = ()
    extra_level_prefixes: tuple[tuple[int, tuple[str, ...]], ...] = ()
    codes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.codes and (self.levels or self.extra_level_prefixes):
            raise ValueError(
                'ClassSelection.codes cannot be combined with levels or '
                'extra_level_prefixes.')
        prefix_levels = [lvl for lvl, _ in self.extra_level_prefixes]
        if len(prefix_levels) != len(set(prefix_levels)):
            raise ValueError(
                'ClassSelection.extra_level_prefixes contains duplicate level '
                f'keys: {prefix_levels}.')

    def required_levels(self) -> set[int]:
        levels = set(self.levels)
        for lvl, _ in self.extra_level_prefixes:
            levels.add(lvl)
        return levels


@dataclasses.dataclass(frozen=True)
class TableSpec:
    """Configuration for one KOSIS annual table CSV export."""

    name: str
    tbl_id: str
    org_id: str
    view_code: str
    list_id: str
    start_year: int
    header_rows: int
    expected_leading_headers: tuple[str, ...]
    language: str = 'en'
    data_opt: str | None = None
    fixed_end_year: int | None = None
    row_axis: str | None = None
    col_axis: str | None = None
    year_col_index: int | None = None
    class_selections: tuple[tuple[str, ClassSelection], ...] = ()
    batch_class_id: str | None = None
    batch_size: int | None = None
    min_cols_per_year: int = 1
    min_rows_per_year: int = 1
    min_total_rows_per_year: int | None = None
    min_data_cols: int = 1
    min_data_rows: int = 1

    def __post_init__(self) -> None:
        if not self.expected_leading_headers:
            raise ValueError(
                f'Table {self.tbl_id}: expected_leading_headers must be '
                'non-empty.')
        if self.header_rows < 1:
            raise ValueError(
                f'Table {self.tbl_id}: header_rows must be >= 1, got '
                f'{self.header_rows}.')
        if self.language not in ('en', 'ko'):
            raise ValueError(
                f'Table {self.tbl_id}: unsupported language {self.language!r}.')
        if (self.fixed_end_year is not None and
                self.fixed_end_year < self.start_year):
            raise ValueError(
                f'Table {self.tbl_id}: fixed_end_year ({self.fixed_end_year}) '
                f'must be >= start_year ({self.start_year}).')
        if (self.year_col_index is not None and not 0 <= self.year_col_index <
                len(self.expected_leading_headers)):
            raise ValueError(
                f'Table {self.tbl_id}: year_col_index ({self.year_col_index}) '
                'must reference one of expected_leading_headers.')
        if (self.batch_class_id is None) != (self.batch_size is None):
            raise ValueError(
                f'Table {self.tbl_id}: batch_class_id and batch_size must be '
                'specified together.')
        if self.batch_size is not None and self.batch_size < 1:
            raise ValueError(
                f'Table {self.tbl_id}: batch_size must be >= 1, got '
                f'{self.batch_size}.')
        selection_cids = [cid for cid, _ in self.class_selections]
        if len(selection_cids) != len(set(selection_cids)):
            raise ValueError(
                f'Table {self.tbl_id}: class_selections contains duplicate '
                f'class_id keys: {selection_cids}.')
        for field_name, value in (
            ('min_cols_per_year', self.min_cols_per_year),
            ('min_rows_per_year', self.min_rows_per_year),
            ('min_data_cols', self.min_data_cols),
            ('min_data_rows', self.min_data_rows),
        ):
            if value < 1:
                raise ValueError(
                    f'Table {self.tbl_id}: {field_name} must be >= 1, got '
                    f'{value}.')
        if self.year_col_index is not None and self.min_cols_per_year > 1:
            raise ValueError(
                f'Table {self.tbl_id}: min_cols_per_year applies only when '
                'year_col_index is None.')
        if self.year_col_index is None and self.min_rows_per_year > 1:
            raise ValueError(f'Table {self.tbl_id}: min_rows_per_year requires '
                             'year_col_index to be set.')
        if self.min_total_rows_per_year is not None:
            if self.year_col_index is None:
                raise ValueError(
                    f'Table {self.tbl_id}: min_total_rows_per_year requires '
                    'year_col_index to be set.')
            if self.min_total_rows_per_year < 1:
                raise ValueError(
                    f'Table {self.tbl_id}: min_total_rows_per_year must be '
                    f'>= 1, got {self.min_total_rows_per_year}.')


@dataclasses.dataclass(frozen=True)
class TableMetadata:
    """Parsed form parameters and dimension metadata from statHtmlContent.do."""

    form_data: dict[str, str]
    class_ids: list[str]
    default_class_codes: dict[str, list[str]]
    default_class_entries: dict[str, list[tuple[int, str]]]
    default_class_by_level: dict[tuple[str, int], list[str]]
    class_level_counts: dict[tuple[str, int], int]
    class_level_totals: dict[str, int]
    default_item_ids: list[str]
    item_ids: list[str]
    row_axis: str
    col_axis: str
    available_years: list[int]
    default_period_years: list[int]


class KosisDownloadError(RuntimeError):
    """Raised when a KOSIS response is malformed, truncated, or rejected."""


class _KosisContentParser(HTMLParser):
    """Extracts ParamInfo form inputs and annual year <select> options."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found_param_form = False
        self._in_param_form = False
        self._in_year_select = False
        self.form_data: dict[str, str] = {}
        self.years: set[int] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str,
                                                          str | None]]) -> None:
        attr_map = dict(attrs)
        tag_lower = tag.lower()
        if tag_lower == 'form' and attr_map.get('id') == 'ParamInfo':
            self.found_param_form = True
            self._in_param_form = True
        elif tag_lower == 'input' and self._in_param_form:
            input_type = (attr_map.get('type') or '').lower()
            if input_type in ('radio',
                              'checkbox') and 'checked' not in attr_map:
                return
            name = attr_map.get('name')
            if name:
                self.form_data[name] = attr_map.get('value') or ''
        elif tag_lower == 'select' and attr_map.get('id') in ('selectStrtTimeY',
                                                              'selectEndTimeY'):
            self._in_year_select = True
        elif tag_lower == 'option' and self._in_year_select:
            value = (attr_map.get('value') or '').strip()
            if _YEAR_RE.match(value):
                self.years.add(int(value))

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower == 'form' and self._in_param_form:
            self._in_param_form = False
        elif tag_lower == 'select' and self._in_year_select:
            self._in_year_select = False


def parse_table_metadata(html_text: str, tbl_id: str) -> TableMetadata:
    """Parses ParamInfo, dimensions, and published annual years from HTML."""
    parser = _KosisContentParser()
    parser.feed(html_text)
    parser.close()

    if not parser.found_param_form or not parser.form_data:
        raise KosisDownloadError(
            f'Table {tbl_id}: ParamInfo form missing from '
            f'{STAT_HTML_CONTENT_URL} response (possible soft error page, '
            f'bytes={len(html_text)}).')

    class_ids = list(dict.fromkeys(_DEFAULT_CLASS_ID_RE.findall(html_text)))
    default_class_codes: dict[str, list[str]] = {}
    default_class_entries: dict[str, list[tuple[int, str]]] = {}
    default_class_by_level: dict[tuple[str, int], list[str]] = {}
    seen_codes: dict[str, set[str]] = {}
    for entry in _DEFAULT_TEMP_CLASS_RE.findall(html_text):
        try:
            cid, rest = entry.split('^', 1)
            lvl_str, code = rest.split('#', 1)
            lvl = int(lvl_str)
        except ValueError as exc:
            raise KosisDownloadError(
                f'Table {tbl_id}: malformed defaultTempClass entry '
                f'{entry!r}.') from exc
        cid_seen = seen_codes.setdefault(cid, set())
        if code not in cid_seen:
            cid_seen.add(code)
            default_class_codes.setdefault(cid, []).append(code)
            default_class_entries.setdefault(cid, []).append((lvl, code))
        lvl_codes = default_class_by_level.setdefault((cid, lvl), [])
        if code not in lvl_codes:
            lvl_codes.append(code)

    class_level_counts: dict[tuple[str, int], int] = {}
    class_level_totals: dict[str, int] = {}
    for cid, lvl_str, cnt_str in _CLASS_LVL_RE.findall(html_text):
        try:
            lvl = int(lvl_str)
        except ValueError as exc:
            raise KosisDownloadError(
                f'Table {tbl_id}: malformed classLvlObj level {lvl_str!r} '
                f'for {cid!r}.') from exc
        if (cid, lvl) in class_level_counts:
            raise KosisDownloadError(
                f'Table {tbl_id}: duplicate classLvlObj entry for '
                f'({cid!r}, level {lvl}).')
        cnt = int(cnt_str)
        class_level_counts[(cid, lvl)] = cnt
        class_level_totals[cid] = class_level_totals.get(cid, 0) + cnt

    default_item_ids = list(
        dict.fromkeys(_DEFAULT_TEMP_ITEM_RE.findall(html_text)))
    item_ids = list(dict.fromkeys(_ITEM_ID_RE.findall(html_text)))
    if not item_ids:
        item_ids = list(default_item_ids)

    row_axis = ','.join(dict.fromkeys(_DEFAULT_ROW_RE.findall(html_text)))
    col_axis = ','.join(dict.fromkeys(_DEFAULT_COL_RE.findall(html_text)))

    available_years = sorted(parser.years)
    default_period_years: list[int] = []
    period_match = _DEFAULT_PERIOD_Y_RE.search(html_text)
    if period_match:
        for token in period_match.group(1).split(','):
            cleaned = token.strip().strip('"\'')
            if _YEAR_RE.match(cleaned):
                default_period_years.append(int(cleaned))

    missing = [
        label for label, present in (
            ('class_ids', bool(class_ids)),
            ('item_ids', bool(item_ids)),
            ('row_axis', bool(row_axis)),
            ('col_axis', bool(col_axis)),
            ('available_years', bool(available_years)),
        ) if not present
    ]
    if missing:
        raise KosisDownloadError(
            f'Table {tbl_id}: missing required metadata fields {missing} '
            f'in {STAT_HTML_CONTENT_URL} response.')

    missing_class_levels = [
        cid for cid in class_ids if cid not in class_level_totals
    ]
    if missing_class_levels:
        raise KosisDownloadError(
            f'Table {tbl_id}: missing classLvlObj counts for class_ids '
            f'{missing_class_levels} in {STAT_HTML_CONTENT_URL} response.')

    if not default_period_years:
        default_period_years = [available_years[-1]]

    return TableMetadata(
        form_data=parser.form_data,
        class_ids=class_ids,
        default_class_codes=default_class_codes,
        default_class_entries=default_class_entries,
        default_class_by_level=default_class_by_level,
        class_level_counts=class_level_counts,
        class_level_totals=class_level_totals,
        default_item_ids=default_item_ids or list(item_ids),
        item_ids=item_ids,
        row_axis=row_axis,
        col_axis=col_axis,
        available_years=available_years,
        default_period_years=default_period_years,
    )


def parse_tree_info_entries(
    tree_html: str,
    class_ids: Sequence[str],
    fallback_entries: Mapping[str, Sequence[tuple[int | None, str]]],
    class_level_totals: Mapping[str, int],
    tbl_id: str,
) -> dict[str, list[tuple[int | None, str]]]:
    """Parses full ``(level, code)`` lists from a KOSIS ``treeInfo.do`` body."""
    blocks = _TREE_BLOCK_SPLIT_RE.split(tree_html)
    if len(blocks) - 1 < len(class_ids):
        raise KosisDownloadError(
            f'Table {tbl_id}: expected {len(class_ids)} tempClassArr blocks '
            f'from {TREE_INFO_URL}, found {len(blocks) - 1}.')

    resolved: dict[str, list[tuple[int | None, str]]] = {
        cid: list(fallback_entries.get(cid, ())) for cid in class_ids
    }
    for idx, cid in enumerate(class_ids):
        block = blocks[idx + 1]
        raw_codes = list(dict.fromkeys(_TREE_CODE_RE.findall(block)))
        if raw_codes:
            lvl_by_code: dict[str, int] = {}
            for lvl_str, code in _TREE_ENTRY_RE.findall(block):
                lvl_by_code.setdefault(code, int(lvl_str))
            resolved[cid] = [(lvl_by_code.get(code), code) for code in raw_codes
                            ]
        if cid not in class_level_totals:
            raise KosisDownloadError(
                f'Table {tbl_id}: missing classLvlObj total for classification '
                f'{cid!r}.')
        expected = class_level_totals[cid]
        if not resolved[cid] or len(resolved[cid]) < expected:
            raise KosisDownloadError(
                f'Table {tbl_id}: classification {cid} returned '
                f'{len(resolved[cid])} codes from {TREE_INFO_URL}, '
                f'expected at least {expected}.')
    return resolved


def apply_class_selection(
    entries: Sequence[tuple[int | None, str]],
    selection: ClassSelection | None,
    cid: str,
    tbl_id: str,
) -> list[str]:
    """Filters ``(level, code)`` entries according to ``selection``."""
    if not entries:
        raise ValueError(
            f'Table {tbl_id}: classification {cid} entries must be non-empty.')
    if selection is None:
        return [code for _, code in entries]

    if selection.codes:
        available = {code for _, code in entries}
        missing = [code for code in selection.codes if code not in available]
        if missing:
            raise KosisDownloadError(
                f'Table {tbl_id}: classification {cid} missing requested codes '
                f'{missing}.')
        return list(selection.codes)

    if not selection.levels and not selection.extra_level_prefixes:
        return [code for _, code in entries]

    if any(lvl is None for lvl, _ in entries):
        raise KosisDownloadError(
            f'Table {tbl_id}: classification {cid} is missing lvlInfo values '
            'required for level filtering.')

    level_set = set(selection.levels)
    prefix_map = dict(selection.extra_level_prefixes)
    selected: list[str] = []
    for lvl, code in entries:
        if lvl in level_set:
            selected.append(code)
            continue
        prefixes = prefix_map.get(lvl) if lvl is not None else None
        if prefixes and code.startswith(prefixes):
            selected.append(code)
    if not selected:
        raise KosisDownloadError(
            f'Table {tbl_id}: classification {cid} selection matched 0 codes.')
    return selected
