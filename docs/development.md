# Development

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
unless only documentation changed ([ci.yml](../.github/workflows/ci.yml)): lint
and tests under pixi on Linux, macOS and Windows, and the tests without pixi on
Python 3.11, the oldest supported version.
