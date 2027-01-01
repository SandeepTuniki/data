# Copyright 2027 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the 'License');
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#         https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an 'AS IS' BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Unit tests for Indonesia Census Health BPS table formatters."""

import csv
import os
import sys
import tempfile
import unittest

_CODEDIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_CODEDIR, '../../..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)

from statvar_imports.indonesia_census.health import table_formatters  # pylint: disable=wrong-import-position


class TableFormattersTest(unittest.TestCase):

    def test_format_year_header_prefixes_four_digit_year(self):
        self.assertEqual(table_formatters.format_year_header(' 2024 '),
                         'Year 2024')
        self.assertEqual(table_formatters.format_year_header('Total'), 'Total')

    def test_clean_label_strips_tags_entities_and_whitespace(self):
        raw = '  <b>Aceh</b> &amp;  North&nbsp;Sumatra  '
        self.assertEqual(table_formatters.clean_label(raw),
                         'Aceh & North Sumatra')
        self.assertEqual(table_formatters.clean_label(None), '')

    def test_html_table_grid_parser_expands_rowspan_and_colspan(self):
        html_src = (
            '<table>'
            '<tr><td rowspan="2">Prov</td><td colspan="2">Cases</td></tr>'
            '<tr><td>2020</td><td>2021</td></tr>'
            '<tr><td>Aceh</td><td>1</td><td>2</td></tr>'
            '</table>')
        parser = table_formatters._HTMLTableGridParser()
        parser.feed(html_src)
        self.assertEqual(
            parser.to_grid(),
            [
                ['Prov', 'Cases', 'Cases'],
                ['Prov', '2020', '2021'],
                ['Aceh', '1', '2'],
            ],
        )

    def test_html_table_grid_parser_defaults_invalid_spans_to_one(self):
        html_src = '<table><tr><td colspan="bad" rowspan="0">A</td><td>B</td></tr></table>'
        parser = table_formatters._HTMLTableGridParser()
        parser.feed(html_src)
        self.assertEqual(parser.to_grid(), [['A', 'B']])

    def test_normalize_numeric_cell_converts_indonesian_formats(self):
        cases = [
            ('4.969', '4969'),
            ('1.234,56', '1234.56'),
            ('2 727', '2727'),
            ('2 727,5', '2727.5'),
            ('-12,34', '-12.34'),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(table_formatters.normalize_numeric_cell(raw),
                                 expected)

    def test_normalize_numeric_cell_maps_sentinels_to_empty(self):
        for sentinel in ('-', '--', '–', '—', '...', 'n.a', 'N/A', 'NA'):
            with self.subTest(sentinel=sentinel):
                self.assertEqual(
                    table_formatters.normalize_numeric_cell(sentinel), '')

    def test_normalize_place_name_maps_abbreviations(self):
        self.assertEqual(
            table_formatters.normalize_place_name('KEP.  BANGKA BELITUNG'),
            'Kepulauan Bangka Belitung',
        )
        self.assertEqual(
            table_formatters.normalize_place_name('d.i. yogyakarta'),
            'DI YOGYAKARTA',
        )
        self.assertEqual(
            table_formatters.normalize_place_name('Jawa  Barat'),
            'Jawa Barat',
        )

    def test_write_single_turvar_csv_offset_zero(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, 'single.csv')
            table_formatters.write_single_turvar_csv(
                out_path, 'Title', 'Province', ['Aceh'], [''], ['2020', '2021'],
                {('Aceh', '', '2020'): 1.5})
            with open(out_path, 'r', encoding='utf-8') as f:
                rows = list(csv.reader(f))
        self.assertEqual(rows, [
            ['Title', '', ''],
            ['Province', 'Year 2020', 'Year 2021'],
            ['Aceh', '1.5', ''],
        ])

    def test_write_single_turvar_csv_offset_one(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, 'single_offset.csv')
            data = {('Aceh', '', '2020'): 1.5, ('Aceh', '', '2021'): 2.5}
            table_formatters.write_single_turvar_csv(out_path,
                                                     'Title',
                                                     'Province', ['Aceh'], [''],
                                                     ['2020', '2021'],
                                                     data,
                                                     title_col_offset=1)
            with open(out_path, 'r', encoding='utf-8') as f:
                rows = list(csv.reader(f))
        self.assertEqual(rows[0], ['', 'Title', ''])
        self.assertEqual(
            rows[1:],
            [['Province', 'Year 2020', 'Year 2021'], ['Aceh', '1.5', '2.5']])

    def test_write_multi_turvar_csv_without_title_row(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, 'multi.csv')
            data = {
                ('Aceh', 'Male', '2021'): 68,
                ('Aceh', 'Female', '2021'): 72
            }
            table_formatters.write_multi_turvar_csv(out_path, None, 'Province',
                                                    ['Aceh'],
                                                    ['Male', 'Female'],
                                                    ['2021'], data)
            with open(out_path, 'r', encoding='utf-8') as f:
                rows = list(csv.reader(f))
        self.assertEqual(rows, [
            ['', 'Male', 'Female'],
            ['Province', 'Year 2021', 'Year 2021'],
            ['Aceh', '68', '72'],
        ])

    def test_write_multi_turvar_csv_with_title_row(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, 'multi_title.csv')
            table_formatters.write_multi_turvar_csv(
                out_path,
                'Life Exp',
                'Province', ['Aceh'], ['Male'], ['2021'],
                {('Aceh', 'Male', '2021'): 68},
                include_title_row=True)
            with open(out_path, 'r', encoding='utf-8') as f:
                rows = list(csv.reader(f))
        expected = [['Life Exp', ''], ['Province', 'Male'], ['', 'Year 2021'],
                    ['Aceh', '68']]
        self.assertEqual(rows, expected)

    def test_process_aids_static_table_formats_and_stops_at_footnote(self):
        grid = [
            ['Title', '', ''],
            ['Provinsi', 'Kasus', 'Meninggal'],
            ['', '2008 2', '2009'],
            ['Jumlah', '4.969', '899'],
            ['Sumber: Kemenkes', '', ''],
            ['Ignored', '1', '2'],
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, 'aids.csv')
            table_formatters.process_aids_static_table(grid, out_path)
            with open(out_path, 'r', encoding='utf-8') as f:
                rows = list(csv.reader(f))
        self.assertEqual(rows, [
            ['Provinsi', 'Kasus', 'Meninggal'],
            ['', 'Year 2008', 'Year 2009'],
            ['INDONESIA', '4969', '899'],
        ])

    def test_process_aids_static_table_raises_on_missing_metric_header(self):
        grid = [['Title'], ['Provinsi', '2008'], ['', '2009'], ['Aceh', '1']]
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, 'aids.csv')
            with self.assertRaisesRegex(RuntimeError, 'metric category header'):
                table_formatters.process_aids_static_table(grid, out_path)

    def test_process_health_complaint_static_table_formats_headers(self):
        grid = [
            ['Title', '', ''],
            ['Provinsi', '2025', '2025'],
            ['', 'LAKI-LAKI', 'PEREMPUAN'],
            ['', 'Perkotaan + Perdesaan', 'Perdesaan'],
            ['Kep. Riau', '21,5', '27,0'],
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, 'hc.csv')
            table_formatters.process_health_complaint_static_table(
                grid, out_path)
            with open(out_path, 'r', encoding='utf-8') as f:
                rows = list(csv.reader(f))
        self.assertEqual(rows, [
            ['P R O V I N S I', 'Year 2025', 'Year 2025'],
            ['', 'LAKILAKI Perkotaan+Perdesaan', 'PEREMPUAN Perdesaan'],
            ['Kepulauan Riau', '21.5', '27.0'],
        ])

    def test_process_health_complaint_static_table_raises_on_mismatch(self):
        grid = [
            ['Title'],
            ['Provinsi', '2025', '2025'],
            ['', 'LAKI-LAKI', 'PEREMPUAN'],
            ['', 'Perkotaan'],
            ['Aceh', '21,5', '27,0'],
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, 'hc.csv')
            with self.assertRaisesRegex(RuntimeError,
                                        'Mismatched gender/area header'):
                table_formatters.process_health_complaint_static_table(
                    grid, out_path)

    def test_process_outpatient_static_table_splits_and_drops_jumlah(self):
        grid = [['PENDUDUK LAKI-LAKI'], ['Provinsi', '2009', '2009'],
                ['', 'RS', 'Jumlah'], ['I N D O N E S I A', '6,7', '100,0'],
                ['PENDUDUK PEREMPUAN'], ['Provinsi', '2009', '2009'],
                ['', 'RS', 'Jumlah'], ['Aceh', '10,5', '100,0']]
        with tempfile.TemporaryDirectory() as tmpdir:
            m_path = os.path.join(tmpdir, 'm.csv')
            f_path = os.path.join(tmpdir, 'f.csv')
            table_formatters.process_outpatient_static_table(
                grid, m_path, f_path)
            with open(m_path, 'r', encoding='utf-8') as f:
                male = list(csv.reader(f))
            with open(f_path, 'r', encoding='utf-8') as f:
                female = list(csv.reader(f))
        self.assertEqual(male,
                         [['Provinsi', 'Year 2009'],
                          ['PENDUDUK LAKI-LAKI', 'RS'], ['Indonesia', '6.7']])
        self.assertEqual(female,
                         [['Provinsi', 'Year 2009'],
                          ['PENDUDUK PEREMPUAN', 'RS'], ['Aceh', '10.5']])

    def test_process_outpatient_static_table_keeps_first_male_section(self):
        grid = [['PENDUDUK LAKI-LAKI'], ['Provinsi', '2009'], ['', 'RS'],
                ['Aceh', '6,7'], ['PENDUDUK LAKI-LAKI'], ['Provinsi', '2010'],
                ['', 'RS'], ['Aceh', '9,9'], ['PENDUDUK PEREMPUAN'],
                ['Provinsi', '2009'], ['', 'RS'], ['Aceh', '10,5']]
        with tempfile.TemporaryDirectory() as tmpdir:
            m_path = os.path.join(tmpdir, 'm.csv')
            f_path = os.path.join(tmpdir, 'f.csv')
            table_formatters.process_outpatient_static_table(
                grid, m_path, f_path)
            with open(m_path, 'r', encoding='utf-8') as f:
                male = list(csv.reader(f))
        self.assertEqual(male, [['Provinsi', 'Year 2009'],
                                ['PENDUDUK LAKI-LAKI', 'RS'], ['Aceh', '6.7']])

    def test_process_outpatient_static_table_raises_when_section_missing(self):
        grid = [
            ['PENDUDUK LAKI-LAKI'],
            ['Provinsi', '2009'],
            ['', 'RS'],
            ['Aceh', '6,7'],
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaisesRegex(RuntimeError,
                                        'Expected both Male and Female'):
                table_formatters.process_outpatient_static_table(
                    grid, os.path.join(tmpdir, 'm.csv'),
                    os.path.join(tmpdir, 'f.csv'))

    def test_process_outpatient_static_table_raises_on_header_mismatch(self):
        grid = [
            ['PENDUDUK LAKI-LAKI'],
            ['Provinsi', '2009'],
            ['', 'RS', 'Puskesmas'],
            ['Aceh', '6,7', '8,9'],
            ['PENDUDUK PEREMPUAN'],
            ['Provinsi', '2009'],
            ['', 'RS'],
            ['Aceh', '7,1'],
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaisesRegex(RuntimeError,
                                        'Mismatched header lengths'):
                table_formatters.process_outpatient_static_table(
                    grid, os.path.join(tmpdir, 'm.csv'),
                    os.path.join(tmpdir, 'f.csv'))


if __name__ == '__main__':
    unittest.main()
