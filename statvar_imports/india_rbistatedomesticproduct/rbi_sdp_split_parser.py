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
"""Split-column body row parsing helpers for the RBI Handbook PDF."""

from collections.abc import Sequence
import os
import re
import statistics
import sys
from typing import Any

_REPO_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from statvar_imports.india_rbistatedomesticproduct import rbi_sdp_table_parser


def _is_data_values_str(text: str, expected_count: int) -> bool:
    """Returns True if text contains exactly expected_count valid data values."""
    tokens = text.split()
    return len(tokens) == expected_count and all(
        rbi_sdp_table_parser.VAL_RE.match(v) for v in tokens)


def _is_continuation_text(prev_text: str, next_text: str) -> bool:
    """Returns True if next_text clearly continues prev_text."""
    return (next_text[0].islower() or next_text.startswith(
        ('&', '(', '-')) or bool(
            rbi_sdp_table_parser.TRAILING_CONJUNCTION_RE.search(prev_text)))


def _is_left_only_text_line(left: str, right: str, full: str) -> bool:
    """Returns True if row has state text only and is not a footer or digit."""
    return (bool(left) and not right and
            not full.startswith(rbi_sdp_table_parser.FOOTER_PREFIXES) and
            not bool(re.fullmatch(r'\d+', full)))


def _next_row_starts_wrapped_state(
    body: Sequence[tuple[str, str, str]],
    body_fulls: Sequence[str],
    cand_idx: int,
    expected_count: int,
) -> bool:
    """Returns True if body[cand_idx] begins the next wrapped state row."""
    # Advance past any left-only lines that clearly continue body[cand_idx]
    # (e.g. a 2-above wrapped state like 'Dadra &' / 'Nagar Haveli' / values).
    last_name_idx = cand_idx
    while last_name_idx + 1 < len(body):
        nxt_left, nxt_right, nxt_full = body[last_name_idx + 1]
        if (_is_left_only_text_line(nxt_left, nxt_right, nxt_full) and
                _is_continuation_text(body[last_name_idx][0], nxt_left)):
            last_name_idx += 1
        else:
            break
    val_idx = last_name_idx + 1
    if val_idx >= len(body):
        return False
    after_left, after_right, after_full = body[val_idx]
    if (after_full.startswith(rbi_sdp_table_parser.FOOTER_PREFIXES) or
            rbi_sdp_table_parser._is_trailing_page_number_line(
                body_fulls, val_idx)):
        return False
    if not _is_data_values_str(after_right, expected_count):
        return False
    if not after_left:
        if expected_count > 1:
            return True
        if rbi_sdp_table_parser.TRAILING_CONJUNCTION_RE.search(
                body[last_name_idx][0]):
            return True
        if val_idx + 1 < len(body):
            third_left, third_right, third_full = body[val_idx + 1]
            if (_is_left_only_text_line(third_left, third_right, third_full) and
                (third_left[0].islower() or third_left.startswith(
                    ('&', '(', '-')))):
                return True
        return False
    return _is_continuation_text(body[last_name_idx][0], after_left)


def _extract_row_vertical_metrics(
    row: Sequence[dict[str, Any]],) -> tuple[float, float]:
    """Returns (center_y, height) across non-empty cells in a tabula row."""
    tops: list[float] = []
    bottoms: list[float] = []
    heights: list[float] = []
    for cell in row:
        if not cell.get('text', '').strip():
            continue
        top = float(cell.get('top', 0.0))
        height = float(cell.get('height', 0.0))
        tops.append(top)
        bottoms.append(top + height)
        if height > 0:
            heights.append(height)
    if not tops:
        return 0.0, 0.0
    center_y = (min(tops) + max(bottoms)) / 2.0
    height = statistics.median(heights) if heights else 0.0
    return center_y, height


def _attach_nearby_fragments(
    truncated: Sequence[tuple[str, str, str, float, float]],
    frag_indices: Sequence[int],
    anchor_y: float,
    gap_threshold: float,
    *,
    backward: bool,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Attaches consecutive fragments within gap_threshold of anchor_y.

    Uses directional subtraction (next_y - cur_y when backward, else
    cur_y - prev_y) and a monotonic latch so once a gap exceeds the threshold,
    all remaining fragments become orphans. Returns (attached, orphans) in
    top-to-bottom order.
    """
    attached_texts: list[str] = []
    orphans: list[tuple[str, str]] = []
    cur_anchor = anchor_y
    attached = True
    ordered = reversed(frag_indices) if backward else frag_indices
    for idx in ordered:
        cur_y = truncated[idx][3]
        gap = (cur_anchor - cur_y) if backward else (cur_y - cur_anchor)
        if attached and gap <= gap_threshold:
            attached_texts.append(truncated[idx][0])
            cur_anchor = cur_y
        else:
            attached = False
            orphans.append((truncated[idx][0], truncated[idx][1]))
    if backward:
        attached_texts.reverse()
        orphans.reverse()
    return attached_texts, orphans


def _parse_split_body_rows_by_coords(
    body_entries: Sequence[tuple[str, str, str, float, float]],
    expected_count: int,
) -> tuple[list[tuple[str, list[str]]], list[tuple[str, str]]]:
    """Groups wrapped state lines around value rows using vertical cell gaps."""
    body_fulls = [entry[2] for entry in body_entries]
    truncated: list[tuple[str, str, str, float, float]] = []
    for idx, entry in enumerate(body_entries):
        if rbi_sdp_table_parser._is_body_stop_line(body_fulls, idx,
                                                   expected_count):
            break
        truncated.append(entry)

    value_indices: list[int] = []
    unparsed: list[tuple[str, str]] = []
    left_only_indices: set[int] = set()
    for idx, (left, right, full, _, _) in enumerate(truncated):
        if right and _is_data_values_str(right, expected_count):
            value_indices.append(idx)
        elif right or re.fullmatch(r'\d+', full):
            unparsed.append((left, right))
        elif left:
            left_only_indices.add(idx)

    if not value_indices:
        for idx in sorted(left_only_indices):
            unparsed.append((truncated[idx][0], truncated[idx][1]))
        return [], unparsed

    heights = [entry[4] for entry in truncated if entry[4] > 0]
    median_height = statistics.median(heights) if heights else 10.0
    orphan_gap_threshold = 1.5 * median_height

    prefix_parts: list[list[str]] = [[] for _ in value_indices]
    suffix_parts: list[list[str]] = [[] for _ in value_indices]

    # Leading left-only lines before the first value row.
    first_val_idx = value_indices[0]
    leading_frags = [
        idx for idx in range(0, first_val_idx) if idx in left_only_indices
    ]
    attached_leading, orphan_leading = _attach_nearby_fragments(
        truncated,
        leading_frags,
        truncated[first_val_idx][3],
        orphan_gap_threshold,
        backward=True,
    )
    prefix_parts[0].extend(attached_leading)
    unparsed.extend(orphan_leading)

    # Split left-only lines between consecutive value rows at the largest
    # vertical gap so wrapped lines attach to their nearest value row.
    for v_pos in range(len(value_indices) - 1):
        prev_idx = value_indices[v_pos]
        next_idx = value_indices[v_pos + 1]
        frags = [
            idx for idx in range(prev_idx + 1, next_idx)
            if idx in left_only_indices
        ]
        if not frags:
            continue

        ys = ([truncated[prev_idx][3]] + [truncated[i][3] for i in frags] +
              [truncated[next_idx][3]])
        gaps = [ys[j + 1] - ys[j] for j in range(len(ys) - 1)]

        prev_has_left = bool(truncated[prev_idx][0])
        next_has_left = bool(truncated[next_idx][0])
        max_gap = max(gaps)
        best_splits = [
            j for j, gap in enumerate(gaps) if abs(gap - max_gap) < 1e-6
        ]
        split_idx = (best_splits[-1]
                     if next_has_left and not prev_has_left else best_splits[0])

        attached_suffix, orphan_left = _attach_nearby_fragments(
            truncated,
            frags[:split_idx],
            truncated[prev_idx][3],
            orphan_gap_threshold,
            backward=False,
        )
        attached_prefix, orphan_right = _attach_nearby_fragments(
            truncated,
            frags[split_idx:],
            truncated[next_idx][3],
            orphan_gap_threshold,
            backward=True,
        )
        suffix_parts[v_pos].extend(attached_suffix)
        prefix_parts[v_pos + 1].extend(attached_prefix)
        unparsed.extend(orphan_left)
        unparsed.extend(orphan_right)

    # Trailing left-only lines after the last value row.
    last_v_pos = len(value_indices) - 1
    last_val_idx = value_indices[last_v_pos]
    trailing_frags = [
        idx for idx in range(last_val_idx + 1, len(truncated))
        if idx in left_only_indices
    ]
    attached_trailing, orphan_trailing = _attach_nearby_fragments(
        truncated,
        trailing_frags,
        truncated[last_val_idx][3],
        orphan_gap_threshold,
        backward=False,
    )
    suffix_parts[last_v_pos].extend(attached_trailing)
    unparsed.extend(orphan_trailing)

    rows: list[tuple[str, list[str]]] = []
    for v_pos, val_idx in enumerate(value_indices):
        left, right, _, _, _ = truncated[val_idx]
        name_parts = list(prefix_parts[v_pos])
        if left:
            name_parts.append(left)
        name_parts.extend(suffix_parts[v_pos])
        state = ' '.join(name_parts)
        if state:
            rows.append((state, right.split()))
        else:
            unparsed.append((left, right))

    return rows, unparsed


def _parse_single_year_value_first(
    body: Sequence[tuple[str, str, str]],
    body_fulls: Sequence[str],
    idx: int,
) -> tuple[tuple[str, list[str]] | None, tuple[str, str] | None, int]:
    """Parses a single-column value row followed by wrapped state lines."""
    left, right, _ = body[idx]
    if (idx + 1 >= len(body) or not _is_left_only_text_line(*body[idx + 1])):
        return None, (left, right), idx + 1
    vals_str = right
    name_parts: list[str] = []
    idx += 1
    while idx < len(body):
        cand_left, cand_right, cand_full = body[idx]
        if not _is_left_only_text_line(cand_left, cand_right, cand_full):
            break
        if (name_parts and
                _next_row_starts_wrapped_state(body, body_fulls, idx, 1)):
            break
        name_parts.append(cand_left)
        idx += 1
    state = ' '.join(name_parts)
    if state and _is_data_values_str(vals_str, 1):
        return (state, vals_str.split()), None, idx
    return None, (state, vals_str), idx


def _parse_wrapped_state_row(
    body: Sequence[tuple[str, str, str]],
    body_fulls: Sequence[str],
    idx: int,
    expected_count: int,
) -> tuple[tuple[str, list[str]] | None, tuple[str, str] | None, int]:
    """Parses a wrapped state name spanning 2+ lines around its numeric row."""
    name_parts = [body[idx][0]]
    vals_str = ''
    idx += 1
    while idx < len(body):
        next_left, next_right, next_full = body[idx]
        if (rbi_sdp_table_parser._is_body_stop_line(body_fulls, idx,
                                                    expected_count) or
            (bool(vals_str) and bool(re.fullmatch(r'\d+', next_full)))):
            break
        if next_right and not vals_str:
            vals_str = next_right
            if next_left:
                name_parts.append(next_left)
            idx += 1
            # Attach trailing state-name continuation lines when values appeared
            # on a middle line (empty left), stopping before any line that
            # begins the next wrapped state. After the first trailing line, only
            # attach further lines that clearly continue the current state name.
            if not next_left:
                attached_trailing = False
                while idx < len(body) and _is_left_only_text_line(*body[idx]):
                    if (attached_trailing and not _is_continuation_text(
                            name_parts[-1], body[idx][0])):
                        break
                    if _next_row_starts_wrapped_state(body, body_fulls, idx,
                                                      expected_count):
                        break
                    name_parts.append(body[idx][0])
                    attached_trailing = True
                    idx += 1
            break
        if next_left and not next_right:
            name_parts.append(next_left)
            idx += 1
        else:
            break
    state = ' '.join(name_parts)
    if _is_data_values_str(vals_str, expected_count):
        return (state, vals_str.split()), None, idx
    return None, (state, vals_str), idx


def _parse_split_body_rows_sequential(
    body_entries: Sequence[tuple[str, str, str, float, float]],
    expected_count: int,
) -> tuple[list[tuple[str, list[str]]], list[tuple[str, str]]]:
    """Fallback sequential parser for fixtures without vertical coordinates."""
    body = [(left, right, full) for left, right, full, _, _ in body_entries]
    rows: list[tuple[str, list[str]]] = []
    unparsed: list[tuple[str, str]] = []
    body_fulls = [entry[2] for entry in body]
    idx = 0
    while idx < len(body):
        left, right, full = body[idx]
        if rbi_sdp_table_parser._is_body_stop_line(body_fulls, idx,
                                                   expected_count):
            break
        if re.fullmatch(r'\d+', full) and (left or not right):
            unparsed.append((left, right))
            idx += 1
            continue
        if (expected_count == 1 and not left and right and
                _is_data_values_str(right, 1)):
            row, err, idx = _parse_single_year_value_first(
                body, body_fulls, idx)
            if row is not None:
                rows.append(row)
            else:
                unparsed.append(err)
            continue
        if left and not right:
            row, err, idx = _parse_wrapped_state_row(body, body_fulls, idx,
                                                     expected_count)
            if row is not None:
                rows.append(row)
            else:
                unparsed.append(err)
            continue
        if left and _is_data_values_str(right, expected_count):
            rows.append((left, right.split()))
        else:
            unparsed.append((left, right))
        idx += 1

    return rows, unparsed


def parse_split_body_rows(
    split_page_data: list[list[dict[str, Any]]],
    expected_years: Sequence[str],
) -> tuple[list[tuple[str, list[str]]], list[tuple[str, str]]]:
    """Parses body rows from a 2-column split tabula pass (state | values)."""
    lines: list[tuple[str, str, str, float, float]] = []
    for row in split_page_data:
        left = row[0].get('text', '').strip() if row else ''
        right = ' '.join(
            cell.get('text', '').strip()
            for cell in row[1:]
            if cell.get('text', '').strip())
        full = ' '.join(part for part in (left, right) if part)
        if full:
            center_y, height = _extract_row_vertical_metrics(row)
            lines.append((left, right, full, center_y, height))

    year_idx: int | None = None
    expected_list = list(expected_years)
    for idx, (_, right, full, _, _) in enumerate(lines[:12]):
        if right.split() == expected_list or full.split() == expected_list:
            year_idx = idx
            break
    if year_idx is None:
        raise RuntimeError(
            f'Could not locate year header {expected_list} in split page.')

    body_entries = lines[year_idx + 1:]
    # Prefer vertical cell-coordinate row-gap grouping whenever tabula JSON
    # carries distinct vertical coordinates (all real PDF extractions).
    if len({round(entry[3], 2) for entry in body_entries}) > 1:
        return _parse_split_body_rows_by_coords(body_entries,
                                                len(expected_list))
    return _parse_split_body_rows_sequential(body_entries, len(expected_list))
