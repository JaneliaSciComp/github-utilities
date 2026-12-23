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
    """Stands in for requests.Session: answers requests from `handler` and records them.

    A GET's params and a POST's JSON (a GraphQL query and its variables) are
    recorded, and handed to the handler, alike; `posted` lists the URLs of
    the POSTs.
    """

    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.posted = []

    def _answer(self, url, sent):
        sent = dict(sent or {})
        self.calls.append((url, sent))
        result = self.handler(url, sent)
        if isinstance(result, Exception):
            raise result
        return result

    def get(self, url, params=None, timeout=None):
        return self._answer(url, params)

    def post(self, url, json=None, timeout=None):
        self.posted.append(url)
        return self._answer(url, json)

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


def searches(table):
    """A /graphql endpoint answering issue searches, a page of `per_page` at a time.

    `table` is {text in the search query: its results}; the first entry
    whose text the query contains answers it, and a query none does finds
    nothing.
    """
    def answer(sent):
        query, after = sent['variables']['q'], int(sent['variables'].get('after') or 0)
        found = next((nodes for text, nodes in table.items() if text in query), [])
        page = found[after:after + github_api.PER_PAGE]
        more = after + len(page) < len(found)
        return ok({'data': {'search': {
            'issueCount': len(found),
            'pageInfo': {'hasNextPage': more, 'endCursor': str(after + len(page))},
            'nodes': page}}})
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
        in self.stderr and self.session, and what it printed in self.stdout,
        also when it exits.
        """
        self.session = FakeSession(handler or routes(table or {}))
        out = io.StringIO()
        with mock.patch.object(sys, 'argv', ['program', *argv]), \
                mock.patch.object(github_api, 'make_session', return_value=self.session), \
                contextlib.redirect_stdout(out), captured_stderr() as err:
            try:
                main()
            finally:
                self.stdout = out.getvalue()
                self.stderr = err.getvalue()
        return out.getvalue()
