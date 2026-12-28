# testproof

A GitHub Action for Python projects that use pytest. It answers one question about a pull request:
**do its new tests fail when its code change is taken out?** If they all still pass, they don't
show that the change works.

It runs the test files the PR changed, puts the PR's source files back to their old version, and
runs the same tests again. It uses no AI. When it finds something, it says so in the job summary
and as a warning on the first new test:

> None of the 2 new tests fail when this PR's code change is taken out, so they don't show that
> it works. If this is a refactor, that's expected.

In every other case it leaves no warning, only a line in the job summary.

How often it's right hasn't been measured yet: the benchmark hasn't run. The exact rule and the
plan for measuring it are in [docs/plans/testproof.md](../docs/plans/testproof.md).

## Use it

```yaml
name: testproof
on: pull_request
permissions:
  contents: read
jobs:
  testproof:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0 # it needs the old version of the code
          persist-credentials: false
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12" # 3.11 or newer
      - run: pip install -e . pytest # and what else your tests need
      - uses: amn-00/pr-review-agent/testproof@main # better: a commit sha instead of main
```

Install your project with `-e`. Otherwise the tests run an installed copy, and changing the
checkout has no effect. testproof looks for such a copy, and if it finds one it says "can't tell".

If you add it to a job you already have, make it the last step: it runs tests again, which can
overwrite files such as coverage reports.

| Input | Default | |
|---|---|---|
| `base` | the PR's base | The branch or commit to compare with, such as `origin/main`. |
| `test-command` | `python -m pytest` | How to start pytest, without test paths. For example `uv run pytest`. It isn't run in a shell, so `&&` and `$VARS` don't work. |
| `fail-on-flag` | `false` | `true` fails the job when the new tests also pass without the change. Otherwise testproof never fails the job. |

## What it can't do

- **It can't say that code or tests are wrong.** A refactor's tests should pass on the old code too.
- **It only sees Python changes.** If compiled code changed, it doesn't check the PR.
- **It only runs the changed `test_*.py` and `*_test.py` files,** from the root of the repo.
- **Your tests must import the changed code.** If they only start it as a command, it can't tell.
- **It can't see code that runs somewhere else.** If your tests import the changed code but really
  test a server or container that was started or built before this step, that still has the change
  in it, and the warning can be false. The same goes for files generated from changed ones.
- **It runs your changed tests up to 4 times,** since it only warns if a second round agrees. A
  run is stopped after 10 minutes.

## Security

- It runs the PR's tests and code, as your CI already does, and needs no token or secrets.
- **Use `on: pull_request`, never `pull_request_target`.** That one gives code from a fork your
  secrets and a token that can write.
- Inputs are passed as environment variables and never written into a shell script with `${{ }}`.
- It swaps files in the checkout and puts them back, also after an error, a timeout or a cancelled
  job. It doesn't start if those files have uncommitted changes.
