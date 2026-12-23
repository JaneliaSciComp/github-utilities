"""A fake GitHub API, shared by the tests of every program (no network, no token)."""

import contextlib
import http
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # the programs under test

import github_api

NOT_JSON = object()  # as a FakeResponse's data: a body that isn't JSON (an HTML error page, say)


class FakeResponse:
    def __init__(self, status_code=200, data=None, headers=None):
        self.status_code = status_code
        self._data = data
        self.headers = headers or {}

    def json(self):
        if self._data is NOT_JSON:
            raise requests.exceptions.JSONDecodeError('Expecting value', '<html>', 0)
        return self._data

    def raise_for_status(self):
        """Raise for an error status, worded as requests words it (less the URL)."""
        if self.status_code >= 400:
            kind = 'Client' if self.status_code < 500 else 'Server'
            reason = http.HTTPStatus(self.status_code).phrase
            raise requests.HTTPError(f'{self.status_code} {kind} Error: {reason}', response=self)


class FakeSession:
    """Stands in for requests.Session: answers GETs from `handler` and records them."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def get(self, url, params=None, timeout=None):
        params = dict(params or {})
        self.calls.append((url, params))
        result = self.handler(url, params)
        if isinstance(result, Exception):
            raise result
        return result

    def calls_to(self, suffix):
        return [params for url, params in self.calls if url.endswith(suffix)]


def routes(table):
    """A handler built from {url suffix: response, or callable(params)}; anything else 404s."""
    def handler(url, params):
        for suffix, answer in table.items():
            if url.endswith(suffix):
                return answer(params) if callable(answer) else answer
        return FakeResponse(404)
    return handler


def scripted(*answers):
    """A handler that returns `answers` in order, one per request."""
    queue = list(answers)
    return lambda url, params: queue.pop(0)


def ok(data):
    return FakeResponse(200, data)


def paged(items):
    """A list endpoint serving `items` according to the request's page/per_page."""
    def answer(params):
        start = (params['page'] - 1) * params['per_page']
        return ok(items[start:start + params['per_page']])
    return answer


@contextlib.contextmanager
def captured_stderr():
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        yield err


class ApiTestCase(unittest.TestCase):
    """Base class: no real sleeping (retry backoff, rate limits, waiting on statistics)."""

    def setUp(self):
        sleep_patch = mock.patch('time.sleep')
        self.sleep = sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

    def slept(self):
        return [call.args[0] for call in self.sleep.call_args_list]

    def run_main(self, main, *argv, table=None, handler=None):
        """Run a program's main() against a fake API.

        Returns what it printed; its stderr and the session it used are left
        in self.stderr and self.session, also when it exits.
        """
        self.session = FakeSession(handler or routes(table or {}))
        out = io.StringIO()
        with mock.patch.object(sys, 'argv', ['program', *argv]), \
                mock.patch.object(github_api, 'make_session', return_value=self.session), \
                contextlib.redirect_stdout(out), captured_stderr() as err:
            try:
                main()
            finally:
                self.stderr = err.getvalue()
        return out.getvalue()
