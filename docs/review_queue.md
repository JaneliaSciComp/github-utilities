# review_queue.py

Shows what on GitHub is waiting on you, and what you are waiting on, in every
repository your token can see. It always reports on the owner of the token;
there is no way to report on anyone else.

Setup (pixi and a GitHub token) is described in the
[README](../README.md#requirements).

```bash
pixi run review-queue
```

```text
Review queue of Ada Lovelace (ada)

Awaiting your review (2), oldest first:
  OPENED  UPDATED  PULL REQUEST                   BY       TITLE
  3w      3d       babbage/difference-engine#212  babbage  Carry the tens in one pass
  2d      5h       babbage/difference-engine#230  clement  Document the printing mechanism

Assigned to you (2), oldest first:
  OPENED  UPDATED  KIND   ITEM                           TITLE
  13mo    3mo      issue  ada/analytical-engine#12       Punched cards jam in humid weather
  9d      4d       issue  babbage/difference-engine#199  Table of logarithms is off by one row

Your open pull requests (3), oldest first:
  OPENED  UPDATED  PULL REQUEST                   REVIEW          CHECKS   CONFLICTS  TITLE
  6w      4w       ada/analytical-engine#41       review pending  failing  yes        Compute Bernoulli numbers
  4d      1d       babbage/difference-engine#228  approved        passing  -          Fix an off-by-one in the tables
  7h      <1h      ada/notes#7                    draft           running  -          Sketch of a loop notation
```

| Option | Meaning | Default |
| --- | --- | --- |
| `--urls` | Show each item as its URL, to click or copy, instead of as `owner/repository#number` | off |
| `--token TOKEN` | GitHub API token | `GITHUB_TOKEN` |

## The three lists

- **Awaiting your review.** Open pull requests whose review is requested
  from you, directly or through a team you are on.
- **Assigned to you.** Open issues and pull requests you are assigned to.
- **Your open pull requests.** Each with where its review stands, the state
  of its checks, and whether it has merge conflicts.

Each list is oldest first, so what has waited longest is at the top. An item
appears once: a pull request of yours is listed with your own even if it is
also assigned to you, and one awaiting your review is not repeated under the
assigned ones. Archived repositories are left out.

## Reading the columns

`OPENED` and `UPDATED` say how long ago, in the largest unit that fits: hours
(`h`), days (`d`), weeks (`w`), months (`mo`) or years (`y`).

`REVIEW`, for a pull request of yours:

| Value | Meaning |
| --- | --- |
| `draft` | Not yet marked ready for review |
| `approved` | Approved, and no reviewer is asking for changes |
| `changes requested` | A reviewer is asking for changes |
| `review pending` | A review is requested, or the branch requires one, and it is not in yet |
| `no reviewer` | Nobody has been asked, and nobody has reviewed |

`CHECKS` is the combined result of the checks and statuses on the pull
request's last commit: `passing`, `failing`, `running`, or `none` if there are
no checks.

`CONFLICTS` is `yes` if the pull request can't be merged until conflicts are
resolved, `-` if there are none, and `?` if GitHub hasn't worked it out yet.
GitHub works it out when asked, so running the program again a little later
settles it.

## Limitations

- GitHub's search returns at most 1,000 results, so a list longer than that
  is cut short. The program prints a warning when it is.
- A pull request you have already reviewed drops off the first list, because
  GitHub then no longer counts the review as requested. It comes back if the
  author asks you again.
- A pull request waiting only on a team review appears for every member of
  the team.
