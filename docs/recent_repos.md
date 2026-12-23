# recent_repos.py

Lists the repositories you have been active in over the last N days. It always
reports on the owner of the token; there is no way to report on anyone else.

Setup (pixi and a GitHub token) is described in the
[README](../README.md#requirements).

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

## Limitations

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
