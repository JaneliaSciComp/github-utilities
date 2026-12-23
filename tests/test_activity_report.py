"""Tests for activity_report.py, run against a fake GitHub API (no network, no token).

    pixi run test
"""

import contextlib
import io
import unittest
from collections import Counter
from datetime import UTC, datetime, timedelta, timezone
from unittest import mock

from fakes import ApiTestCase, FakeResponse, FakeSession, ok, routes, searches

import activity_report as ar
import recent_repos

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
SINCE = NOW - timedelta(days=7)
SINCE_ISO = SINCE.strftime(recent_repos.TS_FMT)


# --- Fake API data -------------------------------------------------------------

def ago(**delta):
    return (NOW - timedelta(**delta)).strftime('%Y-%m-%dT%H:%M:%SZ')


def pull(repo, number, title, opened, merged=None, state=None, draft=False, private=False,
         reviews=()):
    return {'number': number, 'title': title, 'url': f'https://github.com/{repo}/pull/{number}',
            'state': state or ('MERGED' if merged else 'OPEN'), 'isDraft': draft,
            'createdAt': opened, 'mergedAt': merged,
            'repository': {'nameWithOwner': repo, 'isPrivate': private},
            'reviews': {'nodes': [{'state': state, 'submittedAt': when}
                                  for state, when in reviews]}}


def issue(repo, number, title, opened, closed=None, author='me', private=False):
    return {'number': number, 'title': title, 'url': f'https://github.com/{repo}/issues/{number}',
            'state': 'CLOSED' if closed else 'OPEN', 'createdAt': opened, 'closedAt': closed,
            'author': {'login': author} if author else None,
            'repository': {'nameWithOwner': repo, 'isPrivate': private}}


def commit(repo, sha, private=False):
    return {'sha': sha, 'repository': {'full_name': repo, 'private': private},
            'commit': {'committer': {'date': ago(days=1)}}}


QUICK = pull('org/tool', 12, 'Fix the parser', ago(days=3), merged=ago(days=2))
OLDER = pull('org/tool', 9, 'Rework the cache', ago(days=30), merged=ago(days=1))
WAITING = pull('org/tool', 14, 'Add an option', ago(days=1))
SKETCH = pull('me/notes', 2, 'Try something', ago(days=2), draft=True, private=True)
DROPPED = pull('org/tool', 13, 'Wrong idea', ago(days=4), state='CLOSED')
REVIEWED = pull('org/other', 40, "A colleague's change", ago(days=20),
                reviews=[('COMMENTED', ago(days=9)), ('CHANGES_REQUESTED', ago(days=5)),
                         ('APPROVED', ago(days=1))])
REPORTED = issue('org/tool', 7, 'Crash on empty input', ago(days=2))
FIXED = issue('org/tool', 6, 'Typo in the help', ago(days=5), closed=ago(days=4))
ASSIGNED = issue('org/other', 3, 'An old request', ago(days=200), closed=ago(days=1),
                 author='someone')

SEARCHES = {
    'is:pr author:me created': [DROPPED, QUICK, WAITING, SKETCH],
    'is:pr author:me merged': [OLDER, QUICK],
    'reviewed-by:me': [REVIEWED],
    'is:issue author:me created': [FIXED, REPORTED],
    'is:issue author:me closed': [FIXED],
    'is:issue assignee:me closed': [ASSIGNED, FIXED],
}
COMMITS = [commit('org/tool', 'a1'), commit('org/tool', 'a2'), commit('me/notes', 'b1', True)]
TOTALS = ('Totals: 3 commits in 2 repositories; pull requests: 4 opened, 2 merged, 1 reviewed; '
          'issues: 2 opened, 2 closed.')
API_TABLE = {
    '/user': ok({'login': 'me', 'name': 'Me Myself'}),
    '/graphql': searches(SEARCHES),
    '/search/commits': ok({'total_count': len(COMMITS), 'items': COMMITS}),
    '/search/issues': ok({'total_count': 0, 'items': []}),
    '/users/me/events': ok([]),
}


class CollectTestCase(ApiTestCase):
    """Runs one of the collecting functions against the fake search endpoint."""

    def collect(self, function, table=None):
        self.session = FakeSession(routes({'/graphql': searches(table or SEARCHES)}))
        repos, totals = {}, Counter()
        function(self.session, 'me', SINCE_ISO, repos, totals)
        self.queries = [sent['variables']['q'] for _, sent in self.session.calls]
        return repos, totals

    def lines(self, repos, name):
        """A repository's lines as (verb, number, note)."""
        return [(verb, number, note) for _, number, verb, _, _, note in repos[name]['lines']]


# --- Collecting ----------------------------------------------------------------

class PeriodTests(unittest.TestCase):
    def test_the_period_includes_its_first_second(self):
        self.assertTrue(ar._within(SINCE_ISO, SINCE))
        self.assertFalse(ar._within((SINCE - timedelta(seconds=1)).strftime(recent_repos.TS_FMT),
                                    SINCE))
        self.assertFalse(ar._within(None, SINCE))

    def test_a_date_is_given_in_the_local_time_zone(self):
        self.assertEqual(ar._local_date(NOW, NOW), f'{NOW.astimezone():%Y-%m-%d}')

    def test_a_date_the_system_cannot_place_uses_todays_offset(self):
        class BeforeTheEpoch(datetime):      # as Windows treats a moment before 1970
            def astimezone(self, tz=None):
                if tz is None:
                    raise OSError(22, 'Invalid argument')
                return super().astimezone(tz)

        class FarEast(datetime):             # "now" on a computer fourteen hours ahead of UTC
            def astimezone(self, tz=None):
                return super().astimezone(tz or timezone(timedelta(hours=14)))

        long_ago = BeforeTheEpoch(1927, 1, 18, 12, 0, tzinfo=UTC)
        now = FarEast(2026, 12, 23, 12, 0, tzinfo=UTC)
        self.assertEqual(ar._local_date(long_ago, now), '1927-01-19')

class PullRequestTests(CollectTestCase):
    def test_opened_and_merged_are_told_apart_by_their_dates(self):
        repos, totals = self.collect(ar.add_pull_requests)
        self.assertCountEqual(self.lines(repos, 'org/tool'),
                              [('Opened and merged', 12, ''), ('Merged', 9, ''),
                               ('Opened', 14, ''), ('Opened', 13, 'closed unmerged')])
        self.assertEqual(self.lines(repos, 'me/notes'), [('Opened', 2, 'draft')])
        self.assertEqual(repos['me/notes']['private'], True)
        self.assertEqual(repos['org/tool']['private'], False)
        self.assertEqual(totals, Counter(opened=4, merged=2))

    def test_two_searches_and_a_pull_request_in_both_is_counted_once(self):
        repos, _ = self.collect(ar.add_pull_requests)
        self.assertEqual(self.queries,
                         [f'is:pr author:me created:>={SINCE_ISO} sort:created-asc',
                          f'is:pr author:me merged:>={SINCE_ISO} sort:created-asc'])
        self.assertEqual(sum(len(entry['lines']) for entry in repos.values()), 5)

    def test_the_same_number_in_two_repositories_is_two_pull_requests(self):
        twins = [pull('org/tool', 1, 'One', ago(days=1)),
                 pull('org/other', 1, 'Other', ago(days=1))]
        repos, totals = self.collect(ar.add_pull_requests, {'author:me created': twins})
        self.assertEqual(self.lines(repos, 'org/tool'), [('Opened', 1, '')])
        self.assertEqual(self.lines(repos, 'org/other'), [('Opened', 1, '')])
        self.assertEqual(totals['opened'], 2)

    def test_nothing_found(self):
        self.assertEqual(self.collect(ar.add_pull_requests, {'none': []}), ({}, Counter()))


class ReviewTests(CollectTestCase):
    def reviewed(self, *reviews):
        table = {'reviewed-by:me': [pull('org/other', 40, 'A change', ago(days=20),
                                         reviews=reviews)]}
        repos, totals = self.collect(ar.add_reviews, table)
        return self.lines(repos, 'org/other') if repos else [], totals['reviewed']

    def test_the_last_verdict_within_the_period_stands(self):
        repos, totals = self.collect(ar.add_reviews)
        self.assertEqual(self.lines(repos, 'org/other'), [('Reviewed', 40, 'approved')])
        self.assertEqual(totals, Counter(reviewed=1))
        self.assertEqual(self.reviewed(('APPROVED', ago(days=3)),
                                       ('CHANGES_REQUESTED', ago(days=2))),
                         ([('Reviewed', 40, 'changes requested')], 1))
        self.assertEqual(self.reviewed(('APPROVED', ago(days=3)), ('COMMENTED', ago(days=2))),
                         ([('Reviewed', 40, 'approved')], 1))

    def test_comments_alone_are_a_review(self):
        self.assertEqual(self.reviewed(('COMMENTED', ago(days=2)), ('DISMISSED', ago(days=1))),
                         ([('Reviewed', 40, 'commented')], 1))

    def test_a_review_before_the_period_does_not_count(self):
        self.assertEqual(self.reviewed(('APPROVED', ago(days=8))), ([], 0))
        self.assertEqual(self.reviewed(('APPROVED', ago(days=8)), ('COMMENTED', ago(days=6))),
                         ([('Reviewed', 40, 'commented')], 1))

    def test_a_review_not_yet_submitted_does_not_count(self):
        self.assertEqual(self.reviewed(('PENDING', None)), ([], 0))

    def test_the_search_leaves_out_their_own_pull_requests_and_asks_for_their_reviews(self):
        self.collect(ar.add_reviews)
        self.assertEqual(
            self.queries,
            [f'is:pr reviewed-by:me -author:me updated:>={SINCE_ISO} sort:created-asc'])
        self.assertIn('reviews(author: "me", last: 100)', self.session.calls[0][1]['query'])


class IssueTests(CollectTestCase):
    def test_opened_and_closed_are_told_apart(self):
        repos, totals = self.collect(ar.add_issues)
        self.assertCountEqual(self.lines(repos, 'org/tool'),
                              [('Opened issue', 7, ''), ('Opened and closed issue', 6, '')])
        self.assertEqual(self.lines(repos, 'org/other'), [('Closed issue', 3, '')])
        self.assertEqual(totals, Counter({'issues opened': 2, 'issues closed': 2}))

    def test_three_searches(self):
        self.collect(ar.add_issues)
        self.assertEqual(self.queries,
                         [f'is:issue author:me created:>={SINCE_ISO} sort:created-asc',
                          f'is:issue author:me closed:>={SINCE_ISO} sort:created-asc',
                          f'is:issue assignee:me closed:>={SINCE_ISO} sort:created-asc'])

    def test_someone_elses_new_issue_assigned_to_them_is_not_one_they_opened(self):
        theirs = issue('org/tool', 8, 'Please look', ago(days=2), closed=ago(days=1),
                       author='someone')
        repos, totals = self.collect(ar.add_issues, {'assignee:me closed': [theirs]})
        self.assertEqual(self.lines(repos, 'org/tool'), [('Closed issue', 8, '')])
        self.assertEqual(totals['issues opened'], 0)

    def test_an_issue_closed_and_reopened_is_not_closed(self):
        for closed_at in (None, ago(days=1)):     # whether or not GitHub keeps the old date
            reopened = {**issue('org/tool', 8, 'Back again', ago(days=2)), 'closedAt': closed_at}
            repos, totals = self.collect(ar.add_issues, {'author:me created': [reopened]})
            self.assertEqual(self.lines(repos, 'org/tool'), [('Opened issue', 8, '')])
            self.assertEqual(totals['issues closed'], 0)

    def test_an_issue_by_a_deleted_account(self):
        orphan = issue('org/tool', 8, 'Old', ago(days=2), closed=ago(days=1), author=None)
        repos, _ = self.collect(ar.add_issues, {'assignee:me closed': [orphan]})
        self.assertEqual(self.lines(repos, 'org/tool'), [('Closed issue', 8, '')])


class CommitTests(ApiTestCase):
    def test_counts_come_from_the_three_sources_recent_repos_uses(self):
        def source(shas_by_repo):
            def add(session, login, since_iso, counted):
                for name, (private, shas) in shas_by_repo.items():
                    entry = counted.setdefault(name, {'private': private, 'items': {}})
                    entry['items'].update(dict.fromkeys(shas, NOW))
            return add
        repos = {}
        with mock.patch.multiple(
                recent_repos,
                add_commits_via_search=source({'org/tool': (False, ['a1', 'a2'])}),
                add_commits_via_pushes=source({'org/tool': (False, ['a2', 'a3']),
                                               'me/notes': (True, ['b1'])}),
                add_commits_via_prs=source({'org/empty': (None, [])})):
            total = ar.add_commits(mock.sentinel.session, 'me', SINCE_ISO, repos)
        self.assertEqual({name: (entry['commits'], entry['private'])
                          for name, entry in repos.items()},
                         {'org/tool': (3, False), 'me/notes': (1, True)})
        self.assertEqual(total, 4)


# --- Report --------------------------------------------------------------------

class ReportTests(CollectTestCase):
    def everything(self):
        repos, totals = {}, Counter()
        session = FakeSession(routes({'/graphql': searches(SEARCHES)}))
        for add in (ar.add_pull_requests, ar.add_reviews, ar.add_issues):
            add(session, 'me', SINCE_ISO, repos, totals)
        repos['org/tool']['commits'] = 2
        repos['me/notes']['commits'] = 1
        return repos, totals

    def printed(self, printer, repos, totals):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            printer('Activity of Me', repos, totals)
        return out.getvalue().splitlines()

    def test_text(self):
        self.assertEqual(self.printed(ar.print_text, *self.everything()), [
            'Activity of Me:',
            '',
            'me/notes (private)',
            '  1 commit',
            '  Opened  #2  Try something (draft)',
            '',
            'org/other',
            '  Reviewed      #40  A colleague\'s change (approved)',
            '  Closed issue  #3   An old request',
            '',
            'org/tool',
            '  2 commits',
            '  Merged                   #9   Rework the cache',
            '  Opened and merged        #12  Fix the parser',
            '  Opened                   #13  Wrong idea (closed unmerged)',
            '  Opened                   #14  Add an option',
            '  Opened and closed issue  #6   Typo in the help',
            '  Opened issue             #7   Crash on empty input',
            '',
            TOTALS,
        ])

    def test_markdown(self):
        self.assertEqual(self.printed(ar.print_markdown, *self.everything()), [
            '# Activity of Me',
            '',
            '## me/notes (private)',
            '',
            '- 1 commit',
            '- Opened [#2](https://github.com/me/notes/pull/2): Try something (draft)',
            '',
            '## org/other',
            '',
            ("- Reviewed [#40](https://github.com/org/other/pull/40): A colleague's change "
             "(approved)"),
            '- Closed issue [#3](https://github.com/org/other/issues/3): An old request',
            '',
            '## org/tool',
            '',
            '- 2 commits',
            '- Merged [#9](https://github.com/org/tool/pull/9): Rework the cache',
            '- Opened and merged [#12](https://github.com/org/tool/pull/12): Fix the parser',
            '- Opened [#13](https://github.com/org/tool/pull/13): Wrong idea (closed unmerged)',
            '- Opened [#14](https://github.com/org/tool/pull/14): Add an option',
            ('- Opened and closed issue [#6](https://github.com/org/tool/issues/6): '
             'Typo in the help'),
            '- Opened issue [#7](https://github.com/org/tool/issues/7): Crash on empty input',
            '',
            '**Totals:** ' + TOTALS[len('Totals: '):],
        ])

    def test_repositories_are_in_alphabetical_order_whatever_their_case(self):
        repos = {name: {'private': False, 'commits': 1, 'lines': []}
                 for name in ('zeta/z', 'Alpha/b', 'alpha/A', 'Beta/c')}
        lines = self.printed(ar.print_text, repos, Counter())
        self.assertEqual([line for line in lines[1:-1] if line and not line.startswith(' ')],
                         ['alpha/A', 'Alpha/b', 'Beta/c', 'zeta/z'])

    def test_a_repository_whose_visibility_is_unknown_is_not_called_private(self):
        repos = {'org/tool': {'private': None, 'commits': 1, 'lines': []}}
        self.assertIn('org/tool', self.printed(ar.print_text, repos, Counter()))

    def test_markdown_in_a_title_is_escaped(self):
        tricky = pull('org/tool', 5, 'Use `*args` in [x]_y <b> #1 | ~no~ \\ ok', ago(days=1))
        repos, totals = self.collect(ar.add_pull_requests, {'author:me created': [tricky]})
        line = self.printed(ar.print_markdown, repos, totals)[4]
        self.assertEqual(line, '- Opened [#5](https://github.com/org/tool/pull/5): Use '
                               r'\`\*args\` in \[x\]\_y \<b\> \#1 \| \~no\~ \\ ok')
        self.assertIn('Use `*args` in [x]_y <b> #1 | ~no~ \\ ok',
                      self.printed(ar.print_text, repos, totals)[3])

    def test_a_title_is_kept_to_one_line_without_control_characters(self):
        nasty = pull('org/tool', 5, 'Fix\n the \x1b[2Jscreen', ago(days=1))
        repos, totals = self.collect(ar.add_pull_requests, {'author:me created': [nasty]})
        self.assertEqual(self.printed(ar.print_text, repos, totals)[3],
                         '  Opened  #5  Fix the [2Jscreen')

    def test_markdown_in_a_name_is_escaped(self):
        repos = {'org/my_repo__x': {'private': False, 'commits': 1, 'lines': []}}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ar.print_markdown('Activity of A_B *C*', repos, Counter())
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[0], r'# Activity of A\_B \*C\*')
        self.assertEqual(lines[2], r'## org/my\_repo\_\_x')

    def test_nothing_counted_is_plural(self):
        self.assertEqual(ar.summary({}, Counter()),
                         '0 commits in 0 repositories; pull requests: 0 opened, 0 merged, '
                         '0 reviewed; issues: 0 opened, 0 closed')

    def test_totals_are_singular_or_plural_as_counted(self):
        one = {'a/b': {'private': False, 'commits': 1, 'lines': []}}
        self.assertTrue(ar.summary(one, Counter()).startswith('1 commit in 1 repository; '))
        many = {'a/b': {'private': False, 'commits': 1200, 'lines': []},
                'a/c': {'private': False, 'commits': 34, 'lines': []},
                'a/d': {'private': False, 'commits': 0, 'lines': []}}
        self.assertTrue(ar.summary(many, Counter()).startswith('1,234 commits in 2 repositories; '))


# --- The program ---------------------------------------------------------------

class MainTests(ApiTestCase):
    def run_main(self, *argv, **api):
        with mock.patch.object(ar, '_now', return_value=NOW):
            return super().run_main(ar.main, '--token', 't', *argv, **api)

    def heading(self, days=7):
        since = NOW - timedelta(days=days)
        return (f'Activity of Me Myself (me), {since.astimezone():%Y-%m-%d} to '
                f'{NOW.astimezone():%Y-%m-%d} (the last {days} day(s))')

    def test_text_report(self):
        lines = self.run_main(table=API_TABLE).splitlines()
        self.assertEqual(lines[0], self.heading() + ':')
        self.assertEqual([line for line in lines[1:-1] if line and not line.startswith(' ')],
                         ['me/notes (private)', 'org/other', 'org/tool'])
        self.assertIn('  2 commits', lines)
        self.assertIn('  1 commit', lines)
        self.assertEqual(lines[-1], TOTALS)
        self.assertEqual(self.stderr, '')

    def test_markdown_report(self):
        lines = self.run_main('--format', 'markdown', table=API_TABLE).splitlines()
        self.assertEqual(lines[0], '# ' + self.heading())
        self.assertIn('## org/tool', lines)
        self.assertIn('- Opened and merged [#12](https://github.com/org/tool/pull/12): '
                      'Fix the parser', lines)
        self.assertTrue(lines[-1].startswith('**Totals:** 3 commits'))

    def test_the_period_starts_days_ago_to_the_second(self):
        self.run_main('--days', '3', table=API_TABLE)
        since_iso = (NOW - timedelta(days=3)).strftime(recent_repos.TS_FMT)
        self.assertEqual(self.session.calls_to('/search/commits')[0]['q'],
                         f'author:me committer-date:>={since_iso}')
        searched = [sent['variables']['q'] for url, sent in self.session.calls
                    if url.endswith('/graphql')]
        self.assertEqual(len(searched), 6)
        self.assertTrue(all(f':>={since_iso} ' in query for query in searched), searched)

    def test_nothing_to_report(self):
        table = {**API_TABLE, '/graphql': searches({}),
                 '/search/commits': ok({'total_count': 0, 'items': []})}
        self.assertEqual(self.run_main(table=table),
                         'No activity by Me Myself (me) in the last 7 day(s).\n')

    def test_a_long_period_warns_about_the_event_feed(self):
        self.run_main('--days', '31', table=API_TABLE)
        self.assertIn("GitHub's event feed only goes back 30 days", self.stderr)
        self.run_main('--days', '30', table=API_TABLE)
        self.assertEqual(self.stderr, '')

    def test_someone_without_a_display_name_is_named_once(self):
        table = {**API_TABLE, '/user': ok({'login': 'me', 'name': None})}
        self.assertTrue(self.run_main(table=table).startswith('Activity of me, 20'))

    def test_the_longest_period_allowed(self):
        days = recent_repos.MAX_DAYS
        self.assertIn(f'(the last {days} day(s)):', self.run_main('--days', str(days),
                                                               table=API_TABLE))
        searched = [sent['variables']['q'] for url, sent in self.session.calls
                    if url.endswith('/graphql')]
        self.assertTrue(all(':>=1970-01-01T00:00:00Z ' in query for query in searched), searched)

    def test_days_must_be_in_range(self):
        for days in ('0', '-1', str(recent_repos.MAX_DAYS + 1)):
            with self.assertRaises(SystemExit) as caught:
                self.run_main('--days', days, table=API_TABLE)
            self.assertIn('--days must be between 1 and', str(caught.exception.code))
            self.assertEqual(self.session.calls, [])

    def test_a_failed_request_is_a_clean_exit(self):
        table = {**API_TABLE, '/graphql': FakeResponse(401, {'message': 'Bad credentials'})}
        with self.assertRaises(SystemExit) as caught:
            self.run_main(table=table)
        self.assertIn('GitHub API request failed', str(caught.exception.code))
        self.assertEqual(self.stdout, '')


if __name__ == '__main__':
    unittest.main()
