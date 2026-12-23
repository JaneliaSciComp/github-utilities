# activity_report.py

Lists what you did on GitHub over the last N days, repository by repository,
as text or as Markdown to paste into a status report. It always reports on the
owner of the token; there is no way to report on anyone else.

Setup (pixi and a GitHub token) is described in the
[README](../README.md#requirements).

```bash
pixi run activity-report --days 7
```

```text
Activity of Ada Lovelace (ada), 2026-12-11 to 2026-12-18 (the last 7 day(s)):

ada/analytical-engine (private)
  12 commits
  Merged                   #39  Store intermediate results on cards
  Opened                   #43  Add a card reader self-test
  Opened and closed issue  #44  Card reader skips a row

ada/notes
  1 commit
  Opened  #7  Sketch of a loop notation (draft)

babbage/difference-engine
  3 commits
  Opened and merged  #228  Fix an off-by-one in the tables
  Reviewed           #212  Carry the tens in one pass (changes requested)
  Reviewed           #230  Document the printing mechanism (approved)
  Closed issue       #199  Table of logarithms is off by one row
  Opened issue       #231  Handle crank reversal

Totals: 16 commits in 3 repositories; pull requests: 3 opened, 2 merged, 2 reviewed; issues: 2 opened, 2 closed.
```

With `--format markdown`, repositories become headings and every pull
request and issue is a link:

```markdown
# Activity of Ada Lovelace (ada), 2026-12-11 to 2026-12-18 (the last 7 day(s))

## ada/notes

- 1 commit
- Opened [#7](https://github.com/ada/notes/pull/7): Sketch of a loop notation (draft)
```

| Option | Meaning | Default |
| --- | --- | --- |
| `--days N` | Length of the period in days, ending now | 7 |
| `--format {text,markdown}` | `text` for the terminal, or `markdown` with links | `text` |
| `--token TOKEN` | GitHub API token | `GITHUB_TOKEN` |

## What is reported

- **Commits.** How many you made in each repository, counted exactly as
  [recent_repos.py](recent_repos.md) counts them.
- **Your pull requests.** `Opened`, `Merged`, or `Opened and merged` within
  the period. One you opened that is still a draft, or was closed without
  being merged, says so.
- **Reviews.** Other people's pull requests that you reviewed within the
  period, with your last verdict: `approved`, `changes requested`, or
  `commented` if you left review comments without a verdict. Your own pull
  requests are left out, because answering a reviewer there is recorded as a
  review too.
- **Issues.** Issues you opened, and issues of yours (ones you opened or are
  assigned to) that were closed.

Within a repository, your own pull requests come first, then reviews, then
issues, each by number.

## Limitations

- Commit counts have the
  [limitations of recent_repos.py](recent_repos.md#limitations), and the
  program prints the same warnings.
- GitHub's search can't tell who closed an issue, so `Closed issue` means
  that it was closed within the period, by anyone.
- GitHub's search returns at most 1,000 results, so a longer list of pull
  requests or issues is cut short. The program prints a warning when it is.
- Only your most recent 100 reviews of any one pull request are looked at.
- The period is N times 24 hours, ending when the program runs. The dates
  in the heading are in the computer's time zone.
- Private repositories your token can see are included and marked
  `(private)`. Check for them before pasting a report somewhere public.
- A report can take 20 seconds or more. Counting commits takes a request for
  each of your pull requests, and searches are spaced out to stay within
  GitHub's limit of 30 a minute.
