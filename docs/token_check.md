# token_check.py

Shows what your GitHub API token can do, without ever printing the token
itself. Run it first when another utility fails or shows less than you
expected.

Setup (pixi and a GitHub token) is described in the
[README](../README.md#requirements).

```bash
pixi run token-check
```

```text
Token of Ada Lovelace (ada): a classic personal access token
  Expires: 2027-03-01 (in 72 days)
  Scopes:  notifications, read:org, repo, workflow

API BUDGET  USED  LIMIT   LEFT  REFILLS
core         212  5,000  4,788  in 43 min
search         2     30     28  in 1 min
graphql       18  5,000  4,982  in 38 min

CHECK                          NEEDED BY                      RESULT
Issue and pull request search  recent_repos, activity_report  ok: 766 of yours found
Commit search                  recent_repos, activity_report  ok: 6,228 of yours found
GraphQL API                    review_queue, activity_report  ok: answers
Event feed                     recent_repos, activity_report  ok: 100 recent events, 33 of them private
Private repositories           all of them                    ok: visible
```

| Option | Meaning | Default |
| --- | --- | --- |
| `--token TOKEN` | GitHub API token | `GITHUB_TOKEN` |

## Reading the report

- **Kind of token.** Judged from the token's prefix: `ghp_` for a classic
  personal access token, `github_pat_` for a fine-grained one, `gho_` for an
  OAuth token such as the one the GitHub CLI signs in with.
- **Expires.** The date GitHub reports, marked `soon` when it is a week away
  or less, or `no expiry date is set`.
- **Scopes.** GitHub reports these for classic and OAuth tokens only. It
  does not report the permissions of a fine-grained token, so for one of
  those the checks are the only evidence of what it can do.
- **API budgets.** The REST API (`core`), search and GraphQL each have their
  own budget, and the search budget is only 30 requests a minute. Other
  budgets are listed only if something has drawn on them.
- **Checks.** Each makes one real request of the kind the utilities named
  beside it depend on. A check that fails shows `FAILED:` and GitHub's error
  message, and the program then exits with status 1.

## Limitations

- A check that succeeds says the request works, not that it sees everything.
  A token limited to some repositories searches and lists only those.
- `none private` and `none visible` can't tell "you have none" from "the
  token can't see them".
- The two search checks spend two of that minute's 30 search requests.
  Asking for the budgets costs nothing.
- If GitHub words the expiry date in a form the program doesn't know, it is
  shown as GitHub sent it.
