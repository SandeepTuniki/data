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
"""Unit tests for rbi_sdp_split_parser.py."""

import unittest

from statvar_imports.india_rbistatedomesticproduct import rbi_sdp_split_parser


class ParseSplitBodyRowsCoordsTest(unittest.TestCase):

    def test_attaches_leading_and_trailing_fragments_within_gap(self):
        page = [
            [
                dict(text='2021-22', top=10.0, height=10.0),
                dict(text='2022-23', top=10.0, height=10.0),
            ],
            [dict(text='Jammu &', top=30.0, height=10.0)],
            [
                dict(text='', top=42.0, height=10.0),
                dict(text='10 20', top=42.0, height=10.0),
            ],
            [dict(text='Kashmir', top=54.0, height=10.0)],
        ]

        rows, unparsed = rbi_sdp_split_parser.parse_split_body_rows(
            page, ['2021-22', '2022-23'])

        self.assertEqual(rows, [('Jammu & Kashmir', ['10', '20'])])
        self.assertEqual(unparsed, [])

    def test_tie_breaker_attaches_to_next_when_only_prev_has_left(self):
        page = [
            [dict(text='2021-22', top=10.0, height=10.0)],
            [
                dict(text='Row', top=30.0, height=10.0),
                dict(text='10.5', top=30.0, height=10.0),
            ],
            [dict(text='Mid', top=42.0, height=10.0)],
            [
                dict(text='', top=54.0, height=10.0),
                dict(text='20.5', top=54.0, height=10.0),
            ],
        ]

        rows, unparsed = rbi_sdp_split_parser.parse_split_body_rows(
            page, ['2021-22'])

        self.assertEqual(rows, [('Row', ['10.5']), ('Mid', ['20.5'])])
        self.assertEqual(unparsed, [])

    def test_tie_breaker_attaches_to_prev_when_only_next_has_left(self):
        page = [
            [dict(text='2021-22', top=10.0, height=10.0)],
            [
                dict(text='', top=30.0, height=10.0),
                dict(text='10.5', top=30.0, height=10.0),
            ],
            [dict(text='Mid', top=42.0, height=10.0)],
            [
                dict(text='Next', top=54.0, height=10.0),
                dict(text='20.5', top=54.0, height=10.0),
            ],
        ]

        rows, unparsed = rbi_sdp_split_parser.parse_split_body_rows(
            page, ['2021-22'])

        self.assertEqual(rows, [('Mid', ['10.5']), ('Next', ['20.5'])])
        self.assertEqual(unparsed, [])

    def test_preserves_exact_orphan_unparsed_ordering(self):
        items = [('Lead1', '', 10.0), ('Lead2', '', 20.0), ('A', '1', 100.0),
                 ('Mid1', '', 130.0), ('Mid2', '', 170.0), ('B', '2', 200.0),
                 ('Tail1', '', 230.0), ('Tail2', '', 240.0)]
        page = [[dict(text='2021-22', top=0.0, height=10.0)]
               ] + [[dict(text=left, top=y, height=10.0)] +
                    ([dict(text=right, top=y, height=10.0)] if right else [])
                    for left, right, y in items]

        rows, unparsed = rbi_sdp_split_parser.parse_split_body_rows(
            page, ['2021-22'])

        self.assertEqual(rows, [('A', ['1']), ('B', ['2'])])
        self.assertEqual(unparsed, [('Lead1', ''), ('Lead2', ''), ('Mid1', ''),
                                    ('Mid2', ''), ('Tail1', ''), ('Tail2', '')])

    def test_stops_at_footer_and_returns_left_only_when_no_values(self):
        page = [
            [dict(text='2021-22', top=10.0, height=10.0)],
            [dict(text='Orphan State', top=30.0, height=10.0)],
            [dict(text='Source: NSO', top=50.0, height=10.0)],
            [
                dict(text='Goa', top=70.0, height=10.0),
                dict(text='10', top=70.0, height=10.0),
            ],
        ]

        rows, unparsed = rbi_sdp_split_parser.parse_split_body_rows(
            page, ['2021-22'])

        self.assertEqual(rows, [])
        self.assertEqual(unparsed, [('Orphan State', '')])

    def test_zero_heights_fall_back_to_default_gap_threshold(self):
        page = [
            [dict(text='2021-22', top=0.0, height=0.0)],
            [dict(text='Prefix', top=20.0, height=0.0)],
            [
                dict(text='State', top=35.0, height=0.0),
                dict(text='10', top=35.0, height=0.0),
            ],
            [dict(text='Far', top=60.0, height=0.0)],
        ]

        rows, unparsed = rbi_sdp_split_parser.parse_split_body_rows(
            page, ['2021-22'])

        self.assertEqual(rows, [('Prefix State', ['10'])])
        self.assertEqual(unparsed, [('Far', '')])

    def test_empty_left_with_orphans_records_value_row_unparsed(self):
        page = [
            [dict(text='2021-22', top=0.0, height=10.0)],
            [
                dict(text='', top=50.0, height=10.0),
                dict(text='99.5', top=50.0, height=10.0),
            ],
            [dict(text='TooFar', top=90.0, height=10.0)],
        ]

        rows, unparsed = rbi_sdp_split_parser.parse_split_body_rows(
            page, ['2021-22'])

        self.assertEqual(rows, [])
        self.assertEqual(unparsed, [('TooFar', ''), ('', '99.5')])

    def test_single_year_keeps_mid_body_digit_and_stops_at_trailing_digit(self):
        page = [
            [dict(text='2021-22', top=0.0, height=10.0)],
            [dict(text='1234', top=20.0, height=10.0)],
            [
                dict(text='Goa', top=40.0, height=10.0),
                dict(text='10', top=40.0, height=10.0),
            ],
            [dict(text='55', top=60.0, height=10.0)],
            [dict(text='Note: end', top=80.0, height=10.0)],
        ]

        rows, unparsed = rbi_sdp_split_parser.parse_split_body_rows(
            page, ['2021-22'])

        self.assertEqual(rows, [('Goa', ['10'])])
        self.assertEqual(unparsed, [('1234', '')])


class ParseSplitBodyRowsSequentialTest(unittest.TestCase):

    def test_parses_consecutive_wrapped_states_without_coords(self):
        page = [
            [dict(text='2021-22'), dict(text='2022-23')],
            [dict(text='Andaman &')],
            [dict(text=''), dict(text='10 20')],
            [dict(text='Nicobar')],
            [dict(text='Jammu &')],
            [dict(text=''), dict(text='30 40')],
            [dict(text='Kashmir')],
        ]

        rows, unparsed = rbi_sdp_split_parser.parse_split_body_rows(
            page, ['2021-22', '2022-23'])

        self.assertEqual(rows, [('Andaman & Nicobar', ['10', '20']),
                                ('Jammu & Kashmir', ['30', '40'])])
        self.assertEqual(unparsed, [])

    def test_single_year_value_before_state_and_orphan_value(self):
        page = [
            [dict(text='2021-22')],
            [dict(text=''), dict(text='10')],
            [dict(text='Goa')],
            [dict(text=''), dict(text='20.5')],
        ]

        rows, unparsed = rbi_sdp_split_parser.parse_split_body_rows(
            page, ['2021-22'])

        self.assertEqual(rows, [('Goa', ['10'])])
        self.assertEqual(unparsed, [('', '20.5')])

    def test_trailing_attachment_gate_stops_after_non_continuation_line(self):
        page = [
            [dict(text='2021-22'), dict(text='2022-23')],
            [dict(text='Dadra &')],
            [dict(text=''), dict(text='10 20')],
            [dict(text='Nagar Haveli')],
            [dict(text='Goa'), dict(text='30 40')],
        ]

        rows, unparsed = rbi_sdp_split_parser.parse_split_body_rows(
            page, ['2021-22', '2022-23'])

        self.assertEqual(rows, [('Dadra & Nagar Haveli', ['10', '20']),
                                ('Goa', ['30', '40'])])
        self.assertEqual(unparsed, [])

    def test_third_left_checks_only_lowercase_or_punctuation_prefix(self):
        body_lower = [
            ('State A', '', 'State A'),
            ('', '10', '10'),
            ('and union', '', 'and union'),
        ]
        body_upper = [
            ('State A', '', 'State A'),
            ('', '10', '10'),
            ('Next State &', '', 'Next State &'),
        ]

        starts_wrapped = rbi_sdp_split_parser._next_row_starts_wrapped_state
        self.assertTrue(
            starts_wrapped(body_lower, [r[2] for r in body_lower], 0, 1))
        self.assertFalse(
            starts_wrapped(body_upper, [r[2] for r in body_upper], 0, 1))

    def test_single_year_keeps_mid_body_digit_and_stops_at_trailing(self):
        page = [
            [dict(text='2021-22')],
            [dict(text='999')],
            [dict(text='Goa'), dict(text='10')],
            [dict(text='42')],
        ]

        rows, unparsed = rbi_sdp_split_parser.parse_split_body_rows(
            page, ['2021-22'])

        self.assertEqual(rows, [('Goa', ['10'])])
        self.assertEqual(unparsed, [('999', '')])

    def test_multi_year_stops_at_mid_body_pure_digit_line(self):
        page = [
            [dict(text='2021-22'), dict(text='2022-23')],
            [dict(text='999')],
            [dict(text='Goa'), dict(text='10 20')],
        ]

        rows, unparsed = rbi_sdp_split_parser.parse_split_body_rows(
            page, ['2021-22', '2022-23'])

        self.assertEqual(rows, [])
        self.assertEqual(unparsed, [])

    def test_raises_when_year_header_missing(self):
        page = [[dict(text='Goa'), dict(text='10')]]

        with self.assertRaisesRegex(RuntimeError, 'Could not locate year'):
            rbi_sdp_split_parser.parse_split_body_rows(page, ['2021-22'])


if __name__ == '__main__':
    unittest.main()
