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
"""HTTP session, redaction, retry, and raw-response archiving helpers for CBS downloads."""

import logging as py_logging
import os
import re
import sys
import tempfile
import threading
import time
from typing import Any

from absl import logging
import requests
from requests import adapters

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPT_DIR, '..', '..'))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from util import redaction  # pylint: disable=wrong-import-position

RAW_RESPONSES_SUBDIR = 'raw_responses'

_THREAD_LOCAL = threading.local()
_SESSIONS_LOCK = threading.Lock()
_CREATED_SESSIONS: list[requests.Session] = []
_SESSION_GENERATION = 0


def _get_session() -> requests.Session:
    """Returns a thread-local HTTP session with inner retries disabled so outer retry loops control backoff and cookie clearing."""
    gen = getattr(_THREAD_LOCAL, 'generation', None)
    session = getattr(_THREAD_LOCAL, 'session', None)
    if session is None or gen != _SESSION_GENERATION:
        session = requests.Session()
        session.headers.update({
            'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                           'AppleWebKit/537.36 (KHTML, like Gecko) '
                           'Chrome/131.0.0.0 Safari/537.36'),
            'Accept': (
                'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'
            ),
            'Accept-Language': 'en-US,en;q=0.5',
        })
        adapter = adapters.HTTPAdapter(max_retries=0)
        session.mount('https://', adapter)
        session.mount('http://', adapter)
        with _SESSIONS_LOCK:
            _CREATED_SESSIONS.append(session)
            current_gen = _SESSION_GENERATION
        _THREAD_LOCAL.session = session
        _THREAD_LOCAL.generation = current_gen
    return session


def _close_sessions() -> None:
    """Closes all thread-local requests.Session instances created by _get_session()."""
    global _SESSION_GENERATION  # pylint: disable=global-statement
    with _SESSIONS_LOCK:
        sessions = list(_CREATED_SESSIONS)
        _CREATED_SESSIONS.clear()
        _SESSION_GENERATION += 1
    for sess in sessions:
        try:
            sess.close()
        except Exception as err:  # pylint: disable=broad-exception-caught
            logging.warning(
                'Failed to close HTTP session: %s',
                redaction.redact_text(str(err)),
            )
    if hasattr(_THREAD_LOCAL, 'session'):
        delattr(_THREAD_LOCAL, 'session')


def _install_redacting_filter() -> None:
    """Installs util/redaction's SecretRedactingFilter on active loggers."""
    try:
        from util import log_util  # pylint: disable=import-outside-toplevel
    except ImportError:
        root_logger = py_logging.getLogger()
        targets: list[Any] = [root_logger, *root_logger.handlers]
        absl_handler = logging.get_absl_handler()
        if absl_handler is not None:
            targets.append(absl_handler)
        seen: set[int] = set()
        for target in targets:
            if id(target) in seen:
                continue
            seen.add(id(target))
            if not any(
                    isinstance(f, redaction.SecretRedactingFilter)
                    for f in target.filters):
                target.filters.insert(0, redaction.SecretRedactingFilter())
        return
    log_util.install_redacting_filter()


def _resolve_raw_responses_dir(
    raw_responses_dir: str | None,
    *,
    output_dir: str | None = None,
    dest_path: str | None = None,
) -> str:
    """Resolves the directory where raw HTTP responses are archived before validation."""
    if raw_responses_dir is not None:
        return raw_responses_dir
    if output_dir is not None:
        return os.path.join(output_dir, RAW_RESPONSES_SUBDIR)
    if dest_path is not None:
        return os.path.join(
            os.path.dirname(os.path.abspath(dest_path)),
            RAW_RESPONSES_SUBDIR,
        )
    raise ValueError('Either output_dir or dest_path must be provided.')


def _extract_response_status_code(response: Any) -> int | None:
    """Returns integer HTTP status_code if present on response, else None."""
    status_code = getattr(response, 'status_code', None)
    if isinstance(status_code, bool) or not isinstance(status_code, int):
        return None
    return status_code


def _extract_raw_response_bytes(response: Any) -> bytes | None:
    """Extracts raw response bytes when available without failing on bare/mock responses."""
    if response is None:
        return None
    if isinstance(response, requests.Response):
        if (getattr(response, '_content', False) is False and
                getattr(response, 'raw', None) is None):
            return None
    try:
        raw_content = getattr(response, 'content', None)
    except Exception:  # pylint: disable=broad-exception-caught
        return None
    if isinstance(raw_content, (bytes, bytearray)):
        return bytes(raw_content)
    try:
        raw_text = getattr(response, 'text', None)
    except Exception:  # pylint: disable=broad-exception-caught
        return None
    if isinstance(raw_text, str):
        return raw_text.encode('utf-8')
    return None


def _raw_response_extension(default_ext: str, content: bytes) -> str:
    """Returns 'html' when response bytes look like HTML, else default_ext."""
    prefix = content.lstrip()[:16].lower()
    if prefix.startswith((b'<!doctype', b'<html')):
        return 'html'
    return default_ext


def _sanitize_filename_token(value: str) -> str:
    """Converts an identifier into a flat, safe filename component."""
    sanitized = re.sub(r'[^A-Za-z0-9_-]+', '_', value).strip('_')
    return sanitized or 'unknown'


def _save_raw_response(
    raw_responses_dir: str,
    stem: str,
    default_ext: str,
    response: Any,
) -> str | None:
    """Saves raw HTTP response bytes to raw_responses_dir before any validation."""
    content = _extract_raw_response_bytes(response)
    if content is None:
        return None
    status_code = _extract_response_status_code(response)
    status_tag = str(status_code) if status_code is not None else 'unknown'
    ext = _raw_response_extension(default_ext, content)
    raw_path = os.path.join(raw_responses_dir, f'{stem}_http{status_tag}.{ext}')
    _write_bytes_atomically(raw_path, content)
    return raw_path


def _write_bytes_atomically(dest_path: str, content: bytes) -> None:
    """Atomically writes raw bytes to dest_path."""
    parent_dir = os.path.dirname(os.path.abspath(dest_path))
    os.makedirs(parent_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=parent_dir, prefix='.tmp_cbs_')
    try:
        with os.fdopen(fd, 'wb') as fp:
            fp.write(content)
        os.replace(tmp_path, dest_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _is_non_retryable_http_error(err: requests.HTTPError) -> bool:
    """Returns True for permanent 4xx client errors that should fail fast."""
    response = err.response
    if response is None:
        return False
    status_code = response.status_code
    return 400 <= status_code < 500 and status_code not in (403, 408, 429)


def _clear_session_cookies(sess: Any) -> None:
    """Clears cookies on sess when it exposes a cookie jar with clear()."""
    if hasattr(sess, 'cookies') and hasattr(sess.cookies, 'clear'):
        sess.cookies.clear()


def _sleep_backoff(delay: float, attempt: int) -> None:
    """Sleeps for exponential backoff capped at 16 seconds when delay > 0."""
    if delay > 0:
        time.sleep(min(delay * (2**(attempt - 1)), 16.0))


def _get_and_archive(
    sess: Any,
    url: str,
    *,
    raw_dir: str,
    raw_stem: str,
    default_ext: str,
    attempt: int,
    error_label: str,
    params: dict[str, Any] | None = None,
    log_raw_on_request_error: bool = False,
) -> tuple[Any, str | None, int | None, Exception | None]:
    """Performs an HTTP GET, archives the raw response, and handles retryable errors."""
    safe_url = redaction.redact_url(url)
    safe_params = redaction.redact_http_params(params or {})
    raw_path: str | None = None
    status_code: int | None = None
    logging.info(
        'HTTP GET %s params=%s body=None (attempt %d)',
        safe_url,
        safe_params,
        attempt,
    )
    try:
        response = (sess.get(url, timeout=(5, 30)) if params is None else
                    sess.get(url, params=params, timeout=(5, 30)))
        raw_path = _save_raw_response(raw_dir, raw_stem, default_ext, response)
        status_code = _extract_response_status_code(response)
        response.raise_for_status()
        return response, raw_path, status_code, None
    except requests.HTTPError as err:
        if raw_path is None and err.response is not None:
            raw_path = _save_raw_response(raw_dir, raw_stem, default_ext,
                                          err.response)
        err_status = (_extract_response_status_code(err.response)
                      if err.response is not None else status_code)
        safe_err = redaction.redact_text(str(err))
        if _is_non_retryable_http_error(err):
            logging.error(
                'Permanent HTTP error for GET %s params=%s status=%s raw=%s: %s',
                safe_url,
                safe_params,
                err_status,
                raw_path,
                safe_err,
            )
            raise
        logging.warning(
            '%s for GET %s params=%s status=%s raw=%s on attempt %d: %s',
            error_label,
            safe_url,
            safe_params,
            err_status,
            raw_path,
            attempt,
            safe_err,
        )
        return None, raw_path, err_status, err
    except requests.RequestException as err:
        safe_err = redaction.redact_text(str(err))
        if log_raw_on_request_error:
            logging.warning(
                '%s for GET %s params=%s status=%s raw=%s on attempt %d: %s',
                error_label,
                safe_url,
                safe_params,
                status_code if status_code is not None else 'error',
                raw_path,
                attempt,
                safe_err,
            )
        else:
            logging.warning(
                '%s for GET %s params=%s status=error on attempt %d: %s',
                error_label,
                safe_url,
                safe_params,
                attempt,
                safe_err,
            )
        return None, raw_path, status_code, err
