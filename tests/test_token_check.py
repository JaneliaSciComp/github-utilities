"""Tests for token_check.py, run against a fake GitHub API (no network, no token).

    pixi run test
"""

import os
import re
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from fakes import ApiTestCase, FakeResponse, FakeSession, ok, routes

import token_check as tc

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


# --- Fake API data -------------------------------------------------------------

def budget(used, limit, minutes):
    return {'limit': limit, 'used': used, 'remaining': limit - used,
            'reset': int(NOW.timestamp()) + minutes * 60}


def user(headers=None, name='Me Myself'):
    return FakeResponse(200, {'login': 'me', 'name': name}, headers=headers or {})


CLASSIC = {tc.SCOPES_HEADER: 'repo, workflow'}
BUDGETS = {
    'core': budget(9, 5000, 43),
    'search': budget(2, 30, 1),
    'graphql': budget(50, 5000, 38),
    'code_search': budget(0, 10, 1),       # never used: not worth a row
    'audit_log': budget(3, 1750, 60),      # used by something else: shown
}
API_TABLE = {
    '/user': user(CLASSIC),
    '/rate_limit': ok({'resources': BUDGETS}),
    '/search/issues': ok({'total_count': 766}),
    '/search/commits': ok({'total_count': 6228}),
    '/graphql': ok({'data': {'viewer': {'login': 'me'}}}),
    '/users/me/events': ok([{'public': True}, {'public': False}, {'public': True}]),
    '/user/repos': ok([{'full_name': 'me/secret'}]),
}


def cells(line):
    """A table line's cells: columns are two or more spaces apart, words within one a single."""
    return re.split(r'\s{2,}', line.strip())


# --- The pieces ----------------------------------------------------------------

class TokenKindTests(unittest.TestCase):
    def test_kinds_by_prefix(self):
        for token, kind in (('ghp_abc', 'a classic personal access token'),
                            ('github_pat_abc', 'a fine-grained personal access token'),
                            ('gho_abc', 'an OAuth token (the GitHub CLI signs in with one)'),
                            ('ghu_abc', 'a GitHub App user token'),
                            ('ghs_abc', 'a GitHub App installation token'),
                            ('ghr_abc', 'a GitHub App refresh token')):
            self.assertEqual(tc.token_kind(token), kind)

    def test_a_token_without_a_known_prefix(self):
        for token in ('0123456789abcdef0123456789abcdef01234567', 'GHP_abc', 'xghp_abc'):
            self.assertEqual(tc.token_kind(token), 'a token without a prefix this program knows')


class ExpiryTests(unittest.TestCase):
    def test_parses_the_header_in_utc_or_with_an_offset(self):
        self.assertEqual(tc.parse_expiry('2027-03-01 05:00:00 UTC'),
                         datetime(2027, 3, 1, 5, 0, tzinfo=UTC))
        self.assertEqual(tc.parse_expiry(' 2027-03-01 00:00:00 -0500 '),
                         datetime(2027, 3, 1, 5, 0, tzinfo=UTC))

    def test_an_unreadable_header_is_none(self):
        for value in ('', 'soon', '2027-03-01', '2027-03-01 05:00:00', '2027-13-01 05:00:00 UTC'):
            self.assertIsNone(tc.parse_expiry(value))

    def test_no_header_means_no_expiry_date(self):
        self.assertEqual(tc.describe_expiry(None, NOW), 'no expiry date is set')

    def test_how_far_off_the_date_is(self):
        def expiring_in(**delta):
            return tc.describe_expiry(f'{NOW + timedelta(**delta):%Y-%m-%d %H:%M:%S} UTC', NOW)
        self.assertEqual(expiring_in(days=68, hours=5), '2027-03-01 (in 68 days)')
        self.assertEqual(expiring_in(days=7, seconds=1), '2026-12-30 (in 7 days)')
        self.assertEqual(expiring_in(days=7), '2026-12-30 (in 7 days, soon)')
        self.assertEqual(expiring_in(days=1), '2026-12-24 (in 1 day, soon)')
        self.assertEqual(expiring_in(hours=23), '2026-12-24 (in under a day, soon)')
        self.assertEqual(expiring_in(seconds=0), '2026-12-23 (expired)')
        self.assertEqual(expiring_in(days=-3), '2026-12-20 (expired)')

    def test_the_date_is_the_one_in_utc_whatever_offset_the_header_uses(self):
        self.assertEqual(tc.describe_expiry('2027-03-01 23:30:00 -0500', NOW),
                         '2027-03-02 (in 68 days)')

    def test_a_header_in_an_unknown_form_is_quoted_as_it_came(self):
        self.assertEqual(tc.describe_expiry(' next Tuesday ', NOW), 'next Tuesday')


class ScopesTests(unittest.TestCase):
    def test_scopes_are_listed(self):
        self.assertEqual(tc.describe_scopes({tc.SCOPES_HEADER: 'repo,  workflow,gist'}),
                         'repo, workflow, gist')

    def test_a_classic_token_with_no_scopes(self):
        self.assertEqual(tc.describe_scopes({tc.SCOPES_HEADER: ''}),
                         'none (public information only)')

    def test_a_token_whose_scopes_github_does_not_report(self):
        self.assertIn('not reported', tc.describe_scopes({}))


class WaitTests(unittest.TestCase):
    def test_units_grow_with_the_wait_and_round_up(self):
        for seconds, said in ((-5, 'now'), (0, 'now'), (0.2, 'in 1 s'), (59, 'in 59 s'),
                              (60, 'in 1 min'), (61, 'in 2 min'), (3599, 'in 60 min'),
                              (3600, 'in 1 h'), (3601, 'in 2 h')):
            self.assertEqual(tc.describe_wait(seconds), said)


class BudgetRowsTests(unittest.TestCase):
    def test_the_three_the_utilities_use_come_first_then_any_other_in_use(self):
        rows = tc.budget_rows(BUDGETS, NOW)
        self.assertEqual(rows, [('core', '9', '5,000', '4,991', 'in 43 min'),
                                ('search', '2', '30', '28', 'in 1 min'),
                                ('graphql', '50', '5,000', '4,950', 'in 38 min'),
                                ('audit_log', '3', '1,750', '1,747', 'in 1 h')])

    def test_a_budget_github_does_not_report_is_left_out(self):
        self.assertEqual([row[0] for row in tc.budget_rows({'core': budget(1, 60, 5)}, NOW)],
                         ['core'])
        self.assertEqual(tc.budget_rows({}, NOW), [])


class ChecksTests(ApiTestCase):
    def check(self, check, table):
        self.session = FakeSession(routes(table))
        return check(self.session, 'me')

    def test_searches_ask_for_the_owners_work_and_one_result(self):
        self.assertEqual(self.check(tc.check_issue_search, API_TABLE), '766 of yours found')
        self.assertEqual(self.check(tc.check_commit_search, API_TABLE), '6,228 of yours found')
        self.assertEqual(self.session.calls_to('/search/commits'),
                         [{'q': 'author:me', 'per_page': 1}])

    def test_graphql_answers_as_the_owner(self):
        self.assertEqual(self.check(tc.check_graphql, API_TABLE), 'answers')
        other = {'/graphql': ok({'data': {'viewer': {'login': 'someone'}}})}
        self.assertEqual(self.check(tc.check_graphql, other), 'answers, but as someone')

    def test_event_feed_says_whether_private_activity_shows(self):
        self.assertEqual(self.check(tc.check_event_feed, API_TABLE),
                         '3 recent events, 1 of them private')
        public = {'/users/me/events': ok([{'public': True}] * 2)}
        self.assertEqual(self.check(tc.check_event_feed, public),
                         "2 recent events, none private (there may be none, or the token "
                         "can't see them)")
        self.assertEqual(self.check(tc.check_event_feed, {'/users/me/events': ok([])}),
                         'no recent events')

    def test_private_repositories_visible_or_not(self):
        self.assertEqual(self.check(tc.check_private_repos, API_TABLE), 'visible')
        self.assertEqual(self.session.calls_to('/user/repos'),
                         [{'visibility': 'private', 'per_page': 1}])
        self.assertIn('none visible', self.check(tc.check_private_repos, {'/user/repos': ok([])}))

    def test_a_failed_check_does_not_stop_the_others(self):
        table = {**API_TABLE,
                 '/search/commits': FakeResponse(403, {'message': 'Resource not accessible'})}
        results = tc.run_checks(FakeSession(routes(table)), 'me')
        self.assertEqual([passed for *_, passed in results], [True, False, True, True, True])
        self.assertEqual(results[1][2], 'FAILED: 403 Client Error: Forbidden (GitHub says: '
                                        'Resource not accessible)')
        self.assertEqual(results[0][2], 'ok: 766 of yours found')


# --- The program ---------------------------------------------------------------

class MainTests(ApiTestCase):
    def run_main(self, *argv, **api):
        with mock.patch.object(tc, '_now', return_value=NOW):
            return super().run_main(tc.main, *argv, **api)

    def test_report(self):
        lines = self.run_main('--token', 'ghp_made_up', table=API_TABLE).splitlines()
        self.assertEqual(lines[:4], ['Token of Me Myself (me): a classic personal access token',
                                     '  Expires: no expiry date is set',
                                     '  Scopes:  repo, workflow',
                                     ''])
        self.assertEqual([cells(line) for line in lines[4:9]],
                         [['API BUDGET', 'USED', 'LIMIT', 'LEFT', 'REFILLS'],
                          ['core', '9', '5,000', '4,991', 'in 43 min'],
                          ['search', '2', '30', '28', 'in 1 min'],
                          ['graphql', '50', '5,000', '4,950', 'in 38 min'],
                          ['audit_log', '3', '1,750', '1,747', 'in 1 h']])
        self.assertEqual(lines[9], '')
        both = 'recent_repos, activity_report'
        self.assertEqual([cells(line) for line in lines[10:]],
                         [['CHECK', 'NEEDED BY', 'RESULT'],
                          ['Issue and pull request search', both, 'ok: 766 of yours found'],
                          ['Commit search', both, 'ok: 6,228 of yours found'],
                          ['GraphQL API', 'review_queue, activity_report', 'ok: answers'],
                          ['Event feed', both, 'ok: 3 recent events, 1 of them private'],
                          ['Private repositories', 'all of them', 'ok: visible']])
        self.assertEqual(self.stderr, '')

    def test_columns_line_up_and_numbers_are_right_aligned(self):
        lines = self.run_main('--token', 'ghp_made_up', table=API_TABLE).splitlines()
        budgets, checks = lines[4:9], lines[10:]
        self.assertEqual({line.index(cells(line)[4]) for line in budgets}, {32})
        self.assertEqual({line.index(cells(line)[1]) + len(cells(line)[1]) for line in budgets},
                         {16})                              # the USED column ends in one place
        self.assertEqual({line.index(cells(line)[2]) for line in checks}, {62})
        self.assertFalse([line for line in lines if line != line.rstrip()])

    def test_budgets_are_read_after_the_checks_have_spent_theirs(self):
        self.run_main('--token', 'ghp_made_up', table=API_TABLE)
        self.assertTrue(self.session.calls[-1][0].endswith('/rate_limit'))
        self.assertTrue(self.session.calls[0][0].endswith('/user'))

    def test_a_fine_grained_token_with_an_expiry_date(self):
        table = {**API_TABLE, '/user': user({tc.EXPIRY_HEADER: '2027-01-02 12:00:00 UTC'})}
        lines = self.run_main('--token', 'github_pat_made_up', table=table).splitlines()
        self.assertEqual(lines[0], 'Token of Me Myself (me): a fine-grained personal access token')
        self.assertEqual(lines[1], '  Expires: 2027-01-02 (in 10 days)')
        self.assertIn('not reported', lines[2])

    def test_a_long_list_of_scopes_is_wrapped_under_itself(self):
        scopes = ', '.join(f'admin:scope_number_{n}' for n in range(8))
        table = {**API_TABLE, '/user': user({tc.SCOPES_HEADER: scopes})}
        lines = self.run_main('--token', 'ghp_made_up', table=table).splitlines()
        wrapped = lines[2:lines.index('')]
        self.assertGreater(len(wrapped), 1)
        self.assertTrue(wrapped[0].startswith('  Scopes:  admin:scope_number_0, '))
        self.assertTrue(all(line.startswith(' ' * 11 + 'admin:') for line in wrapped[1:]))
        self.assertTrue(all(len(line) <= tc.WIDTH for line in wrapped))
        self.assertEqual(' '.join(line.strip() for line in wrapped), f'Scopes:  {scopes}')

    def test_the_owner_is_named_once_when_there_is_no_display_name(self):
        for name in (None, '', 'me'):
            table = {**API_TABLE, '/user': user(CLASSIC, name=name)}
            output = self.run_main('--token', 'ghp_made_up', table=table)
            self.assertTrue(output.startswith('Token of me: a classic'), output[:60])

    def test_the_token_is_never_printed(self):
        token = 'ghp_SECRETsecretSECRETsecret0123456789ab'
        output = self.run_main('--token', f' {token}\n', table=API_TABLE)
        self.assertNotIn('SECRET', output + self.stderr)
        self.assertIn('a classic personal access token', output)   # judged after trimming it

    def test_a_failed_check_is_reported_and_sets_the_exit_status(self):
        table = {**API_TABLE,
                 '/search/commits': FakeResponse(403, {'message': 'Resource not accessible'}),
                 '/graphql': FakeResponse(401, {'message': 'Bad credentials'})}
        with self.assertRaises(SystemExit) as caught:
            self.run_main('--token', 'ghp_made_up', table=table)
        self.assertEqual(caught.exception.code, '2 checks failed.')
        self.assertIn('FAILED: 403 Client Error: Forbidden (GitHub says: Resource not accessible)',
                      self.stdout)
        self.assertIn('ok: 766 of yours found', self.stdout)
        self.assertIn('API BUDGET', self.stdout)

    def test_one_failed_check_is_singular(self):
        table = {**API_TABLE, '/users/me/events': FakeResponse(404, {'message': 'Not Found'})}
        with self.assertRaises(SystemExit) as caught:
            self.run_main('--token', 'ghp_made_up', table=table)
        self.assertEqual(caught.exception.code, '1 check failed.')

    def test_a_token_github_rejects_is_a_clean_error(self):
        table = {**API_TABLE, '/user': FakeResponse(401, {'message': 'Bad credentials'})}
        with self.assertRaises(SystemExit) as caught:
            self.run_main('--token', 'ghp_made_up', table=table)
        self.assertEqual(caught.exception.code,
                         'Error: GitHub API request failed: 401 Client Error: Unauthorized '
                         '(GitHub says: Bad credentials)')
        self.assertEqual(self.stdout, '')

    def test_a_token_is_required(self):
        with mock.patch.dict(os.environ):
            os.environ.pop('GITHUB_TOKEN', None)
            with self.assertRaises(SystemExit) as caught:
                self.run_main(table=API_TABLE)
        self.assertIn('a GitHub token is required', str(caught.exception.code))


if __name__ == '__main__':
    unittest.main()
