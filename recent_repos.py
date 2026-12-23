"""
Recent Repository Activity (calling user only).

Shows the GitHub repositories the owner of the API token has been active in
over the last N days, measured by one of two metrics (--metric): commits, or
PRs opened. There is no way to report on anyone else; the user is always
whoever the token belongs to.

For commits (the default), combines three sources, because each one alone
misses something:

  - Commit search (author:<login>), which covers commits that landed on a
    repo's default branch, even when someone else did the actual push/merge.
    (Commit search only indexes each repo's default branch, so a commit
    pushed solely to a feature branch is invisible to it.)
  - The user's push events, which covers direct pushes to *any* branch,
    including feature branches that never made it to the default branch.
    GitHub's event feed holds at most 300 events from the past 30 days, and
    can run up to six hours behind, so a push made moments ago may not be
    in it yet. With a fine-grained token, private activity is in the feed
    only if the token has the "Events" user permission (read).
  - The commits on the user's own PR branches, which catches pushes that
    fall outside the event feed's limits (and PRs from forks).

For PRs opened, a single search (is:pr author:<login> created:>=...) covers
everything: unlike commits, a PR is a first-class searchable object
regardless of which branch it's against, so there's no default-branch/
feature-branch gap to close with a second source. "Opened" (rather than
"updated" or "merged") is used to mirror what the commits metric measures:
a one-time creation event tied to the author's own action, not a mutable
timestamp other people's later comments can bump, and not restricted to
already-merged work.

Results are deduplicated by commit SHA or PR number within each repo. The
same work can still be counted twice in two cases: a commit pushed to a fork
and also included in a PR against the upstream repo is counted once under
each repo, and a PR that is squash- or rebase-merged leaves rewritten copies
of its commits on the default branch, which are counted alongside the
originals.

Only commits that GitHub attributes to the token owner are counted, so
commits authored under an email address that isn't linked to their GitHub
account are not.

The API token comes from --token or, failing that, the GITHUB_TOKEN
environment variable; one or the other is required.
"""

import argparse
import sys
import time
from datetime import UTC, datetime, timedelta

import requests

from github_api import (
    API_BASE,
    PER_PAGE,
    add_token_argument,
    call_api,
    clean_exit,
    get_authenticated_user,
    paginate,
    session_from_args,
    status_code,
    warn,
)

TS_FMT = '%Y-%m-%dT%H:%M:%SZ'  # GitHub API timestamp format (UTC)
MAX_DAYS = 36500       # upper bound for --days; keeps the window start a valid date
EARLIEST = datetime(1970, 1, 1, tzinfo=UTC)   # GitHub's search rejects any earlier date
MAX_SEARCH_PAGES = 10  # search API caps results at 1000 (10 pages of 100)
MAX_EVENT_PAGES = 3    # events API caps at 300 events (3 pages of 100)
EVENT_FEED_DAYS = 30   # events API only returns events from the past 30 days
EVENT_ORDER_SLACK = timedelta(days=2)  # feed events aren't in strict time order; allow this much
MAX_PR_COMMITS = 250   # the PR commits endpoint lists at most 250 commits per PR
SEARCH_PACING = 2.1    # seconds between Search API calls, to stay under its 30/min limit

METRIC_LABELS = {
    'commits': ('COMMITS', 'LAST COMMIT', 'commits'),
    'prs': ('PRS', 'LAST PR OPENED', 'PRs'),
}


_last_search_call = [0.0]


def _pace_search():
    """Block until at least `SEARCH_PACING` seconds have passed since the last Search API call.

    The Search API has its own 30-requests/minute budget, separate from (and
    far stricter than) the 5000/hour core budget.
    """
    wait = _last_search_call[0] + SEARCH_PACING - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last_search_call[0] = time.monotonic()


def _search(session, kind, query, sort, noun):
    """Yield every result of a Search API query, most recent first by `sort`.

    `kind` is the search endpoint ('commits' or 'issues'); `noun` names the
    results in warnings. Warns when the results are known to be partial:
    either GitHub flagged them incomplete (its query timed out), or there
    are more matches than the 1000 the Search API will ever return.
    """
    total_count = 0
    incomplete = False
    for page in range(1, MAX_SEARCH_PAGES + 1):
        _pace_search()
        data = call_api(session, f'{API_BASE}/search/{kind}',
                        params={'q': query, 'sort': sort, 'order': 'desc',
                                'per_page': PER_PAGE, 'page': page}).json()
        total_count = data.get('total_count', 0)
        incomplete = incomplete or data.get('incomplete_results', False)
        items = data.get('items', [])
        yield from items
        if not items or page * PER_PAGE >= total_count:
            break
    if incomplete:
        warn(f"GitHub returned incomplete search results for {noun} (its query timed out); "
             f"some may be missing. Running again usually fixes this.")
    if total_count > MAX_SEARCH_PAGES * PER_PAGE:
        warn(f"search matched {total_count} {noun}; only the most recent "
             f"{MAX_SEARCH_PAGES * PER_PAGE} were retrieved.")


def _parse_git_date(iso_ts):
    """Parse a git/GitHub timestamp, e.g. '2026-09-14T16:06:25.000-04:00' or '...Z'."""
    return datetime.fromisoformat(iso_ts)


def _touch_repo(repos, full_name):
    """A mutable per-repo entry, created on first touch.

    `items` maps an activity item's id (a commit sha, or a PR number) to when
    it happened - generic across metrics so `print_report` doesn't need to
    know which metric produced the data. `private` stays None until some
    source determines the repo's visibility.
    """
    return repos.setdefault(full_name, {'full_name': full_name, 'private': None, 'items': {}})


def _repo_of(search_item):
    """The 'owner/name' of the repo an issue/PR search result belongs to."""
    return search_item['repository_url'].removeprefix(f'{API_BASE}/repos/')


def _repo_private_flag(session, full_name, known_private):
    """Whether `full_name` is private, or None if that can't be determined.

    PR search results (unlike commit search results) don't embed the repo's
    visibility, so this costs one extra call per distinct repo, cached in
    `known_private`. A failed lookup is cached too (as None): one unreachable
    repo then costs a single call and a single warning, rather than aborting
    an otherwise-complete report or repeating for each of that repo's PRs.
    """
    if full_name not in known_private:
        try:
            repo = call_api(session, f'{API_BASE}/repos/{full_name}').json()
            known_private[full_name] = repo['private']
        except requests.RequestException as exc:
            warn(f"could not determine whether {full_name} is private ({exc})")
            known_private[full_name] = None
    return known_private[full_name]


def _note_visibility(session, entry, known_private):
    """Look up `entry`'s visibility, unless an earlier source already determined it."""
    if entry['private'] is None:
        entry['private'] = _repo_private_flag(session, entry['full_name'], known_private)


def add_commits_via_search(session, username, since_iso, repos):
    """Add `username`'s default-branch commits on/after `since_iso`, via commit search."""
    query = f'author:{username} committer-date:>={since_iso}'
    for item in _search(session, 'commits', query, 'committer-date', 'commits'):
        repo_info = item['repository']
        entry = _touch_repo(repos, repo_info['full_name'])
        entry['private'] = repo_info.get('private', False)
        entry['items'][item['sha']] = _parse_git_date(item['commit']['committer']['date'])


def _event_feed(session, username):
    """Every event in `username`'s activity feed: at most 300, from the past 30 days."""
    events = []
    for page in range(1, MAX_EVENT_PAGES + 1):
        batch = call_api(session, f'{API_BASE}/users/{username}/events',
                         params={'per_page': PER_PAGE, 'page': page}).json()
        events.extend(batch)
        if len(batch) < PER_PAGE:
            break
    return events


def find_pushed_branches(session, username, since_iso):
    """(full_name, branch, is_public) for every branch `username` pushed to since `since_iso`.

    Deduplicated: a branch pushed to repeatedly in the window yields one entry,
    not one per push. Because the caller is the token owner, the feed includes
    their private activity too.

    The whole feed is read and then filtered by date, rather than stopping at
    the first event older than the window: the feed is not in strict time
    order (events have been seen a day and a half out of place), so stopping
    early can skip in-window pushes that are listed after an older event.
    """
    events = _event_feed(session, username)
    targets = {}
    for event in events:
        if event['type'] != 'PushEvent' or event['created_at'] < since_iso:
            continue
        ref = event['payload'].get('ref') or ''
        if ref.startswith('refs/heads/'):
            branch = ref.removeprefix('refs/heads/')
            targets[(event['repo']['name'], branch)] = event.get('public', True)
    if len(events) >= MAX_EVENT_PAGES * PER_PAGE:
        # A full feed may have dropped events from the start of the window.
        # It is only known to reach back far enough if its oldest event
        # predates the window by more than the feed's ordering slack.
        oldest = min(_parse_git_date(event['created_at']) for event in events)
        if oldest > _parse_git_date(since_iso) - EVENT_ORDER_SLACK:
            warn(f"your event feed is full ({MAX_EVENT_PAGES * PER_PAGE} events) and may "
                 f"not reach the start of the window; older pushes may have been missed.")
    return [(full_name, branch, is_public) for (full_name, branch), is_public in targets.items()]


def add_commits_via_pushes(session, username, since_iso, repos):
    """Add `username`'s commits on branches they pushed to since `since_iso`."""
    for full_name, branch, is_public in find_pushed_branches(session, username, since_iso):
        entry = _touch_repo(repos, full_name)
        if entry['private'] is None:
            entry['private'] = not is_public  # an event is public exactly when its repo is
        params = {'sha': branch, 'author': username, 'since': since_iso}
        try:
            for commit in paginate(session, f'{API_BASE}/repos/{full_name}/commits', params):
                date = _parse_git_date(commit['commit']['committer']['date'])
                entry['items'][commit['sha']] = date
        except requests.RequestException as exc:
            # A 404 just means the branch (or repo) no longer exists, e.g. it
            # was deleted after its PR merged - nothing worth reporting.
            if status_code(exc) != 404:
                warn(f"skipping {full_name}@{branch} ({exc})")


def add_commits_via_prs(session, username, since_iso, repos):
    """Add `username`'s commits found on the branches of PRs they authored.

    A PR's commit list is available regardless of which branch it's on or
    whether it comes from a fork, so this closes the gap left by commit
    search (default branch only) and by push events (limited to the feed's
    most recent 300 events and 30 days). PRs are matched by `updated` rather
    than `created` since new commits can be pushed to an older PR.
    """
    since_dt = _parse_git_date(since_iso)
    known_private = {}
    query = f'is:pr author:{username} updated:>={since_iso}'
    for item in _search(session, 'issues', query, 'updated', 'recently updated PRs'):
        full_name = _repo_of(item)
        pr_label = f"{full_name}#{item['number']}"
        url = f"{API_BASE}/repos/{full_name}/pulls/{item['number']}/commits"
        listed = 0
        try:
            for commit in paginate(session, url):
                listed += 1
                author = commit.get('author')
                if not author or author['login'] != username:
                    continue
                date = _parse_git_date(commit['commit']['committer']['date'])
                if date < since_dt:
                    continue
                entry = _touch_repo(repos, full_name)
                _note_visibility(session, entry, known_private)
                entry['items'][commit['sha']] = date
        except requests.RequestException as exc:
            warn(f"skipping {'the rest of ' if listed else ''}{pr_label} ({exc})")
            continue
        if listed >= MAX_PR_COMMITS:
            warn(f"{pr_label} has {MAX_PR_COMMITS} or more commits; GitHub lists only the "
                 f"first {MAX_PR_COMMITS} for a PR, so its later commits may be missing.")


def add_prs_via_search(session, username, since_iso, repos):
    """Add PRs `username` opened on/after `since_iso`."""
    known_private = {}
    query = f'is:pr author:{username} created:>={since_iso}'
    for item in _search(session, 'issues', query, 'created', 'PRs'):
        entry = _touch_repo(repos, _repo_of(item))
        _note_visibility(session, entry, known_private)
        entry['items'][item['number']] = _parse_git_date(item['created_at'])


def _to_local(dt):
    """Format an aware datetime in the local timezone."""
    return dt.astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')


def _visibility_suffix(private):
    if private is None:
        return ' (visibility unknown)'
    return ' (private)' if private else ''


def print_report(repos, who, days, metric_label, last_label, metric_noun):
    finalized = [r for r in repos.values() if r['items']]
    if not finalized:
        print(f"No {metric_noun} by {who} in the last {days} day(s).")
        return
    for r in finalized:
        r['count'] = len(r['items'])
        r['last_activity'] = max(r['items'].values())
        r['repo_label'] = r['full_name'] + _visibility_suffix(r['private'])
    ranked = sorted(finalized, key=lambda r: r['last_activity'], reverse=True)
    name_width = max(len('REPOSITORY'), *(len(r['repo_label']) for r in ranked)) + 2
    print(f"Repos with {metric_noun} by {who} in the last {days} day(s):\n")
    print(f"{'REPOSITORY'.ljust(name_width)}{metric_label:>8}  {last_label}")
    print('-' * (name_width + 30))
    for r in ranked:
        print(f"{r['repo_label'].ljust(name_width)}{r['count']:>8}  "
              f"{_to_local(r['last_activity'])}")


def window_start(now, days):
    """When a window of `days` days ending at `now` starts.

    Never before 1970: GitHub's search turns down an earlier date, and
    GitHub holds nothing that old to miss.
    """
    return max(now - timedelta(days=days), EARLIEST)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--days', type=int, default=5,
                        help='Size of the activity window in days (default: 5)')
    add_token_argument(parser)
    parser.add_argument('--metric', choices=['commits', 'prs'], default='commits',
                        help="Activity metric to report on: 'commits' or PRs opened "
                             "('prs') (default: commits)")
    args = parser.parse_args()

    session = session_from_args(args)
    if not 1 <= args.days <= MAX_DAYS:
        sys.exit(f'Error: --days must be between 1 and {MAX_DAYS}.')

    since_iso = window_start(datetime.now(UTC), args.days).strftime(TS_FMT)
    repos = {}
    with clean_exit():
        username, display_name = get_authenticated_user(session)
        if args.metric == 'commits':
            if args.days > EVENT_FEED_DAYS:
                warn(f"GitHub's event feed only goes back {EVENT_FEED_DAYS} days; commits "
                     f"older than that are found only if they reached a default branch or "
                     f"are on one of your PRs.")
            add_commits_via_search(session, username, since_iso, repos)
            add_commits_via_pushes(session, username, since_iso, repos)
            add_commits_via_prs(session, username, since_iso, repos)
        else:
            add_prs_via_search(session, username, since_iso, repos)

    metric_label, last_label, metric_noun = METRIC_LABELS[args.metric]
    print_report(repos, display_name, args.days, metric_label, last_label, metric_noun)


if __name__ == '__main__':
    main()
