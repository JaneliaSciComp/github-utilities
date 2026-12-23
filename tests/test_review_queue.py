"""Tests for review_queue.py, run against a fake GitHub API (no network, no token).

    pixi run test
"""

import contextlib
import io
import re
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from fakes import ApiTestCase, FakeResponse, FakeSession, ok, routes, searches

import review_queue as rq

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


# --- Fake API data -------------------------------------------------------------

def ago(**delta):
    return (NOW - timedelta(**delta)).strftime('%Y-%m-%dT%H:%M:%SZ')


def issue(repo, number, title='An issue', opened=None, updated=None, author='someone'):
    opened = opened or ago(days=3)
    return {'__typename': 'Issue', 'number': number, 'title': title,
            'url': f'https://github.com/{repo}/issues/{number}',
            'createdAt': opened, 'updatedAt': updated or opened,
            'repository': {'nameWithOwner': repo},
            'author': {'login': author} if author else None}


def pull(repo, number, title='A change', opened=None, updated=None, author='me', draft=False,
         mergeable='MERGEABLE', decision=None, opinions=(), requests=0, checks=None):
    opened = opened or ago(days=3)
    return {'__typename': 'PullRequest', 'number': number, 'title': title,
            'url': f'https://github.com/{repo}/pull/{number}',
            'createdAt': opened, 'updatedAt': updated or opened,
            'repository': {'nameWithOwner': repo},
            'author': {'login': author} if author else None,
            'isDraft': draft, 'mergeable': mergeable, 'reviewDecision': decision,
            'reviewRequests': {'totalCount': requests},
            'latestOpinionatedReviews': {'nodes': [{'state': state} for state in opinions]},
            'commits': {'nodes': [
                {'commit': {'statusCheckRollup': {'state': checks} if checks else None}}]}}


THEIRS = pull('org/tool', 7, 'Speed up the parser', author='colleague', opened=ago(days=20),
              updated=ago(hours=5))
THEIRS_ASSIGNED_TOO = pull('org/tool', 9, 'Fix the build', author='colleague')
BUG = issue('org/tool', 3, 'Crash on empty input', opened=ago(days=400), updated=ago(days=90))
MINE_READY = pull('me/solo', 12, 'Add an option', opened=ago(days=10), updated=ago(days=2),
                  decision='APPROVED', opinions=['APPROVED'], checks='SUCCESS')
MINE_STUCK = pull('org/tool', 5, 'Rework the cache', opened=ago(days=45), requests=1,
                  mergeable='CONFLICTING', checks='FAILURE')

SEARCHES = {
    'review-requested:me': [THEIRS, THEIRS_ASSIGNED_TOO],
    'author:me': [MINE_STUCK, MINE_READY],
    'assignee:me': [BUG, MINE_STUCK, THEIRS_ASSIGNED_TOO],
}
API_TABLE = {'/user': ok({'login': 'me', 'name': 'Me Myself'}), '/graphql': searches(SEARCHES)}


def cells(line):
    """A table line's cells: columns are two or more spaces apart, words within one a single."""
    return re.split(r'\s{2,}', line.strip())


# --- The pieces ----------------------------------------------------------------

class AgeTests(unittest.TestCase):
    def test_the_largest_unit_that_fits(self):
        for delta, said in (({'seconds': 0}, '<1h'), ({'minutes': 59}, '<1h'),
                            ({'hours': 1}, '1h'), ({'hours': 23, 'minutes': 59}, '23h'),
                            ({'days': 1}, '1d'), ({'days': 13}, '13d'),
                            ({'days': 14}, '2w'), ({'days': 59}, '8w'),
                            ({'days': 60}, '2mo'), ({'days': 729}, '24mo'),
                            ({'days': 730}, '2y'), ({'days': 3000}, '8y')):
            self.assertEqual(rq.age(NOW - timedelta(**delta), NOW), said, delta)

    def test_a_time_slightly_in_the_future_is_just_now(self):
        self.assertEqual(rq.age(NOW + timedelta(seconds=30), NOW), '<1h')   # clocks differ


class ReviewStateTests(unittest.TestCase):
    def test_a_draft_is_a_draft_whatever_else_is_true(self):
        self.assertEqual(rq.review_state(pull('a/b', 1, draft=True, decision='APPROVED')), 'draft')

    def test_githubs_verdict_is_used_when_it_gives_one(self):
        for decision, said in (('APPROVED', 'approved'),
                               ('CHANGES_REQUESTED', 'changes requested'),
                               ('REVIEW_REQUIRED', 'review pending')):
            self.assertEqual(rq.review_state(pull('a/b', 1, decision=decision)), said)
        # One approval where the branch requires two is still pending, and an approval
        # that satisfies the branch's rules stands though someone else asked for changes.
        self.assertEqual(rq.review_state(pull('a/b', 1, decision='REVIEW_REQUIRED',
                                              opinions=['APPROVED'])), 'review pending')
        self.assertEqual(rq.review_state(pull('a/b', 1, decision='APPROVED',
                                              opinions=['CHANGES_REQUESTED'])), 'approved')

    def test_without_a_verdict_the_reviews_and_requests_decide(self):
        both = ['APPROVED', 'CHANGES_REQUESTED']
        self.assertEqual(rq.review_state(pull('a/b', 1, opinions=both)), 'changes requested')
        self.assertEqual(rq.review_state(pull('a/b', 1, opinions=['APPROVED'], requests=1)),
                         'approved')
        self.assertEqual(rq.review_state(pull('a/b', 1, requests=2)), 'review pending')
        self.assertEqual(rq.review_state(pull('a/b', 1)), 'no reviewer')

    def test_fields_github_left_out_do_not_break_it(self):
        self.assertEqual(rq.review_state({}), 'no reviewer')
        empty = {'latestOpinionatedReviews': None, 'reviewRequests': None}
        self.assertEqual(rq.review_state(empty), 'no reviewer')


class CheckStateTests(unittest.TestCase):
    def test_states(self):
        for state, said in (('SUCCESS', 'passing'), ('FAILURE', 'failing'), ('ERROR', 'failing'),
                            ('PENDING', 'running'), ('EXPECTED', 'running'), (None, 'none')):
            self.assertEqual(rq.check_state(pull('a/b', 1, checks=state)), said)

    def test_a_state_this_program_does_not_know_is_shown_as_github_names_it(self):
        self.assertEqual(rq.check_state(pull('a/b', 1, checks='STALE')), 'stale')

    def test_no_commits_or_missing_fields_mean_no_checks(self):
        for pr in ({}, {'commits': None}, {'commits': {'nodes': []}},
                   {'commits': {'nodes': [None]}}, {'commits': {'nodes': [{'commit': None}]}}):
            self.assertEqual(rq.check_state(pr), 'none')


class CollectTests(ApiTestCase):
    def collect(self, table=None):
        self.session = FakeSession(routes({'/graphql': searches(table or SEARCHES)}))
        return rq.collect(self.session, 'me')

    def test_three_searches_for_open_items_outside_archived_repositories(self):
        self.collect()
        self.assertEqual([sent['variables']['q'] for _, sent in self.session.calls],
                         ['is:open is:pr review-requested:me archived:false sort:created-asc',
                          'is:open is:pr author:me archived:false sort:created-asc',
                          'is:open assignee:me archived:false sort:created-asc'])

    def test_an_item_is_listed_once(self):
        requested, assigned, mine = self.collect()
        self.assertEqual(requested, [THEIRS, THEIRS_ASSIGNED_TOO])
        self.assertEqual(mine, [MINE_STUCK, MINE_READY])
        self.assertEqual(assigned, [BUG])       # not the two already in the other lists

    def test_nothing_anywhere(self):
        self.assertEqual(self.collect({'none': []}), ([], [], []))


class PrintReportTests(unittest.TestCase):
    def report(self, requested=(), assigned=(), mine=(), **options):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rq.print_report('Me (me)', list(requested), list(assigned), list(mine), NOW, **options)
        return out.getvalue()

    def row(self, containing, *queues, **options):
        """The cells of the report line that mentions `containing`."""
        lines = self.report(*queues, **options).splitlines()
        return cells(next(line for line in lines if containing in line))

    def test_each_table_is_indented_under_its_title(self):
        lines = self.report([THEIRS]).splitlines()
        self.assertEqual(lines[2], 'Awaiting your review (1), oldest first:')
        self.assertRegex(lines[3], r'^  OPENED  ')
        self.assertRegex(lines[4], r'^  2w  ')

    def test_empty_queues_say_so(self):
        self.assertEqual(self.report().splitlines(),
                         ['Review queue of Me (me)', '',
                          'Awaiting your review: none', '',
                          'Assigned to you: none', '',
                          'Your open pull requests: none'])

    def test_each_list_has_its_own_columns(self):
        lines = self.report([THEIRS], [BUG], [MINE_STUCK, MINE_READY]).splitlines()
        self.assertEqual(lines[2], 'Awaiting your review (1), oldest first:')
        self.assertEqual([cells(line) for line in lines[3:5]],
                         [['OPENED', 'UPDATED', 'PULL REQUEST', 'BY', 'TITLE'],
                          ['2w', '5h', 'org/tool#7', 'colleague', 'Speed up the parser']])
        self.assertEqual(lines[6], 'Assigned to you (1), oldest first:')
        self.assertEqual([cells(line) for line in lines[7:9]],
                         [['OPENED', 'UPDATED', 'KIND', 'ITEM', 'TITLE'],
                          ['13mo', '3mo', 'issue', 'org/tool#3', 'Crash on empty input']])
        self.assertEqual(lines[10], 'Your open pull requests (2), oldest first:')
        self.assertEqual([cells(line) for line in lines[11:]],
                         [['OPENED', 'UPDATED', 'PULL REQUEST', 'REVIEW', 'CHECKS', 'CONFLICTS',
                           'TITLE'],
                          ['6w', '6w', 'org/tool#5', 'review pending', 'failing', 'yes',
                           'Rework the cache'],
                          ['10d', '2d', 'me/solo#12', 'approved', 'passing', '-',
                           'Add an option']])

    def test_no_line_ends_in_spaces_and_the_report_ends_with_its_last_row(self):
        report = self.report([THEIRS], [BUG], [MINE_READY])
        self.assertFalse([line for line in report.splitlines() if line != line.rstrip()])
        self.assertTrue(report.endswith('Add an option\n'))

    def test_an_assigned_pull_request_is_called_one(self):
        self.assertEqual(self.row('org/tool#7', [], [THEIRS])[2:4], ['pull request', 'org/tool#7'])

    def test_urls_instead_of_names(self):
        report = self.report([THEIRS], [BUG], [MINE_READY], urls=True)
        for url in ('https://github.com/org/tool/pull/7', 'https://github.com/org/tool/issues/3',
                    'https://github.com/me/solo/pull/12'):
            self.assertIn(f'  {url}  ', report)
        self.assertNotIn('org/tool#7', report)

    def test_a_title_cannot_break_the_table_or_reach_the_terminal(self):
        nasty = pull('org/tool', 8, 'Fix\n  the \x1b[2Jscreen\tplease ', author='colleague')
        self.assertEqual(self.row('org/tool#8', [nasty])[-1], 'Fix the [2Jscreen please')

    def test_conflicts_not_yet_worked_out_are_a_question_mark(self):
        for mergeable, shown in (('CONFLICTING', 'yes'), ('MERGEABLE', '-'), ('UNKNOWN', '?'),
                                 (None, '?')):
            waiting = pull('me/solo', 8, mergeable=mergeable)
            self.assertEqual(self.row('me/solo#8', [], [], [waiting])[5], shown, mergeable)

    def test_a_deleted_author_is_ghost(self):
        gone = pull('org/tool', 8, author=None)
        self.assertEqual(self.row('org/tool#8', [gone])[3], 'ghost')


# --- The program ---------------------------------------------------------------

class MainTests(ApiTestCase):
    def run_main(self, *argv, **api):
        with mock.patch.object(rq, '_now', return_value=NOW):
            return super().run_main(rq.main, '--token', 't', *argv, **api)

    def test_report(self):
        lines = self.run_main(table=API_TABLE).splitlines()
        self.assertEqual(lines[0], 'Review queue of Me Myself (me)')
        self.assertEqual([line for line in lines if line.endswith(':')],
                         ['Awaiting your review (2), oldest first:',
                          'Assigned to you (1), oldest first:',
                          'Your open pull requests (2), oldest first:'])
        self.assertEqual(self.stderr, '')
        self.assertEqual(len(self.session.calls), 4)      # who am I, then three searches

    def test_urls_option(self):
        self.assertIn('https://github.com/me/solo/pull/12',
                      self.run_main('--urls', table=API_TABLE))
        self.assertNotIn('https://', self.run_main(table=API_TABLE))

    def test_the_owner_is_named_once_when_there_is_no_display_name(self):
        table = {**API_TABLE, '/user': ok({'login': 'me', 'name': None})}
        self.assertEqual(self.run_main(table=table).splitlines()[0], 'Review queue of me')

    def test_a_long_queue_is_listed_in_full(self):
        many = [issue('org/tool', n) for n in range(1, 231)]
        table = {**API_TABLE, '/graphql': searches({'assignee:me': many})}
        output = self.run_main(table=table)
        self.assertIn('Assigned to you (230), oldest first:', output)
        self.assertIn('org/tool#230', output)

    def test_results_github_could_only_partly_give_are_shown_with_a_warning(self):
        def endpoint(sent):
            answer = searches(SEARCHES)(sent).json()
            answer['errors'] = [{'message': 'Resource protected by organization SAML enforcement'}]
            return ok(answer)
        output = self.run_main(table={**API_TABLE, '/graphql': endpoint})
        self.assertIn('Your open pull requests (2)', output)
        self.assertIn('only part of the results (Resource protected by organization SAML',
                      self.stderr)

    def test_a_failed_request_is_a_clean_exit(self):
        table = {**API_TABLE, '/graphql': FakeResponse(401, {'message': 'Bad credentials'})}
        with self.assertRaises(SystemExit) as caught:
            self.run_main(table=table)
        self.assertIn('GitHub API request failed', str(caught.exception.code))
        self.assertIn('Bad credentials', str(caught.exception.code))
        self.assertEqual(self.stdout, '')


if __name__ == '__main__':
    unittest.main()
