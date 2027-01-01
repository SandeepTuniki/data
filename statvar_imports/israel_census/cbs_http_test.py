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
"""Unit tests for cbs_http.py."""

import logging as py_logging
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

import requests

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPT_DIR, '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from statvar_imports.israel_census import cbs_http  # pylint: disable=wrong-import-position


class CbsHttpTest(unittest.TestCase):

    def tearDown(self):
        cbs_http._close_sessions()
        super().tearDown()

    def test_get_session_reuses_thread_local_and_disables_retries(self):
        first = cbs_http._get_session()
        second = cbs_http._get_session()

        self.assertIs(first, second)
        self.assertEqual(
            first.get_adapter('https://apis.cbs.gov.il').max_retries.total, 0)
        self.assertEqual(
            first.get_adapter('http://apis.cbs.gov.il').max_retries.total, 0)

    def test_close_sessions_closes_and_bumps_generation(self):
        sess = cbs_http._get_session()
        gen_before = cbs_http._SESSION_GENERATION

        with mock.patch.object(sess, 'close') as mock_close:
            cbs_http._close_sessions()
        next_sess = cbs_http._get_session()

        mock_close.assert_called_once()
        self.assertEqual(cbs_http._SESSION_GENERATION, gen_before + 1)
        self.assertIsNot(sess, next_sess)

    def test_close_sessions_logs_warning_when_close_raises(self):
        sess = cbs_http._get_session()
        with (mock.patch.object(sess, 'close', side_effect=OSError('boom')),
              mock.patch.object(cbs_http.logging, 'warning') as mock_warn):
            cbs_http._close_sessions()

        mock_warn.assert_called_once()
        self.assertIn(
            'boom', mock_warn.call_args.args[0] % mock_warn.call_args.args[1:])

    def test_install_redacting_filter_fallback_attaches_without_duplicates(
            self):
        root = py_logging.getLogger()
        handler = py_logging.NullHandler()
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)
        with (mock.patch.dict(sys.modules, {'util.log_util': None}),
              mock.patch.object(cbs_http.logging,
                                'get_absl_handler',
                                return_value=None)):
            cbs_http._install_redacting_filter()
            cbs_http._install_redacting_filter()
        f_cls = cbs_http.redaction.SecretRedactingFilter
        self.assertEqual(sum(isinstance(f, f_cls) for f in root.filters), 1)
        self.assertEqual(sum(isinstance(f, f_cls) for f in handler.filters), 1)

    def test_install_redacting_filter_deduplicates_absl_handler(self):
        root = py_logging.getLogger()
        shared = py_logging.NullHandler()
        root.addHandler(shared)
        self.addCleanup(root.removeHandler, shared)
        with (mock.patch.dict(sys.modules, {'util.log_util': None}),
              mock.patch.object(cbs_http.logging,
                                'get_absl_handler',
                                return_value=shared)):
            cbs_http._install_redacting_filter()
        f_cls = cbs_http.redaction.SecretRedactingFilter
        self.assertEqual(sum(isinstance(f, f_cls) for f in shared.filters), 1)

    def test_install_redacting_filter_delegates_to_log_util_when_available(
            self):
        fake_log_util = types.SimpleNamespace(
            install_redacting_filter=mock.MagicMock())
        with mock.patch.dict(sys.modules, {'util.log_util': fake_log_util}):
            cbs_http._install_redacting_filter()
        fake_log_util.install_redacting_filter.assert_called_once()

    def test_resolve_raw_responses_dir_precedence_and_error(self):
        self.assertEqual(
            cbs_http._resolve_raw_responses_dir('/explicit', output_dir='/out'),
            '/explicit')
        self.assertEqual(
            cbs_http._resolve_raw_responses_dir(None, output_dir='/out'),
            os.path.join('/out', 'raw_responses'))
        self.assertEqual(
            cbs_http._resolve_raw_responses_dir(None, dest_path='/d/file.csv'),
            os.path.join('/d', 'raw_responses'))
        with self.assertRaises(ValueError):
            cbs_http._resolve_raw_responses_dir(None)

    def test_sanitize_filename_token_normalizes_and_defaults(self):
        self.assertEqual(cbs_http._sanitize_filename_token('2,1,1,1'),
                         '2_1_1_1')
        self.assertEqual(cbs_http._sanitize_filename_token('../a/b!'), 'a_b')
        self.assertEqual(cbs_http._sanitize_filename_token('!!!'), 'unknown')

    def test_write_bytes_atomically_writes_and_cleans_up_on_error(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dest = os.path.join(tmp_dir, 'nested', 'out.bin')
            cbs_http._write_bytes_atomically(dest, b'hello')
            with open(dest, 'rb') as fp:
                self.assertEqual(fp.read(), b'hello')
            with (mock.patch.object(os, 'replace', side_effect=OSError('full')),
                  self.assertRaises(OSError)):
                cbs_http._write_bytes_atomically(dest, b'world')
            leftover = os.listdir(os.path.dirname(dest))
            self.assertEqual(leftover, ['out.bin'])

    def test_extract_response_status_code_accepts_int_and_rejects_bool(self):
        self.assertEqual(
            cbs_http._extract_response_status_code(
                types.SimpleNamespace(status_code=200)), 200)
        self.assertIsNone(
            cbs_http._extract_response_status_code(
                types.SimpleNamespace(status_code=True)))
        self.assertIsNone(cbs_http._extract_response_status_code(object()))

    def test_extract_raw_response_bytes_handles_bare_response_and_text(self):
        self.assertIsNone(cbs_http._extract_raw_response_bytes(None))
        self.assertIsNone(
            cbs_http._extract_raw_response_bytes(requests.Response()))
        resp = types.SimpleNamespace(content=None, text='ok')
        self.assertEqual(cbs_http._extract_raw_response_bytes(resp), b'ok')
        raw_resp = types.SimpleNamespace(content=bytearray(b'xy'))
        self.assertEqual(cbs_http._extract_raw_response_bytes(raw_resp), b'xy')

    def test_extract_raw_response_bytes_returns_none_when_attrs_raise(self):
        broken = mock.MagicMock()
        type(broken).content = mock.PropertyMock(
            side_effect=RuntimeError('no content'))
        type(broken).text = mock.PropertyMock(
            side_effect=RuntimeError('no text'))
        self.assertIsNone(cbs_http._extract_raw_response_bytes(broken))

    def test_save_raw_response_sniffs_html_and_unknown_status(self):
        resp = types.SimpleNamespace(content=b'  <!doctype html>hi',
                                     status_code=None)
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = cbs_http._save_raw_response(tmp_dir, 'stem', 'csv', resp)
            self.assertEqual(os.path.basename(path), 'stem_httpunknown.html')
            with open(path, 'rb') as fp:
                self.assertEqual(fp.read(), b'  <!doctype html>hi')

    def test_save_raw_response_returns_none_for_bare_response(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = cbs_http._save_raw_response(tmp_dir, 'stem', 'csv',
                                               requests.Response())
            self.assertIsNone(path)
            self.assertEqual(os.listdir(tmp_dir), [])

    def test_is_non_retryable_http_error_rules(self):
        for code, expected in ((400, True), (404, True), (403, False),
                               (408, False), (429, False), (500, False)):
            resp = requests.Response()
            resp.status_code = code
            err = requests.HTTPError(response=resp)
            self.assertEqual(cbs_http._is_non_retryable_http_error(err),
                             expected,
                             msg=f'status={code}')
        self.assertFalse(
            cbs_http._is_non_retryable_http_error(requests.HTTPError()))

    def test_get_and_archive_reraises_404_and_archives_body(self):
        resp = requests.Response()
        resp.status_code = 404
        resp._content = b'<html>missing</html>'  # pylint: disable=protected-access
        sess = mock.MagicMock()
        sess.get.return_value = resp
        with tempfile.TemporaryDirectory() as tmp_dir:
            with self.assertRaises(requests.HTTPError):
                cbs_http._get_and_archive(sess,
                                          'https://example.test/a',
                                          raw_dir=tmp_dir,
                                          raw_stem='s',
                                          default_ext='csv',
                                          attempt=1,
                                          error_label='Fail')
            self.assertTrue(
                os.path.exists(os.path.join(tmp_dir, 's_http404.html')))

    def test_get_and_archive_returns_retryable_http_error_and_saves_body(self):
        err_resp = requests.Response()
        err_resp.status_code = 403
        err_resp._content = b'<!DOCTYPE html>waf'  # pylint: disable=protected-access
        sess = mock.MagicMock()
        sess.get.side_effect = requests.HTTPError('403', response=err_resp)
        with tempfile.TemporaryDirectory() as tmp_dir:
            got, raw_path, status, err = cbs_http._get_and_archive(
                sess,
                'https://example.test/a',
                raw_dir=tmp_dir,
                raw_stem='s',
                default_ext='csv',
                attempt=2,
                error_label='Fail')
            self.assertIsNone(got)
            self.assertEqual(status, 403)
            self.assertIsInstance(err, requests.HTTPError)
            self.assertTrue(raw_path.endswith('s_http403.html'))

    def test_get_and_archive_logs_single_warning_on_request_exception(self):
        sess = mock.MagicMock()
        sess.get.side_effect = requests.ConnectionError('reset')
        with (tempfile.TemporaryDirectory() as
              tmp_dir, mock.patch.object(cbs_http.logging,
                                         'warning') as mock_warn):
            res = cbs_http._get_and_archive(sess,
                                            'https://example.test/a',
                                            raw_dir=tmp_dir,
                                            raw_stem='s',
                                            default_ext='csv',
                                            attempt=1,
                                            error_label='Fail')
        self.assertIsNone(res[0])
        self.assertIsInstance(res[3], requests.ConnectionError)
        mock_warn.assert_called_once()
        msg = mock_warn.call_args.args[0] % mock_warn.call_args.args[1:]
        self.assertIn('status=error', msg)
        self.assertNotIn('raw=', msg)

    def test_get_and_archive_logs_raw_field_when_enabled(self):
        sess = mock.MagicMock()
        sess.get.side_effect = requests.ConnectionError('reset')
        with (tempfile.TemporaryDirectory() as
              tmp_dir, mock.patch.object(cbs_http.logging,
                                         'warning') as mock_warn):
            cbs_http._get_and_archive(sess,
                                      'https://example.test/a',
                                      raw_dir=tmp_dir,
                                      raw_stem='s',
                                      default_ext='json',
                                      attempt=1,
                                      error_label='Fail',
                                      log_raw_on_request_error=True)
        msg = mock_warn.call_args.args[0] % mock_warn.call_args.args[1:]
        self.assertIn('status=error raw=None', msg)

    def test_clear_session_cookies_handles_present_and_missing(self):
        sess = mock.MagicMock()
        cbs_http._clear_session_cookies(sess)
        sess.cookies.clear.assert_called_once()
        cbs_http._clear_session_cookies(object())
        cbs_http._clear_session_cookies(types.SimpleNamespace(cookies=object()))

    def test_sleep_backoff_caps_at_16_and_skips_zero(self):
        with mock.patch.object(cbs_http.time, 'sleep') as mock_sleep:
            cbs_http._sleep_backoff(0.0, 1)
            cbs_http._sleep_backoff(2.0, 1)
            cbs_http._sleep_backoff(2.0, 3)
            cbs_http._sleep_backoff(2.0, 5)
        self.assertEqual(
            mock_sleep.call_args_list,
            [mock.call(2.0), mock.call(8.0),
             mock.call(16.0)])

    def test_get_and_archive_omits_params_kwarg_when_none(self):
        resp = requests.Response()
        resp.status_code, resp._content = 200, b'ok'  # pylint: disable=protected-access
        sess = mock.MagicMock(get=mock.MagicMock(return_value=resp))
        with tempfile.TemporaryDirectory() as tmp_dir:
            cbs_http._get_and_archive(sess,
                                      'https://example.test/x',
                                      raw_dir=tmp_dir,
                                      raw_stem='no',
                                      default_ext='xls',
                                      attempt=1,
                                      error_label='E')
        self.assertEqual(sess.get.call_args,
                         mock.call('https://example.test/x', timeout=(5, 30)))

    def test_get_and_archive_passes_params_kwarg_when_given(self):
        resp = requests.Response()
        resp.status_code, resp._content = 200, b'ok'  # pylint: disable=protected-access
        sess = mock.MagicMock(get=mock.MagicMock(return_value=resp))
        with tempfile.TemporaryDirectory() as tmp_dir:
            cbs_http._get_and_archive(sess,
                                      'https://example.test/y',
                                      params={'a': 1},
                                      raw_dir=tmp_dir,
                                      raw_stem='p',
                                      default_ext='csv',
                                      attempt=1,
                                      error_label='E')
        self.assertEqual(
            sess.get.call_args,
            mock.call('https://example.test/y',
                      params={'a': 1},
                      timeout=(5, 30)))


if __name__ == '__main__':
    unittest.main()
