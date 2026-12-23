"""
Token Check (calling user only).

Shows what the GitHub API token in use can do, without ever printing the
token itself:

  - whose it is, and what kind of token it is (judged by its prefix);
  - when it expires, and the scopes of a classic or OAuth token. GitHub
    does not report the permissions of a fine-grained token, so for one of
    those the checks below are the only evidence;
  - how much of each API budget is left and when it refills. The REST,
    search and GraphQL APIs each have their own, and the search budget is
    only 30 requests a minute;
  - whether the requests the other utilities here depend on succeed.

Run it when another utility fails or shows less than expected. Each check
makes one real request, so the two search checks spend two of that minute's
search requests. Asking for the budgets costs nothing.

A check that succeeds says the request works, not that it sees everything:
a token limited to some repositories searches and lists only those. The
event feed and private repository checks say what was visible.

Exits with status 1 if a check fails.

The API token comes from --token or, failing that, the GITHUB_TOKEN
environment variable; one or the other is required.
"""

import argparse
import contextlib
import math
import sys
import textwrap
from datetime import UTC, datetime, timedelta

import requests

from github_api import (
    API_BASE,
    PER_PAGE,
    add_token_argument,
    call_api,
    clean_exit,
    graphql,
    print_table,
    session_from_args,
    tolerant_stdout,
)

EXPIRY_HEADER = 'GitHub-Authentication-Token-Expiration'
SCOPES_HEADER = 'X-OAuth-Scopes'
EXPIRES_SOON = timedelta(days=7)
WIDTH = 80  # a long list of scopes is wrapped to this
BUDGETS = ('core', 'search', 'graphql')  # the ones the utilities here draw on, always shown

# Longest prefix first: every fine-grained token also starts with "github_".
TOKEN_KINDS = (
    ('github_pat_', 'a fine-grained personal access token'),
    ('ghp_', 'a classic personal access token'),
    ('gho_', 'an OAuth token (the GitHub CLI signs in with one)'),
    ('ghu_', 'a GitHub App user token'),
    ('ghs_', 'a GitHub App installation token'),
    ('ghr_', 'a GitHub App refresh token'),
)


def _now():
    return datetime.now(UTC)


def token_kind(token):
    """What kind of token this is, judged by its prefix alone."""
    for prefix, kind in TOKEN_KINDS:
        if token.startswith(prefix):
            return kind
    return 'a token without a prefix this program knows'


def parse_expiry(value):
    """When GitHub's expiry header ('2027-03-01 05:00:00 UTC') says, or None if unreadable."""
    text = value.strip()
    if text.endswith(' UTC'):
        text = text.removesuffix(' UTC') + ' +0000'
    with contextlib.suppress(ValueError):
        return datetime.strptime(text, '%Y-%m-%d %H:%M:%S %z')
    return None


def describe_expiry(value, now):
    """The token's expiry date and how far off it is, from the header's value (or None)."""
    if not value:
        return 'no expiry date is set'
    expires = parse_expiry(value)
    if expires is None:
        return value.strip()  # in a form this program doesn't know: GitHub's own words
    day = f'{expires.astimezone(UTC):%Y-%m-%d}'
    left = expires - now
    if left <= timedelta(0):
        return f'{day} (expired)'
    if left < timedelta(days=1):
        how_long = 'in under a day'
    else:
        how_long = f"in {left.days} day{'' if left.days == 1 else 's'}"
    return f"{day} ({how_long}{', soon' if left <= EXPIRES_SOON else ''})"


def describe_scopes(headers):
    """The scopes GitHub says the token has, from the headers of any API response."""
    if SCOPES_HEADER not in headers:
        return 'not reported (GitHub lists them for classic and OAuth tokens only)'
    scopes = [scope.strip() for scope in headers[SCOPES_HEADER].split(',') if scope.strip()]
    return ', '.join(scopes) if scopes else 'none (public information only)'


def describe_wait(seconds):
    """How long until a budget refills: 'in 40 s', 'in 12 min', 'in 3 h'."""
    if seconds <= 0:
        return 'now'
    if seconds < 60:
        return f'in {math.ceil(seconds)} s'
    if seconds < 3600:
        return f'in {math.ceil(seconds / 60)} min'
    return f'in {math.ceil(seconds / 3600)} h'


# --- Checks: each makes the kind of request a utility depends on ------------------

def _found(session, kind, login):
    data = call_api(session, f'{API_BASE}/search/{kind}',
                    params={'q': f'author:{login}', 'per_page': 1}).json()
    return f"{data.get('total_count', 0):,} of yours found"


def check_issue_search(session, login):
    return _found(session, 'issues', login)


def check_commit_search(session, login):
    return _found(session, 'commits', login)


def check_graphql(session, login):
    answered_as = (graphql(session, 'query { viewer { login } }').get('viewer') or {}).get('login')
    return 'answers' if answered_as == login else f'answers, but as {answered_as}'


def check_event_feed(session, login):
    events = call_api(session, f'{API_BASE}/users/{login}/events',
                      params={'per_page': PER_PAGE}).json()
    private = sum(1 for event in events if event.get('public') is False)
    if not events:
        return 'no recent events'
    if private:
        return f'{len(events)} recent events, {private} of them private'
    return (f"{len(events)} recent events, none private (there may be none, or the token "
            f"can't see them)")


def check_private_repos(session, login):
    repos = call_api(session, f'{API_BASE}/user/repos',
                     params={'visibility': 'private', 'per_page': 1}).json()
    return 'visible' if repos else "none visible (you may have none, or the token can't see them)"


# (what is checked, the utilities that need it, the check)
CHECKS = (
    ('Issue and pull request search', 'recent_repos, activity_report', check_issue_search),
    ('Commit search', 'recent_repos, activity_report', check_commit_search),
    ('GraphQL API', 'review_queue, activity_report', check_graphql),
    ('Event feed', 'recent_repos, activity_report', check_event_feed),
    ('Private repositories', 'all of them', check_private_repos),
)


def run_checks(session, login):
    """(what was checked, the utilities that need it, the result, whether it passed), each."""
    results = []
    for label, needed_by, check in CHECKS:
        try:
            results.append((label, needed_by, f'ok: {check(session, login)}', True))
        except requests.RequestException as exc:
            results.append((label, needed_by, f'FAILED: {exc}', False))
    return results


# --- Budgets ----------------------------------------------------------------------

def budget_rows(resources, now):
    """A row per API budget: the ones the utilities draw on, then any other in use."""
    names = [name for name in BUDGETS if name in resources]
    names += sorted(name for name, budget in resources.items()
                    if name not in BUDGETS and budget.get('used'))
    rows = []
    for name in names:
        budget = resources[name]
        rows.append((name, f"{budget['used']:,}", f"{budget['limit']:,}",
                     f"{budget['remaining']:,}",
                     describe_wait(budget['reset'] - now.timestamp())))
    return rows


# --- Report -----------------------------------------------------------------------

def print_report(who, kind, headers, results, resources, now):
    print(f'Token of {who}: {kind}')
    print(f'  Expires: {describe_expiry(headers.get(EXPIRY_HEADER), now)}')
    print(textwrap.fill(describe_scopes(headers), width=WIDTH, initial_indent='  Scopes:  ',
                        subsequent_indent=' ' * 11, break_long_words=False,
                        break_on_hyphens=False))
    print()
    print_table(('API BUDGET', 'USED', 'LIMIT', 'LEFT', 'REFILLS'),
                budget_rows(resources, now), right=(1, 2, 3))
    print()
    print_table(('CHECK', 'NEEDED BY', 'RESULT'),
                [(label, needed_by, result) for label, needed_by, result, _ in results])


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    add_token_argument(parser)
    args = parser.parse_args()

    session = session_from_args(args)
    tolerant_stdout()
    kind = token_kind(args.token.strip())
    with clean_exit():
        response = call_api(session, f'{API_BASE}/user')
        user = response.json()
        login = user['login']
        results = run_checks(session, login)
        # Last, so that the budgets shown are what is left after the checks.
        resources = call_api(session, f'{API_BASE}/rate_limit').json().get('resources') or {}

    name = user.get('name')
    who = f'{name} ({login})' if name and name != login else login
    print_report(who, kind, response.headers, results, resources, _now())
    failed = sum(1 for *_, passed in results if not passed)
    if failed:
        sys.exit(f"{failed} check{'' if failed == 1 else 's'} failed.")


if __name__ == '__main__':
    main()
