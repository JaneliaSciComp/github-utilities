# github-utilities [![HHMI Janelia Research Campus](https://raw.githubusercontent.com/janelia-flyem/janelia-flyem.github.com/master/images/HHMI_Janelia_Color_Alternate_180x40.png)](https://www.janelia.org)

[![CI](https://github.com/JaneliaSciComp/github-utilities/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/JaneliaSciComp/github-utilities/actions/workflows/ci.yml)
[![GitHub last commit](https://img.shields.io/github/last-commit/JaneliaSciComp/github-utilities.svg)](https://github.com/JaneliaSciComp/github-utilities)
[![License: BSD 3-Clause](https://img.shields.io/badge/license-BSD--3--Clause-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![Lint: ruff](https://img.shields.io/badge/lint-ruff-261230.svg)](https://docs.astral.sh/ruff/)
[![Powered by pixi](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/prefix-dev/pixi/main/assets/badge/v0.json)](https://pixi.sh)
[![Conventional Commits](https://img.shields.io/badge/Conventional%20Commits-1.0.0-yellow.svg)](https://www.conventionalcommits.org)

Command-line utilities for working with GitHub.

## Requirements

- [pixi](https://pixi.sh), which supplies Python and every dependency:

  ```bash
  pixi install
  ```

  Each utility is a pixi task, and anything after the task name is passed
  through to the program. `pixi task list` shows them all.

- A GitHub API token, set in the `GITHUB_TOKEN` environment variable or
  passed with `--token`. Prefer the environment variable: a token given on
  the command line is visible in the machine's process list. Each program
  reports only what its token can see, so private repositories appear only if
  the token has access to them.

The programs are plain scripts that share one module (`github_api.py`), so
they also run without pixi under Python 3.11 or later with `requests`
installed (`python recent_repos.py`).

## recent_repos.py

Lists the repositories you have been active in over the last N days. It always
reports on the owner of the token; there is no way to report on anyone else.

```bash
pixi run recent-repos --days 7
```

```text
Repos with commits by Ada Lovelace in the last 7 day(s):

REPOSITORY                        COMMITS  LAST COMMIT
---------------------------------------------------------------
ada/analytical-engine (private)        12  2026-12-18 14:47:56 EST
babbage/difference-engine               3  2026-12-16 09:12:40 EST
```

| Option | Meaning | Default |
| --- | --- | --- |
| `--days N` | Size of the activity window in days | 5 |
| `--metric {commits,prs}` | What to count: commits, or pull requests opened | `commits` |
| `--token TOKEN` | GitHub API token | `GITHUB_TOKEN` |

Run `pixi run recent-repos --help` for a description of how each metric is
measured.

### Limitations

- GitHub's event feed holds at most 300 events from the past 30 days. Commits
  outside it are still found if they reached a repository's default branch or
  are on one of your pull requests; a commit that is only on an older feature
  branch with no pull request is not.
- The Search API returns at most 1,000 results per query.
- GitHub lists at most 250 commits for a single pull request.
- The event feed can run up to six hours behind. A commit just pushed to a
  feature branch that has no pull request may be missing until it catches up.
- With a fine-grained token, private activity is in the event feed only if the
  token has the "Events" user permission (read). Without it, pushes to
  private repositories are found only if they reached a default branch or
  are on one of your pull requests.
- A commit pushed to a fork and also included in a pull request against the
  upstream repository is counted once under each repository.
- A pull request that is squash- or rebase-merged leaves rewritten copies of
  its commits on the default branch, and those are counted alongside the
  originals.
- Only commits that GitHub attributes to you are counted. Commits authored
  under an email address that is not linked to your GitHub account are not.

The program prints a warning whenever one of the first three limits may have
affected a report.

## contribution_share.py

Shows what share of a repository's commits and changed lines one person
accounts for. It reports on the owner of the token unless `--user` names
someone else.

```bash
pixi run contribution-share ada/analytical-engine babbage/difference-engine --weeks 12
```

```text
Share of contributions by Ada Lovelace, the last 12 week(s):

REPOSITORY                     COMMITS    TOTAL   SHARE        LINES        TOTAL   SHARE
-----------------------------------------------------------------------------------------
ada/analytical-engine              212      308   68.8%       24,500       36,000   68.1%
babbage/difference-engine *          9      440    2.0%          355       72,455    0.5%

* As many contributors as GitHub will list (the 100 most active, or 500 for a repository
  with 10,000 or more commits), so there are probably more. TOTAL leaves those out, and
  the true share is then lower than shown.
Left out of the totals: claude (140 commits), dependabot[bot] (12 commits).
```

| Option | Meaning | Default |
| --- | --- | --- |
| `owner/name ...` | Repositories to report on | required |
| `--user LOGIN` | GitHub login to report on | the token owner |
| `--weeks N` | Count only this week and the N-1 before it | all time |
| `--exclude LOGIN` | Also leave this account out of the totals; may be repeated, or given several logins separated by commas | none |
| `--keep-all` | Count bots and coding assistants too | off |
| `--token TOKEN` | GitHub API token | `GITHUB_TOKEN` |

Two shares are shown because either one alone can mislead. The commit share
rewards many small commits. The line share (additions plus deletions) can be
dominated by lock files, generated code and bulk reformatting.

### Accounts left out of the totals

GitHub gives every account credited on a commit the whole commit, co-authors
included. A coding assistant named in a commit's `Co-authored-by` line
therefore appears as a contributor in its own right, holding a second copy of
every commit it helped with, which shrinks everyone else's share. To prevent
that, accounts GitHub marks as bots and known coding-assistant accounts
(`claude`, `codex`, `cursoragent`, `kiro-agent` and `openhands-agent`) are
left out of the totals and listed under the report.

`--exclude` leaves out further accounts, such as an assistant that is not on
that list; the program says so if a login given to it matches no contributor.
`--keep-all` counts the bots and assistants after all, though not an account
named with `--exclude`. The person being reported on always counts.

### Limitations

- The numbers are GitHub's contributor statistics. They leave out merge
  commits and empty commits, and appear to cover the default branch only.
- GitHub lists only a repository's most active contributors: 100 of them, or
  500 for a repository with 10,000 or more commits. A repository whose list
  is full is marked with `*`. It probably has more contributors, whose
  commits are then missing from `TOTAL`, so the true share is lower than the
  one shown. Someone who is not on a full list is shown as `not listed`
  rather than with a count.
- Commits made under an email address that no GitHub account has claimed are
  not in the statistics at all: they count for no one and are missing from
  `TOTAL`. In an old, widely used repository that can be a large part of the
  history (more than a third of the non-merge commits in `psf/requests`).
- GitHub reports no line counts for repositories with 10,000 or more commits;
  the line share is then shown as `n/a`.
- A commit co-authored by two people counts once for each of them.
- Weeks run from Sunday to Saturday, so `--weeks` cannot express an exact
  number of days. GitHub files each commit under the date it carries, in the
  time zone it was made in; "this week" is the one that holds today's date on
  the computer running the program.
- GitHub computes the statistics on demand. The first request for a
  repository can take up to a minute, and the program says so while it
  waits. If they are still not ready after that, the repository is skipped
  with a message; running the program again a minute later usually works.

## Development

The tests run against a fake GitHub API, so they need neither a token nor a
network connection:

```bash
pixi run test
```

Lint with ruff:

```bash
pixi run lint
```

Or run both:

```bash
pixi run check
```

Without pixi, the tests run under Python 3.11 or later with `requests`
installed:

```bash
python -m unittest discover -s tests
```

GitHub Actions runs the same checks on pull requests and on pushes to `main`,
unless only documentation changed ([ci.yml](.github/workflows/ci.yml)): lint
and tests under pixi on Linux, macOS and Windows, and the tests without pixi on
Python 3.11, the oldest supported version.

## License

[BSD 3-Clause](LICENSE)
