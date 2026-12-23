# github-utilities [![HHMI Janelia Research Campus](https://raw.githubusercontent.com/janelia-flyem/janelia-flyem.github.com/master/images/HHMI_Janelia_Color_Alternate_180x40.png)](https://www.janelia.org)

[![CI](https://github.com/JaneliaSciComp/github-utilities/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/JaneliaSciComp/github-utilities/actions/workflows/ci.yml)
[![GitHub last commit](https://img.shields.io/github/last-commit/JaneliaSciComp/github-utilities.svg)](https://github.com/JaneliaSciComp/github-utilities)
[![License: BSD 3-Clause](https://img.shields.io/badge/license-BSD--3--Clause-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![Lint: ruff](https://img.shields.io/badge/lint-ruff-261230.svg)](https://docs.astral.sh/ruff/)
[![Powered by pixi](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/prefix-dev/pixi/main/assets/badge/v0.json)](https://pixi.sh)
[![Conventional Commits](https://img.shields.io/badge/Conventional%20Commits-1.0.0-yellow.svg)](https://www.conventionalcommits.org)

Command-line utilities for working with GitHub.

| Utility | Run with | What it shows |
| --- | --- | --- |
| [recent_repos.py](docs/recent_repos.md) | `pixi run recent-repos` | The repositories you have been active in over the last N days |
| [contribution_share.py](docs/contribution_share.md) | `pixi run contribution-share` | One person's share of a repository's commits and changed lines |
| [token_check.py](docs/token_check.md) | `pixi run token-check` | What your token can do: its scopes and expiry, the API budgets left, and whether the requests the other utilities need succeed |
| [review_queue.py](docs/review_queue.md) | `pixi run review-queue` | Pull requests awaiting your review, items assigned to you, and where your own open pull requests stand |
| [activity_report.py](docs/activity_report.md) | `pixi run activity-report` | What you did over the last N days, repository by repository, as text or Markdown |

Each utility's page shows an example of its output and lists its options and
limitations. Running any of them with `--help` explains how its numbers are
measured.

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

## Development

`pixi run check` lints the code and runs the tests, which need neither a token
nor a network connection. See [docs/development.md](docs/development.md).

## License

[BSD 3-Clause](LICENSE)
