"""Tests for github_api.py, the plumbing shared by every program (no network, no token).

    pixi run test
"""

import argparse
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests
from fakes import (
    NOT_JSON,
    ApiTestCase,
    FakeResponse,
    FakeSession,
    captured_stderr,
    ok,
    paged,
    routes,
    scripted,
)

import github_api as api

API = api.API_BASE


# --- Low-level plumbing -------------------------------------------------------

class GithubMessageTests(unittest.TestCase):
    def test_quotes_the_message_and_any_details_under_it(self):
        self.assertEqual(api.github_message(FakeResponse(401, {'message': 'Bad credentials'})),
                         'Bad credentials')
        invalid = FakeResponse(422, {'message': 'Validation Failed',
                                     'errors': [{'message': 'The listed users cannot be searched.'},
                                                {'code': 'invalid'}, 'not an object']})
        self.assertEqual(api.github_message(invalid),
                         'Validation Failed The listed users cannot be searched.')

    def test_a_response_that_explains_nothing(self):
        for response in (FakeResponse(502, NOT_JSON), FakeResponse(500), FakeResponse(404, {}),
                         FakeResponse(403, ['not', 'an', 'object'])):
            self.assertEqual(api.github_message(response), '')


class RateLimitWaitTests(unittest.TestCase):
    def test_other_statuses_are_not_rate_limits(self):
        self.assertIsNone(api.rate_limit_wait(FakeResponse(404, headers={'Retry-After': '5'})))

    def test_retry_after_header(self):
        self.assertEqual(api.rate_limit_wait(FakeResponse(429, headers={'Retry-After': '7'})), 7.0)

    def test_reset_header_when_budget_is_exhausted(self):
        headers = {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': '1060'}
        with mock.patch.object(api.time, 'time', return_value=1000):
            self.assertEqual(api.rate_limit_wait(FakeResponse(403, headers=headers)), 61)

    def test_plain_forbidden_is_not_a_rate_limit(self):
        self.assertIsNone(api.rate_limit_wait(FakeResponse(403)))
        no_access = FakeResponse(403, {'message': 'Resource not accessible by this token'})
        self.assertIsNone(api.rate_limit_wait(no_access))
        self.assertIsNone(api.rate_limit_wait(FakeResponse(403, ['not', 'an', 'object'])))
        self.assertIsNone(api.rate_limit_wait(FakeResponse(403, NOT_JSON)))

    def test_secondary_rate_limit_that_names_no_wait(self):
        # GitHub's guidance for this case is to wait at least a minute.
        message = 'You have exceeded a secondary rate limit. Please wait a few minutes.'
        limited = FakeResponse(403, {'message': message},
                               headers={'X-RateLimit-Remaining': '4000'})
        self.assertEqual(api.rate_limit_wait(limited), api.SECONDARY_LIMIT_WAIT)
        self.assertEqual(api.rate_limit_wait(FakeResponse(429)), api.SECONDARY_LIMIT_WAIT)

    def test_unparseable_headers_fall_back_to_the_other_signals(self):
        vague = {'Retry-After': 'soon'}
        self.assertEqual(api.rate_limit_wait(FakeResponse(429, headers=vague)),
                         api.SECONDARY_LIMIT_WAIT)
        self.assertIsNone(api.rate_limit_wait(FakeResponse(403, headers=vague)))
        exhausted = FakeResponse(403, {'message': 'API rate limit exceeded for user'},
                                 headers={'X-RateLimit-Remaining': '0',
                                          'X-RateLimit-Reset': 'later'})
        self.assertEqual(api.rate_limit_wait(exhausted), api.SECONDARY_LIMIT_WAIT)


class CallApiTests(ApiTestCase):
    def test_success_needs_no_retry(self):
        session = FakeSession(scripted(ok({'a': 1})))
        self.assertEqual(api.call_api(session, 'u').json(), {'a': 1})
        self.assertEqual(self.slept(), [])

    def test_server_errors_are_retried_with_growing_backoff(self):
        session = FakeSession(scripted(FakeResponse(502), FakeResponse(503), ok({'a': 1})))
        with captured_stderr():
            response = api.call_api(session, 'u')
        self.assertEqual(response.json(), {'a': 1})
        self.assertEqual(self.slept(), [2, 4])

    def test_gives_up_on_persistent_server_errors(self):
        session = FakeSession(scripted(*[FakeResponse(500)] * 3))
        with captured_stderr(), self.assertRaises(requests.HTTPError):
            api.call_api(session, 'u')
        self.assertEqual(len(session.calls), api.MAX_RETRIES)
        self.assertEqual(len(self.slept()), api.MAX_RETRIES - 1)  # no pointless final sleep

    def test_network_errors_are_retried_with_backoff(self):
        session = FakeSession(scripted(requests.ConnectionError('boom'), ok([])))
        with captured_stderr():
            self.assertEqual(api.call_api(session, 'u').json(), [])
        self.assertEqual(self.slept(), [2])

    def test_persistent_network_errors_propagate(self):
        session = FakeSession(scripted(*[requests.ConnectionError('boom')] * 3))
        with captured_stderr(), self.assertRaises(requests.ConnectionError):
            api.call_api(session, 'u')
        self.assertEqual(len(session.calls), api.MAX_RETRIES)

    def test_a_response_cut_short_or_timed_out_is_retried(self):
        session = FakeSession(scripted(requests.exceptions.ChunkedEncodingError('cut short'),
                                       requests.Timeout('too slow'), ok([])))
        with captured_stderr():
            self.assertEqual(api.call_api(session, 'u').json(), [])
        self.assertEqual(self.slept(), [2, 4])

    def test_a_request_that_could_never_be_sent_is_not_retried(self):
        # Regression: a bad header value was retried as if it were a network
        # failure, and each "retrying" line quoted the header - token included.
        session = FakeSession(scripted(requests.exceptions.InvalidHeader('bad header')))
        with captured_stderr() as err, self.assertRaises(requests.exceptions.InvalidHeader):
            api.call_api(session, 'u')
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(self.slept(), [])
        self.assertEqual(err.getvalue(), '')

    def test_rate_limit_waits_as_long_as_github_says(self):
        limited = FakeResponse(429, headers={'Retry-After': '3'})
        session = FakeSession(scripted(limited, ok([])))
        with captured_stderr():
            api.call_api(session, 'u')
        self.assertEqual(self.slept(), [3.0])

    def test_secondary_rate_limit_is_waited_out_and_retried(self):
        # Regression: a 403 blaming a secondary rate limit, with no Retry-After
        # header, used to fail on the first attempt.
        limited = FakeResponse(403, {'message': 'You have exceeded a secondary rate limit.'})
        session = FakeSession(scripted(limited, ok([])))
        with captured_stderr():
            self.assertEqual(api.call_api(session, 'u').json(), [])
        self.assertEqual(self.slept(), [api.SECONDARY_LIMIT_WAIT])

    def test_client_errors_are_not_retried(self):
        for status in (403, 404, 422):
            session = FakeSession(scripted(FakeResponse(status)))
            with self.assertRaises(requests.HTTPError) as caught:
                api.call_api(session, 'u')
            self.assertEqual(caught.exception.response.status_code, status)
            self.assertEqual(len(session.calls), 1)

    def test_the_error_quotes_githubs_explanation(self):
        session = FakeSession(scripted(FakeResponse(401, {'message': 'Bad credentials'})))
        with self.assertRaises(requests.HTTPError) as caught:
            api.call_api(session, 'u')
        self.assertEqual(str(caught.exception),
                         '401 Client Error: Unauthorized (GitHub says: Bad credentials)')
        self.assertEqual(api.status_code(caught.exception), 401)

    def test_an_explanation_that_only_repeats_the_status_is_left_off(self):
        for response in (FakeResponse(404, {'message': 'Not Found'}), FakeResponse(404, NOT_JSON)):
            with self.assertRaises(requests.HTTPError) as caught:
                api.call_api(FakeSession(scripted(response)), 'u')
            self.assertEqual(str(caught.exception), '404 Client Error: Not Found')

    def test_other_success_statuses_are_returned_to_the_caller(self):
        for status in (202, 204):
            session = FakeSession(scripted(FakeResponse(status)))
            self.assertEqual(api.call_api(session, 'u').status_code, status)
            self.assertEqual(len(session.calls), 1)


class StatusCodeTests(unittest.TestCase):
    def test_the_status_of_the_response_behind_an_error(self):
        error = requests.HTTPError('not found', response=FakeResponse(404))
        self.assertEqual(api.status_code(error), 404)

    def test_none_when_there_never_was_a_response(self):
        self.assertIsNone(api.status_code(requests.ConnectionError('boom')))


class PaginateTests(ApiTestCase):
    def test_follows_pages_until_a_short_one(self):
        session = FakeSession(routes({'/things': paged(list(range(230)))}))
        items = list(api.paginate(session, f'{API}/things', {'x': 'y'}))
        self.assertEqual(items, list(range(230)))
        self.assertEqual([p['page'] for p in session.calls_to('/things')], [1, 2, 3])
        self.assertTrue(all(p['x'] == 'y' and p['per_page'] == 100
                            for p in session.calls_to('/things')))

    def test_stops_after_an_empty_page(self):
        session = FakeSession(routes({'/things': paged(list(range(100)))}))
        self.assertEqual(len(list(api.paginate(session, f'{API}/things'))), 100)
        self.assertEqual(len(session.calls), 2)

    def test_items_from_earlier_pages_survive_a_later_failure(self):
        def flaky(params):
            return ok(list(range(100))) if params['page'] == 1 else FakeResponse(403)
        session = FakeSession(routes({'/things': flaky}))
        things = api.paginate(session, f'{API}/things')
        self.assertEqual([next(things) for _ in range(100)], list(range(100)))
        with self.assertRaises(requests.HTTPError):
            next(things)


class MakeSessionTests(unittest.TestCase):
    def prepared(self, session):
        """The request `session` would send to the API, as it would leave (nothing is sent)."""
        return session.prepare_request(requests.Request('GET', f'{API}/user'))

    def redirected(self, session, url):
        """That request as it would be sent on to `url` by a redirect."""
        request = self.prepared(session)
        response = requests.Response()
        response.request = request
        onward = request.copy()
        onward.url = url
        session.rebuild_auth(onward, response)
        return onward

    def test_headers(self):
        headers = self.prepared(api.make_session('abc')).headers
        self.assertEqual(headers['Authorization'], 'Bearer abc')
        self.assertEqual(headers['Accept'], 'application/vnd.github+json')
        self.assertEqual(headers['X-GitHub-Api-Version'], api.API_VERSION)

    def test_a_netrc_entry_for_the_host_does_not_replace_the_token(self):
        # Regression: requests swaps an Authorization header for the login of
        # a ~/.netrc entry for the host, so the token was silently never used.
        with tempfile.TemporaryDirectory() as folder:
            netrc = Path(folder) / 'netrc'
            netrc.write_text('machine api.github.com login someone password made-up\n')
            with mock.patch.dict(os.environ, {'NETRC': str(netrc)}):
                plain = requests.Session()
                plain.headers['Authorization'] = 'Bearer abc'
                swapped = self.prepared(plain).headers['Authorization']
                self.assertTrue(swapped.startswith('Basic '), 'the premise of this test')

                session = api.make_session('abc')
                self.assertEqual(self.prepared(session).headers['Authorization'], 'Bearer abc')
                moved = self.redirected(session, f'{API}/repositories/1')
                self.assertEqual(moved.headers['Authorization'], 'Bearer abc')

    def test_a_redirect_to_another_host_does_not_take_the_token_along(self):
        session = api.make_session('abc')
        self.assertEqual(self.redirected(session, f'{API}/repositories/1')
                         .headers['Authorization'], 'Bearer abc')
        self.assertNotIn('Authorization',
                         self.redirected(session, 'https://example.com/elsewhere').headers)


class TokenTests(unittest.TestCase):
    def parser(self, token_in_environment=None):
        """A parser with the --token option, built with or without GITHUB_TOKEN set."""
        parser = argparse.ArgumentParser()
        with mock.patch.dict(os.environ):
            os.environ.pop('GITHUB_TOKEN', None)
            if token_in_environment is not None:
                os.environ['GITHUB_TOKEN'] = token_in_environment
            api.add_token_argument(parser)
        return parser

    def token_sent(self, token):
        """The token `session_from_args` would make a session with."""
        with mock.patch.object(api, 'make_session') as make_session:
            api.session_from_args(argparse.Namespace(token=token))
        return make_session.call_args.args[0]

    def test_token_defaults_to_the_environment_variable(self):
        parser = self.parser('from-env')
        self.assertEqual(parser.parse_args([]).token, 'from-env')
        self.assertEqual(parser.parse_args(['--token', 'given']).token, 'given')
        self.assertIsNone(self.parser().parse_args([]).token)

    def test_help_never_shows_the_token(self):
        self.assertNotIn('from-env', self.parser('from-env').format_help())

    def test_whitespace_around_the_token_is_dropped(self):
        # Regression: a token read from a file with a trailing line break was
        # sent as it was, and the resulting error printed it on the terminal.
        self.assertEqual(self.token_sent('abc'), 'abc')
        self.assertEqual(self.token_sent(' abc\r\n'), 'abc')

    def test_a_missing_or_blank_token_is_an_error(self):
        for token in (None, '', ' \n'):
            with self.assertRaises(SystemExit) as caught:
                api.session_from_args(argparse.Namespace(token=token))
            self.assertIn('token is required', str(caught.exception.code))

    def test_a_token_that_could_not_be_sent_is_refused_without_quoting_it(self):
        for token in ('abc def', 'abc\ndef', 'abc\tdef', 'abc\x00def', 'abç', 'ab中'):
            with self.assertRaises(SystemExit) as caught:
                api.session_from_args(argparse.Namespace(token=token))
            message = str(caught.exception.code)
            self.assertIn("can't be part of a token", message)
            self.assertNotIn(token, message)


if __name__ == '__main__':
    unittest.main()
