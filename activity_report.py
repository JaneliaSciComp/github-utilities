"""
Activity Report (calling user only).

Lists what the owner of the API token did on GitHub over the last N days,
repository by repository, as text or as Markdown to paste into a status
report:

  - how many commits they made;
  - pull requests they opened, and pull requests of theirs that were merged;
  - pull requests of other people that they reviewed;
  - issues they opened, and issues of theirs that were closed.

There is no way to report on anyone else; the user is always whoever the
token belongs to.

Commits are counted exactly as recent_repos.py counts them, from the same
three sources (commit search, the branches they pushed to, and the commits
on their own pull requests), so the same limits apply: see its --help.

A pull request counts as reviewed if they submitted a review of it within
the period: an approval, a request for changes, or review comments. Their
own pull requests are left out, because answering a reviewer there is
recorded as a review too.

An issue "of theirs" is one they opened or are assigned to. GitHub's search
can't tell who closed an issue, so "Closed issue" means that it was closed
within the period, by anyone.

The API token comes from --token or, failing that, the GITHUB_TOKEN
environment variable; one or the other is required.
"""

import argparse
import json
import re
import sys
from collections import Counter
from datetime import UTC, datetime

import recent_repos
from github_api import (
    add_token_argument,
    clean_exit,
    get_authenticated_user,
    one_line,
    search_issues,
    session_from_args,
    tolerant_stdout,
    warn,
)

REPOSITORY = 'repository { nameWithOwner isPrivate }'
PR_FIELDS = (f'... on PullRequest {{ number title url state isDraft createdAt mergedAt '
             f'{REPOSITORY} }}')
ISSUE_FIELDS = (f'... on Issue {{ number title url state createdAt closedAt author {{ login }} '
                f'{REPOSITORY} }}')
# The reviews are narrowed to the token owner's own, the most recent hundred of them.
REVIEW_FIELDS = (f'... on PullRequest {{ number title url {REPOSITORY} '
                 f'reviews(author: %s, last: 100) {{ nodes {{ state submittedAt }} }} }}')

REVIEW_NOTES = {'APPROVED': 'approved', 'CHANGES_REQUESTED': 'changes requested'}
PULL_REQUEST, REVIEW, ISSUE = range(3)   # the order of a repository's lines


def _now():
    return datetime.now(UTC)


def _local_date(moment, now):
    """The date of `moment` in the computer's time zone.

    Windows can't say what the local time was before 1970, which the start
    of the longest period --days allows can be in a time zone west of UTC;
    the date is then worked out with today's offset from UTC.
    """
    try:
        local = moment.astimezone()
    except (OSError, OverflowError, ValueError):
        local = moment.astimezone(now.astimezone().tzinfo)
    return f'{local:%Y-%m-%d}'


def _within(timestamp, since):
    """Whether a GitHub timestamp (or None, for something that hasn't happened) is in the period."""
    return bool(timestamp) and datetime.fromisoformat(timestamp) >= since


def _touch(repos, node):
    """The entry for the repository a search result belongs to, created on first touch."""
    repo = node['repository']
    entry = repos.setdefault(repo['nameWithOwner'], {'private': None, 'commits': 0, 'lines': []})
    entry['private'] = repo.get('isPrivate')
    return entry


def _add_line(repos, node, kind, verb, note=''):
    _touch(repos, node)['lines'].append(
        (kind, node['number'], verb, one_line(node['title']), node['url'], note))


def add_commits(session, login, since_iso, repos):
    """Count `login`'s commits per repository, exactly as recent_repos.py does."""
    counted = {}
    recent_repos.add_commits_via_search(session, login, since_iso, counted)
    recent_repos.add_commits_via_pushes(session, login, since_iso, counted)
    recent_repos.add_commits_via_prs(session, login, since_iso, counted)
    for name, found in counted.items():
        if found['items']:
            entry = repos.setdefault(name, {'private': None, 'commits': 0, 'lines': []})
            entry['commits'] = len(found['items'])
            entry['private'] = found['private']
    return sum(entry['commits'] for entry in repos.values())


def add_pull_requests(session, login, since_iso, repos, totals):
    """Add the pull requests `login` opened in the period and those of theirs merged in it."""
    since = datetime.fromisoformat(since_iso)
    found = {}
    for when, noun in (('created', 'pull requests opened'), ('merged', 'pull requests merged')):
        query = f'is:pr author:{login} {when}:>={since_iso} sort:created-asc'
        found.update((pr['url'], pr) for pr in search_issues(session, query, PR_FIELDS, noun))
    for pr in found.values():
        opened, merged = _within(pr['createdAt'], since), _within(pr.get('mergedAt'), since)
        totals['opened'] += opened
        totals['merged'] += merged
        if opened and merged:
            _add_line(repos, pr, PULL_REQUEST, 'Opened and merged')
        elif merged:
            _add_line(repos, pr, PULL_REQUEST, 'Merged')
        elif opened:
            note = ('closed unmerged' if pr.get('state') == 'CLOSED'
                    else 'draft' if pr.get('isDraft') else '')
            _add_line(repos, pr, PULL_REQUEST, 'Opened', note)


def add_reviews(session, login, since_iso, repos, totals):
    """Add other people's pull requests that `login` reviewed in the period.

    The search finds pull requests they have ever reviewed that changed in
    the period (submitting a review is a change); the dates of their own
    reviews, which come along with each result, settle which count.
    """
    since = datetime.fromisoformat(since_iso)
    query = f'is:pr reviewed-by:{login} -author:{login} updated:>={since_iso} sort:created-asc'
    fields = REVIEW_FIELDS % json.dumps(login)
    for pr in search_issues(session, query, fields, 'pull requests reviewed'):
        states = [review.get('state') for review in (pr.get('reviews') or {}).get('nodes') or []
                  if review and _within(review.get('submittedAt'), since)]
        if not states:
            continue
        verdicts = [state for state in states if state in REVIEW_NOTES]   # the last one stands
        totals['reviewed'] += 1
        _add_line(repos, pr, REVIEW, 'Reviewed',
                  REVIEW_NOTES[verdicts[-1]] if verdicts else 'commented')


def add_issues(session, login, since_iso, repos, totals):
    """Add the issues `login` opened in the period and those of theirs closed in it."""
    since = datetime.fromisoformat(since_iso)
    found = {}
    for what, noun in ((f'author:{login} created', 'issues opened'),
                       (f'author:{login} closed', 'issues of yours closed'),
                       (f'assignee:{login} closed', 'issues assigned to you closed')):
        query = f'is:issue {what}:>={since_iso} sort:created-asc'
        found.update((issue['url'], issue)
                     for issue in search_issues(session, query, ISSUE_FIELDS, noun))
    for issue in found.values():
        opened = ((issue.get('author') or {}).get('login') == login
                  and _within(issue['createdAt'], since))
        closed = issue.get('state') == 'CLOSED' and _within(issue.get('closedAt'), since)
        totals['issues opened'] += opened
        totals['issues closed'] += closed
        if opened and closed:
            _add_line(repos, issue, ISSUE, 'Opened and closed issue')
        elif closed:
            _add_line(repos, issue, ISSUE, 'Closed issue')
        elif opened:
            _add_line(repos, issue, ISSUE, 'Opened issue')


# --- Report -----------------------------------------------------------------------

def _plural(count, noun, plural=None):
    return f"{count:,} {noun if count == 1 else plural or noun + 's'}"


def summary(repos, totals):
    """One line of totals for the whole period."""
    commits = _plural(sum(entry['commits'] for entry in repos.values()), 'commit')
    places = _plural(sum(1 for entry in repos.values() if entry['commits']),
                     'repository', 'repositories')
    return (f"{commits} in {places}; "
            f"pull requests: {totals['opened']} opened, {totals['merged']} merged, "
            f"{totals['reviewed']} reviewed; "
            f"issues: {totals['issues opened']} opened, {totals['issues closed']} closed")


def _markdown(text):
    """Text with the characters Markdown would act on escaped, so a title reads as written."""
    return re.sub(r'([\\`*_\[\]<>#|~])', r'\\\1', text)


def _ordered(repos):
    """(name, entry) by repository name, each entry's lines in order: own PRs, reviews, issues."""
    for name in sorted(repos, key=str.lower):
        entry = repos[name]
        entry['lines'].sort(key=lambda line: line[:2])
        yield name + (' (private)' if entry['private'] else ''), entry


def print_text(heading, repos, totals):
    print(f'{heading}:')
    for name, entry in _ordered(repos):
        print(f'\n{name}')
        if entry['commits']:
            print(f"  {_plural(entry['commits'], 'commit')}")
        verb_width = max((len(line[2]) for line in entry['lines']), default=0)
        number_width = max((len(str(line[1])) for line in entry['lines']), default=0) + 1
        for _, number, verb, title, _, note in entry['lines']:
            print(f"  {verb.ljust(verb_width)}  {('#' + str(number)).ljust(number_width)}  {title}"
                  + (f' ({note})' if note else ''))
    print(f'\nTotals: {summary(repos, totals)}.')


def print_markdown(heading, repos, totals):
    print(f'# {_markdown(heading)}')
    for name, entry in _ordered(repos):
        print(f'\n## {_markdown(name)}\n')
        if entry['commits']:
            print(f"- {_plural(entry['commits'], 'commit')}")
        for _, number, verb, title, url, note in entry['lines']:
            print(f'- {verb} [#{number}]({url}): {_markdown(title)}'
                  + (f' ({note})' if note else ''))
    print(f'\n**Totals:** {summary(repos, totals)}.')


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--days', type=int, default=7,
                        help='Length of the period in days, ending now (default: 7)')
    parser.add_argument('--format', choices=['text', 'markdown'], default='text',
                        help="'text' for the terminal, or 'markdown' with links, to paste into "
                             "a report (default: text)")
    add_token_argument(parser)
    args = parser.parse_args()

    session = session_from_args(args)
    if not 1 <= args.days <= recent_repos.MAX_DAYS:
        sys.exit(f'Error: --days must be between 1 and {recent_repos.MAX_DAYS}.')
    tolerant_stdout()

    now = _now()
    since = recent_repos.window_start(now, args.days)
    since_iso = since.strftime(recent_repos.TS_FMT)
    repos, totals = {}, Counter()
    with clean_exit():
        login, display_name = get_authenticated_user(session)
        if args.days > recent_repos.EVENT_FEED_DAYS:
            warn(f"GitHub's event feed only goes back {recent_repos.EVENT_FEED_DAYS} days; "
                 f"commits older than that are counted only if they reached a default branch "
                 f"or are on one of your pull requests.")
        add_commits(session, login, since_iso, repos)
        add_pull_requests(session, login, since_iso, repos, totals)
        add_reviews(session, login, since_iso, repos, totals)
        add_issues(session, login, since_iso, repos, totals)

    who = f'{display_name} ({login})' if display_name != login else login
    if not repos:
        print(f'No activity by {who} in the last {args.days} day(s).')
        return
    heading = (f'Activity of {who}, {_local_date(since, now)} to {_local_date(now, now)} '
               f'(the last {args.days} day(s))')
    (print_markdown if args.format == 'markdown' else print_text)(heading, repos, totals)


if __name__ == '__main__':
    main()
