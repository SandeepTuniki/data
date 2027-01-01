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
"""Unit tests for census_2008.py."""

import csv
import json
import os
import sys
import tempfile
import unittest

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPT_DIR, '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from statvar_imports.israel_census import census_2008  # pylint: disable=wrong-import-position


class Census2008Test(unittest.TestCase):

    def test_parse_boardsgenerator_payload_preserves_numeric_zero(self):
        subjects = [{
            'Id': 18,
            'Name': 'Zero int',
            'Value': 0
        }, {
            'Id': 19,
            'Name': 'Zero float',
            'Value': 0.0
        }, {
            'Id': 20,
            'Name': 'Missing',
            'Value': None
        }]
        payload = {'Groups': [{'Id': 0, 'Name': 'Zero', 'Subjects': subjects}]}
        rows = census_2008.parse_cbs_boardsgenerator_census_payload(
            payload, '999', 'Machoz')
        self.assertEqual([r['value'] for r in rows], ['0', '0.0'])
        self.assertEqual([r['group_id'] for r in rows], ['0', '0'])

    def test_parse_boardsgenerator_payload_skips_malformed_entries(self):
        subjects = ['bad_subject', {'Id': 18, 'Name': 'Pop', 'Value': '104.5'}]
        payload = {'Groups': ['bad_group', {'Id': 2, 'Subjects': subjects}]}
        rows = census_2008.parse_cbs_boardsgenerator_census_payload(
            payload, '21', 'Nafa')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['value'], '104.5')

    def test_convert_yishuv_json_writes_regions_and_skips_negatives(self):
        pos = {'Groups': [{'Id': 1, 'Subjects': [{'Id': 218, 'Value': '52'}]}]}
        neg = {'Groups': [{'Id': 1, 'Subjects': [{'Id': 218, 'Value': '-10'}]}]}
        rec_a = {'region_code': '999', 'data_mode': 'Machoz', 'payload': pos}
        rec_b = {'region_code': '1', 'data_mode': 'Machoz', 'payload': neg}
        with tempfile.TemporaryDirectory() as tmp:
            jpath = os.path.join(tmp, 'yishuv.json')
            with open(jpath, 'w', encoding='utf-8') as fp:
                json.dump([rec_a, rec_b], fp)
            census_2008._convert_yishuv_json_to_csvs(jpath, tmp)
            out = os.path.join(tmp, 'isr_agebracket_gender_aa1_2008.csv')
            with open(out, 'r', encoding='utf-8') as fp:
                rows = list(csv.DictReader(fp))
        self.assertEqual([r['Region'] for r in rows], ['ISR'])
        self.assertEqual(rows[0]['Those aged 15 and over – total'], '52')

    def test_match_mifkad_row_label_checks_preferred_last_and_first(self):
        mapping = {'TOTAL': 'ISR', '0-14': '_0To14Years'}
        self.assertEqual(
            census_2008._match_mifkad_row_label(['x', 'TOTAL', ''], mapping,
                                                (1,)), 'ISR')
        self.assertEqual(
            census_2008._match_mifkad_row_label(['x', 'y', 'TOTAL', ''],
                                                mapping, (0,)), 'ISR')
        self.assertEqual(
            census_2008._match_mifkad_row_label(['0-14', 'other'], mapping,
                                                (5,)), '_0To14Years')
        self.assertIsNone(
            census_2008._match_mifkad_row_label(['unknown', ''], mapping, (0,)))

    def test_convert_dem1_2_blanks_isr_grand_total_only(self):
        row_isr = [
            '', '74121.8', '36638.9', '37482.9', '68232', '1', '2', '3', '4',
            '5', 'TOTAL'
        ]
        row_d4 = [
            '', '1000', '500', '500', '900', '1', '2', '3', '4', '5',
            'Central District'
        ]
        with tempfile.TemporaryDirectory() as tmp:
            src, dest = os.path.join(tmp, 'in.csv'), os.path.join(tmp, 'o.csv')
            with open(src, 'w', encoding='utf-8', newline='') as fp:
                csv.writer(fp).writerows([row_isr, row_d4])
            census_2008._convert_dem1_2_xls_to_csv(src, dest)
            with open(dest, 'r', encoding='utf-8') as fp:
                by_reg = {r['Region']: r for r in csv.DictReader(fp)}
        self.assertEqual(by_reg['ISR']['Grand totalTotal'], '')
        self.assertEqual(by_reg['ISR']['Grand totalMales'], '36638.9')
        self.assertEqual(by_reg['DIST_4']['Grand totalTotal'], '1000')

    def test_convert_dem1_14_subtracts_children_from_15_plus_never_married(
            self):
        rows_in = [
            [
                'סך הכל', '74042.5', '36684.4', '31301.2', '2996', '2793.7',
                '267.3', 'TOTAL'
            ],
            ['14-0', '20524.6', '20524.6', '', '', '', '', '0-14'],
        ]
        with tempfile.TemporaryDirectory() as tmp_dir:
            src = os.path.join(tmp_dir, 'dem1_14.csv')
            dest = os.path.join(tmp_dir, 'out.csv')
            with open(src, 'w', encoding='utf-8', newline='') as fp:
                csv.writer(fp).writerows(rows_in)
            census_2008._convert_dem1_14_xls_to_csv(src, dest)
            with open(dest, 'r', encoding='utf-8') as fp:
                rows = list(csv.DictReader(fp))
        self.assertEqual([r['Age group'] for r in rows], ['15+', '0-14'])
        self.assertEqual(rows[0]['Never married'], '16159.8')
        self.assertEqual(rows[0]['Married'], '31301.2')

    def test_convert_dem1_14_guards_negative_child_and_negative_diff(self):
        rows_in = [
            ['TOTAL', '1000', '500', '100', '', '', '', 'TOTAL'],
            ['0-14', '200', '-100', '200', '', '', '', '0-14'],
        ]
        with tempfile.TemporaryDirectory() as tmp_dir:
            src = os.path.join(tmp_dir, 'dem1_14.csv')
            dest = os.path.join(tmp_dir, 'out.csv')
            with open(src, 'w', encoding='utf-8', newline='') as fp:
                csv.writer(fp).writerows(rows_in)
            census_2008._convert_dem1_14_xls_to_csv(src, dest)
            with open(dest, 'r', encoding='utf-8') as fp:
                rows = list(csv.DictReader(fp))
        self.assertEqual([r['Age group'] for r in rows], ['0-14'])
        self.assertEqual(rows[0]['Never married'], '')
        self.assertEqual(rows[0]['Married'], '200')

    def test_convert_emp_emits_male_widowed_r26_row(self):
        rows_in = [
            [
                'אלמן', '90.3', '-', '-', '-', '2.1', '3.3', '6.6', '10.4',
                '17.5', '20.1', '30.4', 'Widowed'
            ],
        ]
        with tempfile.TemporaryDirectory() as tmp_dir:
            src = os.path.join(tmp_dir, 'lab4_14_1.csv')
            dest = os.path.join(tmp_dir, 'out.csv')
            with open(src, 'w', encoding='utf-8', newline='') as fp:
                csv.writer(fp).writerows(rows_in)
            census_2008._convert_emp_xls_to_csv(src, dest, '_Male', False)
            with open(dest, 'r', encoding='utf-8') as fp:
                by_code = {r['code']: r for r in csv.DictReader(fp)}
        self.assertEqual(by_code['אלמן_15_39']['סך הכל'], '2.1')
        self.assertEqual(by_code['אלמן']['39-35'], '')

    def test_convert_emp_raises_on_male_widowed_r26_double_count(self):
        rows_in = [
            [
                'אלמן', '90.4', '0.5', '-', '-', '2.1', '3.3', '6.6', '10.4',
                '17.5', '20', '30.5', 'Widowed'
            ],
        ]
        with tempfile.TemporaryDirectory() as tmp_dir:
            src = os.path.join(tmp_dir, 'lab4_14_1.csv')
            dest = os.path.join(tmp_dir, 'out.csv')
            with open(src, 'w', encoding='utf-8', newline='') as fp:
                csv.writer(fp).writerows(rows_in)
            with self.assertRaisesRegex(RuntimeError, 'double-count'):
                census_2008._convert_emp_xls_to_csv(src, dest, '_Male', False)


if __name__ == '__main__':
    unittest.main()
