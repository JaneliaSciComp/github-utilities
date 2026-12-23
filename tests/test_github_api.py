"""Tests for github_api.py, the plumbing shared by every program (no network, no token).

    pixi run test
"""

import argparse
import contextlib
import io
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
    searches,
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


class GraphqlTests(ApiTestCase):
    QUERY = 'query($n: Int) { viewer { login } }'

    def run_query(self, *answers):
        self.session = FakeSession(scripted(*answers))
        with captured_stderr() as err:
            try:
                return api.graphql(self.session, self.QUERY, {'n': 1})
            finally:
                self.stderr = err.getvalue()

    def test_posts_the_query_and_returns_its_data(self):
        data = self.run_query(ok({'data': {'viewer': {'login': 'me'}}}))
        self.assertEqual(data, {'viewer': {'login': 'me'}})
        self.assertEqual(self.session.calls,
                         [(api.GRAPHQL_URL, {'query': self.QUERY, 'variables': {'n': 1}})])
        self.assertEqual(self.session.posted, [api.GRAPHQL_URL])
        self.assertEqual(self.stderr, '')

    def test_a_rest_request_is_still_a_get(self):
        session = FakeSession(scripted(ok({'login': 'me'})))
        api.call_api(session, f'{api.API_BASE}/user')
        self.assertEqual(session.posted, [])

    def test_variables_are_optional(self):
        session = FakeSession(scripted(ok({'data': {'viewer': {'login': 'me'}}})))
        api.graphql(session, self.QUERY)
        self.assertEqual(session.calls[0][1]['variables'], {})

    def test_partial_results_are_returned_with_a_warning_per_distinct_error(self):
        sso = {'type': 'FORBIDDEN', 'message': 'Resource protected by organization SAML'}
        data = self.run_query(ok({'data': {'viewer': {'login': 'me'}, 'repository': None},
                                  'errors': [sso, sso, {'message': 'Could not resolve'}]}))
        self.assertEqual(data['viewer'], {'login': 'me'})
        self.assertEqual(self.stderr.count('Resource protected by organization SAML'), 1)
        self.assertIn('only part of the results (Could not resolve)', self.stderr)

    def test_a_query_github_could_not_run_raises_with_its_reasons(self):
        errors = [{'message': "Field 'x' doesn't exist"}]
        for body in ({'errors': errors}, {'data': None, 'errors': errors},
                     {'data': {'search': None}, 'errors': errors}):
            with self.assertRaises(requests.RequestException) as caught:
                self.run_query(ok(body))
            self.assertIn("could not run the query (Field 'x' doesn't exist)",
                          str(caught.exception))

    def test_an_answer_that_is_not_a_graphql_answer_raises(self):
        for answer in (ok({}), ok([1, 2]), ok(NOT_JSON)):
            with self.assertRaises(requests.RequestException):
                self.run_query(answer)

    def test_is_retried_and_reports_errors_like_any_request(self):
        data = self.run_query(FakeResponse(502), ok({'data': {'viewer': {'login': 'me'}}}))
        self.assertEqual(data, {'viewer': {'login': 'me'}})
        self.assertEqual(self.slept(), [api.RETRY_BACKOFF])
        with self.assertRaises(requests.HTTPError) as caught:
            self.run_query(FakeResponse(401, {'message': 'Bad credentials'}))
        self.assertIn('GitHub says: Bad credentials', str(caught.exception))


class SearchIssuesTests(ApiTestCase):
    FIELDS = '... on Issue { number }'

    def search(self, endpoint, query='is:open label:bug'):
        self.session = FakeSession(routes({'/graphql': endpoint}))
        with captured_stderr() as err:
            found = list(api.search_issues(self.session, query, self.FIELDS, 'bugs'))
        self.stderr = err.getvalue()
        return found

    def test_follows_the_cursor_through_every_page_in_order(self):
        issues = [{'number': n} for n in range(250)]
        self.assertEqual(self.search(searches({'label:bug': issues})), issues)
        sent = [call[1] for call in self.session.calls]
        self.assertEqual([s['variables'] for s in sent],
                         [{'q': 'is:open label:bug', 'after': after}
                          for after in (None, '100', '200')])
        self.assertIn(self.FIELDS, sent[0]['query'])
        self.assertIn(f'first: {api.PER_PAGE}', sent[0]['query'])
        self.assertEqual(self.stderr, '')

    def test_nothing_found(self):
        self.assertEqual(self.search(searches({})), [])
        self.assertEqual(len(self.session.calls), 1)

    def test_results_the_token_may_not_read_are_skipped(self):
        nodes = [{'number': 1}, None, {}, {'number': 2}]
        self.assertEqual(self.search(searches({'label:bug': nodes})),
                         [{'number': 1}, {'number': 2}])

    def matching(self, count):
        def endpoint(sent):
            return ok({'data': {'search': {
                'issueCount': count, 'pageInfo': {'hasNextPage': False, 'endCursor': None},
                'nodes': [{'number': 1}]}}})
        return endpoint

    def test_warns_when_more_match_than_github_will_return(self):
        self.assertEqual(self.search(self.matching(2500)), [{'number': 1}])
        self.assertIn('search matched 2500 bugs; GitHub returns only the first 1000', self.stderr)

    def test_as_many_as_github_will_return_is_not_too_many(self):
        self.search(self.matching(api.SEARCH_LIMIT))
        self.assertEqual(self.stderr, '')
        self.search(self.matching(api.SEARCH_LIMIT + 1))
        self.assertIn('search matched 1001 bugs', self.stderr)


class OneLineTests(unittest.TestCase):
    def test_line_breaks_and_runs_of_spaces_become_one_space(self):
        self.assertEqual(api.one_line('  Fix\tthe \r\n  thing \n'), 'Fix the thing')

    def test_control_characters_cannot_reach_the_terminal(self):
        self.assertEqual(api.one_line('red \x1b[31malert\x07 \u2028 done'), 'red [31malert done')

    def test_other_characters_are_kept(self):
        self.assertEqual(api.one_line('Añadir «soporte» 日本語 🎉'), 'Añadir «soporte» 日本語 🎉')

    def test_nothing_is_an_empty_string(self):
        self.assertEqual(api.one_line(None), '')
        self.assertEqual(api.one_line(''), '')


class PrintTableTests(unittest.TestCase):
    def table(self, *args, **kwargs):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            api.print_table(*args, **kwargs)
        return out.getvalue().splitlines()

    def test_columns_are_as_wide_as_their_widest_cell(self):
        self.assertEqual(self.table(('NAME', 'N', 'NOTE'),
                                    [('a', 5, 'short'), ('a long name', 12345, '')],
                                    right=(1,), indent='  '),
                         ['  NAME             N  NOTE',
                          '  a                5  short',
                          '  a long name  12345'])

    def test_headings_alone_when_there_are_no_rows(self):
        self.assertEqual(self.table(('NAME', 'COUNT'), []), ['NAME  COUNT'])


class TolerantStdoutTests(unittest.TestCase):
    def ascii_stream(self):
        """(a text stream that can only encode ASCII, the bytes it writes)."""
        raw = io.BytesIO()
        # newline='\n': Windows would otherwise write each line ending as '\r\n'.
        return io.TextIOWrapper(raw, encoding='ascii', newline='\n'), raw

    def test_a_character_the_encoding_lacks_is_replaced_instead_of_raising(self):
        stream, raw = self.ascii_stream()
        with mock.patch('sys.stdout', stream), self.assertRaises(UnicodeEncodeError):
            print('caf\u00e9', flush=True)
        stream, raw = self.ascii_stream()
        with mock.patch('sys.stdout', stream):
            api.tolerant_stdout()
            print('caf\u00e9', flush=True)
        self.assertEqual(raw.getvalue(), b'caf?\n')

    def test_a_stream_that_cannot_be_reconfigured_is_left_alone(self):
        with mock.patch('sys.stdout', io.StringIO()):
            api.tolerant_stdout()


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
