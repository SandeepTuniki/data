#!/usr/bin/env python3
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
"""Offline preprocessor for US ITA TradeStats Express raw Tableau captures.

Reads raw captured Tableau VizQL JSONL/JSONL.GZ responses written by
download.py under --raw_dir, decodes the multi-segment Tableau dataDictionary
and genVizDataPresModel tables offline with zero network calls, and writes
normalized long-format CSV files into --output_dir.

Usage:
  python3 preprocess.py --raw_dir=raw_source_files --output_dir=source_files
"""

import csv
import gzip
import json
import os
import tempfile
from typing import Any, Iterator

from absl import app
from absl import flags
from absl import logging

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
FLAGS = flags.FLAGS

PARTNERS_LANDING_URL = ('https://www.trade.gov/data-visualization/'
                        'tradestats-express-us-trade-product')
PRODUCTS_LANDING_URL = ('https://www.trade.gov/data-visualization/'
                        'tradestats-express-us-trade-products')

FLOW_SLUGS = {
    'Exports': 'exports',
    'Imports': 'imports',
    'Trade Balance': 'trade_balance',
    'Two-Way Trade': 'two_way_trade',
}

PARTNER_TYPE_CONFIGS = {
    'country': {
        'landing_url': PARTNERS_LANDING_URL,
        'region_type': 'Country',
    },
    'geo_region': {
        'landing_url': PRODUCTS_LANDING_URL,
        'region_type': 'Geographic Region',
    },
}

COUNTRY_HEADER = ['Country', 'Flow', 'Unit', 'Product', 'Year', 'Value']
GEO_REGION_HEADER = [
    'Product',
    'Flow',
    'Country',
    'Product Classification',
    'Unit',
    'Year',
    'Value',
]

MAX_FILTER_SLICES = 500


def _define_flags() -> None:
    """Defines command-line flags for this script."""
    flags.DEFINE_string(
        'raw_dir',
        os.path.join(_SCRIPT_DIR, 'raw_source_files'),
        'Directory containing raw captured Tableau VizQL responses.',
    )
    flags.DEFINE_string(
        'output_dir',
        os.path.join(_SCRIPT_DIR, 'source_files'),
        'Directory where preprocessed long-format CSV files are written.',
    )
    flags.DEFINE_string(
        'flows',
        'Exports,Imports,Trade Balance,Two-Way Trade',
        'Comma-separated trade flows to preprocess.',
    )
    flags.DEFINE_string(
        'partner_types',
        'country,geo_region',
        'Comma-separated partner types to preprocess: country, geo_region.',
    )
    flags.DEFINE_integer(
        'max_slices',
        0,
        'Maximum filter slices per (partner_type, flow); 0 decodes all.',
    )


def raw_capture_filename(
    partner_type: str,
    flow: str,
    *,
    compressed: bool = True,
) -> str:
    """Returns the canonical raw capture filename for (partner_type, flow)."""
    ext = 'jsonl.gz' if compressed else 'jsonl'
    return f'us_ita_{partner_type}_{FLOW_SLUGS[flow]}_raw.{ext}'


def output_csv_filename(partner_type: str, flow: str) -> str:
    """Returns the canonical preprocessed CSV filename for (partner_type, flow)."""
    return f'us_ita_{partner_type}_{FLOW_SLUGS[flow]}.csv'


def resolve_raw_capture_path(
    raw_dir: str,
    partner_type: str,
    flow: str,
) -> str:
    """Resolves the raw capture path (.jsonl.gz preferred, then .jsonl)."""
    gz_path = os.path.join(
        raw_dir, raw_capture_filename(partner_type, flow, compressed=True))
    if os.path.exists(gz_path):
        return gz_path
    plain_path = os.path.join(
        raw_dir, raw_capture_filename(partner_type, flow, compressed=False))
    if os.path.exists(plain_path):
        return plain_path
    raise FileNotFoundError(
        f'No raw capture file found for partner_type={partner_type!r}, '
        f'flow={flow!r} under {raw_dir!r} (checked {gz_path!r} and '
        f'{plain_path!r}).')


def parse_bootstrap_chunks(raw_text: str) -> list[dict[str, Any]]:
    """Parses Tableau length-prefixed JSON chunks (`<len>;<json>...`)."""
    if not raw_text or not raw_text.strip():
        raise ValueError('Empty Tableau bootstrapSession response.')

    pos = 0
    total_len = len(raw_text)
    chunks: list[dict[str, Any]] = []

    while pos < total_len:
        semi_idx = raw_text.find(';', pos)
        if semi_idx == -1:
            raise ValueError(
                f'Malformed Tableau bootstrap chunk header at offset {pos}.')
        len_token = raw_text[pos:semi_idx]
        if not len_token.isdigit():
            raise ValueError(
                f'Invalid Tableau bootstrap chunk length {len_token!r} at {pos}.'
            )
        chunk_len = int(len_token)
        start = semi_idx + 1
        end = start + chunk_len
        if end > total_len:
            raise ValueError(
                f'Truncated Tableau bootstrap chunk: expected {chunk_len} bytes '
                f'from offset {start}, got {total_len - start}.')
        try:
            payload = json.loads(raw_text[start:end])
        except json.JSONDecodeError as exc:
            raise ValueError(
                f'Invalid JSON in Tableau bootstrap chunk at offset {start}: {exc}'
            ) from exc
        if not isinstance(payload, dict):
            raise ValueError(
                f'Expected dict in Tableau bootstrap chunk, got {type(payload)}.'
            )
        chunks.append(payload)
        pos = end

    if len(chunks) < 2:
        raise ValueError(
            f'Expected at least 2 Tableau bootstrap chunks, got {len(chunks)}.')
    return chunks


def _str_field(rec: dict[str, Any], key: str) -> str:
    """Extracts a string field from a Tableau dict, stripping whitespace."""
    return str(rec.get(key) or '').strip()


def discover_controls(
    zones: dict[str, Any],
    sheet_id: str = '',
) -> dict[str, Any]:
    """Discovers parameter names, quick-filter metadata, and table zone."""
    params_by_caption: dict[str, str] = {}
    qf_zone_id = ''
    qf_worksheet = ''
    qf_fn = ''
    latest_selection: str | None = None
    table_zone_id = ''
    table_worksheet = ''

    for zid, zone in zones.items():
        pmh = zone.get('presModelHolder') or {}
        worksheet = zone.get('worksheet') or ''
        if 'parameterControl' in pmh:
            pc = pmh['parameterControl']
            caption = _str_field(pc, 'fieldCaption').lower()
            param_name = pc.get('parameterName') or ''
            if caption and param_name:
                params_by_caption[caption] = param_name

        if 'quickFilterDisplay' in pmh and not qf_zone_id:
            qf = pmh['quickFilterDisplay'].get('quickFilter') or {}
            qf_zone_id = str(zid)
            qf_worksheet = worksheet
            qf_fn = qf.get('fn') or ''
            latest_selection = qf.get('selectionSummary')

        if 'visual' in pmh and worksheet.startswith('Table-'):
            table_zone_id = str(zid)
            table_worksheet = worksheet

    if not params_by_caption:
        raise RuntimeError(
            f'No parameter controls discovered for sheet {sheet_id!r}.')
    if not qf_zone_id or not qf_fn:
        raise RuntimeError(
            f'No quickFilter control discovered for sheet {sheet_id!r}.')
    if not table_zone_id:
        raise RuntimeError(
            f'No Table-* visual zone discovered for sheet {sheet_id!r}.')

    return {
        'params_by_caption': params_by_caption,
        'qf_zone_id': qf_zone_id,
        'qf_worksheet': qf_worksheet,
        'qf_fn': qf_fn,
        'latest_selection': latest_selection,
        'table_zone_id': table_zone_id,
        'table_worksheet': table_worksheet,
    }


def update_data_segments(
    seg_store: dict[str, dict[str, list[Any]]],
    data_dict: dict[str, Any] | None,
) -> None:
    """Applies incremental Tableau dataDictionary updates to seg_store.

  Tableau encodes deleted segments as `null` (`None`), which must be removed
  rather than preserved, and replaces active segments by string ID.
  """
    if not data_dict:
        return
    segments = data_dict.get('dataSegments') or {}
    for seg_id, seg_val in segments.items():
        seg_key = str(seg_id)
        if seg_val is None:
            seg_store.pop(seg_key, None)
        else:
            seg_store[seg_key] = {
                col['dataType']: col['dataValues']
                for col in seg_val.get('dataColumns', [])
            }


def _build_flat_lookup(
        seg_store: dict[str, dict[str, list[Any]]]) -> dict[str, list[Any]]:
    """Concatenates dataDictionary segments ordered by numeric segment ID."""
    flat: dict[str, list[Any]] = {}
    for seg_key in sorted(seg_store.keys(), key=int):
        for data_type, values in seg_store[seg_key].items():
            flat.setdefault(data_type, []).extend(values)
    return flat


def _resolve_lookup_value(
    flat_lookup: dict[str, list[Any]],
    data_type: str,
    idx: int | None,
) -> Any:
    """Resolves a Tableau dataDictionary index (negative indices reference cstring)."""
    if idx is None:
        return None
    if idx < 0:
        cstrings = flat_lookup.get('cstring', [])
        pos = -idx - 1
        if not 0 <= pos < len(cstrings):
            raise ValueError(
                f'Out-of-range cstring index {idx} (pos={pos}, len={len(cstrings)}).'
            )
        return cstrings[pos]
    values = flat_lookup.get(data_type, [])
    if not 0 <= idx < len(values):
        raise ValueError(
            f'Out-of-range {data_type} index {idx} (len={len(values)}).')
    return values[idx]


def decode_viz_table(
    seg_store: dict[str, dict[str, list[Any]]],
    viz_data: dict[str, Any],
) -> list[dict[str, Any]]:
    """Decodes a Tableau genVizDataPresModel table into a list of row dicts."""
    flat_lookup = _build_flat_lookup(seg_store)
    pane_cols_data = viz_data.get('paneColumnsData') or {}
    viz_cols = pane_cols_data.get('vizDataColumns') or []
    pane_list = pane_cols_data.get('paneColumnsList') or []

    rows: list[dict[str, Any]] = []
    for pane_idx, pane_obj in enumerate(pane_list):
        viz_pane_cols = pane_obj.get('vizPaneColumns') or []
        mapped_cols: list[tuple[str, str, list[Any]]] = []
        nrows = 0

        for col in viz_cols:
            caption = _str_field(col, 'fieldCaption')
            if not caption:
                continue
            data_type = col.get('dataType') or 'cstring'
            for p_idx, c_idx in zip(
                    col.get('paneIndices') or [],
                    col.get('columnIndices') or [],
            ):
                if p_idx != pane_idx or not (0 <= c_idx < len(viz_pane_cols)):
                    continue
                col_pane = viz_pane_cols[c_idx]
                alias_indices = col_pane.get('aliasIndices') or []
                val_indices = col_pane.get('valueIndices') or []
                if data_type in ('integer', 'real'):
                    indices = val_indices or alias_indices
                else:
                    indices = alias_indices or val_indices
                mapped_cols.append((caption, data_type, indices))
                nrows = max(nrows, len(alias_indices), len(val_indices))

        for row_idx in range(nrows):
            record: dict[str, Any] = {}
            for caption, data_type, indices in mapped_cols:
                idx = indices[row_idx] if indices else None
                record[caption] = _resolve_lookup_value(flat_lookup, data_type,
                                                        idx)
            rows.append(record)

    return rows


def format_trade_value(val: Any) -> str:
    """Formats a trade value to up to 6 decimals without trailing zeros."""
    if val in (None, ''):
        return ''
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        formatted = f'{val:.6f}'.rstrip('0').rstrip('.')
        return '0' if formatted == '-0' else formatted
    return str(val).strip()


def write_csv_atomic(
    output_path: str,
    header: list[str],
    rows: list[list[str]],
) -> None:
    """Writes rows to output_path atomically via a temporary sibling file."""
    output_dir = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(output_dir, exist_ok=True)
    base_name = os.path.basename(output_path)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
                mode='w',
                encoding='utf-8',
                newline='',
                dir=output_dir,
                prefix=f'.{base_name}.',
                suffix='.tmp',
                delete=False,
        ) as tmp_fp:
            tmp_path = tmp_fp.name
            writer = csv.writer(tmp_fp)
            writer.writerow(header)
            writer.writerows(rows)
        os.replace(tmp_path, output_path)
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


def _accumulate_rows(
    partner_type: str,
    decoded_rows: list[dict[str, Any]],
    row_map: dict[tuple[str, ...], dict[int, Any]],
    years_seen: set[int],
) -> None:
    """Accumulates decoded Tableau rows by (row_key, year) for long-format output."""
    for rec in decoded_rows:
        year_raw = rec.get('YEAR(Year)')
        if year_raw is None:
            continue
        year = int(year_raw)
        years_seen.add(year)

        country = _str_field(rec, 'Country')
        flow_val = _str_field(rec, 'Flow')
        unit = _str_field(rec, 'Unit')
        product = _str_field(rec, 'Product')
        trade_val = rec.get('SUM(Trade Value )')

        if partner_type == 'country':
            key = (country, flow_val, unit, product)
        else:
            classification = _str_field(rec, 'Product Classification')
            key = (product, flow_val, country, classification, unit)

        row_map.setdefault(key, {})[year] = trade_val


def _sort_key_for_row(partner_type: str,
                      row_key: tuple[str, ...]) -> tuple[str, ...]:
    """Orders rows deterministically by (Product, Country, ...)."""
    if partner_type == 'country':
        return (row_key[3], row_key[0], row_key[1], row_key[2])
    return (row_key[0], row_key[2], row_key[1], row_key[3], row_key[4])


def iter_raw_events(raw_path: str) -> Iterator[dict[str, Any]]:
    """Yields parsed JSON event records from a .jsonl or .jsonl.gz capture."""
    opener = gzip.open if raw_path.endswith('.gz') else open
    with opener(raw_path, 'rt', encoding='utf-8') as fp:
        for line_num, line in enumerate(fp, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f'Invalid JSON in raw capture {raw_path!r} line '
                    f'{line_num}: {exc}') from exc
            if not isinstance(record, dict):
                raise ValueError(
                    f'Expected JSON object in {raw_path!r} line {line_num}, '
                    f'got {type(record)}.')
            yield record


def _apply_command_response(
    raw_body: str | None,
    *,
    seg_store: dict[str, dict[str, list[Any]]],
    qf_zone_id: str,
    table_zone_id: str,
    state: dict[str, Any],
) -> tuple[dict[str, Any], str | None, dict[str, Any] | None]:
    """Applies one VizQL command delta to offline replay state."""
    payload = json.loads(raw_body or '{}')
    apm = (payload.get('vqlCmdResponse', {}).get(
        'layoutStatus', {}).get('applicationPresModel') or {})
    update_data_segments(seg_store, apm.get('dataDictionary'))

    fresh_selection: str | None = None
    fresh_viz_data: dict[str, Any] | None = None
    zones = (apm.get('workbookPresModel', {}).get('dashboardPresModel',
                                                  {}).get('zones') or {})
    if qf_zone_id in zones:
        qf = (zones[qf_zone_id].get('presModelHolder',
                                    {}).get('quickFilterDisplay',
                                            {}).get('quickFilter', {}))
        if 'selectionSummary' in qf:
            fresh_selection = qf['selectionSummary']
            state['latest_selection'] = fresh_selection

    if table_zone_id in zones:
        visual = zones[table_zone_id].get('presModelHolder',
                                          {}).get('visual', {})
        if 'vizData' in visual:
            fresh_viz_data = visual['vizData']
            state['latest_table_viz_data'] = fresh_viz_data

    return apm, fresh_selection, fresh_viz_data


def _resolve_slice_output(
    idx: int,
    apm: dict[str, Any],
    fresh_selection: str | None,
    fresh_viz_data: dict[str, Any] | None,
    state: dict[str, Any],
) -> tuple[str | None, dict[str, Any] | None]:
    """Resolves (selection, viz_data) for one select_filter_index response."""
    latest_selection = state['latest_selection']
    if latest_selection in (None, '(None)'):
        return None, None
    if 'workbookPresModel' not in apm:
        if idx == 0 and state['latest_table_viz_data'] is not None:
            return latest_selection, state['latest_table_viz_data']
        return None, None
    if idx == 0:
        return latest_selection, state['latest_table_viz_data']
    if fresh_viz_data is not None:
        return latest_selection, fresh_viz_data
    return fresh_selection, None


def preprocess_slice_table(
    *,
    partner_type: str,
    flow: str,
    raw_dir: str,
    output_dir: str,
    raw_path: str | None = None,
    max_slices: int = 0,
) -> str:
    """Decodes one raw Tableau capture and writes its long-format CSV."""
    if partner_type not in PARTNER_TYPE_CONFIGS:
        raise ValueError(
            f'Unsupported partner_type {partner_type!r}; expected one of '
            f'{sorted(PARTNER_TYPE_CONFIGS.keys())}.')
    if flow not in FLOW_SLUGS:
        raise ValueError(f'Unsupported flow {flow!r}; expected one of '
                         f'{sorted(FLOW_SLUGS.keys())}.')
    if max_slices < 0:
        raise ValueError(f'max_slices must be >= 0, got {max_slices}.')

    capture_path = raw_path or resolve_raw_capture_path(raw_dir, partner_type,
                                                        flow)
    output_path = os.path.join(output_dir,
                               output_csv_filename(partner_type, flow))

    seg_store: dict[str, dict[str, list[Any]]] = {}
    controls: dict[str, Any] | None = None
    state: dict[str, Any] = {
        'latest_selection': None,
        'latest_table_viz_data': None,
    }
    row_map: dict[tuple[str, ...], dict[int, Any]] = {}
    years_seen: set[int] = set()
    slices_decoded = 0

    for event in iter_raw_events(capture_path):
        event_type = event.get('event')
        if event_type == 'bootstrap_session':
            chunks = parse_bootstrap_chunks(event.get('body') or '')
            zones = (chunks[0].get('worldUpdate', {}).get(
                'applicationPresModel', {}).get('workbookPresModel',
                                                {}).get('dashboardPresModel',
                                                        {}).get('zones', {}))
            controls = discover_controls(zones)
            state['latest_selection'] = controls['latest_selection']

            sec_pres = chunks[1].get('secondaryInfo',
                                     {}).get('presModelMap', {})
            dd_holder = (sec_pres.get('dataDictionary', {}).get(
                'presModelHolder', {}).get('genDataDictionaryPresModel'))
            seg_store = {}
            update_data_segments(seg_store, dd_holder)

            viz_map = (sec_pres.get('vizData',
                                    {}).get('presModelHolder',
                                            {}).get('genPresModelMapPresModel',
                                                    {}).get('presModelMap', {}))
            table_entry = viz_map.get(controls['table_worksheet'], {})
            state['latest_table_viz_data'] = (table_entry.get(
                'presModelHolder', {}).get('genVizDataPresModel'))
            continue

        if event_type not in ('set_parameter', 'select_filter_index'):
            continue
        if controls is None:
            raise RuntimeError(
                f'{event_type} appeared before bootstrap_session in '
                f'{capture_path!r}.')
        if event_type == 'set_parameter':
            _apply_command_response(
                event.get('body'),
                seg_store=seg_store,
                qf_zone_id=controls['qf_zone_id'],
                table_zone_id=controls['table_zone_id'],
                state=state,
            )
            continue

        idx = int(event['idx'])
        if max_slices > 0 and idx >= max_slices:
            break

        apm, fresh_selection, fresh_viz_data = _apply_command_response(
            event.get('body'),
            seg_store=seg_store,
            qf_zone_id=controls['qf_zone_id'],
            table_zone_id=controls['table_zone_id'],
            state=state,
        )
        selection, viz_data = _resolve_slice_output(idx, apm, fresh_selection,
                                                    fresh_viz_data, state)

        if selection in (None, '(None)'):
            break
        if max_slices == 0 and idx >= MAX_FILTER_SLICES:
            raise RuntimeError(
                f'Tableau quick-filter domain exceeded MAX_FILTER_SLICES '
                f'({MAX_FILTER_SLICES}) for partner_type={partner_type!r}, '
                f'flow={flow!r}; aborting to prevent silent data '
                f'truncation.')
        if viz_data is None:
            logging.warning(
                'No table vizData returned for %s/%s slice idx=%d (%s); '
                'skipping slice.',
                partner_type,
                flow,
                idx,
                selection,
            )
            continue

        decoded = decode_viz_table(seg_store, viz_data)
        if not decoded:
            logging.warning(
                'Empty decoded table for %s/%s slice idx=%d (%s).',
                partner_type,
                flow,
                idx,
                selection,
            )
            continue
        _accumulate_rows(partner_type, decoded, row_map, years_seen)
        slices_decoded += 1
        logging.info(
            'Decoded %s/%s slice %d (%s): %d rows.',
            partner_type,
            flow,
            idx,
            selection,
            len(decoded),
        )

    header = COUNTRY_HEADER if partner_type == 'country' else GEO_REGION_HEADER
    csv_rows: list[list[str]] = []
    for row_key in sorted(
            row_map.keys(),
            key=lambda k: _sort_key_for_row(partner_type, k),
    ):
        year_values = row_map[row_key]
        for year in sorted(year_values.keys()):
            formatted_val = format_trade_value(year_values[year])
            if formatted_val == '':
                continue
            csv_rows.append([*row_key, str(year), formatted_val])

    if not csv_rows:
        raise RuntimeError(
            f'No observations decoded for partner_type={partner_type!r}, '
            f'flow={flow!r} (slices_decoded={slices_decoded}).')

    sorted_years = sorted(years_seen)
    write_csv_atomic(output_path, header, csv_rows)
    logging.info(
        'Wrote %d rows (%d years, %d slices) to %s.',
        len(csv_rows),
        len(sorted_years),
        slices_decoded,
        output_path,
    )
    return output_path


def preprocess_all(
    *,
    raw_dir: str,
    output_dir: str,
    flows: list[str] | None = None,
    partner_types: list[str] | None = None,
    max_slices: int = 0,
) -> list[str]:
    """Preprocesses all requested (partner_type, flow) raw captures to CSV."""
    flow_list = flows if flows is not None else list(FLOW_SLUGS.keys())
    partner_list = (partner_types if partner_types is not None else
                    list(PARTNER_TYPE_CONFIGS))
    if not flow_list:
        raise ValueError('At least one trade flow must be specified.')
    if not partner_list:
        raise ValueError('At least one partner type must be specified.')

    written_paths: list[str] = []
    for partner_type in partner_list:
        for flow in flow_list:
            written_paths.append(
                preprocess_slice_table(
                    partner_type=partner_type,
                    flow=flow,
                    raw_dir=raw_dir,
                    output_dir=output_dir,
                    max_slices=max_slices,
                ))
    return written_paths


def _parse_csv_flag(raw: str) -> list[str]:
    """Splits a comma-separated flag string into non-empty stripped values."""
    return [item.strip() for item in raw.split(',') if item.strip()]


def main(_) -> None:
    preprocess_all(
        raw_dir=FLAGS.raw_dir,
        output_dir=FLAGS.output_dir,
        flows=_parse_csv_flag(FLAGS.flows),
        partner_types=_parse_csv_flag(FLAGS.partner_types),
        max_slices=FLAGS.max_slices,
    )


if __name__ == '__main__':
    _define_flags()
    app.run(main)
