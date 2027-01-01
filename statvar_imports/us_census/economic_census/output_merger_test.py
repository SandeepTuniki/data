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
"""Hermetic unit tests for output_merger.py."""

import csv
import os
import tempfile
import unittest

from statvar_imports.us_census.economic_census import output_merger


class OutputMergerTest(unittest.TestCase):
    """Tests shard merging, atomic publishing, MCF deduplication, and checks."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = tmp.name

    def _write(self, rel_path: str, content: str) -> str:
        full_path = os.path.join(self.tmp_dir, rel_path)
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with open(full_path, 'w', encoding='utf-8', newline='') as fp:
            fp.write(content)
        return full_path

    def _read(self, path: str) -> str:
        with open(path, 'r', encoding='utf-8') as fp:
            return fp.read()

    def test_atomic_output_path_publishes_and_creates_parent_dirs(self):
        target = os.path.join(self.tmp_dir, 'nested', 'dir', 'out.txt')

        with output_merger._atomic_output_path(target) as tmp_path:
            with open(tmp_path, 'w', encoding='utf-8') as fp:
                fp.write('published\n')
            self.assertFalse(os.path.exists(target))

        self.assertEqual(self._read(target), 'published\n')
        self.assertFalse(os.path.exists(f'{target}.tmp'))

    def test_atomic_output_path_cleans_up_temp_file_on_error(self):
        target = self._write('existing.txt', 'original\n')

        with self.assertRaisesRegex(ValueError, 'write aborted'):
            with output_merger._atomic_output_path(target) as tmp_path:
                with open(tmp_path, 'w', encoding='utf-8') as fp:
                    fp.write('partial\n')
                raise ValueError('write aborted')

        self.assertEqual(self._read(target), 'original\n')
        self.assertFalse(os.path.exists(f'{target}.tmp'))

    def test_iter_mcf_blocks_splits_blank_lines_and_handles_trailing_eof(self):
        mcf_path = self._write(
            'nodes.mcf',
            '\n  \nNode: dcid:sv1\ntypeOf: StatisticalVariable\n\n\n'
            'Node: dcid:sv2\ntypeOf: StatisticalVariable',
        )

        blocks = list(output_merger.iter_mcf_blocks(mcf_path))

        self.assertEqual(
            blocks,
            [
                'Node: dcid:sv1\ntypeOf: StatisticalVariable\n',
                'Node: dcid:sv2\ntypeOf: StatisticalVariable',
            ],
        )

    def test_iter_mcf_blocks_empty_file_yields_nothing(self):
        empty_path = self._write('empty.mcf', '')
        blank_path = self._write('blank.mcf', '   \n\n\t\n')

        self.assertEqual(list(output_merger.iter_mcf_blocks(empty_path)), [])
        self.assertEqual(list(output_merger.iter_mcf_blocks(blank_path)), [])

    def test_split_csv_arg_trims_whitespace_and_skips_empty_entries(self):
        self.assertEqual(
            output_merger.split_csv_arg(' a.csv , , b.csv,  c.csv '),
            ['a.csv', 'b.csv', 'c.csv'],
        )
        self.assertEqual(output_merger.split_csv_arg(''), [])
        self.assertEqual(output_merger.split_csv_arg(' , , '), [])

    def test_merge_shard_csvs_raises_on_header_mismatch_and_cleans_tmp(self):
        shard_a = self._write('a.csv', 'col1,col2\n1,2\n')
        shard_b = self._write('b.csv', 'col1,other\n3,4\n')
        out_csv = os.path.join(self.tmp_dir, 'merged.csv')

        with self.assertRaisesRegex(ValueError, 'Header mismatch'):
            output_merger.merge_shard_csvs([shard_a, shard_b], out_csv)

        self.assertFalse(os.path.exists(out_csv))
        self.assertFalse(os.path.exists(f'{out_csv}.tmp'))

    def test_merge_shard_csvs_empty_inputs_raise_and_clean_tmp(self):
        out_csv = os.path.join(self.tmp_dir, 'empty_out.csv')
        empty_a = self._write('empty_a.csv', '')
        empty_b = self._write('empty_b.csv', '')

        with self.assertRaisesRegex(RuntimeError, 'No shard CSV outputs'):
            output_merger.merge_shard_csvs([], out_csv)
        with self.assertRaisesRegex(RuntimeError, 'were empty'):
            output_merger.merge_shard_csvs([empty_a, empty_b], out_csv)

        self.assertFalse(os.path.exists(out_csv))
        self.assertFalse(os.path.exists(f'{out_csv}.tmp'))

    def test_merge_shard_tmcf_rewrites_entity_and_column_stems(self):
        src_tmcf = self._write(
            'div1__25.tmcf',
            'Node: E:div1__25->E0\n'
            'observationAbout: C:div1__25->observationAbout\n'
            'variableMeasured: C:div1__25->variableMeasured\n'
            'typeOf: dcs:StatVarObservation\n',
        )
        out_tmcf = os.path.join(self.tmp_dir, 'out', 'merged_div1.tmcf')

        output_merger.merge_shard_tmcf(src_tmcf, 'div1__25', out_tmcf,
                                       'merged_div1')

        content = self._read(out_tmcf)
        self.assertIn('Node: E:merged_div1->E0', content)
        self.assertIn('C:merged_div1->observationAbout', content)
        self.assertIn('C:merged_div1->variableMeasured', content)
        self.assertNotIn('div1__25', content)

    def test_merge_shard_counters_sums_counts_and_skips_headers_and_rates(self):
        c1 = self._write(
            'c1.csv',
            'counter,count\n'
            'output-svobs-csv-rows,100\n'
            'processing-input-rows-rate,42.5\n'
            'estimated-remaining_time,12\n'
            'non-numeric,abc\n',
        )
        c2 = self._write(
            'c2.csv',
            'key,value\n'
            'output-svobs-csv-rows,55\n'
            'short_row_ignored\n'
            '1:process_input_dropped-svobs-invalid,0\n',
        )
        missing = os.path.join(self.tmp_dir, 'does_not_exist.csv')
        out_csv = os.path.join(self.tmp_dir, 'counters.csv')

        merged = output_merger.merge_shard_counters([c1, c2, missing], out_csv)

        self.assertEqual(
            dict(merged),
            {
                '1:process_input_dropped-svobs-invalid': 0,
                'output-svobs-csv-rows': 155,
            },
        )
        with open(out_csv, 'r', encoding='utf-8', newline='') as fp:
            rows = list(csv.reader(fp))
        self.assertEqual(
            rows,
            [
                ['counter', 'count'],
                ['1:process_input_dropped-svobs-invalid', '0'],
                ['output-svobs-csv-rows', '155'],
            ],
        )

    def test_validate_merged_counters_flags_exact_and_suffixed_fatal_keys(self):
        output_merger._validate_merged_counters({
            'output-svobs-csv-rows': 500,
            'error-mismatched-svobs': 0,
            '1:stage_dropped-svobs-invalid': 0,
        })

        with self.assertRaisesRegex(
                RuntimeError,
                '1:stage_dropped-svobs-unresolved-date=3, '
                'error-mismatched-svobs=1',
        ):
            output_merger._validate_merged_counters({
                'error-mismatched-svobs': 1,
                '1:stage_dropped-svobs-unresolved-date': 3,
                'unrelated-counter': 9,
            })

    def test_write_nodes_atomically_writes_non_empty_and_deletes_on_empty(self):
        out_mcf = os.path.join(self.tmp_dir, 'stat_vars.mcf')
        nodes = {
            'dcid:Count_USCEstablishment': {
                'Node': 'dcid:Count_USCEstablishment',
                'typeOf': 'dcs:StatisticalVariable',
                'populationType': 'dcs:USCEstablishment',
            }
        }

        written = output_merger._write_nodes_atomically(nodes, out_mcf,
                                                        '# header\n')
        self.assertEqual(written, 1)
        self.assertIn('Count_USCEstablishment', self._read(out_mcf))
        self.assertFalse(os.path.exists(f'{out_mcf}.tmp'))

        removed_count = output_merger._write_nodes_atomically({}, out_mcf, '')
        self.assertEqual(removed_count, 0)
        self.assertFalse(os.path.exists(out_mcf))

    def test_dedup_mcf_blocks_to_file_counts_excluded_and_skips_comments(self):
        m1 = self._write(
            'm1.mcf',
            '# standalone comment block\n\n'
            'Node: dcid:sv_existing\ntypeOf: StatisticalVariable\n\n'
            'Node: dcs:sv_new_a\ntypeOf: StatisticalVariable\n',
        )
        m2 = self._write(
            'm2.mcf',
            'Node: dcid:sv_new_a\ntypeOf: StatisticalVariable\n\n'
            'Node: sv_new_b\ntypeOf: StatisticalVariable\n',
        )
        dst = os.path.join(self.tmp_dir, 'candidates.mcf')

        total_unique, written = output_merger._dedup_mcf_blocks_to_file(
            [m1, m2], dst, exclude_dcids={'sv_existing'})

        self.assertEqual((total_unique, written), (3, 2))
        self.assertEqual(
            output_merger._load_existing_dcids(dst),
            {'sv_new_a', 'sv_new_b'},
        )

    def test_extract_division_from_shard_path_supports_both_formats(self):
        self.assertEqual(
            output_merger._extract_division_from_shard_path(
                '/shards/div1_new_england__25_p02.csv'),
            'div1_new_england',
        )
        self.assertEqual(
            output_merger._extract_division_from_shard_path(
                '/shards/2022_06_p01.csv'),
            'div9_pacific_and_us',
        )
        with self.assertRaisesRegex(ValueError, 'Unknown US Census Division'):
            output_merger._extract_division_from_shard_path(
                '/shards/invalid_div__06.csv')
        with self.assertRaisesRegex(ValueError, 'Cannot determine'):
            output_merger._extract_division_from_shard_path(
                '/shards/plain_name.csv')

    def test_validate_statvar_dcids_rejects_non_dc_slashes(self):
        output_merger._validate_statvar_dcids(
            {'Count_Establishment_NAICS4245906', 'dc/abc123'})

        with self.assertRaisesRegex(RuntimeError, 'malformed StatVar DCID'):
            output_merger._validate_statvar_dcids(
                {'Count_Establishment_NAICS/4245906'})

    def test_format_worker_error_strips_counters_shutdown_noise_and_tails(self):
        noisy_stderr = (
            'line1\n'
            'ERROR: real failure\n'
            'Exception ignored in: <function Counters.__del__ at 0x1>\n'
            'Traceback (most recent call last):\n'
            '  File "counters.py", line 126, in __del__\n'
            "KeyError: 'psutil'\n"
            'final error detail\n')

        cleaned = output_merger._format_worker_error(noisy_stderr,
                                                     'ignored stdout',
                                                     max_lines=2)
        self.assertEqual(cleaned, 'ERROR: real failure\nfinal error detail')
        self.assertEqual(
            output_merger._format_worker_error('', 'stdout fallback'),
            'stdout fallback',
        )

    def test_merge_outputs_by_division_orders_divisions_and_validates_tmcf(
            self):
        header = 'observationAbout,variableMeasured,observationDate,value\n'
        p_ca = os.path.join(self.tmp_dir, 'work', 'div9_pacific_and_us__06')
        p_ma = os.path.join(self.tmp_dir, 'work', 'div1_new_england__25')
        self._write('work/div9_pacific_and_us__06.csv',
                    header + 'dcid:geoId/06,dcid:sv1,2022,10\n')
        self._write('work/div9_pacific_and_us__06.tmcf',
                    'Node: E:div9_pacific_and_us__06->E0\n')
        self._write('work/div1_new_england__25.csv',
                    header + 'dcid:geoId/25,dcid:sv1,2022,20\n')
        self._write('work/div1_new_england__25.tmcf',
                    'Node: E:div1_new_england__25->E0\n')

        completed = [
            ('/in/div9_pacific_and_us__06.csv', p_ca, f'{p_ca}_c.csv'),
            ('/in/div1_new_england__25.csv', p_ma, f'{p_ma}_c.csv'),
        ]
        out_prefix = os.path.join(self.tmp_dir, 'out', 'ec')

        result = output_merger.merge_outputs_by_division(completed, out_prefix)

        self.assertEqual(
            list(result.items()),
            [('div1_new_england', 1), ('div9_pacific_and_us', 1)],
        )
        self.assertIn(
            'Node: E:ec_div1_new_england->E0',
            self._read(f'{out_prefix}_div1_new_england.tmcf'),
        )

        p_no_tmcf = os.path.join(self.tmp_dir, 'work', 'div2_mid_atlantic__36')
        self._write('work/div2_mid_atlantic__36.csv',
                    header + 'dcid:geoId/36,dcid:sv1,2022,30\n')
        with self.assertRaisesRegex(RuntimeError, 'No shard TMCF outputs'):
            output_merger.merge_outputs_by_division(
                [('/in/div2_mid_atlantic__36.csv', p_no_tmcf, '')], out_prefix)


if __name__ == '__main__':
    unittest.main()
