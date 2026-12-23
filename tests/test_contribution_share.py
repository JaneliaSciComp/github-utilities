"""Tests for contribution_share.py, run against a fake GitHub API (no network, no token).

    pixi run test
"""

import contextlib
import functools
import io
import unittest
from datetime import UTC, date, datetime
from unittest import mock

import requests
from fakes import ApiTestCase, FakeResponse, FakeSession, captured_stderr, ok, routes, scripted

import contribution_share as cs

WEEK = 7 * 24 * 3600
SUNDAY = int(datetime(2026, 12, 20, tzinfo=UTC).timestamp())   # GitHub's name for the week of...
WEDNESDAY = date(2026, 12, 23)                                  # ...this Wednesday


# --- Fake API data -------------------------------------------------------------

def week(commits, additions=0, deletions=0, weeks_ago=0):
    return {'w': SUNDAY - weeks_ago * WEEK, 'c': commits, 'a': additions, 'd': deletions}


def contributor(login, *weeks, kind='User'):
    author = {'login': login, 'type': kind} if login else None
    return {'author': author, 'total': sum(w['c'] for w in weeks), 'weeks': list(weeks)}


def crowd(count, lines=10):
    """`count` further contributors with one commit each, changing `lines` lines."""
    return [contributor(f'user{number}', week(1, lines)) for number in range(count)]


def unwrapped(report):
    """`report` with each note under its table back on one line (a long one wraps, indented)."""
    return report.replace('\n  ', ' ')


ME = contributor('me', week(6, 500, 100), week(4, 300, 100, weeks_ago=3))
COLLEAGUE = contributor('colleague', week(2, 150, 50), week(8, 700, 100, weeks_ago=3))
ASSISTANT = contributor('claude', week(5, 450, 90))            # co-author on five of my commits
DEPENDABOT = contributor('dependabot[bot]', week(3, 30, 30), kind='Bot')
NO_AUTHOR = contributor(None, week(1, 10, 0, weeks_ago=3))     # GitHub sends the odd one like this


# --- Tallying -----------------------------------------------------------------

class SummarizeTests(unittest.TestCase):
    def test_share_of_commits_and_lines(self):
        summary = cs.summarize([ME, COLLEAGUE], 'me')
        self.assertEqual((summary['commits'], summary['total_commits']), (10, 20))
        self.assertEqual((summary['lines'], summary['total_lines']), (1000, 2000))
        self.assertEqual(summary['left_out'], {})
        self.assertFalse(summary['lines_withheld'])
        self.assertFalse(summary['capped'])

    def test_login_matches_whatever_its_capitalization(self):
        self.assertEqual(cs.summarize([ME, COLLEAGUE], 'Me')['commits'], 10)

    def test_someone_with_no_commits_has_none(self):
        summary = cs.summarize([ME, COLLEAGUE], 'stranger')
        self.assertEqual((summary['commits'], summary['total_commits']), (0, 20))

    def test_bots_and_excluded_accounts_are_left_out_of_the_totals(self):
        # Regression for the reason this exists: a co-author account holds a
        # second copy of the commits it helped with, deflating everyone else.
        entries = [ME, COLLEAGUE, ASSISTANT, DEPENDABOT]
        summary = cs.summarize(entries, 'me', exclude=frozenset({'claude'}))
        self.assertEqual((summary['commits'], summary['total_commits']), (10, 20))
        self.assertEqual((summary['lines'], summary['total_lines']), (1000, 2000))
        self.assertEqual(summary['left_out'], {'claude': 5, 'dependabot[bot]': 3})

    def test_a_bot_is_recognized_by_account_type_or_by_login(self):
        typed = contributor('renovate', week(2), kind='Bot')
        named = contributor('some-app[bot]', week(3), kind='User')
        self.assertEqual(cs.summarize([ME, typed, named], 'me')['left_out'],
                         {'renovate': 2, 'some-app[bot]': 3})

    def test_bots_can_be_kept(self):
        entries = [ME, COLLEAGUE, ASSISTANT, DEPENDABOT]
        summary = cs.summarize(entries, 'me', keep_bots=True)
        self.assertEqual(summary['total_commits'], 28)
        self.assertEqual(summary['left_out'], {})

    def test_an_excluded_account_stays_out_even_when_bots_are_kept(self):
        # Regression: keeping bots used to switch every exclusion off, so an
        # account the caller had named was counted after all.
        entries = [ME, COLLEAGUE, ASSISTANT, DEPENDABOT]
        summary = cs.summarize(entries, 'me', exclude=frozenset({'claude'}), keep_bots=True)
        self.assertEqual(summary['total_commits'], 23)
        self.assertEqual(summary['left_out'], {'claude': 5})

    def test_the_person_asked_about_always_counts(self):
        summary = cs.summarize([ME, ASSISTANT], 'claude', exclude=frozenset({'claude'}))
        self.assertEqual((summary['commits'], summary['total_commits']), (5, 15))
        bot_summary = cs.summarize([ME, DEPENDABOT], 'dependabot[bot]')
        self.assertEqual((bot_summary['commits'], bot_summary['total_commits']), (3, 13))

    def test_an_entry_without_an_author_counts_toward_the_total(self):
        summary = cs.summarize([ME, NO_AUTHOR], 'me')
        self.assertEqual((summary['commits'], summary['total_commits']), (10, 11))
        self.assertEqual(summary['left_out'], {})

    def test_window_counts_only_weeks_starting_on_or_after_it(self):
        summary = cs.summarize([ME, COLLEAGUE, ASSISTANT], 'me', since=SUNDAY - 2 * WEEK,
                               exclude=frozenset({'claude'}))
        self.assertEqual((summary['commits'], summary['total_commits']), (6, 8))
        self.assertEqual((summary['lines'], summary['total_lines']), (600, 800))
        self.assertEqual(summary['left_out'], {'claude': 5})
        boundary = cs.summarize([ME, COLLEAGUE], 'me', since=SUNDAY - 3 * WEEK)
        self.assertEqual(boundary['total_commits'], 20)   # the boundary week itself counts

    def test_an_account_with_nothing_in_the_window_is_not_listed_as_left_out(self):
        summary = cs.summarize([ME, ASSISTANT], 'me', since=SUNDAY + WEEK,
                               exclude=frozenset({'claude'}))
        self.assertEqual(summary['left_out'], {})

    def test_line_counts_withheld_by_github_are_told_apart_from_a_quiet_window(self):
        big = [contributor('me', week(7000)), contributor('colleague', week(5000))]
        self.assertTrue(cs.summarize(big, 'me')['lines_withheld'])
        # No activity inside the window, but the repository does have line counts.
        quiet = cs.summarize([ME, COLLEAGUE], 'me', since=SUNDAY + WEEK)
        self.assertEqual((quiet['total_commits'], quiet['total_lines']), (0, 0))
        self.assertFalse(quiet['lines_withheld'])
        self.assertFalse(cs.summarize([], 'me')['lines_withheld'])   # an empty repository

    def test_whether_the_person_is_on_the_list(self):
        self.assertTrue(cs.summarize([ME, COLLEAGUE], 'ME')['listed'])
        self.assertFalse(cs.summarize([ME, COLLEAGUE], 'stranger')['listed'])
        # On the list with nothing inside the window, or as an account otherwise left out.
        self.assertTrue(cs.summarize([ME, COLLEAGUE], 'me', since=SUNDAY + WEEK)['listed'])
        self.assertTrue(cs.summarize([ME, DEPENDABOT], 'dependabot[bot]')['listed'])

    def test_a_list_as_long_as_github_allows_is_flagged(self):
        # Regression: GitHub lists only the 100 most active contributors, and
        # the rest were silently missing from the totals.
        self.assertFalse(cs.summarize([ME, *crowd(98)], 'me')['capped'])
        self.assertTrue(cs.summarize([ME, *crowd(99)], 'me')['capped'])

    def test_a_large_repository_may_list_five_times_as_many(self):
        # No line counts means 10,000 or more commits, and up to 500 listed -
        # though in practice such a list often stops one or two short of that.
        self.assertFalse(cs.summarize(crowd(300, lines=0), 'me')['capped'])
        self.assertTrue(cs.summarize(crowd(498, lines=0), 'me')['capped'])
        self.assertTrue(cs.summarize(crowd(500, lines=0), 'me')['capped'])


class WindowStartTests(unittest.TestCase):
    def test_one_week_is_the_current_week_from_its_sunday(self):
        self.assertEqual(cs.window_start(1, today=WEDNESDAY), SUNDAY)

    def test_each_further_week_reaches_one_sunday_further_back(self):
        self.assertEqual(cs.window_start(4, today=WEDNESDAY), SUNDAY - 3 * WEEK)

    def test_a_week_runs_from_sunday_to_saturday(self):
        self.assertEqual(cs.window_start(1, today=date(2026, 12, 19)), SUNDAY - WEEK)  # Saturday
        self.assertEqual(cs.window_start(1, today=date(2026, 12, 20)), SUNDAY)         # Sunday
        self.assertEqual(cs.window_start(1, today=date(2026, 12, 26)), SUNDAY)         # Saturday
        self.assertEqual(cs.window_start(1, today=date(2026, 12, 27)), SUNDAY + WEEK)  # Sunday

    def test_today_is_the_date_here_rather_than_the_date_in_utc(self):
        # Regression: GitHub files a commit under the date in the commit's own
        # time zone. On a Saturday evening in New York it is already Sunday in
        # UTC, and the window used to skip ahead to a week with nothing in it.
        with mock.patch.object(cs, 'date') as calendar:
            calendar.today.return_value = date(2026, 12, 19)
            self.assertEqual(cs.window_start(1), SUNDAY - WEEK)

    def test_the_longest_window_allowed_still_starts_on_a_valid_date(self):
        self.assertLess(cs.window_start(cs.MAX_WEEKS, today=WEDNESDAY), 0)   # in the 1920s


# --- Fetching -----------------------------------------------------------------

class FetchContributorStatsTests(ApiTestCase):
    def fetch(self, *answers):
        self.session = FakeSession(scripted(*answers))
        with captured_stderr() as err:
            entries = cs.fetch_contributor_stats(self.session, 'a/b')
        return entries, err.getvalue()

    def test_returns_the_statistics(self):
        session = FakeSession(routes({'/repos/a/b/stats/contributors': ok([ME])}))
        with captured_stderr() as err:
            self.assertEqual(cs.fetch_contributor_stats(session, 'a/b'), [ME])
        self.assertEqual(self.slept(), [])
        self.assertEqual(err.getvalue(), '')

    def test_asks_again_while_github_is_still_computing(self):
        computing = FakeResponse(202, {})
        entries, stderr = self.fetch(computing, computing, ok([ME]))
        self.assertEqual(entries, [ME])
        self.assertEqual(self.slept(), [2, 4])
        # Said once, however long the wait: up to a minute of silence looked like a hang.
        self.assertEqual(stderr.count('GitHub is computing the statistics for a/b'), 1)

    def test_gives_up_if_the_statistics_never_arrive(self):
        entries, _ = self.fetch(*[FakeResponse(202, {})] * cs.STATS_ATTEMPTS)
        self.assertIsNone(entries)
        self.assertEqual(len(self.session.calls), cs.STATS_ATTEMPTS)
        self.assertEqual(self.slept(), [2, 4, 8, 16, 32])   # no pointless final wait

    def test_an_empty_repository_has_no_contributors(self):
        self.assertEqual(self.fetch(FakeResponse(204)), ([], ''))

    def test_an_answer_that_holds_no_statistics_is_an_error(self):
        for answer in (ok({'not': 'a list'}), FakeResponse(205)):
            with self.assertRaises(requests.RequestException) as caught:
                self.fetch(answer)
            self.assertIn('without any statistics', str(caught.exception))


# --- Report and command line --------------------------------------------------

class PrintReportTests(unittest.TestCase):
    def printed(self, rows, weeks=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cs.print_report(rows, 'Me', weeks)
        return out.getvalue()

    def report(self, rows, weeks=None):
        """The report's lines, each note counting as one line however it wrapped."""
        return unwrapped(self.printed(rows, weeks)).splitlines()

    def test_shares_and_what_was_left_out(self):
        rows = [
            ('org/shared', cs.summarize([ME, COLLEAGUE, ASSISTANT, DEPENDABOT], 'me',
                                        exclude=frozenset({'claude'}))),
            ('me/solo', cs.summarize([ME, ASSISTANT], 'me', exclude=frozenset({'claude'}))),
        ]
        lines = self.report(rows)
        self.assertEqual(lines[0], 'Share of contributions by Me, all time:')
        self.assertEqual(lines[2].split(),
                         ['REPOSITORY', 'COMMITS', 'TOTAL', 'SHARE', 'LINES', 'TOTAL', 'SHARE'])
        self.assertEqual(lines[4].split(),
                         ['org/shared', '10', '20', '50.0%', '1,000', '2,000', '50.0%'])
        self.assertEqual(lines[5].split(),
                         ['me/solo', '10', '10', '100.0%', '1,000', '1,000', '100.0%'])
        self.assertEqual(len(lines), 8)
        self.assertEqual(lines[7], 'Left out of the totals: claude (10 commits), '
                                   'dependabot[bot] (3 commits).')

    def test_a_single_commit_left_out_is_not_called_commits(self):
        lone = contributor('lone[bot]', week(1), kind='Bot')
        lines = self.report([('me/solo', cs.summarize([ME, lone], 'me'))])
        self.assertEqual(lines[-1], 'Left out of the totals: lone[bot] (1 commit).')

    def test_withheld_line_counts_and_empty_totals_read_as_not_available(self):
        big = [contributor('me', week(7000)), contributor('colleague', week(5000))]
        rows = [('org/huge', cs.summarize(big, 'me')), ('org/empty', cs.summarize([], 'me'))]
        lines = self.report(rows, weeks=3)
        self.assertEqual(lines[0], 'Share of contributions by Me, the last 3 week(s):')
        self.assertEqual(lines[4].split(),
                         ['org/huge', '7,000', '12,000', '58.3%', 'n/a', 'n/a', 'n/a'])
        self.assertEqual(lines[5].split(), ['org/empty', '0', '0', 'n/a', '0', '0', 'n/a'])
        self.assertEqual(len(lines), 8)
        self.assertIn('n/a under LINES: GitHub reported no changed lines at all', lines[7])
        self.assertIn('10,000 or more commits', lines[7])

    def test_a_full_contributor_list_is_marked_and_explained(self):
        rows = [('org/crowded', cs.summarize([ME, *crowd(99)], 'me')),
                ('me/solo', cs.summarize([ME], 'me'))]
        lines = self.report(rows)
        self.assertEqual(lines[4].split(),
                         ['org/crowded', '*', '10', '109', '9.2%', '1,000', '1,990', '50.3%'])
        self.assertEqual(lines[5].split(),
                         ['me/solo', '10', '10', '100.0%', '1,000', '1,000', '100.0%'])
        self.assertEqual(len(lines), 8)
        self.assertTrue(lines[7].startswith('* As many contributors as GitHub will list'))
        self.assertIn('the true share is then lower than shown', lines[7])

    def test_someone_missing_from_a_full_list_is_not_given_a_count(self):
        # Regression: such a person was shown with 0 commits and a 0.0% share,
        # though a contributor outside the 100 listed has some.
        rows = [('org/crowded', cs.summarize(crowd(100), 'me')),
                ('org/small', cs.summarize([COLLEAGUE], 'me'))]
        lines = self.report(rows)
        self.assertEqual(lines[4].split(), ['org/crowded', '*', 'not', 'listed', '100', 'n/a',
                                            'not', 'listed', '1,000', 'n/a'])
        # Missing from a complete list does mean no commits, and that is a count.
        self.assertEqual(lines[5].split(), ['org/small', '0', '10', '0.0%', '0', '1,000', '0.0%'])
        self.assertTrue(lines[7].startswith('* As many contributors'))
        self.assertTrue(lines[8].startswith('"not listed": not one of the listed contributors'))

    def test_missing_from_a_full_list_of_a_large_repository(self):
        lines = self.report([('org/huge', cs.summarize(crowd(500, lines=0), 'me'))])
        self.assertEqual(lines[4].split(),
                         ['org/huge', '*', 'not', 'listed', '500', 'n/a', 'n/a', 'n/a', 'n/a'])

    def test_long_notes_wrap_at_the_width_of_the_table(self):
        accounts = [contributor(f'some-app-{number}[bot]', week(3), kind='Bot')
                    for number in range(12)]
        summary = cs.summarize([*crowd(100), *accounts], 'me')
        for repo in ('org/crowded', 'an-organization/a-repository-with-quite-a-long-name-indeed'):
            lines = self.printed([(repo, summary)]).splitlines()
            width = max(len(lines[2]), cs.NOTE_WIDTH)   # a narrow table doesn't squeeze them
            notes = lines[6:]
            self.assertTrue(all(len(line) <= width for line in notes))
            self.assertGreater(max(len(line) for line in notes), width - 25)
            self.assertEqual([line[:2] for line in notes if not line.startswith('  ')],
                             ['* ', '"n', 'Le'])        # three notes, each begun flush left...
            self.assertGreater(len(notes), 3)           # ...and continued, indented
            # A login is never split between lines, hyphens and all.
            self.assertEqual(sum(line.count('some-app-') for line in notes), 12)
            self.assertEqual(sum(line.count('[bot] (3 commits)') for line in notes), 12)
        self.assertGreater(len(lines[2]), cs.NOTE_WIDTH + 30)   # the second table is a wide one

    def test_columns_line_up_whatever_the_lengths(self):
        # Regression: a name shorter than its heading pushed the headings out
        # of line, and a seven-digit count ran into the one beside it.
        millions = [contributor('me', week(1_234_567)), contributor('colleague', week(8_765_433))]
        for rows in ([('a/b', cs.summarize([ME, COLLEAGUE], 'me'))],
                     [('torvalds/linux', cs.summarize(millions, 'me'))],
                     [('org/crowded', cs.summarize(crowd(100), 'me'))]):
            header, rule, row = self.report(rows)[2:5]
            self.assertEqual(len(header), len(row))
            self.assertEqual(len(rule), len(row))
        self.assertEqual(row.split()[:4], ['org/crowded', '*', 'not', 'listed'])
        linux = self.report([('torvalds/linux', cs.summarize(millions, 'me'))])[4]
        self.assertEqual(linux.split()[:4], ['torvalds/linux', '1,234,567', '10,000,000', '12.3%'])


API_TABLE = {
    '/user': ok({'login': 'me', 'name': 'Me Myself'}),
    '/users/colleague': ok({'login': 'Colleague', 'name': None}),
    '/repos/org/shared/stats/contributors': ok([ME, COLLEAGUE, ASSISTANT, DEPENDABOT]),
    '/repos/me/solo/stats/contributors': ok([ME, ASSISTANT]),
    '/repos/org/crowded/stats/contributors': ok([ME, *crowd(99)]),
}


class MainTests(ApiTestCase):
    def run_main(self, *argv, **api):
        """What the program prints for `argv`, each note under the table on one line."""
        api.setdefault('table', API_TABLE)
        return unwrapped(super().run_main(cs.main, '--token', 't', *argv, **api))

    def rows(self, output):
        """The report's table rows: the block after the title, minus its two header lines."""
        return [line.split() for line in output.split('\n\n')[1].splitlines()[2:]]

    def test_reports_on_the_token_owner_by_default(self):
        output = self.run_main('org/shared', 'me/solo')
        self.assertIn('Share of contributions by Me Myself, all time:', output)
        self.assertEqual(self.rows(output), [
            ['org/shared', '10', '20', '50.0%', '1,000', '2,000', '50.0%'],
            ['me/solo', '10', '10', '100.0%', '1,000', '1,000', '100.0%'],
        ])
        self.assertIn('Left out of the totals: claude (10 commits), dependabot[bot] (3 commits).',
                      output)
        self.assertEqual(self.stderr, '')

    def test_user_option_reports_on_someone_else(self):
        output = self.run_main('org/shared', '--user', 'colleague')
        self.assertIn('Share of contributions by Colleague, all time:', output)
        self.assertEqual(self.rows(output),
                         [['org/shared', '10', '20', '50.0%', '1,000', '2,000', '50.0%']])
        self.assertEqual(self.session.calls_to('/user'), [])

    def test_user_option_takes_a_managed_user_login_and_an_at_sign(self):
        # Regression: an enterprise-managed login (name_shortcode) was refused
        # as "not a GitHub login" because of its underscore.
        managed_user = ok({'login': 'mona-cat_octo', 'name': 'Mona'})
        table = {**API_TABLE, '/users/mona-cat_octo': managed_user}
        for spelling in ('mona-cat_octo', '@mona-cat_octo'):
            output = self.run_main('org/shared', '--user', spelling, table=table)
            self.assertIn('Share of contributions by Mona, all time:', output)
            self.assertEqual(self.rows(output),
                             [['org/shared', '0', '20', '0.0%', '0', '2,000', '0.0%']])

    def test_unknown_user_is_a_clean_error(self):
        with self.assertRaises(SystemExit) as caught:
            self.run_main('org/shared', '--user', 'nobody')
        self.assertIn("no GitHub user named 'nobody'", str(caught.exception.code))

    def test_a_user_lookup_that_fails_otherwise_is_a_clean_error_too(self):
        table = {**API_TABLE, '/users/colleague': FakeResponse(401, {'message': 'Bad credentials'})}
        with self.assertRaises(SystemExit) as caught:
            self.run_main('org/shared', '--user', 'colleague', table=table)
        self.assertEqual(str(caught.exception.code), 'Error: GitHub API request failed: '
                         '401 Client Error: Unauthorized (GitHub says: Bad credentials)')

    def test_exclude_option_leaves_another_account_out(self):
        output = self.run_main('org/shared', '--exclude', 'Colleague')
        self.assertEqual(self.rows(output),
                         [['org/shared', '10', '10', '100.0%', '1,000', '1,000', '100.0%']])
        self.assertIn('colleague (10 commits)', output)
        self.assertEqual(self.stderr, '')

    def test_exclude_option_takes_several_logins_at_once(self):
        output = self.run_main('org/shared', '--exclude', '@Colleague, me', '--user', 'colleague')
        # The person asked about always counts, so only "me" is left out.
        self.assertEqual(self.rows(output),
                         [['org/shared', '10', '10', '100.0%', '1,000', '1,000', '100.0%']])
        self.assertIn('Left out of the totals: me (10 commits), claude (5 commits), '
                      'dependabot[bot] (3 commits).', output)

    def test_an_exclude_that_matches_no_contributor_is_pointed_out(self):
        # Regression: a misspelled login was ignored without a word.
        self.run_main('org/shared', 'me/solo', '--exclude', 'colleage,claude')
        self.assertIn('--exclude colleage changed nothing', self.stderr)
        self.assertNotIn('--exclude claude', self.stderr)

    def test_known_coding_assistants_are_left_out_without_being_named(self):
        helpers = [contributor(login, week(2, 20))
                   for login in ('Codex', 'cursoragent', 'kiro-agent', 'openhands-agent')]
        table = {**API_TABLE, '/repos/org/ai/stats/contributors': ok([ME, ASSISTANT, *helpers])}
        output = self.run_main('org/ai', table=table)
        self.assertEqual(self.rows(output),
                         [['org/ai', '10', '10', '100.0%', '1,000', '1,000', '100.0%']])
        self.assertIn('Left out of the totals: claude (5 commits), Codex (2 commits), '
                      'cursoragent (2 commits), kiro-agent (2 commits), '
                      'openhands-agent (2 commits).', output)

    def test_keep_all_option_counts_bots_and_assistants(self):
        output = self.run_main('org/shared', '--keep-all')
        self.assertEqual(self.rows(output),
                         [['org/shared', '10', '28', '35.7%', '1,000', '2,600', '38.5%']])
        self.assertNotIn('Left out', output)

    def test_keep_all_option_still_honors_an_exclude(self):
        output = self.run_main('org/shared', '--keep-all', '--exclude', 'claude')
        self.assertEqual(self.rows(output),
                         [['org/shared', '10', '23', '43.5%', '1,000', '2,060', '48.5%']])
        self.assertIn('Left out of the totals: claude (5 commits).', output)

    def test_weeks_option_limits_the_window(self):
        fixed_clock = functools.partial(cs.window_start, today=WEDNESDAY)
        with mock.patch.object(cs, 'window_start', fixed_clock):
            this_week = self.run_main('org/shared', '--weeks', '1')
            four_weeks = self.run_main('org/shared', '--weeks', '4')
        self.assertIn('the last 1 week(s)', this_week)
        self.assertEqual(self.rows(this_week),
                         [['org/shared', '6', '8', '75.0%', '600', '800', '75.0%']])
        self.assertEqual(self.rows(four_weeks),
                         [['org/shared', '10', '20', '50.0%', '1,000', '2,000', '50.0%']])

    def test_options_may_come_between_repositories(self):
        # Regression: "a/b --weeks 4 c/d" ended in "unrecognized arguments: c/d".
        output = self.run_main('org/shared', '--keep-all', 'me/solo')
        self.assertEqual([row[0] for row in self.rows(output)], ['org/shared', 'me/solo'])

    def test_a_repository_named_twice_is_reported_once(self):
        # Capitalization doesn't make it another repository, nor does a trailing .git.
        output = self.run_main('me/solo', 'me/solo', 'Me/Solo', 'me/solo.git')
        self.assertEqual([row[0] for row in self.rows(output)], ['me/solo'])
        asked_for = [url for url, _ in self.session.calls if url.endswith('/stats/contributors')]
        self.assertEqual(asked_for, [f'{cs.API_BASE}/repos/me/solo/stats/contributors'])
        self.assertEqual(self.stderr, '')

    def test_a_clone_address_ending_in_git_names_the_repository(self):
        # Regression: "owner/name.git" was reported as no such repository.
        output = self.run_main('org/shared.git')
        self.assertEqual([row[0] for row in self.rows(output)], ['org/shared'])
        self.assertEqual(self.stderr, '')

    def test_a_full_contributor_list_is_marked_in_the_report(self):
        output = self.run_main('org/crowded')
        self.assertEqual(self.rows(output), [['org/crowded', '*', '10', '109', '9.2%',
                                              '1,000', '1,990', '50.3%']])
        self.assertIn('\n\n* As many contributors as GitHub will list', output)
        self.assertNotIn('"not listed"', output)

    def test_someone_missing_from_a_full_list_is_reported_as_not_listed(self):
        output = self.run_main('org/crowded', '--user', 'colleague')
        self.assertEqual(self.rows(output), [['org/crowded', '*', 'not', 'listed', '109', 'n/a',
                                              'not', 'listed', '1,990', 'n/a']])
        self.assertIn('\n"not listed": not one of the listed contributors', output)

    def test_a_repository_that_cannot_be_read_is_skipped(self):
        output = self.run_main('org/missing', 'me/solo')
        self.assertEqual([row[0] for row in self.rows(output)], ['me/solo'])
        self.assertIn("skipping org/missing: no such repository", self.stderr)

    def test_a_repository_the_token_may_not_read_is_skipped_with_githubs_reason(self):
        denied = FakeResponse(403, {'message': 'Resource not accessible by personal access token'})
        table = {**API_TABLE, '/repos/org/locked/stats/contributors': denied}
        output = self.run_main('org/locked', 'me/solo', table=table)
        self.assertEqual([row[0] for row in self.rows(output)], ['me/solo'])
        self.assertIn('skipping org/locked (403 Client Error: Forbidden (GitHub says: '
                      'Resource not accessible by personal access token))', self.stderr)

    def test_an_answer_without_statistics_is_skipped_rather_than_shown_as_zeros(self):
        table = {**API_TABLE, '/repos/org/odd/stats/contributors': ok({'not': 'a list'})}
        output = self.run_main('org/odd', 'me/solo', table=table)
        self.assertEqual([row[0] for row in self.rows(output)], ['me/solo'])
        self.assertIn('skipping org/odd (GitHub answered 200 without any statistics)', self.stderr)

    def test_says_so_while_github_computes_the_statistics(self):
        answers = iter([FakeResponse(202, {}), FakeResponse(202, {}), ok([ME])])
        table = {**API_TABLE, '/repos/org/slow/stats/contributors': lambda params: next(answers)}
        output = self.run_main('org/slow', table=table)
        self.assertEqual([row[0] for row in self.rows(output)], ['org/slow'])
        self.assertEqual(self.stderr.count('GitHub is computing the statistics for org/slow'), 1)

    def test_statistics_still_being_computed_are_reported_as_such(self):
        table = {**API_TABLE, '/repos/org/slow/stats/contributors': FakeResponse(202, {})}
        output = self.run_main('org/slow', 'me/solo', table=table)
        self.assertEqual([row[0] for row in self.rows(output)], ['me/solo'])
        self.assertIn('still computing statistics for org/slow', self.stderr)

    def test_nothing_to_report_is_an_error(self):
        with self.assertRaises(SystemExit) as caught:
            self.run_main('org/missing')
        self.assertIn('no statistics could be retrieved', str(caught.exception.code))

    def test_bad_arguments_are_clean_errors(self):
        for argv, message in ((['not-a-repo'], 'owner/name form'),
                              (['https://github.com/a/b'], 'owner/name form'),
                              (['a/b', '--user', 'no/such'], 'not a GitHub login'),
                              (['a/b', '--user', '@'], 'not a GitHub login'),
                              (['a/b', '--weeks', '0'], '--weeks must be between 1 and')):
            with self.assertRaises(SystemExit) as caught:
                self.run_main(*argv)
            self.assertIn(message, str(caught.exception.code))


if __name__ == '__main__':
    unittest.main()
