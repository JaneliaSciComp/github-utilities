"""
Review Queue (calling user only).

Shows what on GitHub is waiting on the owner of the API token, and what
they are waiting on, in every repository the token can see:

  - open pull requests whose review is requested from them, directly or
    through a team they are on;
  - open issues and pull requests assigned to them;
  - their own open pull requests, each with where its review stands, the
    state of its checks, and whether it has merge conflicts.

Each list is oldest first, so what has waited longest is at the top. An
item appears once: a pull request of theirs is listed with their own even
if it is also assigned to them, and one awaiting their review is not
repeated under the assigned ones. Archived repositories are left out.
There is no way to report on anyone else; the user is always whoever the
token belongs to.

OPENED and UPDATED say how long ago, in the largest unit that fits: hours
(h), days (d), weeks (w), months (mo) or years (y).

REVIEW, for a pull request of theirs:

  draft               not yet marked ready for review
  approved            approved, and no reviewer is asking for changes
  changes requested   a reviewer is asking for changes
  review pending      a review is requested, or the branch requires one,
                      and it is not in yet
  no reviewer         nobody has been asked, and nobody has reviewed

CHECKS is the combined result of the checks and statuses on its last
commit: passing, failing, running, or none if there are no checks.

CONFLICTS is yes if it can't be merged until conflicts are resolved, - if
there are none, and ? if GitHub hasn't worked it out yet. GitHub works it
out when asked, so running the program again a little later settles it.

The API token comes from --token or, failing that, the GITHUB_TOKEN
environment variable; one or the other is required.
"""

import argparse
from datetime import UTC, datetime

from github_api import (
    add_token_argument,
    clean_exit,
    get_authenticated_user,
    one_line,
    print_table,
    search_issues,
    session_from_args,
    tolerant_stdout,
)

# What is asked about every search result. Only a pull request of the token
# owner's shows its review and check state, but asking for them on every pull
# request keeps this to one selection and costs nothing extra to send.
FIELDS = """
__typename
... on Issue {
  number title url createdAt updatedAt
  repository { nameWithOwner }
  author { login }
}
... on PullRequest {
  number title url createdAt updatedAt isDraft mergeable reviewDecision
  repository { nameWithOwner }
  author { login }
  reviewRequests { totalCount }
  latestOpinionatedReviews(first: 100) { nodes { state } }
  commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
}
"""

CONFLICTS = {'CONFLICTING': 'yes', 'MERGEABLE': '-'}   # anything else: not worked out yet
CHECK_STATES = {
    'SUCCESS': 'passing',
    'FAILURE': 'failing',
    'ERROR': 'failing',
    'PENDING': 'running',
    'EXPECTED': 'running',
}


def _now():
    return datetime.now(UTC)


def age(then, now):
    """How long ago `then` was, in the largest unit that fits: '<1h', '5h', '3d', '6w', '8mo'."""
    seconds = (now - then).total_seconds()   # negative if the clocks differ: also '<1h'
    days = int(seconds // 86400)
    if seconds < 3600:
        return '<1h'
    if days < 1:
        return f'{int(seconds // 3600)}h'
    if days < 14:
        return f'{days}d'
    if days < 60:
        return f'{days // 7}w'
    if days < 730:
        return f'{days // 30}mo'
    return f'{days // 365}y'


def review_state(pr):
    """Where a pull request's review stands, in the words the --help text explains.

    GitHub's own verdict (`reviewDecision`) is used when it gives one. It
    gives none for a branch that doesn't require reviews until somebody has
    reviewed, so then the reviews and review requests themselves decide.
    """
    if pr.get('isDraft'):
        return 'draft'
    decision = pr.get('reviewDecision')
    opinions = {review.get('state')
                for review in (pr.get('latestOpinionatedReviews') or {}).get('nodes') or []
                if review}
    requested = (pr.get('reviewRequests') or {}).get('totalCount') or 0
    if decision == 'CHANGES_REQUESTED' or (decision is None and 'CHANGES_REQUESTED' in opinions):
        return 'changes requested'
    if decision == 'APPROVED' or (decision is None and 'APPROVED' in opinions):
        return 'approved'
    if decision == 'REVIEW_REQUIRED' or requested:
        return 'review pending'
    return 'no reviewer'


def check_state(pr):
    """The combined state of the checks on a pull request's last commit, or 'none'."""
    commits = (pr.get('commits') or {}).get('nodes') or []
    rollup = ((commits[-1] or {}).get('commit') or {}).get('statusCheckRollup') if commits else None
    state = (rollup or {}).get('state')
    return CHECK_STATES.get(state, 'none' if state is None else state.lower())


def collect(session, login):
    """(review requests, assigned items, own pull requests) of `login`, each oldest first."""
    def search(what, noun):
        query = f'is:open {what} archived:false sort:created-asc'
        return list(search_issues(session, query, FIELDS, noun))

    requested = search(f'is:pr review-requested:{login}', 'pull requests awaiting your review')
    mine = search(f'is:pr author:{login}', 'open pull requests of yours')
    listed = {item['url'] for item in requested + mine}
    assigned = [item for item in search(f'assignee:{login}', 'items assigned to you')
                if item['url'] not in listed]
    return requested, assigned, mine


# --- Report -----------------------------------------------------------------------

def _common_cells(item, now, urls):
    """The cells every list starts with: OPENED, UPDATED and the item's name (or its URL)."""
    name = item['url'] if urls else f"{item['repository']['nameWithOwner']}#{item['number']}"
    return (age(datetime.fromisoformat(item['createdAt']), now),
            age(datetime.fromisoformat(item['updatedAt']), now),
            name)


def _author(item):
    return (item.get('author') or {}).get('login') or 'ghost'  # GitHub's name for a deleted account


def print_queue(title, headings, rows):
    print()
    if rows:
        print(f'{title} ({len(rows)}), oldest first:')
        print_table(headings, rows, indent='  ')
    else:
        print(f'{title}: none')


def print_report(who, requested, assigned, mine, now, urls=False):
    print(f'Review queue of {who}')
    print_queue('Awaiting your review', ('OPENED', 'UPDATED', 'PULL REQUEST', 'BY', 'TITLE'),
                [(*_common_cells(pr, now, urls), _author(pr), one_line(pr['title']))
                 for pr in requested])
    print_queue('Assigned to you', ('OPENED', 'UPDATED', 'KIND', 'ITEM', 'TITLE'),
                [(*_common_cells(item, now, urls)[:2],
                  'pull request' if item['__typename'] == 'PullRequest' else 'issue',
                  _common_cells(item, now, urls)[2], one_line(item['title']))
                 for item in assigned])
    print_queue('Your open pull requests',
                ('OPENED', 'UPDATED', 'PULL REQUEST', 'REVIEW', 'CHECKS', 'CONFLICTS', 'TITLE'),
                [(*_common_cells(pr, now, urls), review_state(pr), check_state(pr),
                  CONFLICTS.get(pr.get('mergeable'), '?'),
                  one_line(pr['title']))
                 for pr in mine])


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    add_token_argument(parser)
    parser.add_argument('--urls', action='store_true',
                        help='Show each item as its URL, to click or copy, instead of as '
                             'owner/repository#number')
    args = parser.parse_args()

    session = session_from_args(args)
    tolerant_stdout()
    with clean_exit():
        login, display_name = get_authenticated_user(session)
        requested, assigned, mine = collect(session, login)

    who = f'{display_name} ({login})' if display_name != login else login
    print_report(who, requested, assigned, mine, _now(), urls=args.urls)


if __name__ == '__main__':
    main()
