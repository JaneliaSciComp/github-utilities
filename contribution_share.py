"""
Contribution Share.

Shows what share of each repository's commits and changed lines one person
accounts for, from GitHub's contributor statistics (one request per
repository).

Reports on the owner of the API token unless --user names someone else, and
on each repository's whole history unless --weeks limits it to recent weeks.

Two shares are shown, because either one alone can mislead:

  - COMMITS: the person's commits out of everyone's. This rewards many small
    commits, and a squash merge turns a whole pull request into one commit.
  - LINES: additions plus deletions, the person's out of everyone's. Lock
    files, generated code and bulk reformatting can dominate it. GitHub
    reports no line counts for repositories with 10,000 or more commits, so
    for those it is shown as n/a.

What GitHub's statistics count shapes both numbers:

  - Merge commits and empty commits are left out.
  - Only the default branch appears to be covered. GitHub's documentation
    doesn't say, but the counts match it.
  - Only commits GitHub can tie to an account are counted. A commit made
    under an email address that no account has claimed counts for no one,
    and is missing from TOTAL too.
  - Only a repository's most active contributors are listed: 100 of them, or
    500 if it has 10,000 or more commits. A repository whose list is full is
    marked with a *. It probably has more contributors, and then TOTAL
    leaves them out and the true share is lower than the one shown. Someone
    who isn't on a full list is shown as "not listed", since their commits
    can't be counted.
  - Every account credited on a commit is given the whole commit, co-authors
    included. A coding assistant named in a commit's Co-authored-by line
    therefore appears as a contributor in its own right, holding a second
    copy of every commit it helped with, which would shrink everyone else's
    share. So accounts GitHub marks as bots, and known coding-assistant
    accounts, are left out of the totals, as is any account named with
    --exclude. They are listed under the report; --keep-all counts the bots
    and assistants instead. A commit co-authored by two people still counts
    once for each.
  - A week runs from Sunday to Saturday, and a commit belongs to the week of
    the date it carries, in the time zone it was made in. --weeks N covers
    this week so far and the N-1 weeks before it.

The API token comes from --token or, failing that, the GITHUB_TOKEN
environment variable; one or the other is required.
"""

import argparse
import re
import sys
import textwrap
import time
from collections import Counter
from datetime import UTC, date, datetime, timedelta

import requests

from github_api import (
    API_BASE,
    add_token_argument,
    call_api,
    clean_exit,
    get_authenticated_user,
    session_from_args,
    status_code,
    warn,
)

STATS_ATTEMPTS = 6   # requests to make while GitHub is still computing a repo's statistics
STATS_WAIT = 2       # seconds before the second request; doubles each time (about a minute in all)
MAX_WEEKS = 5200     # upper bound for --weeks; keeps the window start a valid date
REPO_PATTERN = re.compile(r'[\w.-]+/[\w.-]+')
# Letters, digits and hyphens, plus the underscore that sets off the enterprise
# shortcode in a managed user's login (mona-cat_octo) and the suffix of an app's.
LOGIN_PATTERN = re.compile(r'[A-Za-z0-9_-]+(\[bot\])?')

# The statistics list only a repository's most active contributors: 100 of
# them, or 500 once it has 10,000 commits (the size at which GitHub also stops
# counting lines). GitHub documents neither limit. A large repository's list
# often stops one or two short of 500, hence the margin.
CONTRIBUTOR_CAP = 100
LARGE_REPO_CONTRIBUTOR_CAP = 490

# Coding assistants that GitHub credits as contributors through Co-authored-by
# lines. They have ordinary user accounts, so unlike bots they can't be told
# apart by account type. Lowercase.
ASSISTANT_ACCOUNTS = frozenset({
    'claude',
    'codex',
    'cursoragent',
    'kiro-agent',
    'openhands-agent',
})

# The report's columns after the repository: heading, and narrowest width.
COLUMNS = (('COMMITS', 9), ('TOTAL', 9), ('SHARE', 8), ('LINES', 13), ('TOTAL', 13), ('SHARE', 8))
NOTE_WIDTH = 80      # the notes under the table wrap at its width, or here if it is narrower
NBSP = '\xa0'        # a space at which a note is not wrapped; printed as an ordinary one


def fetch_contributor_stats(session, repo):
    """GitHub's weekly statistics for each contributor to `repo`, or None if they aren't ready.

    GitHub computes these on demand. A request for a repository whose
    statistics aren't cached is answered 202 and starts the job, so this asks
    again, waiting longer each time, before giving up with None.
    """
    url = f'{API_BASE}/repos/{repo}/stats/contributors'
    for attempt in range(STATS_ATTEMPTS):
        response = call_api(session, url)
        if response.status_code == 204:
            return []  # an empty repository
        entries = response.json() if response.status_code == 200 else None
        if isinstance(entries, list):
            return entries
        if response.status_code != 202:
            raise requests.RequestException(
                f'GitHub answered {response.status_code} without any statistics')
        if attempt == 0:
            print(f"  GitHub is computing the statistics for {repo}; this can take a minute.",
                  file=sys.stderr)
        if attempt < STATS_ATTEMPTS - 1:
            time.sleep(STATS_WAIT * 2 ** attempt)
    return None


def window_start(weeks, today=None):
    """The timestamp GitHub gives the first week of a window of `weeks` weeks ending this week.

    GitHub names a week by the UTC midnight that begins its Sunday, but files
    each commit under the date it carries in its own time zone. So "this
    week" is the one holding today's date here, not the current moment in
    UTC: on a Saturday evening in New York the week isn't over yet.
    """
    today = today or date.today()
    sunday = today - timedelta(days=(today.weekday() + 1) % 7)
    first = sunday - timedelta(weeks=weeks - 1)
    return int(datetime(first.year, first.month, first.day, tzinfo=UTC).timestamp())


def _login(entry):
    """The login of the account a statistics entry is for, or '' if it names none."""
    return (entry.get('author') or {}).get('login') or ''


def _is_bot(author):
    return author.get('type') == 'Bot' or author.get('login', '').endswith('[bot]')


def summarize(entries, login, since=None, exclude=frozenset(), keep_bots=False):
    """Tally `login`'s commits and changed lines in `entries` against everyone's.

    `since` is a Unix timestamp: only weeks starting on or after it count.
    Accounts whose lowercase login is in `exclude`, and bots unless
    `keep_bots` is set, are left out of the totals - except `login` itself,
    which always counts. `left_out` maps each account left out to its commits.

    `lines_withheld` reports whether GitHub declined to count lines for this
    repository at all (it returns zeros at 10,000 or more commits), as
    opposed to there genuinely being none in the window.

    `capped` reports whether the list is as long as GitHub lets one get. It
    then probably stops short of all the contributors, so the totals are too
    low; and if `listed` is false as well - `login` is not in `entries` -
    there is no telling how many commits are theirs.
    """
    login = login.lower()
    summary = {'commits': 0, 'total_commits': 0, 'lines': 0, 'total_lines': 0,
               'left_out': {}, 'listed': False}
    any_commits = any_lines = False
    for entry in entries:
        any_commits = any_commits or any(week['c'] for week in entry['weeks'])
        any_lines = any_lines or any(week['a'] or week['d'] for week in entry['weeks'])
        weeks = [week for week in entry['weeks'] if since is None or week['w'] >= since]
        commits = sum(week['c'] for week in weeks)
        lines = sum(week['a'] + week['d'] for week in weeks)
        # GitHub sends the odd entry with no author; its documentation doesn't
        # say who that stands for. Such commits count toward the totals.
        author = entry.get('author') or {}
        name = author.get('login', '')
        is_target = name.lower() == login
        summary['listed'] = summary['listed'] or is_target
        left_out = name.lower() in exclude or (_is_bot(author) and not keep_bots)
        if left_out and not is_target:
            if commits:
                summary['left_out'][name] = commits
            continue
        summary['total_commits'] += commits
        summary['total_lines'] += lines
        if is_target:
            summary['commits'] += commits
            summary['lines'] += lines
    summary['lines_withheld'] = any_commits and not any_lines
    cap = LARGE_REPO_CONTRIBUTOR_CAP if summary['lines_withheld'] else CONTRIBUTOR_CAP
    summary['capped'] = len(entries) >= cap
    return summary


def get_user(session, login):
    """(login, display name) of `login`, as GitHub spells it; exits if there is no such user."""
    try:
        data = call_api(session, f'{API_BASE}/users/{login}').json()
    except requests.HTTPError as exc:
        if status_code(exc) == 404:
            sys.exit(f"Error: there is no GitHub user named '{login}'.")
        raise
    return data['login'], data.get('name') or data['login']


def _share(part, whole):
    return f'{100 * part / whole:.1f}%' if whole else 'n/a'


def _figures(part, whole, known):
    """The cells for a count, the total it is part of, and its share of that total."""
    if not known:
        return ['not listed', f'{whole:,}', 'n/a']
    return [f'{part:,}', f'{whole:,}', _share(part, whole)]


def _cells(repo, summary):
    """A report row: the repository, then the three figures for commits and for lines."""
    # Someone missing from a complete list has no commits; from a capped one, who knows.
    known = summary['listed'] or not summary['capped']
    cells = [f'{repo} *' if summary['capped'] else repo]
    cells += _figures(summary['commits'], summary['total_commits'], known)
    if summary['lines_withheld']:
        cells += ['n/a'] * 3
    else:
        cells += _figures(summary['lines'], summary['total_lines'], known)
    return cells


def print_report(rows, who, weeks):
    """Print one line per (repo, summary) in `rows`, then notes on what the figures leave out."""
    period = 'all time' if weeks is None else f'the last {weeks} week(s)'
    print(f"Share of contributions by {who}, {period}:\n")
    table = [_cells(repo, summary) for repo, summary in rows]
    name_width = max(len('REPOSITORY'), *(len(cells[0]) for cells in table)) + 2
    # Each column is as wide as its longest figure needs, so that none runs into the next.
    widths = [max(narrowest, *(len(cells[column]) + 2 for cells in table))
              for column, (_, narrowest) in enumerate(COLUMNS, start=1)]
    header = 'REPOSITORY'.ljust(name_width) + ''.join(
        f'{heading:>{width}}' for (heading, _), width in zip(COLUMNS, widths, strict=True))
    print(header)
    print('-' * len(header))
    for cells in table:
        print(cells[0].ljust(name_width) + ''.join(
            f'{cell:>{width}}' for cell, width in zip(cells[1:], widths, strict=True)))

    summaries = [summary for _, summary in rows]
    left_out = Counter()
    for summary in summaries:
        left_out.update(summary['left_out'])
    notes = []
    if any(summary['capped'] for summary in summaries):
        notes.append("* As many contributors as GitHub will list (the 100 most active, or 500 "
                     "for a repository with 10,000 or more commits), so there are probably "
                     "more. TOTAL leaves those out, and the true share is then lower than shown.")
    if any(summary['capped'] and not summary['listed'] for summary in summaries):
        notes.append('"not listed": not one of the listed contributors, so their commits '
                     "(few, if any) can't be counted.")
    if left_out:
        # The no-break spaces keep an account and its count together when the note wraps.
        accounts = [f"{name}{NBSP}({count:,}{NBSP}commit{'' if count == 1 else 's'})"
                    for name, count in left_out.most_common()]
        notes.append(f"Left out of the totals: {', '.join(accounts)}.")
    if any(summary['lines_withheld'] for summary in summaries):
        notes.append("n/a under LINES: GitHub reported no changed lines at all, which is what "
                     "it does for a repository with 10,000 or more commits.")
    if notes:
        print()
    for note in notes:  # wrapped to the table's width, later lines indented, logins kept whole
        wrapped = textwrap.fill(note, width=max(len(header), NOTE_WIDTH), subsequent_indent='  ',
                                break_long_words=False, break_on_hyphens=False)
        print(wrapped.replace(NBSP, ' '))


def _repositories(names):
    """`names` without any trailing .git, each repository once however capitalized, in order."""
    unique = {}
    for name in names:
        repo = name.removesuffix('.git')
        unique.setdefault(repo.lower(), repo)
    return list(unique.values())


def _logins(values):
    """The lowercase logins in a repeatable option's values, each of which may hold several."""
    names = (name.strip().removeprefix('@') for value in values for name in value.split(','))
    return {name.lower() for name in names if name}


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('repos', nargs='+', metavar='owner/name',
                        help='Repository to report on; several may be given')
    parser.add_argument('--user', metavar='LOGIN',
                        help='GitHub login to report on (default: the token owner)')
    parser.add_argument('--weeks', type=int, metavar='N',
                        help='Count only this week and the N-1 before it (default: all time)')
    parser.add_argument('--exclude', action='append', default=[], metavar='LOGIN',
                        help='Also leave this account out of the totals; may be repeated, '
                             'or given several logins separated by commas')
    parser.add_argument('--keep-all', action='store_true',
                        help='Count bots and coding assistants too (an account named with '
                             '--exclude is still left out)')
    add_token_argument(parser)
    args = parser.parse_intermixed_args()  # so that options may come between repositories

    session = session_from_args(args)
    repos = _repositories(args.repos)
    for repo in repos:
        if not REPO_PATTERN.fullmatch(repo):
            sys.exit(f"Error: '{repo}' is not a repository in owner/name form.")
    user = None if args.user is None else args.user.removeprefix('@')
    if user is not None and not LOGIN_PATTERN.fullmatch(user):
        sys.exit(f"Error: '{args.user}' is not a GitHub login.")
    if args.weeks is not None and not 1 <= args.weeks <= MAX_WEEKS:
        sys.exit(f'Error: --weeks must be between 1 and {MAX_WEEKS}.')

    since = None if args.weeks is None else window_start(args.weeks)
    named = _logins(args.exclude)
    exclude = named if args.keep_all else named | ASSISTANT_ACCOUNTS
    rows = []
    listed = set()
    with clean_exit():
        if user is None:
            login, who = get_authenticated_user(session)
        else:
            login, who = get_user(session, user)
        for repo in repos:
            try:
                entries = fetch_contributor_stats(session, repo)
            except requests.RequestException as exc:
                if status_code(exc) == 404:
                    warn(f"skipping {repo}: no such repository, or this token can't see it.")
                else:
                    warn(f"skipping {repo} ({exc})")
                continue
            if entries is None:
                warn(f"GitHub is still computing statistics for {repo}; try again in a minute.")
                continue
            listed.update(_login(entry).lower() for entry in entries)
            rows.append((repo, summarize(entries, login, since, exclude, args.keep_all)))

    if not rows:
        sys.exit('Error: no statistics could be retrieved.')
    for name in sorted(named - listed):  # most likely a misspelled login
        warn(f"--exclude {name} changed nothing: GitHub lists no contributor by that name.")
    print_report(rows, who, args.weeks)


if __name__ == '__main__':
    main()
