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
"""Unit tests for DynamicWorld_Floods S2 consolidation and shared I/O helpers."""

import csv
import os
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.dirname(os.path.dirname(_TEST_DIR))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from floods.dynamicworld_floods import s2_consolidation  # pylint: disable=wrong-import-position

_LEVEL13_CELL_A = 's2CellId/0x5b267c8c00000000'
_LEVEL13_CELL_B = 's2CellId/0x5b267cec00000000'
_LEVEL13_CELL_C = 's2CellId/0x07054dbc00000000'
_LEVEL10_PARENT = 's2CellId/0x5b267d0000000000'


class S2ConsolidationTest(unittest.TestCase):
    """Tests for s2_consolidation file helpers, KG filtering, and CSV merging."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = tmp.name

    def _write_csv(self, filename, header, rows):
        path = os.path.join(self.tmp_dir, filename)
        with open(path, 'w', encoding='utf-8', newline='') as fh:
            writer = csv.writer(fh)
            writer.writerow(header)
            writer.writerows(rows)
        return path

    def _mock_dc_client(self, provs):

        def _fetch(node_dcids, **_):
            data = {
                d: dict(arcs=dict(typeOf=dict(nodes=provs.get(d, []))))
                for d in node_dcids
            }
            return types.SimpleNamespace(to_dict=lambda: dict(data=data))

        client = mock.MagicMock()
        client.node.fetch.side_effect = _fetch
        return client

    def test_atomic_write_path_publishes_and_creates_parent_dir(self):
        target = os.path.join(self.tmp_dir, 'nested', 'out.txt')

        with s2_consolidation._atomic_write_path(target) as tmp_path:
            Path(tmp_path).write_text('final-content', encoding='utf-8')

        self.assertEqual(
            Path(target).read_text(encoding='utf-8'), 'final-content')
        self.assertEqual(os.listdir(os.path.dirname(target)), ['out.txt'])

    def test_atomic_write_path_removes_temp_file_on_exception(self):
        target = os.path.join(self.tmp_dir, 'out.txt')

        with self.assertRaises(RuntimeError):
            with s2_consolidation._atomic_write_path(target) as tmp_path:
                Path(tmp_path).write_text('partial', encoding='utf-8')
                raise RuntimeError('write failed')

        self.assertFalse(os.path.exists(target))
        self.assertEqual(os.listdir(self.tmp_dir), [])

    def test_is_nonempty_file_distinguishes_missing_empty_dir_and_data(self):
        missing = os.path.join(self.tmp_dir, 'missing.csv')
        empty = os.path.join(self.tmp_dir, 'empty.csv')
        nonempty = os.path.join(self.tmp_dir, 'data.csv')
        Path(empty).write_text('', encoding='utf-8')
        Path(nonempty).write_text('x', encoding='utf-8')

        self.assertFalse(s2_consolidation._is_nonempty_file(''))
        self.assertFalse(s2_consolidation._is_nonempty_file(missing))
        self.assertFalse(s2_consolidation._is_nonempty_file(empty))
        self.assertFalse(s2_consolidation._is_nonempty_file(self.tmp_dir))
        self.assertTrue(s2_consolidation._is_nonempty_file(nonempty))

    def test_map_concurrent_sequential_runs_in_caller_thread(self):
        self.assertEqual(
            s2_consolidation._map_concurrent(lambda x: x, [], max_workers=4),
            [],
        )
        caller_tid = threading.get_ident()
        tids = []

        def _worker(val):
            tids.append(threading.get_ident())
            return val * 10

        result = s2_consolidation._map_concurrent(_worker, [3, 1, 2],
                                                  max_workers=1)

        self.assertEqual(result, [30, 10, 20])
        self.assertEqual(tids, [caller_tid, caller_tid, caller_tid])

    def test_map_concurrent_parallel_preserves_input_order(self):
        # Force item 0 to finish after item 1 via an event to verify ordering.
        second_done = threading.Event()

        def _worker(val):
            if val == 0:
                second_done.wait(timeout=5)
            else:
                second_done.set()
            return f'item-{val}'

        result = s2_consolidation._map_concurrent(_worker, [0, 1],
                                                  max_workers=2)

        self.assertEqual(result, ['item-0', 'item-1'])

    def test_normalize_s2_dcid_prefixes_bare_s2_cells_and_strips_whitespace(
            self):
        self.assertEqual(
            s2_consolidation._normalize_s2_dcid(f'  {_LEVEL13_CELL_A}\n'),
            f'dcid:{_LEVEL13_CELL_A}',
        )
        self.assertEqual(
            s2_consolidation._normalize_s2_dcid(f' dcid:{_LEVEL13_CELL_A} '),
            f'dcid:{_LEVEL13_CELL_A}',
        )
        self.assertEqual(s2_consolidation._normalize_s2_dcid('geoId/06'),
                         'geoId/06')

    def test_load_known_kg_s2_cells_returns_empty_when_unset_or_missing(self):
        self.assertEqual(s2_consolidation._load_known_kg_s2_cells(''), set())
        self.assertEqual(s2_consolidation._load_known_kg_s2_cells(self.tmp_dir),
                         set())

    def test_save_and_load_known_kg_s2_cells_round_trip(self):
        cache_dir = os.path.join(self.tmp_dir, 'kg_cache')

        s2_consolidation._save_known_kg_s2_cells('',
                                                 {f'dcid:{_LEVEL13_CELL_A}'})
        s2_consolidation._save_known_kg_s2_cells(
            cache_dir,
            {f'dcid:{_LEVEL13_CELL_B}', f'dcid:{_LEVEL13_CELL_A}'},
        )

        self.assertEqual(
            s2_consolidation._load_known_kg_s2_cells(cache_dir),
            {f'dcid:{_LEVEL13_CELL_A}', f'dcid:{_LEVEL13_CELL_B}'},
        )

    def test_filter_missing_kg_s2_dcids_skips_external_and_keeps_own_provenance(
            self):
        client = self._mock_dc_client({
            _LEVEL13_CELL_B: [dict(provenanceId='dc/base/Place')],
            _LEVEL13_CELL_C: [dict(provenanceId='dc/base/DynamicWorld_Floods')],
        })

        missing = s2_consolidation._filter_missing_kg_s2_dcids(
            [_LEVEL13_CELL_B, f'dcid:{_LEVEL13_CELL_C}', _LEVEL10_PARENT],
            batch_size=1,
            max_workers=2,
            get_dc_client=lambda: client,
        )

        self.assertEqual(missing,
                         [f'dcid:{_LEVEL13_CELL_C}', f'dcid:{_LEVEL10_PARENT}'])

    def test_filter_missing_kg_s2_dcids_reuses_and_updates_cache(self):
        cache_dir = os.path.join(self.tmp_dir, 'kg_cache')
        s2_consolidation._save_known_kg_s2_cells(cache_dir,
                                                 {f'dcid:{_LEVEL13_CELL_A}'})
        client = self._mock_dc_client(
            {_LEVEL13_CELL_B: [dict(provenanceId='dc/base/Place')]})

        missing = s2_consolidation._filter_missing_kg_s2_dcids(
            [f'dcid:{_LEVEL13_CELL_A}', _LEVEL13_CELL_B, _LEVEL10_PARENT],
            cache_dir=cache_dir,
            get_dc_client=lambda: client,
        )

        self.assertEqual(missing, [f'dcid:{_LEVEL10_PARENT}'])
        queried = sorted(d for c in client.node.fetch.call_args_list
                         for d in c.kwargs['node_dcids'])
        self.assertEqual(queried, [_LEVEL13_CELL_B, _LEVEL10_PARENT])
        self.assertEqual(
            s2_consolidation._load_known_kg_s2_cells(cache_dir),
            {f'dcid:{_LEVEL13_CELL_A}', f'dcid:{_LEVEL13_CELL_B}'},
        )

    def test_write_s2_places_mcf_formats_level13_parent_and_omits_for_level10(
            self):
        out_mcf = os.path.join(self.tmp_dir, 'places.mcf')

        count = s2_consolidation._write_s2_places_mcf(
            [_LEVEL10_PARENT, f'dcid:{_LEVEL13_CELL_A}'],
            out_mcf,
        )

        self.assertEqual(count, 2)
        expected = ('Node: dcid:s2CellId/0x5b267c8c00000000\n'
                    'typeOf: dcid:S2CellLevel13\n'
                    'containedInPlace: dcid:s2CellId/0x5b267d0000000000\n'
                    'name: "Level 13 S2 Cell 0x5b267c8c00000000"\n\n'
                    'Node: dcid:s2CellId/0x5b267d0000000000\n'
                    'typeOf: dcid:S2CellLevel10\n'
                    'name: "Level 10 S2 Cell 0x5b267d0000000000"\n\n')
        self.assertEqual(Path(out_mcf).read_text(encoding='utf-8'), expected)

    def test_write_s2_places_mcf_rejects_invalid_hex_and_invalid_cell_id(self):
        out_mcf = os.path.join(self.tmp_dir, 'bad.mcf')

        with self.assertRaises(ValueError):
            s2_consolidation._write_s2_places_mcf(['dcid:s2CellId/not_hex'],
                                                  out_mcf)
        with self.assertRaises(ValueError):
            s2_consolidation._write_s2_places_mcf(['dcid:s2CellId/0x0'],
                                                  out_mcf)
        self.assertFalse(os.path.exists(out_mcf))

    def test_consolidate_merges_schemas_and_sorts_output(self):
        raster_csv = self._write_csv('b_raster.csv',
                                     ['area', 'date', 's2CellId'], [
                                         ['0.25', '2026-10', _LEVEL13_CELL_B],
                                         ['', '2026-10', _LEVEL13_CELL_A],
                                     ])
        annual_csv = self._write_csv(
            'a_annual.csv', s2_consolidation._S2_SVOBS_HEADER, [
                [f'dcid:{_LEVEL13_CELL_A}', '2026-10', 'P1M', '0.50'],
                [f'dcid:{_LEVEL13_CELL_B}', '2025-12', 'P1M', '1.00'],
            ])
        out_csv = os.path.join(self.tmp_dir, 'out.csv')

        count = s2_consolidation._consolidate_s2_svobs_csvs(
            [raster_csv, annual_csv], out_csv)

        self.assertEqual(count, 3)
        with open(out_csv, 'r', encoding='utf-8', newline='') as fh:
            rows = list(csv.reader(fh))
        self.assertEqual(rows, [
            s2_consolidation._S2_SVOBS_HEADER,
            [f'dcid:{_LEVEL13_CELL_B}', '2025-12', 'P1M', '1.00'],
            [f'dcid:{_LEVEL13_CELL_A}', '2026-10', 'P1M', '0.50'],
            [f'dcid:{_LEVEL13_CELL_B}', '2026-10', 'P1M', '0.25'],
        ])

    def test_consolidate_dedupes_identical_rows_with_warning(self):
        csv_path = self._write_csv(
            'dupes.csv',
            ['area', 'date', 's2CellId'],
            [
                ['0.25', '2026-10', _LEVEL13_CELL_B],
                ['0.25', '2026-10', f'dcid:{_LEVEL13_CELL_B}'],
            ],
        )
        out_csv = os.path.join(self.tmp_dir, 'out.csv')

        with self.assertLogs(level='WARNING') as logs:
            count = s2_consolidation._consolidate_s2_svobs_csvs([csv_path],
                                                                out_csv)

        self.assertEqual(count, 1)
        self.assertTrue(any('identical duplicate' in m for m in logs.output))

    def test_consolidate_raises_on_conflicting_duplicate_area_strings(self):
        csv_path = self._write_csv(
            'conflict.csv',
            ['area', 'date', 's2CellId'],
            [
                ['0.5', '2026-10', _LEVEL13_CELL_A],
                ['0.50', '2026-10', _LEVEL13_CELL_A],
            ],
        )
        out_csv = os.path.join(self.tmp_dir, 'out.csv')

        with self.assertRaises(ValueError):
            s2_consolidation._consolidate_s2_svobs_csvs([csv_path], out_csv)

    def test_consolidate_empty_input_writes_header_only_and_skips_places_mcf(
            self):
        header_only = self._write_csv('empty.csv', ['area', 'date', 's2CellId'],
                                      [])
        out_csv = os.path.join(self.tmp_dir, 'out.csv')
        out_mcf = os.path.join(self.tmp_dir, 'places.mcf')

        count = s2_consolidation._consolidate_s2_svobs_csvs([header_only],
                                                            out_csv,
                                                            places_mcf=out_mcf)

        self.assertEqual(count, 0)
        self.assertEqual(
            Path(out_csv).read_text(encoding='utf-8').splitlines(),
            [','.join(s2_consolidation._S2_SVOBS_HEADER)],
        )
        self.assertFalse(os.path.exists(out_mcf))


if __name__ == '__main__':
    unittest.main()
