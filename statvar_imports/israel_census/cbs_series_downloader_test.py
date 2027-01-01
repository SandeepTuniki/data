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
"""Unit tests for cbs_series_downloader.py."""

import os
import sys
import tempfile
import unittest
from unittest import mock

import requests

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPT_DIR, '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from statvar_imports.israel_census import cbs_series_downloader as dl  # pylint: disable=wrong-import-position

_HDR = (b'id,time_name,obs_time_period,obs_value,page_current_page,'
        b'page_last_page\n')
_HDR_NO_LP = b'id,time_name,obs_time_period,obs_value\n'


class CbsSeriesDownloaderTest(unittest.TestCase):

    def test_single_page_writes_exact_raw_bytes(self):
        raw = _HDR + b'3700,Year,2024-01,100.5,1,1\r\n\r\n'
        sess = mock.MagicMock()
        sess.get.return_value = mock.MagicMock(content=raw)
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = os.path.join(tmp_dir, 's.csv')
            size = dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                               dest,
                                               session=sess,
                                               min_unique_series=1,
                                               min_annual_rows={},
                                               required_earliest_years={},
                                               paired_series_year_parity=())
            self.assertEqual(size, len(raw))
            with open(dest, 'rb') as fp:
                self.assertEqual(fp.read(), raw)

    def test_multi_page_matching_headers_concat_preserves_crlf(self):
        hdr = _HDR.replace(b'\n', b'\r\n')
        p1 = hdr + b'3700,Year,2024-01,10,1,2\r\n\r\n'
        p2 = hdr + b'3701,Year,2024-01,20,2,2\r\n\r\n'
        sess = mock.MagicMock()
        sess.get.side_effect = [
            mock.MagicMock(content=p1),
            mock.MagicMock(content=p2)
        ]
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = os.path.join(tmp_dir, 'm.csv')
            dl.fetch_cbs_series_raw_csv('9,9,9',
                                        dest,
                                        session=sess,
                                        min_unique_series=2)
            with open(dest, 'rb') as fp:
                got = fp.read()
        expected = hdr + b'3700,Year,2024-01,10,1,2\r\n3701,Year,2024-01,20,2,2\r\n'
        self.assertEqual(got, expected)

    def test_header_drift_triggers_reserialization_with_padded_columns(self):
        p1 = _HDR + b'3700,Year,2023-01,10,1,2\r\n'
        p2 = (b'id,time_name,obs_value,obs_time_period,extra,'
              b'page_current_page,page_last_page\r\n'
              b'3700,Year,20,2024-01,m,2,2\r\n')
        sess = mock.MagicMock()
        sess.get.side_effect = [
            mock.MagicMock(content=p1),
            mock.MagicMock(content=p2)
        ]
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = os.path.join(tmp_dir, 'd.csv')
            dl.fetch_cbs_series_raw_csv('9,9,9',
                                        dest,
                                        session=sess,
                                        min_annual_rows={'3700': 2})
            with open(dest, 'rb') as fp:
                got = fp.read()
        self.assertEqual(
            got, _HDR[:-1] + b',extra\n3700,Year,2023-01,10,1,2,\n'
            b'3700,Year,2024-01,20,2,2,m\n')

    def test_within_attempt_placeholder_upgrade_reserializes(self):
        p1 = _HDR + b'3700,Year,2024-01,-,1,2\r\n'
        p2 = _HDR + b'3700,Year,2024-01,100.5,2,2\r\n'
        sess = mock.MagicMock()
        sess.get.side_effect = [
            mock.MagicMock(content=p1),
            mock.MagicMock(content=p2)
        ]
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = os.path.join(tmp_dir, 'u.csv')
            dl.fetch_cbs_series_raw_csv('9,9,9',
                                        dest,
                                        session=sess,
                                        min_annual_rows={'3700': 1})
            with open(dest, 'rb') as fp:
                self.assertEqual(fp.read(),
                                 _HDR + b'3700,Year,2024-01,100.5,2,2\n')

    def test_cross_attempt_fresher_valid_overwrites_earlier_with_warning(self):
        r1 = mock.MagicMock(content=_HDR_NO_LP + b'3700,Year,2023-01,10\n')
        r2 = mock.MagicMock(content=_HDR_NO_LP + b'3700,Year,2023-01,20\n'
                            b'3700,Year,2024-01,30\n')
        sess = mock.MagicMock()
        sess.get.side_effect = [r1, r2]
        with (tempfile.TemporaryDirectory() as
              tmp_dir, mock.patch.object(dl.logging, 'warning') as mock_warn):
            dest = os.path.join(tmp_dir, 'f.csv')
            dl.fetch_cbs_series_raw_csv('9,9,9',
                                        dest,
                                        session=sess,
                                        min_annual_rows={'3700': 2})
            with open(dest, 'rb') as fp:
                text = fp.read()
        self.assertIn(b'3700,Year,2023-01,20', text)
        msgs = [c.args[0] % c.args[1:] for c in mock_warn.call_args_list]
        self.assertTrue(any("'10' -> '20'" in m for m in msgs))

    def test_cross_attempt_placeholder_never_overwrites_valid_value(self):
        r1 = mock.MagicMock(content=_HDR_NO_LP + b'3700,Year,2023-01,10\n')
        r2 = mock.MagicMock(content=_HDR_NO_LP + b'3700,Year,2023-01,-\n'
                            b'3700,Year,2024-01,30\n')
        sess = mock.MagicMock()
        sess.get.side_effect = [r1, r2]
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = os.path.join(tmp_dir, 'p.csv')
            dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                        dest,
                                        session=sess,
                                        min_unique_series=1,
                                        min_annual_rows={'3700': 2},
                                        required_earliest_years={},
                                        paired_series_year_parity=())
            with open(dest, 'rb') as fp:
                text = fp.read()
        self.assertIn(b'3700,Year,2023-01,10', text)
        self.assertNotIn(b'3700,Year,2023-01,-', text)

    def test_unkeyed_rows_kept_in_attempt_reserialization_only(self):
        p1 = _HDR + b'3700,Year,2024-01,-,1,2\n,Year,2024-01,99,1,2\n'
        p2 = _HDR + b'3700,Year,2024-01,10,2,2\n'
        sess = mock.MagicMock()
        sess.get.side_effect = [
            mock.MagicMock(content=p1),
            mock.MagicMock(content=p2)
        ]
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = os.path.join(tmp_dir, 'uk_attempt.csv')
            dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                        dest,
                                        session=sess,
                                        min_unique_series=1,
                                        min_annual_rows={'3700': 1},
                                        required_earliest_years={},
                                        paired_series_year_parity=())
            with open(dest, 'rb') as fp:
                self.assertIn(b',Year,2024-01,99,1,2', fp.read())

    def test_unkeyed_rows_excluded_from_cross_attempt_merge(self):
        r1 = mock.MagicMock(content=_HDR_NO_LP +
                            b'3700,Year,2023-01,10\n,Year,2023-01,99\n')
        r2 = mock.MagicMock(content=_HDR_NO_LP + b'3700,Year,2024-01,20\n')
        sess = mock.MagicMock()
        sess.get.side_effect = [r1, r2]
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = os.path.join(tmp_dir, 'uk_merge.csv')
            dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                        dest,
                                        session=sess,
                                        min_unique_series=1,
                                        min_annual_rows={'3700': 2},
                                        required_earliest_years={},
                                        paired_series_year_parity=())
            with open(dest, 'rb') as fp:
                text = fp.read()
        self.assertNotIn(b',Year,2023-01,99', text)

    def test_rejects_page_current_mismatch_and_current_gt_last(self):
        mismatch = mock.MagicMock(content=_HDR + b'3700,Year,2024-01,10,2,2\n')
        gt_last = mock.MagicMock(content=_HDR + b'3700,Year,2024-01,10,2,1\n')
        for resp in (mismatch, gt_last):
            sess = mock.MagicMock()
            sess.get.return_value = resp
            with (tempfile.TemporaryDirectory() as
                  tmp_dir, self.assertRaises(RuntimeError)):
                dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                            os.path.join(tmp_dir, 'x.csv'),
                                            session=sess,
                                            min_unique_series=1,
                                            min_annual_rows={},
                                            required_earliest_years={},
                                            paired_series_year_parity=())

    def test_rejects_page_last_change_mid_attempt(self):
        p1 = mock.MagicMock(content=_HDR + b'3700,Year,2023-01,10,1,3\n')
        p2_chg = mock.MagicMock(content=_HDR + b'3700,Year,2024-01,20,2,2\n')
        sess = mock.MagicMock()
        sess.get.side_effect = [p1, p2_chg] * 3
        kw = dict(session=sess,
                  min_unique_series=1,
                  min_annual_rows={},
                  required_earliest_years={},
                  paired_series_year_parity=())
        with (tempfile.TemporaryDirectory() as
              tmp_dir, self.assertRaises(RuntimeError)):
            dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                        os.path.join(tmp_dir, 'a.csv'), **kw)

    def test_rejects_page_last_shrink_across_attempts(self):
        p1 = mock.MagicMock(content=_HDR + b'3700,Year,2023-01,10,1,3\n')
        p1_shrink = mock.MagicMock(content=_HDR + b'3700,Year,2023-01,10,1,2\n')
        sess = mock.MagicMock()
        sess.get.side_effect = [p1, requests.Timeout('t'), p1_shrink, p1_shrink]
        kw = dict(session=sess,
                  min_unique_series=1,
                  min_annual_rows={},
                  required_earliest_years={},
                  paired_series_year_parity=())
        with (tempfile.TemporaryDirectory() as
              tmp_dir, self.assertRaises(RuntimeError)):
            dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                        os.path.join(tmp_dir, 'b.csv'), **kw)

    def test_rejects_page_total_items_change_mid_attempt(self):
        hdr_t = _HDR[:-1] + b',page_total_items\n'
        p1 = mock.MagicMock(content=hdr_t + b'3700,Year,2023-01,10,1,2,2\n')
        p2_chg = mock.MagicMock(content=hdr_t + b'3701,Year,2023-01,20,2,2,3\n')
        sess = mock.MagicMock()
        sess.get.side_effect = [p1, p2_chg] * 3
        kw = dict(session=sess,
                  min_unique_series=2,
                  min_annual_rows={},
                  required_earliest_years={},
                  paired_series_year_parity=())
        with (tempfile.TemporaryDirectory() as
              tmp_dir, self.assertRaises(RuntimeError)):
            dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                        os.path.join(tmp_dir, 'a.csv'), **kw)

    def test_rejects_unique_series_exceeding_page_total_items(self):
        hdr_t = _HDR[:-1] + b',page_total_items\n'
        over = mock.MagicMock(content=hdr_t + b'3700,Year,2023-01,10,1,1,1\n'
                              b'3701,Year,2023-01,20,1,1,1\n')
        sess = mock.MagicMock()
        sess.get.return_value = over
        kw = dict(session=sess,
                  min_unique_series=1,
                  min_annual_rows={},
                  required_earliest_years={},
                  paired_series_year_parity=())
        with (tempfile.TemporaryDirectory() as
              tmp_dir, self.assertRaises(RuntimeError)):
            dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                        os.path.join(tmp_dir, 'b.csv'), **kw)

    def test_rejects_page_2_with_zero_new_or_upgraded_rows(self):
        p1 = mock.MagicMock(content=_HDR + b'3700,Year,2024-01,10,1,2\n')
        p2_dup = mock.MagicMock(content=_HDR + b'3700,Year,2024-01,10,2,2\n')
        sess = mock.MagicMock()
        sess.get.side_effect = [p1, p2_dup] * 3
        with (tempfile.TemporaryDirectory() as
              tmp_dir, self.assertRaises(RuntimeError)):
            dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                        os.path.join(tmp_dir, 'dup.csv'),
                                        session=sess,
                                        min_unique_series=1,
                                        min_annual_rows={},
                                        required_earliest_years={},
                                        paired_series_year_parity=())

    def test_rejects_short_unbounded_page_below_expected_min_pages(self):
        a1_p1 = mock.MagicMock(content=_HDR + b'3700,Year,2023-01,10,1,2\n')
        a1_p2 = mock.MagicMock(content=_HDR + b'3701,Year,2023-01,20,2,2\n')
        a2_short = mock.MagicMock(content=_HDR_NO_LP + b'3700,Year,2024-01,9\n')
        sess = mock.MagicMock()
        sess.get.side_effect = [a1_p1, a1_p2, a2_short, a2_short]
        with (tempfile.TemporaryDirectory() as tmp_dir,
              self.assertRaisesRegex(RuntimeError,
                                     r'complete_pages=\[1, 2\]/2')):
            dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                        os.path.join(tmp_dir, 'sh.csv'),
                                        session=sess,
                                        page_size=2,
                                        min_unique_series=2,
                                        min_annual_rows={'3700': 2},
                                        required_earliest_years={},
                                        paired_series_year_parity=())

    def test_exceeding_max_pages_logs_warning_and_fails(self):
        p1 = mock.MagicMock(content=_HDR + b'3700,Year,2023-01,10,1,2\n')
        sess = mock.MagicMock()
        sess.get.return_value = p1
        with (tempfile.TemporaryDirectory() as
              tmp_dir, mock.patch.object(dl.logging, 'warning') as
              mock_warn, self.assertRaises(RuntimeError)):
            dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                        os.path.join(tmp_dir, 'mp.csv'),
                                        session=sess,
                                        max_pages=1,
                                        min_unique_series=1,
                                        min_annual_rows={},
                                        required_earliest_years={},
                                        paired_series_year_parity=())
        msgs = [c.args[0] % c.args[1:] for c in mock_warn.call_args_list]
        self.assertTrue(any('exceeded max_pages=1' in m for m in msgs))

    def test_unclosed_unbounded_attempt_blocks_cross_attempt_merge(self):
        a1 = mock.MagicMock(content=_HDR_NO_LP + b'3700,Year,2023-01,10\n')
        a2_p1 = mock.MagicMock(content=_HDR_NO_LP + b'3700,Year,2024-01,20\n'
                               b'3701,Year,2024-01,30\n')
        sess = mock.MagicMock()
        sess.get.side_effect = [
            a1, a2_p1,
            requests.Timeout('t'), a2_p1,
            requests.Timeout('t')
        ]
        with (tempfile.TemporaryDirectory() as
              tmp_dir, self.assertRaises(RuntimeError)):
            dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                        os.path.join(tmp_dir, 'ub.csv'),
                                        session=sess,
                                        page_size=2,
                                        min_unique_series=2,
                                        min_annual_rows={'3700': 2},
                                        required_earliest_years={},
                                        paired_series_year_parity=())

    def test_complete_unbounded_multi_page_attempt_succeeds(self):
        p1 = mock.MagicMock(content=_HDR_NO_LP + b'3700,Year,2024-01,10\n'
                            b'3701,Year,2024-01,20\n')
        p2 = mock.MagicMock(content=_HDR_NO_LP + b'3702,Year,2024-01,30\n')
        sess = mock.MagicMock()
        sess.get.side_effect = [p1, p2]
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = os.path.join(tmp_dir, 'ub_ok.csv')
            dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                        dest,
                                        session=sess,
                                        page_size=2,
                                        min_unique_series=3,
                                        min_annual_rows={},
                                        required_earliest_years={},
                                        paired_series_year_parity=())
            self.assertEqual(sess.get.call_count, 2)
            self.assertTrue(os.path.exists(dest))

    def test_shrinking_total_items_allowed_with_min_annual_rows(self):
        hdr_t = _HDR[:-1] + b',page_total_items\n'
        a1 = mock.MagicMock(content=hdr_t + b'3700,Year,2023-01,10,1,1,3\n')
        a2 = mock.MagicMock(content=hdr_t + b'3700,Year,2023-01,10,1,1,2\n'
                            b'3701,Year,2023-01,20,1,1,2\n')
        sess = mock.MagicMock()
        sess.get.side_effect = [a1, a2]
        kw = dict(session=sess,
                  min_unique_series=1,
                  min_annual_rows={'3701': 1},
                  required_earliest_years={},
                  paired_series_year_parity=())
        with tempfile.TemporaryDirectory() as tmp_dir:
            dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                        os.path.join(tmp_dir, 'ok.csv'), **kw)

    def test_shrinking_total_items_rejected_without_min_annual_rows(self):
        hdr_t = _HDR[:-1] + b',page_total_items\n'
        a1 = mock.MagicMock(content=hdr_t + b'3700,Year,2023-01,10,1,1,3\n')
        a2 = mock.MagicMock(content=hdr_t + b'3700,Year,2023-01,10,1,1,2\n'
                            b'3701,Year,2023-01,20,1,1,2\n')
        sess = mock.MagicMock()
        sess.get.side_effect = [a1, a2, a2]
        kw = dict(session=sess,
                  min_unique_series=1,
                  min_annual_rows={},
                  required_earliest_years={},
                  paired_series_year_parity=())
        with (tempfile.TemporaryDirectory() as tmp_dir,
              self.assertRaisesRegex(RuntimeError,
                                     r'returned only 1/3 series')):
            dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                        os.path.join(tmp_dir, 'fail.csv'), **kw)

    def test_clears_cookies_once_per_attempt_not_per_page(self):
        p1 = mock.MagicMock(content=_HDR + b'3700,Year,2024-01,10,1,2\n')
        p2 = mock.MagicMock(content=_HDR + b'3701,Year,2024-01,20,2,2\n')
        sess = mock.MagicMock()
        sess.get.side_effect = [p1, p2]
        with tempfile.TemporaryDirectory() as tmp_dir:
            dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                        os.path.join(tmp_dir, 'c.csv'),
                                        session=sess,
                                        min_unique_series=2,
                                        min_annual_rows={},
                                        required_earliest_years={},
                                        paired_series_year_parity=())
        self.assertEqual(sess.cookies.clear.call_count, 1)

    def test_exhausted_retries_raises_runtime_error_with_cause(self):
        cause = requests.ConnectionError('network down')
        sess = mock.MagicMock()
        sess.get.side_effect = cause
        with (tempfile.TemporaryDirectory() as tmp_dir,
              self.assertRaisesRegex(RuntimeError, r'returned only 0/2 series')
              as ctx):
            dl.fetch_cbs_series_raw_csv('2,1,1,1',
                                        os.path.join(tmp_dir, 'e.csv'),
                                        session=sess,
                                        min_unique_series=2,
                                        min_annual_rows={},
                                        required_earliest_years={},
                                        paired_series_year_parity=())
        self.assertIs(ctx.exception.__cause__, cause)

    def test_fetch_cbs_series_datasets_raw_custom_fetch_fn(self):
        fake_fetch = mock.MagicMock(return_value=12)
        with tempfile.TemporaryDirectory() as tmp_dir:
            paths = dl.fetch_cbs_series_datasets_raw(tmp_dir,
                                                     fetch_fn=fake_fetch)
        self.assertEqual(len(paths), 3)
        self.assertEqual(fake_fetch.call_count, 3)
        for call in fake_fetch.call_args_list:
            self.assertNotIn('api_url', call.kwargs)

    def test_fetch_cbs_series_datasets_raw_forwards_api_url(self):
        with (tempfile.TemporaryDirectory() as tmp_dir,
              mock.patch.object(dl, 'fetch_cbs_series_raw_csv', return_value=5)
              as mock_fetch):
            paths = dl.fetch_cbs_series_datasets_raw(
                tmp_dir, api_url='https://example.test/series')
        self.assertEqual(len(paths), 3)
        self.assertEqual(mock_fetch.call_count, 3)
        for call in mock_fetch.call_args_list:
            self.assertEqual(call.kwargs['api_url'],
                             'https://example.test/series')


if __name__ == '__main__':
    unittest.main()
