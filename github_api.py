"""Shared GitHub API plumbing for the utilities in this repository.

Each utility is its own program. What they all need - an authenticated
session, retries, rate-limit handling, pagination, GraphQL queries, and a
clean exit when a request fails - lives here, so a fix only has to be made
once.
"""

import contextlib
import os
import sys
import time

import requests

REQUEST_TIMEOUT = 30   # seconds, per HTTP request
MAX_RETRIES = 3        # attempts per request (rate limits, server errors, network failures)
RETRY_BACKOFF = 2      # seconds before the first retry of a failed request; doubles each retry
SECONDARY_LIMIT_WAIT = 60  # seconds to wait when GitHub rate limits without saying how long
PER_PAGE = 100
API_BASE = 'https://api.github.com'
GRAPHQL_URL = f'{API_BASE}/graphql'
SEARCH_LIMIT = 1000    # the most results GitHub returns for one search, however many match
API_VERSION = '2026-03-10'  # pinned so a new default version can't change responses unnoticed

# Failures of the connection rather than of the request itself, so worth another attempt.
TRANSIENT_ERRORS = (
    requests.ConnectionError,
    requests.Timeout,
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.ContentDecodingError,
)


def warn(message):
    print(f"  Warning: {message}", file=sys.stderr)


def github_message(response):
    """What an error response from GitHub says went wrong, or '' if it doesn't say."""
    try:
        body = response.json()
    except ValueError:
        return ''
    if not isinstance(body, dict):
        return ''
    parts = [body.get('message')]
    parts += [error.get('message') for error in body.get('errors') or []
              if isinstance(error, dict)]
    return ' '.join(str(part) for part in parts if part)


def _mentions_rate_limit(response):
    """Whether an error response's message blames a rate limit."""
    return 'rate limit' in github_message(response).lower()


def rate_limit_wait(response):
    """Seconds to wait for a rate-limited response, or None if not rate limited.

    Follows GitHub's guidance, in order: honor Retry-After; else, if the
    budget is exhausted, wait for its reset; else, for a secondary rate limit
    that names no wait, wait at least a minute. A 403 that isn't about rate
    limits (no access to a repo, say) is not a rate limit and gets None.
    """
    if response.status_code not in (403, 429):
        return None
    with contextlib.suppress(TypeError, ValueError):
        return float(response.headers.get('Retry-After'))
    if response.headers.get('X-RateLimit-Remaining') == '0':
        with contextlib.suppress(TypeError, ValueError):
            return max(float(response.headers.get('X-RateLimit-Reset')) - time.time(), 0) + 1
    if response.status_code == 429 or _mentions_rate_limit(response):
        return SECONDARY_LIMIT_WAIT
    return None


def call_api(session, url, params=None, *, json=None):
    """GET `url`, retrying on rate limits, server errors, and network failures.

    Given `json`, POSTs it to `url` instead. That is how a GraphQL query is
    sent, and a query is as safe to repeat as a GET.

    Network failures and server errors back off before each retry (doubling
    from `RETRY_BACKOFF`), so the attempts aren't all spent inside one brief
    outage; rate limits wait for as long as GitHub says to. A request that
    could never be sent (a malformed URL, say) is not retried.

    Returns the response for any success status, not only 200: some endpoints
    answer 202 or 204, and it is the caller's job to know what those mean.

    Raises on final failure: the underlying `requests.RequestException` if
    the connection itself failed, otherwise a `requests.HTTPError` that
    quotes GitHub's own explanation of the error status when it gave one.
    """
    response = None
    for attempt in range(MAX_RETRIES):
        last_attempt = attempt == MAX_RETRIES - 1
        backoff = RETRY_BACKOFF * 2 ** attempt
        try:
            if json is None:
                response = session.get(url, params=params, timeout=REQUEST_TIMEOUT)
            else:
                response = session.post(url, json=json, timeout=REQUEST_TIMEOUT)
        except TRANSIENT_ERRORS as exc:
            if last_attempt:
                raise
            print(f"  Network error ({exc}); retrying in {backoff}s", file=sys.stderr)
            time.sleep(backoff)
            continue
        if response.status_code == 200:
            return response
        if last_attempt:
            break
        if response.status_code >= 500:
            print(f"  Server error {response.status_code}; retrying in {backoff}s",
                  file=sys.stderr)
            time.sleep(backoff)
            continue
        wait = rate_limit_wait(response)
        if wait is None:
            break
        print(f"  Rate limited; waiting {wait:.0f}s before retry", file=sys.stderr)
        time.sleep(wait)
    try:
        response.raise_for_status()
    except requests.HTTPError as exc:
        # The status line alone ("401 Client Error: Unauthorized") rarely says
        # what to do about it; GitHub's message ("Bad credentials") usually does.
        said = github_message(response)
        if not said or said.lower() in str(exc).lower():
            raise
        raise requests.HTTPError(f'{exc} (GitHub says: {said})', response=response) from None
    return response


def status_code(exc):
    """The HTTP status behind a `requests` exception, or None if it never got a response."""
    response = getattr(exc, 'response', None)
    return response.status_code if response is not None else None


def paginate(session, url, params=None):
    """Yield every item of a page-numbered list endpoint, fetching pages lazily.

    Lazy so that a caller recording items as it iterates keeps everything
    from the pages that succeeded if a later page raises.
    """
    page = 1
    while True:
        items = call_api(session, url,
                         params={**(params or {}), 'per_page': PER_PAGE, 'page': page}).json()
        yield from items
        if len(items) < PER_PAGE:
            return
        page += 1


def graphql(session, query, variables=None):
    """Run a GraphQL `query` and return its data.

    GitHub answers a query it could run only in part with the data it has
    and the errors that kept back the rest (a result in an organization
    whose single sign-on the token isn't authorized for, say). Those are
    warned about and the data returned. A query it could not run at all
    raises a `requests.RequestException`, as a failed REST request does.
    """
    body = call_api(session, GRAPHQL_URL,
                    json={'query': query, 'variables': variables or {}}).json()
    if not isinstance(body, dict):
        body = {}
    said = list(dict.fromkeys(str(error.get('message') or error)
                              for error in body.get('errors') or [] if isinstance(error, dict)))
    data = body.get('data')
    if not isinstance(data, dict) or all(value is None for value in data.values()):
        raise requests.RequestException(
            'GitHub could not run the query' + (f" ({'; '.join(said)})" if said else ''))
    for message in said:
        warn(f'GitHub returned only part of the results ({message})')
    return data


_SEARCH = """
query($q: String!, $after: String) {
  search(query: $q, type: ISSUE, first: %d, after: $after) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes { %s }
  }
}
"""


def search_issues(session, query, fields, noun):
    """Yield the issues and pull requests matching a search `query`, in the order it asks for.

    `fields` is the GraphQL selection made on each result (`... on Issue {}`
    and/or `... on PullRequest {}`); `noun` names the results in a warning.
    GraphQL rather than the REST search because one request can then carry
    everything about each result (its reviews, its checks) that REST would
    need several more requests per result to collect.

    A result the token may not read comes back empty and is skipped.
    """
    after = None
    while True:
        found = graphql(session, _SEARCH % (PER_PAGE, fields), {'q': query, 'after': after})
        found = found['search']
        yield from (node for node in found['nodes'] if node)
        if not found['pageInfo']['hasNextPage']:
            break
        after = found['pageInfo']['endCursor']
    if found['issueCount'] > SEARCH_LIMIT:
        warn(f"search matched {found['issueCount']} {noun}; GitHub returns only the first "
             f"{SEARCH_LIMIT}.")


def one_line(text):
    """Someone else's text (a title, say) made safe to print: one line, no control characters."""
    return ' '.join(''.join(ch if ch.isprintable() else ' ' for ch in str(text or '')).split())


def print_table(headings, rows, right=(), indent=''):
    """Print rows under headings, each column as wide as its content.

    Columns are two spaces apart; those whose index is in `right` are
    right-aligned (numbers), and every line starts with `indent`.
    """
    widths = [max(len(str(cell)) for cell in column) for column in zip(headings, *rows)]
    for row in (headings, *rows):
        cells = [str(cell).rjust(width) if index in right else str(cell).ljust(width)
                 for index, (cell, width) in enumerate(zip(row, widths))]
        print(indent + '  '.join(cells).rstrip())


def tolerant_stdout():
    """Have print() replace a character the output's encoding lacks, where it would raise.

    Titles are other people's text and can hold any character, and output
    sent to a file or a pipe is not UTF-8 everywhere (on Windows before
    Python 3.15, it is the system's legacy encoding).
    """
    with contextlib.suppress(AttributeError, ValueError):
        sys.stdout.reconfigure(errors='replace')


class _TokenAuth(requests.auth.AuthBase):
    """Puts the token on each request a session sends."""

    def __init__(self, token):
        self._token = token

    def __call__(self, request):
        request.headers['Authorization'] = f'Bearer {self._token}'
        return request


class _Session(requests.Session):
    """A session that keeps sending its own token, whatever ~/.netrc holds.

    Left alone, requests swaps a session's Authorization header for the login
    and password of a ~/.netrc entry for the host, without a word: the token
    given to the program is then never used. Sending the token through `auth`
    (see `make_session`) stops that for a request. This stops it for a
    redirect, where requests would consult ~/.netrc once more.
    """

    def rebuild_auth(self, prepared_request, response):
        headers = prepared_request.headers
        if 'Authorization' in headers and self.should_strip_auth(response.request.url,
                                                                 prepared_request.url):
            del headers['Authorization']  # redirected to another host, which must not see it


def make_session(token):
    """A session that sends `token`, which must be free of whitespace, on every request."""
    session = _Session()
    session.auth = _TokenAuth(token)
    session.headers.update({
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': API_VERSION,
    })
    return session


def get_authenticated_user(session):
    """(login, display name) of the token owner; the display name falls back to the login."""
    data = call_api(session, f'{API_BASE}/user').json()
    return data['login'], data.get('name') or data['login']


def add_token_argument(parser):
    parser.add_argument('--token', default=os.environ.get('GITHUB_TOKEN'),
                        help='GitHub API token (default: the GITHUB_TOKEN env var, which '
                             'unlike this option keeps the token out of the process list)')


def session_from_args(args):
    """An authenticated session for the parsed arguments' token; exits if it can't be one."""
    token = (args.token or '').strip()  # a token read from a file tends to end in a line break
    if not token:
        sys.exit('Error: a GitHub token is required (--token or GITHUB_TOKEN env var).')
    if not (token.isascii() and token.isprintable()) or ' ' in token:
        # Sent anyway, it would fail with an error that quotes the token on the terminal.
        sys.exit("Error: the GitHub token contains a space, a line break or another character "
                 "that can't be part of a token. Check how it was copied.")
    return make_session(token)


@contextlib.contextmanager
def clean_exit():
    """Turn a failed API request, or Ctrl-C, into a one-line message and an exit status."""
    try:
        yield
    except requests.RequestException as exc:
        sys.exit(f"Error: GitHub API request failed: {exc}")
    except KeyboardInterrupt:
        print('\nInterrupted.', file=sys.stderr)
        sys.exit(130)
