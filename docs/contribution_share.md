# contribution_share.py

Shows what share of a repository's commits and changed lines one person
accounts for. It reports on the owner of the token unless `--user` names
someone else.

Setup (pixi and a GitHub token) is described in the
[README](../README.md#requirements).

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

## Accounts left out of the totals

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

## Limitations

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
