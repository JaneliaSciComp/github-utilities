"""Tests for recent_repos.py, run against a fake GitHub API (no network, no token).

    pixi run test
"""

import contextlib
import io
import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from fakes import ApiTestCase, FakeResponse, FakeSession, captured_stderr, ok, paged, routes

import recent_repos as rr

API = rr.API_BASE
NOW = datetime.now(UTC)


def days_ago(days):
    return NOW - timedelta(days=days)


def iso(days):
    return days_ago(days).strftime(rr.TS_FMT)


SINCE = iso(5)            # start of the activity window used throughout
IN_WINDOW = iso(1)
BEFORE_WINDOW = iso(10)


# --- Fake API data -------------------------------------------------------------

def search_result(items, total_count=None, incomplete=False):
    """A Search API endpoint serving `items` according to the request's page/per_page."""
    def answer(params):
        start = (params['page'] - 1) * params['per_page']
        return ok({'total_count': len(items) if total_count is None else total_count,
                   'incomplete_results': incomplete,
                   'items': items[start:start + params['per_page']]})
    return answer


def commit(sha, login='me', date=IN_WINDOW):
    return {'sha': sha, 'author': {'login': login} if login else None,
            'commit': {'committer': {'date': date}}}


def found_commit(sha, repo, private=False, date=IN_WINDOW):
    """A commit as the commit *search* returns it (with its repository embedded)."""
    return {'sha': sha, 'repository': {'full_name': repo, 'private': private},
            'commit': {'committer': {'date': date}}}


def push_event(repo, branch, created_at=IN_WINDOW, public=True):
    return {'type': 'PushEvent', 'created_at': created_at, 'public': public,
            'repo': {'name': repo}, 'payload': {'ref': f'refs/heads/{branch}'}}


def other_event(created_at=IN_WINDOW):
    return {'type': 'WatchEvent', 'created_at': created_at, 'public': True,
            'repo': {'name': 'someone/else'}, 'payload': {}}


def pr_item(repo, number, created_at=IN_WINDOW):
    return {'repository_url': f'{API}/repos/{repo}', 'number': number, 'created_at': created_at}


def repo_entry(full_name, private=None, items=None):
    return {'full_name': full_name, 'private': private, 'items': dict(items or {})}


class RecentReposTestCase(ApiTestCase):
    """No real waiting between Search API calls either."""

    def setUp(self):
        super().setUp()
        pacing_patch = mock.patch.object(rr, 'SEARCH_PACING', 0)
        pacing_patch.start()
        self.addCleanup(pacing_patch.stop)


# --- Search -------------------------------------------------------------------

class SearchTests(RecentReposTestCase):
    def search(self, endpoint_answer):
        session = FakeSession(routes({'/search/issues': endpoint_answer}))
        with captured_stderr() as err:
            items = list(rr._search(session, 'issues', 'is:pr', 'created', 'PRs'))
        return items, session, err.getvalue()

    def test_reads_every_page(self):
        items, session, err = self.search(search_result(list(range(150))))
        self.assertEqual(items, list(range(150)))
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(session.calls[0][1]['q'], 'is:pr')
        self.assertEqual(err, '')

    def test_no_results(self):
        items, session, err = self.search(search_result([]))
        self.assertEqual((items, len(session.calls), err), ([], 1, ''))

    def test_warns_when_github_flags_results_incomplete(self):
        items, _, err = self.search(search_result([1, 2], incomplete=True))
        self.assertEqual(items, [1, 2])
        self.assertIn('incomplete search results for PRs', err)

    def test_warns_when_more_matches_than_the_api_returns(self):
        items, session, err = self.search(search_result(list(range(1000)), total_count=1500))
        self.assertEqual(len(items), 1000)
        self.assertEqual(len(session.calls), rr.MAX_SEARCH_PAGES)
        self.assertIn('matched 1500 PRs; only the most recent 1000', err)


class PaceSearchTests(RecentReposTestCase):
    def pace(self, last_call, now):
        with mock.patch.object(rr, 'SEARCH_PACING', 2.0), \
                mock.patch.object(rr, '_last_search_call', [last_call]), \
                mock.patch.object(rr.time, 'monotonic', return_value=now):
            rr._pace_search()
            return rr._last_search_call[0]

    def test_waits_out_the_rest_of_the_interval(self):
        self.assertEqual(self.pace(last_call=100.0, now=100.5), 100.5)
        self.assertEqual(self.slept(), [1.5])

    def test_no_wait_once_the_interval_has_passed(self):
        self.assertEqual(self.pace(last_call=100.0, now=102.0), 102.0)
        self.assertEqual(self.slept(), [])


# --- Commit search ------------------------------------------------------------

class AddCommitsViaSearchTests(RecentReposTestCase):
    def test_groups_commits_by_repo(self):
        repos = {}
        session = FakeSession(routes({'/search/commits': search_result([
            found_commit('a', 'me/proj'), found_commit('b', 'me/proj'),
            found_commit('a', 'me/proj'), found_commit('c', 'org/secret', private=True),
        ])}))
        rr.add_commits_via_search(session, 'me', SINCE, repos)
        self.assertEqual(set(repos['me/proj']['items']), {'a', 'b'})  # 'a' counted once
        self.assertIs(repos['me/proj']['private'], False)
        self.assertEqual(set(repos['org/secret']['items']), {'c'})
        self.assertIs(repos['org/secret']['private'], True)
        self.assertEqual(session.calls[0][1]['q'], f'author:me committer-date:>={SINCE}')


# --- Push events --------------------------------------------------------------

class FindPushedBranchesTests(RecentReposTestCase):
    def find(self, events, since=SINCE):
        session = FakeSession(routes({'/users/me/events': paged(events)}))
        with captured_stderr() as err:
            found = rr.find_pushed_branches(session, 'me', since)
        return found, session, err.getvalue()

    def test_collects_each_pushed_branch_once(self):
        tag_push = push_event('me/proj', 'x')
        tag_push['payload']['ref'] = 'refs/tags/v1'
        no_ref = push_event('me/proj', 'x')
        no_ref['payload']['ref'] = None
        events = [
            push_event('me/proj', 'feat'),
            push_event('me/proj', 'feat'),
            push_event('org/secret', 'main', public=False),
            tag_push,
            no_ref,
            other_event(),
            push_event('me/ancient', 'main', created_at=BEFORE_WINDOW),
        ]
        found, _, err = self.find(events)
        self.assertEqual(found, [('me/proj', 'feat', True), ('org/secret', 'main', False)])
        self.assertEqual(err, '')

    def test_a_push_listed_after_an_older_event_is_still_found(self):
        # Regression: the feed is not in strict time order, and reading used to
        # stop at the first page that held an event older than the window.
        events = ([other_event()] * 99 + [other_event(BEFORE_WINDOW)]
                  + [push_event('me/proj', 'feat')] + [other_event(BEFORE_WINDOW)] * 60)
        found, session, err = self.find(events)
        self.assertEqual(found, [('me/proj', 'feat', True)])
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(err, '')

    def test_feed_ending_partway_through_the_last_page_is_not_a_full_feed(self):
        # Regression: 240 in-window events fill pages 1-2 and part of page 3.
        # Nothing was missed, so there must be no "feed is full" warning.
        _, session, err = self.find([other_event()] * 240)
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(err, '')

    def test_feed_ending_exactly_on_a_page_boundary(self):
        _, session, err = self.find([other_event()] * 200)
        self.assertEqual(len(session.calls), 3)  # the third page comes back empty
        self.assertEqual(err, '')

    def test_warns_when_a_full_feed_does_not_reach_the_window_start(self):
        _, session, err = self.find([other_event()] * 300)
        self.assertEqual(len(session.calls), rr.MAX_EVENT_PAGES)
        self.assertIn('event feed is full (300 events)', err)

    def test_a_full_feed_reaching_well_past_the_window_start_is_complete(self):
        _, _, err = self.find([other_event()] * 299 + [other_event(BEFORE_WINDOW)])
        self.assertEqual(err, '')

    def test_a_full_feed_barely_reaching_the_window_start_still_warns(self):
        # Feed order is loose, so one event just before the window start does
        # not prove that everything since then is still in the feed.
        _, _, err = self.find([other_event()] * 299 + [other_event(iso(6))])
        self.assertIn('event feed is full (300 events)', err)


class AddCommitsViaPushesTests(RecentReposTestCase):
    def add(self, table, repos=None):
        repos = {} if repos is None else repos
        session = FakeSession(routes(table))
        with captured_stderr() as err:
            rr.add_commits_via_pushes(session, 'me', SINCE, repos)
        return repos, session, err.getvalue()

    def test_adds_commits_from_every_pushed_branch(self):
        branches = {'feat-1': [commit('a'), commit('b')], 'feat-2': [commit('b'), commit('c')]}
        repos, session, err = self.add({
            '/users/me/events': paged([push_event('me/proj', 'feat-1'),
                                       push_event('me/proj', 'feat-2')]),
            '/repos/me/proj/commits': lambda params: paged(branches[params['sha']])(params),
        })
        self.assertEqual(set(repos['me/proj']['items']), {'a', 'b', 'c'})  # 'b' counted once
        self.assertEqual(repos['me/proj']['items']['a'], rr._parse_git_date(IN_WINDOW))
        for params in session.calls_to('/repos/me/proj/commits'):
            self.assertEqual((params['author'], params['since']), ('me', SINCE))
        self.assertEqual(err, '')

    def test_reads_every_page_of_a_busy_branch(self):
        repos, _, _ = self.add({
            '/users/me/events': paged([push_event('me/proj', 'main')]),
            '/repos/me/proj/commits': paged([commit(f's{i}') for i in range(130)]),
        })
        self.assertEqual(len(repos['me/proj']['items']), 130)

    def test_deleted_branch_is_skipped_quietly(self):
        repos, _, err = self.add({
            '/users/me/events': paged([push_event('me/gone', 'merged'),
                                       push_event('me/proj', 'main')]),
            '/repos/me/proj/commits': paged([commit('a')]),
        })
        self.assertEqual(repos['me/gone']['items'], {})
        self.assertEqual(set(repos['me/proj']['items']), {'a'})
        self.assertEqual(err, '')

    def test_other_failures_warn_and_move_on(self):
        repos, _, err = self.add({
            '/users/me/events': paged([push_event('org/locked', 'main'),
                                       push_event('me/proj', 'main')]),
            '/repos/org/locked/commits': FakeResponse(403),
            '/repos/me/proj/commits': paged([commit('a')]),
        })
        self.assertIn('skipping org/locked@main', err)
        self.assertEqual(set(repos['me/proj']['items']), {'a'})

    def test_visibility_is_taken_from_the_event_only_when_unknown(self):
        table = {
            '/users/me/events': paged([push_event('me/hidden', 'main', public=False),
                                       push_event('me/known', 'main', public=False)]),
        }
        repos, _, _ = self.add(table, {'me/known': repo_entry('me/known', private=False)})
        self.assertIs(repos['me/hidden']['private'], True)
        self.assertIs(repos['me/known']['private'], False)


# --- PR branches --------------------------------------------------------------

class AddCommitsViaPrsTests(RecentReposTestCase):
    def add(self, table, repos=None):
        repos = {} if repos is None else repos
        session = FakeSession(routes(table))
        with captured_stderr() as err:
            rr.add_commits_via_prs(session, 'me', SINCE, repos)
        return repos, session, err.getvalue()

    def test_counts_every_commit_of_a_pr_with_more_than_one_page(self):
        # Regression: only the first 100 commits of a PR used to be read.
        repos, session, err = self.add({
            '/search/issues': search_result([pr_item('org/repo', 7)]),
            '/repos/org/repo/pulls/7/commits': paged([commit(f's{i}') for i in range(150)]),
            '/repos/org/repo': ok({'private': True}),
        })
        self.assertEqual(len(repos['org/repo']['items']), 150)
        self.assertIs(repos['org/repo']['private'], True)
        self.assertEqual(len(session.calls_to('/repos/org/repo')), 1)  # looked up once, not 150x
        self.assertEqual(session.calls_to('/search/issues')[0]['q'],
                         f'is:pr author:me updated:>={SINCE}')
        self.assertEqual(err, '')

    def test_only_the_users_own_commits_inside_the_window_count(self):
        commits = [commit('mine'), commit('theirs', login='someone'),
                   commit('unlinked', login=None), commit('old', date=BEFORE_WINDOW)]
        repos, _, _ = self.add({
            '/search/issues': search_result([pr_item('org/repo', 7)]),
            '/repos/org/repo/pulls/7/commits': paged(commits),
            '/repos/org/repo': ok({'private': False}),
        })
        self.assertEqual(set(repos['org/repo']['items']), {'mine'})

    def test_warns_when_a_pr_hits_githubs_commit_listing_cap(self):
        _, _, err = self.add({
            '/search/issues': search_result([pr_item('org/repo', 7)]),
            '/repos/org/repo/pulls/7/commits': paged([commit(f's{i}') for i in range(250)]),
            '/repos/org/repo': ok({'private': False}),
        })
        self.assertIn('org/repo#7 has 250 or more commits', err)

    def test_an_unreadable_pr_is_skipped_and_the_rest_still_count(self):
        repos, _, err = self.add({
            '/search/issues': search_result([pr_item('org/broken', 1), pr_item('org/fine', 2)]),
            '/repos/org/fine/pulls/2/commits': paged([commit('a')]),
            '/repos/org/fine': ok({'private': False}),
        })
        self.assertIn('skipping org/broken#1', err)
        self.assertNotIn('org/broken', repos)
        self.assertEqual(set(repos['org/fine']['items']), {'a'})

    def test_commits_read_before_a_mid_listing_failure_are_kept(self):
        def flaky(params):
            if params['page'] == 1:
                return ok([commit(f's{i}') for i in range(100)])
            return FakeResponse(403)
        repos, _, err = self.add({
            '/search/issues': search_result([pr_item('org/repo', 7)]),
            '/repos/org/repo/pulls/7/commits': flaky,
            '/repos/org/repo': ok({'private': False}),
        })
        self.assertEqual(len(repos['org/repo']['items']), 100)
        self.assertIn('skipping the rest of org/repo#7', err)

    def test_a_failed_visibility_lookup_does_not_abort_the_report(self):
        # Regression: a 404/403 on GET /repos/{repo} used to end the whole run.
        repos, session, err = self.add({
            '/search/issues': search_result([pr_item('org/odd', 7)]),
            '/repos/org/odd/pulls/7/commits': paged([commit('a'), commit('b')]),
        })
        self.assertEqual(set(repos['org/odd']['items']), {'a', 'b'})
        self.assertIsNone(repos['org/odd']['private'])
        self.assertEqual(len(session.calls_to('/repos/org/odd')), 1)
        self.assertEqual(err.count('could not determine whether org/odd is private'), 1)

    def test_visibility_already_known_is_not_looked_up_again(self):
        repos, session, _ = self.add({
            '/search/issues': search_result([pr_item('org/repo', 7)]),
            '/repos/org/repo/pulls/7/commits': paged([commit('a')]),
        }, {'org/repo': repo_entry('org/repo', private=True)})
        self.assertEqual(session.calls_to('/repos/org/repo'), [])
        self.assertIs(repos['org/repo']['private'], True)


# --- PRs opened ---------------------------------------------------------------

class AddPrsViaSearchTests(RecentReposTestCase):
    def add(self, table):
        repos = {}
        session = FakeSession(routes(table))
        with captured_stderr() as err:
            rr.add_prs_via_search(session, 'me', SINCE, repos)
        return repos, session, err.getvalue()

    def test_counts_prs_per_repo(self):
        repos, session, err = self.add({
            '/search/issues': search_result([pr_item('a/one', 1), pr_item('a/one', 2),
                                             pr_item('b/two', 9)]),
            '/repos/a/one': ok({'private': False}),
            '/repos/b/two': ok({'private': True}),
        })
        self.assertEqual(set(repos['a/one']['items']), {1, 2})
        self.assertEqual(set(repos['b/two']['items']), {9})
        self.assertIs(repos['a/one']['private'], False)
        self.assertIs(repos['b/two']['private'], True)
        self.assertEqual(len(session.calls_to('/repos/a/one')), 1)
        self.assertEqual(session.calls_to('/search/issues')[0]['q'],
                         f'is:pr author:me created:>={SINCE}')
        self.assertEqual(err, '')

    def test_a_failed_visibility_lookup_does_not_abort_the_report(self):
        # Regression: a 404/403 on GET /repos/{repo} used to end the whole run.
        repos, session, err = self.add({
            '/search/issues': search_result([pr_item('b/odd', 8), pr_item('b/odd', 9),
                                             pr_item('a/one', 1)]),
            '/repos/a/one': ok({'private': False}),
        })
        self.assertEqual(set(repos['b/odd']['items']), {8, 9})
        self.assertIsNone(repos['b/odd']['private'])
        self.assertEqual(set(repos['a/one']['items']), {1})
        self.assertEqual(len(session.calls_to('/repos/b/odd')), 1)  # failure is cached too
        self.assertEqual(err.count('could not determine whether b/odd is private'), 1)


# --- Report and command line --------------------------------------------------

class PrintReportTests(unittest.TestCase):
    def report(self, repos):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rr.print_report(repos, 'Me', 5, 'COMMITS', 'LAST COMMIT', 'commits')
        return out.getvalue().splitlines()

    def test_nothing_to_report(self):
        repos = {'a/empty': repo_entry('a/empty', private=False)}
        self.assertEqual(self.report(repos), ['No commits by Me in the last 5 day(s).'])

    def test_most_recently_active_repo_first(self):
        repos = {
            'a/older': repo_entry('a/older', False, {'x': days_ago(3)}),
            'a/newer': repo_entry('a/newer', True, {'y': days_ago(1), 'z': days_ago(4)}),
            'a/unknown': repo_entry('a/unknown', None, {'w': days_ago(2)}),
            'a/empty': repo_entry('a/empty', False),
        }
        lines = self.report(repos)
        self.assertEqual(lines[0], 'Repos with commits by Me in the last 5 day(s):')
        self.assertTrue(lines[2].startswith('REPOSITORY'))
        rows = [line.split() for line in lines[4:]]
        self.assertEqual([row[0] for row in rows], ['a/newer', 'a/unknown', 'a/older'])
        self.assertEqual(rows[0][1:3], ['(private)', '2'])
        self.assertEqual(rows[1][1:4], ['(visibility', 'unknown)', '1'])
        self.assertEqual(rows[2][1], '1')

    def test_columns_line_up_under_a_name_shorter_than_its_heading(self):
        # Regression: the headings were pushed out of line with the figures.
        when = days_ago(1)
        lines = self.report({'d3/d3': repo_entry('d3/d3', False, {'x': when})})
        self.assertEqual(lines[2].index('LAST COMMIT'), lines[4].index(rr._to_local(when)))
        self.assertEqual(lines[2].index('COMMITS') + len('COMMITS'), lines[4].index(' 1 ') + 2)


class MainTests(RecentReposTestCase):
    def run_main(self, *argv, **api):
        return super().run_main(rr.main, *argv, **api)

    def test_interrupt_is_a_clean_exit(self):
        def interrupted(url, params):
            raise KeyboardInterrupt
        with self.assertRaises(SystemExit) as caught:
            self.run_main('--token', 't', handler=interrupted)
        self.assertEqual(caught.exception.code, 130)
        self.assertIn('Interrupted', self.stderr)

    def test_warns_only_when_the_window_is_longer_than_the_event_feed(self):
        # Regression: a window of exactly 30 days used to trigger the warning.
        table = {
            '/user': ok({'login': 'me', 'name': 'Me'}),
            '/search/commits': search_result([]),
            '/search/issues': search_result([]),
            '/users/me/events': paged([]),
        }
        self.run_main('--token', 't', '--days', '30', table=table)
        self.assertNotIn('only goes back 30 days', self.stderr)
        self.run_main('--token', 't', '--days', '31', table=table)
        self.assertIn('only goes back 30 days', self.stderr)
        self.run_main('--token', 't', '--days', '31', '--metric', 'prs', table=table)
        self.assertNotIn('only goes back 30 days', self.stderr)

    def test_token_is_required(self):
        with mock.patch.dict(os.environ):
            os.environ.pop('GITHUB_TOKEN', None)
            with self.assertRaises(SystemExit) as caught:
                self.run_main()
        self.assertIn('token is required', str(caught.exception.code))

    def test_a_window_never_starts_before_the_dates_github_searches(self):
        now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
        self.assertEqual(rr.window_start(now, 7), datetime(2026, 12, 16, 12, 0, tzinfo=UTC))
        self.assertEqual(rr.window_start(now, 20810), datetime(1970, 1, 1, 12, 0, tzinfo=UTC))
        self.assertEqual(rr.window_start(now, 20811), rr.EARLIEST)
        self.assertEqual(rr.window_start(now, rr.MAX_DAYS), rr.EARLIEST)

    def test_the_longest_window_allowed_searches_from_1970(self):
        self.run_main('--token', 't', '--days', str(rr.MAX_DAYS), table={
            '/user': ok({'login': 'me', 'name': 'Me'}),
            '/search/commits': ok({'total_count': 0, 'items': []}),
            '/search/issues': ok({'total_count': 0, 'items': []}),
            '/users/me/events': ok([])})
        self.assertEqual(self.session.calls_to('/search/commits')[0]['q'],
                         'author:me committer-date:>=1970-01-01T00:00:00Z')

    def test_days_must_be_in_range(self):
        for days in ('0', '-3', '99999999'):
            with self.assertRaises(SystemExit) as caught:
                self.run_main('--token', 't', '--days', days)
            self.assertIn('--days must be between 1 and', str(caught.exception.code))

    def test_api_failure_is_a_clean_error(self):
        with self.assertRaises(SystemExit) as caught:
            self.run_main('--token', 't', table={'/user': FakeResponse(401)})
        self.assertIn('GitHub API request failed', str(caught.exception.code))

    def test_prs_report(self):
        output = self.run_main('--token', 't', '--metric', 'prs', table={
            '/user': ok({'login': 'me', 'name': 'Me Myself'}),
            '/search/issues': search_result([pr_item('a/one', 1), pr_item('a/one', 2)]),
            '/repos/a/one': ok({'private': True}),
        })
        self.assertIn('Repos with PRs by Me Myself in the last 5 day(s):', output)
        self.assertEqual(output.splitlines()[-1].split()[:3], ['a/one', '(private)', '2'])

    def test_commits_report_combines_all_three_sources(self):
        output = self.run_main('--token', 't', '--days', '7', table={
            '/user': ok({'login': 'me', 'name': None}),
            # 'd1' reached the default branch; 'f1' only exists on a feature branch.
            '/search/commits': search_result([found_commit('d1', 'me/proj')]),
            '/users/me/events': paged([push_event('me/proj', 'feat')]),
            '/repos/me/proj/commits': paged([commit('d1'), commit('f1')]),
            # 'f1' and 'p1' are also on a PR against the upstream repo.
            '/search/issues': search_result([pr_item('org/up', 3)]),
            '/repos/org/up/pulls/3/commits': paged([commit('f1'), commit('p1')]),
            '/repos/org/up': ok({'private': False}),
        })
        self.assertIn('Repos with commits by me in the last 7 day(s):', output)
        counts = {row[0]: row[1] for row in (line.split() for line in output.splitlines()[4:])}
        self.assertEqual(counts, {'me/proj': '2', 'org/up': '2'})


if __name__ == '__main__':
    unittest.main()
