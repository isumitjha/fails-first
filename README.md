# fails-first

[![CI](https://github.com/isumitjha/fails-first/actions/workflows/ci.yml/badge.svg)](https://github.com/isumitjha/fails-first/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A pull request that fixes a bug should come with a test that fails without the fix. CI only shows that the tests pass with it, and a new test can pass just as well on the old code. Coding agents in particular have been caught making tests pass by editing the tests instead of the code: of [327 agent pull requests](https://dev.to/moonrunnerkc/ai-agents-cheat-on-pull-requests-i-mined-327-of-them-to-prove-it-43ij) on public GitHub, 27 drew a maintainer complaint that named such a cheat (7 held up under a strict re-audit), and 20 of those were rejected at review. A [request to run new tests without the source changes](https://github.com/laminas/laminas-continuous-integration-action/issues/117) has been open in a CI action since 2022.

`fails-first` is a GitHub Action that runs the test files a pull request adds or changes twice: on the pull request, where they must pass, and on its base with only those test files copied in. At least one of them must fail there, or the tests do not show that the rest of the change fixes or adds anything. It also flags assertions the pull request removes or edits and skip markers it adds.

## Usage

```yaml
name: Tests fail first

on:
  pull_request:

permissions:
  contents: read

jobs:
  fails-first:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          fetch-depth: 0
          persist-credentials: false
      - uses: astral-sh/setup-uv@1c37ad07a6a961277cf70c0d37d6f313000f5884 # v10.3.0
      - uses: isumitjha/fails-first@<commit-sha> # v0.1.0
        with:
          command: uv run --frozen pytest -q
```

Replace `<commit-sha>` with the full commit SHA of the release you reviewed, as for any third-party action: a tag can be moved to other code, a commit cannot. `fetch-depth: 0` makes sure the base commit is in the clone. Linux and macOS runners are supported. The action runs its script with Python 3.13 or later from `PATH` or from the runner's tool cache, which has it on GitHub-hosted runners; it installs nothing and leaves the job's Python and `PATH` as they are. On a self-hosted runner without one, put it in the tool cache first, for example with `actions/setup-python` and `update-environment: false`.

The command runs once per test file, with the file's path added at the end, in a fresh checkout of each commit. It has to load the code of the checkout it runs in, not the code of your workspace:

- **uv**: `uv run --frozen pytest -q`, as above. uv makes a separate environment in each checkout from its own lockfile, with the project installed from there.
- **pip**: an installed package, editable or not, points at the workspace, so both runs would test the pull request's code. Set `PYTHONPATH` to the source folder; a relative path is read from the checkout being tested. Code at the top of the repository needs nothing more, because `python -m pytest` puts the current folder first.

  ```yaml
      - run: pip install -e . pytest
      - uses: isumitjha/fails-first@<commit-sha> # v0.1.0
        env:
          PYTHONPATH: src
        with:
          command: python -m pytest -q
  ```

- **Jest and Vitest**: the checkouts have no `node_modules`, so `link` makes the installed one available in both. Use `npx jest --runTestsByPath`, so that Jest takes the paths as paths rather than as patterns, or `npx vitest run`.

  ```yaml
      - run: npm ci
      - uses: isumitjha/fails-first@<commit-sha> # v0.1.0
        with:
          command: npx jest --runTestsByPath
          link: node_modules
  ```

A pull request that only refactors tests fails the check, because nothing fails on base. To run it only on bug fixes, add `if: contains(github.event.pull_request.labels.*.name, 'bug')` to the job.

### Inputs

| Input | Default | Meaning |
| ----- | ------- | ------- |
| `command` | required | Test command; each test file's path is added at the end. Split into words like a shell would, but never run by one |
| `base` | the pull request's base commit | Branch or commit the pull request is for |
| `head` | `HEAD` | Commit with the change; `actions/checkout` checks out the pull request merged into its base |
| `tests` | see [How it works](#how-it-works) | Glob patterns for test files, one per line, instead of the defaults. `*` stays within a folder, `**/` matches any number of folders |
| `support` | none | Glob patterns, one per line, for other files the tests need, such as `**/conftest.py`, fixtures or snapshots. Changed ones are copied to base as well, but not run |
| `link` | none | Untracked folders of the workspace, one per line, such as `node_modules`, to symlink into both checkouts. `..` may lead up to the top of the repository |
| `working-directory` | `.` | Folder of a project inside a larger repository. Test patterns, `support` and `link` are relative to it, only files in it are checked, and the command runs in the same folder of each checkout |
| `runner` | `auto` | `pytest`: exit codes 2 to 5 mean the file could not be checked, not that it failed. `other`: any non-zero exit code is a failure. `auto` picks `pytest` when the command runs pytest |
| `timeout` | `300` | Seconds each run of the command may take |
| `max-files` | `50` | When more test files changed, nothing runs and the result is inconclusive |

### Outputs

| Output | Meaning |
| ------ | ------- |
| `result` | `caught`, `not-caught`, `inconclusive` or `no-tests` |
| `caught` | Number of changed test files that fail on base and pass on the head |
| `warnings` | Number of removed or changed assertions and added skip or expected-failure markers |

## How it works

1. `fails-first` finds the merge base of `base` and `head` and the test files that differ between the two. By default these are `test_*.py` and `*_test.py` (pytest), and `*.test.*`, `*.spec.*` and files in `__tests__` folders with a JavaScript or TypeScript extension (`js`, `jsx`, `ts`, `tsx`, `mjs`, `cjs`, `mts`, `cts`), in any folder.
2. It checks out the head and the merge base into two temporary git worktrees, and copies the changed test files and the changed files that match `support`, as a checkout of the head writes them, into the base worktree. Nothing else from the change goes there.
3. It runs the command for each test file in the head worktree. A file that does not pass there is reported and not run on base: it says nothing about the change, and it usually means the command does not work in a fresh checkout.
4. It runs the files that passed in the base worktree. A file that fails there catches the change.
5. It removes both worktrees, and anything the tests left running.

| On the head | On base | Result |
| ----------- | ------- | ------ |
| passes | fails | catches the change |
| passes | passes | does not catch it |
| passes | could not be checked: a pytest exit code from 2 to 5, a timeout or a signal | not checked |
| does not pass | not run | not checked |

```console
$ fails-first --base main --command "uv run --frozen pytest -q"
fails-first: base 67b6564c1ea2 (merge base of main and HEAD), head cc0b2e8fce97
== tests/test_add.py on the head: uv run --frozen pytest -q ./tests/test_add.py
.                                                                        [100%]
1 passed in 0.01s
== tests/test_add.py on base: uv run --frozen pytest -q ./tests/test_add.py
F                                                                        [100%]
…
Results:
  tests/test_add.py  fails on base (exit 1), passes on the head
  tests/test_mul.py  could not be checked on base (pytest exit 2: interrupted, usually by an error while collecting, such as an import error)
  tests/test_old.py  passes on base

Warnings:
  tests/test_old.py:5  Skip or expected-failure marker added: @pytest.mark.skip

1 of 3 changed test files fails on base and passes on the head: the tests catch the change.
```

Here `test_mul.py` imports a function that the pull request adds, so it cannot even be imported on base. That is not counted as a failure, because none of its assertions ran.

In the action, each run's output is a collapsed group in the log, the results and warnings are added to the job summary, and warnings and a failed result also appear as annotations on the pull request.

### Warnings

Warnings do not change the result; they point a reviewer at lines worth a look:

- a removed line with an assertion (`assert`, `assertEqual(` and other `assert…(` calls, `expect(` and `expect.soft(`, `pytest.raises`, `pytest.warns`), unless the same line, apart from whitespace, is added again somewhere in the changed test files. An edited expected value counts as removed.
- an added skip or expected-failure marker: `pytest.mark.skip`, `skipif` and `xfail`, `pytest.skip()`, `pytest.xfail()` and `pytest.importorskip()`, unittest's `skip`, `skipIf`, `skipUnless`, `expectedFailure`, `skipTest()` and `SkipTest`, `.skip`, `.skipIf`, `.runIf`, `.todo`, `.fails` and `.failing` on `it`, `test`, `describe` and `suite`, and `xit`, `xtest` and `xdescribe`.

Comment lines are ignored. Deleted test files count too, and test files are read as text even where `.gitattributes` marks them as binary.

### Exit codes

| Exit code | Meaning |
| --------- | ------- |
| 0 | A changed test file fails on base and passes on the head, or no test file changed |
| 1 | Every changed test file passes on base |
| 2 | Invalid options, a git error, or the command could not be started |
| 3 | No changed test file fails on base, and some could not be checked; or more than `max-files` changed; or the change only deletes test files |

The action's step fails for anything but 0.

## Limits

- Only exit codes are read. pytest exits with 2 to 5 when a file cannot be collected or has no tests, and that is reported apart; set `runner: pytest` if pytest runs through a script that passes its exit code on. Other runners exit with 1 for a failing test and for a file that cannot be loaded alike, so a JavaScript test that fails on base only because something it imports does not exist there counts as a failure. So does a pytest test whose import is inside the test function, or that needs a fixture missing on base.
- Only the changed test files, and the changed files that match `support`, are copied to base. A test that needs another changed file, such as a new fixture in `conftest.py`, gets its base version there and can fail for that reason alone. List such files in `support`, for example `**/conftest.py`.
- Both runs use the job's environment, so dependencies installed for the head are used on base too. Untracked files, submodules and build output are not in the checkouts, apart from what `link` adds.
- Jest without `--runTestsByPath`, and Vitest, read the paths as patterns: `a.test.js` also runs `a.test.jsx`.
- A flaky test can fail on base by chance.
- Each changed test file runs up to twice, in a process of its own. `max-files` caps how many.
- Warnings look at single lines: changing `.toBe(3)` on the line after `expect(` is not flagged.
- It cannot stop a pull request that sets out to fool it: the tests are the pull request's own code and run with the same access as `fails-first`, so they could change the base checkout before running there. It checks that tests test the change, and is not a security boundary.

## Security

- The action runs the pull request's code, as any test job does. Run it on `pull_request`, give the job `permissions: contents: read`, and no secrets. On `pull_request_target`, where a fork's code would get the repository's secrets and a token that can write, it stops before doing anything else.
- `persist-credentials: false` keeps the token out of `.git/config`, which both checkouts share with the workspace.
- No shell: inputs reach the script only through environment variables, and the command is split into words and started directly, with each test file's path as one more argument. The path starts with `./`, so it cannot be read as an option (`-k`) or as a file of arguments (`@args`).
- git is run only from absolute `PATH` entries, without hooks when creating worktrees, and without external diff or textconv programs.
- Changed test files are written only inside the base checkout, never through a symlinked folder or an existing symlink. Test files that are symlinks or submodules are not run.
- File names and lines from the repository are printed with control characters escaped, and escaped again inside GitHub annotations. In the action, the report that shows them is printed with workflow commands stopped, so a name such as `::error::…` or `##[add-mask]…` cannot add annotations, masks or other commands.
- Both worktrees, and every process left in the test command's process group, are removed at the end, also after an error, a timeout, Ctrl-C or a cancelled job. A process that starts a session of its own leaves that group. Linked folders are unlinked, not deleted.

## Running it locally

```sh
uv tool install git+https://github.com/isumitjha/fails-first
fails-first --base main --command "uv run --frozen pytest -q"
```

It compares commits, so commit the change first. Run it in a subfolder to check only the project there, as `working-directory` does. `fails-first --help` lists the options; they match the other inputs above.

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run ty check
uv run pytest
```

Tests build throwaway repositories with the real `git`, isolated from your git config, and run pytest and small scripts in them, so they run offline. See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE)
