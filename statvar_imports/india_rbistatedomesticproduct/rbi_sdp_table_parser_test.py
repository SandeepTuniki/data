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
"""Unit tests for rbi_sdp_table_parser.py."""

import unittest

from statvar_imports.india_rbistatedomesticproduct import rbi_sdp_table_parser


class ParseTocSdpTablesTest(unittest.TestCase):

    def test_parses_sdp_entries_and_next_section_page(self):
        toc_pages = [
            dict(data=[
                [dict(text='CONTENTS')],
                [dict(text='STATE DOMESTIC PRODUCT')],
                [dict(text='19 Per Capita NSDP (Current) 41')],
                [dict(text='20 Per Capita NSDP (Constant) 44')],
                [dict(text='AGRICULTURE AND ALLIED')],
                [dict(text='21 Land Use Statistics 50')],
            ])
        ]

        tables, next_page = rbi_sdp_table_parser.parse_toc_sdp_tables(toc_pages)

        self.assertEqual(tables, [(19, 41), (20, 44)])
        self.assertEqual(next_page, 50)

    def test_ignores_lines_before_contents_heading(self):
        toc_pages = [
            dict(data=[
                [dict(text='STATE DOMESTIC PRODUCT')],
                [dict(text='19 Early Mention 12')],
                [dict(text='CONTENTS')],
                [dict(text='STATE DOMESTIC PRODUCT')],
                [dict(text='19 Real Table 40')],
            ])
        ]

        tables, next_page = rbi_sdp_table_parser.parse_toc_sdp_tables(toc_pages)

        self.assertEqual(tables, [(19, 40)])
        self.assertIsNone(next_page)

    def test_skips_repeated_sdp_heading_inside_section(self):
        toc_pages = [
            dict(data=[
                [dict(text='CONTENTS')],
                [dict(text='STATE DOMESTIC PRODUCT')],
                [dict(text='19 Table One 40')],
                [dict(text='STATE DOMESTIC PRODUCT (CONTD)')],
                [dict(text='20 Table Two 42')],
            ])
        ]

        tables, next_page = rbi_sdp_table_parser.parse_toc_sdp_tables(toc_pages)

        self.assertEqual(tables, [(19, 40), (20, 42)])
        self.assertIsNone(next_page)

    def test_resolves_wrapped_sdp_and_next_section_entries(self):
        toc_pages = [
            dict(data=[
                [dict(text='CONTENTS')],
                [dict(text='STATE DOMESTIC PRODUCT')],
                [dict(text='19 Per Capita Net State')],
                [dict(text='Domestic Product 41')],
                [dict(text='AGRICULTURE')],
                [dict(text='20 Production of')],
                [dict(text='Foodgrains 52')],
            ])
        ]

        tables, next_page = rbi_sdp_table_parser.parse_toc_sdp_tables(toc_pages)

        self.assertEqual(tables, [(19, 41)])
        self.assertEqual(next_page, 52)

    def test_rejects_years_and_large_table_number_jumps(self):
        toc_pages = [
            dict(data=[
                [dict(text='CONTENTS')],
                [dict(text='STATE DOMESTIC PRODUCT')],
                [dict(text='1999 Some Year Line 10')],
                [dict(text='19 Valid Table 2024')],
                [dict(text='19 Valid Table 41')],
                [dict(text='30 Too Big Jump 45')],
                [dict(text='20 Next Valid Table 43')],
            ])
        ]

        tables, next_page = rbi_sdp_table_parser.parse_toc_sdp_tables(toc_pages)

        self.assertEqual(tables, [(19, 41), (20, 43)])
        self.assertIsNone(next_page)

    def test_raises_on_unresolved_sdp_entry_before_section_heading(self):
        toc_pages = [
            dict(data=[
                [dict(text='CONTENTS')],
                [dict(text='STATE DOMESTIC PRODUCT')],
                [dict(text='19 Wrapped Without Page')],
                [dict(text='AGRICULTURE')],
            ])
        ]

        with self.assertRaisesRegex(RuntimeError, 'before section heading'):
            rbi_sdp_table_parser.parse_toc_sdp_tables(toc_pages)

    def test_raises_on_unresolved_sdp_entry_before_next_table(self):
        toc_pages = [
            dict(data=[
                [dict(text='CONTENTS')],
                [dict(text='STATE DOMESTIC PRODUCT')],
                [dict(text='19 Wrapped Without Page')],
                [dict(text='20 Next Table 44')],
            ])
        ]

        with self.assertRaisesRegex(RuntimeError, 'before Table 20'):
            rbi_sdp_table_parser.parse_toc_sdp_tables(toc_pages)

    def test_raises_on_unresolved_sdp_entry_at_eof(self):
        toc_pages = [
            dict(data=[
                [dict(text='CONTENTS')],
                [dict(text='STATE DOMESTIC PRODUCT')],
                [dict(text='19 Wrapped Without Page')],
            ])
        ]

        with self.assertRaisesRegex(RuntimeError, 'end of TOC'):
            rbi_sdp_table_parser.parse_toc_sdp_tables(toc_pages)

    def test_after_section_returns_none_on_unresolved_before_heading(self):
        toc_pages = [
            dict(data=[
                [dict(text='CONTENTS')],
                [dict(text='STATE DOMESTIC PRODUCT')],
                [dict(text='19 Only SDP Table 41')],
                [dict(text='AGRICULTURE')],
                [dict(text='20 Missing Page')],
                [dict(text='INDUSTRY')],
                [dict(text='21 Later Section 60')],
            ])
        ]

        tables, next_page = rbi_sdp_table_parser.parse_toc_sdp_tables(toc_pages)

        self.assertEqual(tables, [(19, 41)])
        self.assertIsNone(next_page)

    def test_after_section_returns_none_on_unresolved_before_next_table(self):
        toc_pages = [
            dict(data=[
                [dict(text='CONTENTS')],
                [dict(text='STATE DOMESTIC PRODUCT')],
                [dict(text='19 Only SDP Table 41')],
                [dict(text='AGRICULTURE')],
                [dict(text='20 Missing Page')],
                [dict(text='21 Next Table 55')],
            ])
        ]

        tables, next_page = rbi_sdp_table_parser.parse_toc_sdp_tables(toc_pages)

        self.assertEqual(tables, [(19, 41)])
        self.assertIsNone(next_page)


class ParsePdfTablePageTest(unittest.TestCase):

    def test_parses_table_headers_and_wrapped_title(self):
        page_data = [
            [dict(text='TABLE 19 : PER CAPITA NET STATE')],
            [dict(text='DOMESTIC PRODUCT')],
            [dict(text='(AT CURRENT PRICES)')],
            [dict(text='(₹ Lakh)')],
            [dict(text='Base: 2011-12')],
            [dict(text='State/Union Territory')],
            [dict(text='2021-22'), dict(text='2022-23')],
        ]

        parsed = rbi_sdp_table_parser.parse_pdf_table_page(page_data)

        self.assertEqual(parsed['table_num'], 19)
        self.assertEqual(parsed['title'],
                         'TABLE 19 : PER CAPITA NET STATE DOMESTIC PRODUCT')
        self.assertEqual((parsed['subtitle'], parsed['unit'], parsed['base']),
                         ('(AT CURRENT PRICES)', '(₹ Lakh)', 'Base: 2011-12'))

    def test_parses_indian_numbers_dashes_and_stops_at_source(self):
        page_data = [
            [dict(text='TABLE 19 : TITLE')],
            [dict(text='2021-22'), dict(text='2022-23')],
            [dict(text='Goa'),
             dict(text='4,50,123'),
             dict(text='-')],
            [dict(text='Source: NSO')],
            [dict(text='Ignored Line')],
        ]

        parsed = rbi_sdp_table_parser.parse_pdf_table_page(page_data)

        self.assertEqual(parsed['years'], ['2021-22', '2022-23'])
        self.assertEqual(parsed['rows'], [('Goa', ['4,50,123', '-'])])
        self.assertEqual(parsed['unparsed'], [])

    def test_returns_none_for_empty_non_table_or_missing_years(self):
        non_table = [[dict(text='AGRICULTURE')]]
        missing_years = [[dict(text='TABLE 19 : TITLE')], [dict(text='Goa 10')]]

        self.assertIsNone(rbi_sdp_table_parser.parse_pdf_table_page([]))
        self.assertIsNone(rbi_sdp_table_parser.parse_pdf_table_page(non_table))
        self.assertIsNone(
            rbi_sdp_table_parser.parse_pdf_table_page(missing_years))

    def test_stops_at_multi_year_page_number_and_flags_bad_rows(self):
        page_data = [
            [dict(text='TABLE 19 : TITLE')],
            [dict(text='2021-22 2022-23')],
            [dict(text='Wrapped State')],
            [dict(text='Goa 100 200')],
            [dict(text='42')],
            [dict(text='Kerala 300 400')],
        ]

        parsed = rbi_sdp_table_parser.parse_pdf_table_page(page_data)

        self.assertEqual(parsed['rows'], [('Goa', ['100', '200'])])
        self.assertEqual(parsed['unparsed'], ['Wrapped State'])

    def test_single_year_keeps_mid_body_digit_and_stops_at_trailing_digit(self):
        page_data = [
            [dict(text='TABLE 19 : TITLE')],
            [dict(text='2022-23')],
            [dict(text='1234')],
            [dict(text='Goa 100')],
            [dict(text='42')],
            [dict(text='Note: footer')],
        ]

        parsed = rbi_sdp_table_parser.parse_pdf_table_page(page_data)

        self.assertEqual(parsed['rows'], [('Goa', ['100'])])
        self.assertEqual(parsed['unparsed'], ['1234'])


class TableParserHelpersTest(unittest.TestCase):

    def test_compute_split_x_uses_ratio_between_state_and_year_columns(self):
        page_data = [[
            dict(text='State/Union Territory', left=40.0, width=80.0),
            dict(text='2021-22', left=220.0, width=40.0),
        ]]

        split_x = rbi_sdp_table_parser.compute_split_x(page_data, ratio=0.25)

        self.assertEqual(split_x, 145.0)

    def test_compute_split_x_falls_back_to_160_without_headers(self):
        page_data = [[dict(text='Goa', left=40.0, width=20.0)]]

        split_x = rbi_sdp_table_parser.compute_split_x(page_data)

        self.assertEqual(split_x, 160.0)

    def test_is_trailing_section_divider_or_blank(self):
        blank = []
        heading = [[dict(text='AGRICULTURE AND ALLIED')]]
        boilerplate = [[dict(text='TABLE OF CONTENTS')]]
        multi_line = [[dict(text='AGRICULTURE')], [dict(text='SECOND LINE')]]

        is_divider = rbi_sdp_table_parser._is_trailing_section_divider_or_blank
        self.assertTrue(is_divider(blank))
        self.assertTrue(is_divider(heading))
        self.assertFalse(is_divider(boilerplate))
        self.assertFalse(is_divider(multi_line))

    def test_build_expected_table_page_map_maps_span(self):
        page_map, counts = rbi_sdp_table_parser._build_expected_table_page_map(
            toc_tables=[(19, 10), (20, 12)],
            next_section_printed=14,
            offset=5,
            end_pdf=18,
        )

        self.assertEqual(page_map, {15: 19, 16: 19, 17: 20, 18: 20})
        self.assertEqual(counts, {19: 2, 20: 2})

    def test_build_expected_table_page_map_raises_on_non_increasing_pages(self):
        with self.assertRaisesRegex(RuntimeError, 'Non-increasing'):
            rbi_sdp_table_parser._build_expected_table_page_map([(19, 10),
                                                                 (20, 10)],
                                                                None, 5, 20)

    def test_build_expected_table_page_map_raises_on_bad_next_section(self):
        with self.assertRaisesRegex(RuntimeError, 'does not follow'):
            rbi_sdp_table_parser._build_expected_table_page_map([(19, 10)], 10,
                                                                5, 20)


if __name__ == '__main__':
    unittest.main()
