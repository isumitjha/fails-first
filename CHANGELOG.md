# Changelog

Notable changes to this project. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.0]

### Added

- `support` (`--support`) copies other changed files that the tests need, such as `conftest.py`, fixtures or snapshots, to base as well, without running them.
- In the action, the results and warnings are added to the job summary.
- `working-directory`, or running `fails-first` in a subfolder, checks a project inside a larger repository: only test files in that folder count, patterns and `link` paths are relative to it, and the command runs in the same folder of each checkout.

## [0.1.0]

### Added

- A composite GitHub Action and a `fails-first` command that run the test files a pull request adds or changes in two temporary git worktrees: on the head, where they must pass, and on the merge base with only those files copied in. At least one must fail on base.
- Test files are found with glob patterns; the defaults cover the file names pytest, Jest and Vitest pick up.
- pytest runs that end with exit code 2 to 5 on base, such as a test file that cannot be imported there, are reported as not checked instead of as failures; so are timeouts and files that do not pass on the head.
- Warnings, also as annotations on the pull request, for assertions that the change removes or edits and for skip or expected-failure markers it adds.
- `link` makes untracked folders such as `node_modules` available in both worktrees.
- No shell: the command is split into words and each test file's path, starting with `./`, is one more argument. Refuses to run on `pull_request_target`, writes test files only inside the base worktree, prints names from the repository with workflow commands stopped, and removes both worktrees and the test command's process group, also on errors, timeouts and cancelled jobs.
- The action installs nothing: it runs with Python 3.13 or later from `PATH` or the runner's tool cache.
- Outputs `result`, `caught` and `warnings`, and exit codes for scripts: 0 when a test catches the change or no test changed, 1 when every test passes on base, 2 on errors, 3 when nothing could be checked or the change only deletes tests.
