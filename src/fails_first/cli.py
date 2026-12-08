"""Check that the tests a change adds or edits fail without the rest of the change.

Each test file that differs between the merge base and the head runs twice, in two temporary git
worktrees: on the head, where it must pass, and on the merge base with only the changed test files
copied in. At least one must fail there, or the tests do not show that the change does anything.
"""

import argparse
import contextlib
import os
import posixpath
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from argparse import Namespace
from collections import Counter
from collections.abc import Generator, Iterator
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path, PurePosixPath
from types import FrameType
from typing import TextIO

JS = ("js", "jsx", "ts", "tsx", "mjs", "cjs", "mts", "cts")
# pytest's default python_files, and the files that Jest and Vitest pick up by default.
DEFAULT_TESTS = (
    "**/test_*.py",
    "**/*_test.py",
    *(f"**/*.{kind}.{ext}" for kind in ("test", "spec") for ext in JS),
    *(f"**/__tests__/**/*.{ext}" for ext in JS),
)
REGULAR_FILE = ("100644", "100755")
# pytest exit codes for runs that never got to a test result.
PYTEST_ERRORS = {
    2: "interrupted, usually by an error while collecting, such as an import error",
    3: "internal error",
    4: "usage error",
    5: "no tests collected",
}
ASSERTION = re.compile(
    r"\bassert\b|\bassert\w*\s*\(|\bexpect(?:\.\w+)*\s*\(|\bpytest\.(?:raises|warns)\b"
)
SKIP = re.compile(
    r"\bpytest\.mark\.(?:skip|skipif|xfail)\b|\bpytest\.(?:skip|xfail|importorskip)\s*\("
    r"|@(?:unittest\.)?(?:skip|skipIf|skipUnless|expectedFailure)\b|\.skipTest\s*\(|\bSkipTest\b"
    r"|\b(?:it|test|describe|suite)(?:\.\w+)*\.(?:skip|skipIf|runIf|todo|fails|failing)\b"
    r"|\bx(?:it|test|describe)\s*\("
)
COMMENT = ("#", "//", "/*", "*")
HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
GIT_TIMEOUT = 300


class Failure(Exception):
    """Stops the check with exit status 2."""


@dataclass(frozen=True)
class Change:
    status: str  # A, C, D, M, R or T, as in `git diff --raw`
    old: str  # the path on base
    path: str  # the path on the head
    mode: str  # on the head: 100644 or 100755 for a file, 120000 for a symlink
    blob: str


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    title: str
    text: str


@dataclass(frozen=True)
class Result:
    path: str
    state: str  # "caught", "passes" or "unchecked"
    note: str


def display(text: str) -> str:
    """`text` with control and other non-printable characters escaped, so a file name or a line
    from the repository cannot start a new line in the log or send escape sequences."""
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in text)


def escape(text: str, prop: bool = False) -> str:
    """Escape a value for a GitHub workflow command (a property, if `prop`)."""
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return text.replace(":", "%3A").replace(",", "%2C") if prop else text


def markdown(text: str) -> str:
    """`text` as plain text in Markdown, also in a table cell: every ASCII punctuation character
    is escaped, so a file name cannot add links, HTML or table columns."""
    return re.sub(r"([!-/:-@\[-`{-~])", r"\\\1", display(text))


def annotate(level: str, title: str, message: str, path: str = "", line: int = 0) -> None:
    where = f"file={escape(display(path), True)},line={line}," if path else ""
    print(f"::{level} {where}title={escape(title, True)}::{escape(display(message))}")


@contextlib.contextmanager
def verbatim(github: bool, file: TextIO) -> Generator[None]:
    """In GitHub mode, stop the runner from reading lines printed in the block to `file` as
    workflow commands: `::cmd::` at the start of a line, or `##[cmd]` anywhere in it, could come
    from a file name or a line in the repository."""
    if not github:
        yield
        return
    token = secrets.token_hex(16)
    print(f"::stop-commands::{token}", file=file, flush=True)
    try:
        yield
    finally:
        print(f"::{token}::", file=file, flush=True)


def count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def git(repo: Path, *args: str, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[bytes]:
    # Only absolute PATH entries: a relative one such as "." would run a `git` from the
    # repository being checked.
    entries = os.environ.get("PATH", os.defpath).split(os.pathsep)
    executable = shutil.which("git", path=os.pathsep.join(filter(os.path.isabs, entries)))
    if not executable:
        raise Failure("git was not found on PATH")
    try:
        result = subprocess.run(
            [executable, "-C", str(repo), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Failure(f"could not run git: {exc}") from exc
    if result.returncode not in ok:
        message = result.stderr.decode(errors="replace").strip()
        raise Failure(message or f"git exited with {result.returncode}")
    return result


def commit(repo: Path, ref: str) -> str:
    found = git(
        repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}", ok=(0, 1)
    )
    if found.returncode:
        raise Failure(f"{ref} is not a commit here (in a shallow clone, fetch it first)")
    return found.stdout.decode().strip()


def changed_files(repo: Path, base: str, head: str, globs: list[str]) -> list[Change]:
    """The files matching `globs` that differ between `base` and `head`, deleted ones included."""
    if not globs:
        return []
    pathspecs = [f":(glob){glob}" for glob in globs]
    raw = git(
        repo, "diff", "--raw", "-z", "--no-abbrev", "--find-renames", base, head, "--", *pathspecs
    )
    # Records are ":oldmode newmode oldblob newblob status", then one path, or two for a rename
    # or copy, each ending with NUL. Names are bytes; fsdecode keeps them exact.
    fields = iter(os.fsdecode(raw.stdout).split("\0"))
    changes = []
    for meta in fields:
        if meta:
            _, mode, _, blob, status = meta.removeprefix(":").split()
            old = next(fields)
            path = next(fields) if status[0] in "RC" else old
            changes.append(Change(status[0], old, path, mode, blob))
    return changes


def changed_lines(patch: str) -> Iterator[tuple[str, int, str]]:
    """("-" or "+", line, text) for each line that a patch made with -U0 removes or adds. `line` is
    where it was removed or added in the new version of the file."""
    old_left = new_left = line = 0
    for row in patch.split("\n"):
        if old_left or new_left:
            # Counting a hunk's lines, so that a removed "-- a/x" is never read as a header.
            if row.startswith("-") and old_left:
                old_left -= 1
                yield "-", max(line, 1), row[1:]
            elif row.startswith("+") and new_left:
                new_left -= 1
                yield "+", line, row[1:]
                line += 1
        elif hunk := HUNK.match(row):
            old_left, line, new_left = int(hunk[1] or "1"), int(hunk[2]), int(hunk[3] or "1")


def normal(text: str) -> str:
    return "".join(text.split())


def unmatched(
    lines: list[tuple[str, int, str]],
    others: list[tuple[str, int, str]],
    pattern: re.Pattern[str],
    title: str,
) -> list[Finding]:
    """Findings for the `lines` that match `pattern` and do not appear in `others` as well, apart
    from whitespace: a line that only moved is not a finding."""
    left = Counter(normal(text) for _, _, text in others if pattern.search(text))
    found = []
    for path, line, text in lines:
        if pattern.search(text):
            if left[normal(text)]:
                left[normal(text)] -= 1
            else:
                text = text.strip()
                found.append(Finding(path, line, title, text[:200] + ("…" if text[200:] else "")))
    return found


def findings(repo: Path, base: str, head: str, changes: list[Change]) -> list[Finding]:
    """Assertions that the changes remove or edit, and skip or expected-failure markers they add."""
    removed: list[tuple[str, int, str]] = []
    added: list[tuple[str, int, str]] = []
    for change in changes:
        pathspecs = [f":(literal){path}" for path in dict.fromkeys((change.old, change.path))]
        diff = ["diff", "-U0", "--text", "--no-color", "--no-ext-diff", "--no-textconv", "-M"]
        patch = git(repo, *diff, base, head, "--", *pathspecs).stdout.decode(errors="replace")
        for sign, line, text in changed_lines(patch):
            if not text.strip().startswith(COMMENT):
                (removed if sign == "-" else added).append((change.path, line, text))
    found = unmatched(removed, added, ASSERTION, "Assertion removed or changed")
    found += unmatched(added, removed, SKIP, "Skip or expected-failure marker added")
    return sorted(found, key=lambda finding: (finding.path, finding.line))


def relative(folder: str, path: str, option: str) -> str:
    """`path`, given relative to `folder`, as a path relative to the top of the repository."""
    normal = posixpath.normpath(folder + path)
    if path.startswith("/") or normal in (".", "..") or normal.startswith("../"):
        raise Failure(f"{option} {path}: use a relative path inside the repository")
    return normal


def place(root: Path, path: str) -> Path:
    """`root / path` with its missing folders created, unless a symlinked folder on the way leads
    out of `root`."""
    target = root.joinpath(*PurePosixPath(path).parts)
    existing = target.parent
    while not existing.exists():
        existing = existing.parent
    if not existing.resolve().is_relative_to(root.resolve()):
        raise Failure(f"{path} leads out of the worktree through a symbolic link")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise Failure(f"cannot create the folder for {path}: {exc.strerror}") from exc
    return target


def write(target: Path, data: bytes, executable: bool) -> None:
    """Put a file at `target` in place of whatever is there, never writing through a symlink."""
    try:
        if os.path.lexists(target):
            target.unlink()
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o755 if executable else 0o644)
        with os.fdopen(fd, "wb") as file:
            file.write(data)
    except OSError as exc:
        raise Failure(f"cannot write {target}: {exc.strerror}") from exc


def link(repo: Path, root: Path, path: str) -> None:
    source = repo / path
    if not os.path.lexists(source):
        raise Failure(f"--link {path}: not found in the checkout")
    target = place(root, path)
    if not os.path.lexists(target):  # a path the commit has is left as it is
        target.symlink_to(source)


def remove(directory: Path) -> None:
    """Delete `directory`, also when tests made folders in it read-only. Symlinks in it, such as
    linked dependency folders, are removed without touching what they point to."""
    for root, folders, _ in os.walk(directory):
        for folder in folders:
            path = os.path.join(root, folder)
            if not os.path.islink(path):
                with contextlib.suppress(OSError):
                    os.chmod(path, 0o700)
    shutil.rmtree(directory, ignore_errors=True)
    if directory.exists():
        print(display(f"fails-first: could not delete all of {directory}"), file=sys.stderr)


@contextlib.contextmanager
def worktrees(repo: Path, commits: dict[str, str]) -> Generator[dict[str, Path]]:
    """A temporary detached worktree for each commit, removed again however the block ends."""
    # Resolved, as git records it: once the folder is gone, git can no longer resolve a symlink in
    # the path (such as /tmp on macOS) to match it.
    folder = Path(tempfile.mkdtemp(prefix="fails-first-")).resolve()
    added: dict[str, Path] = {}
    try:
        for name, sha in commits.items():
            # Recorded first: an interrupted `worktree add` leaves a locked worktree behind.
            added[name] = folder / name
            # No hooks: the repository's config may point core.hooksPath into the checkout.
            hooks = "core.hooksPath=/dev/null"
            git(repo, "-c", hooks, "worktree", "add", "--quiet", "--detach", str(added[name]), sha)
        yield added
    finally:
        remove(folder)
        for path in added.values():
            # Also removes a locked worktree, and works now that its folder is gone.
            with contextlib.suppress(Failure):  # as when it was never added
                git(repo, "worktree", "remove", "--force", "--force", str(path))


def run(argv: list[str], cwd: Path, title: str, timeout: int, github: bool) -> int | None:
    """The exit status of `argv`, or None if it took longer than `timeout` seconds. Its output
    goes straight to ours."""
    heading = display(f"{title}: {shlex.join(argv)}")
    print(f"::group::{escape(heading)}" if github else f"== {heading}", flush=True)
    try:
        try:
            process = subprocess.Popen(
                argv, cwd=cwd, stdin=subprocess.DEVNULL, start_new_session=True
            )
        except OSError as exc:
            raise Failure(f"could not run {argv[0]}: {exc.strerror or exc}") from exc
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        finally:
            # The whole process group, so nothing the tests started keeps running in the worktree.
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    finally:
        sys.stdout.flush()
        if github:
            print("::endgroup::", flush=True)


def outcome(status: int | None, pytest: bool, timeout: int) -> tuple[str, str]:
    """("pass", "fail" or "error", what happened) for an exit status from `run`."""
    if status is None:
        return "error", f"timed out after {timeout} s"
    if status < 0:
        return "error", f"stopped by signal {-status}"
    if pytest and status in PYTEST_ERRORS:
        return "error", f"pytest exit {status}: {PYTEST_ERRORS[status]}"
    return ("pass" if status == 0 else "fail"), f"exit {status}"


def check_file(
    change: Change,
    roots: dict[str, Path],
    folder: str,
    command: list[str],
    pytest: bool,
    args: Namespace,
) -> Result:
    if change.mode not in REGULAR_FILE:
        return Result(change.path, "unchecked", "not run: a symlink or submodule, not a file")
    # The command runs in `folder`, which holds every changed test file. With "./", no test
    # runner can read the path as an option ("-k") or an argument file ("@x").
    argv = [*command, f"./{change.path.removeprefix(folder)}"]
    head, base = roots["head"] / folder, roots["base"] / folder
    status = run(argv, head, f"{change.path} on the head", args.timeout, args.github)
    state, note = outcome(status, pytest, args.timeout)
    if state != "pass":
        return Result(change.path, "unchecked", f"does not pass on the head ({note})")
    status = run(argv, base, f"{change.path} on base", args.timeout, args.github)
    state, note = outcome(status, pytest, args.timeout)
    if state == "fail":
        return Result(change.path, "caught", f"fails on base ({note}), passes on the head")
    if state == "pass":
        return Result(change.path, "passes", "passes on base")
    return Result(change.path, "unchecked", f"could not be checked on base ({note})")


def run_tests(
    repo: Path,
    base: str,
    head: str,
    tests: list[Change],
    support: list[Change],
    folder: str,
    command: list[str],
    links: list[str],
    pytest: bool,
    args: Namespace,
) -> list[Result]:
    with worktrees(repo, {"head": head, "base": base}) as roots:
        for root in roots.values():
            for path in links:
                link(repo, root, path)
        for change in tests + support:
            if change.mode in REGULAR_FILE:
                # With the filters a checkout applies, such as line endings, as on the head.
                filters = ["cat-file", "--filters", f"--path={change.path}", change.blob]
                data = git(repo, *filters).stdout
                write(place(roots["base"], change.path), data, change.mode == "100755")
        if support:
            copied = ", ".join(change.path for change in support)
            with verbatim(args.github, sys.stdout):
                print(display(f"Also copied to base: {copied}"), flush=True)
        return [check_file(change, roots, folder, command, pytest, args) for change in tests]


def verdict(results: list[Result]) -> tuple[int, str, str]:
    """(exit status, result output, summary) for the results."""
    caught = sum(result.state == "caught" for result in results)
    unchecked = sum(result.state == "unchecked" for result in results)
    total = count(len(results), "changed test file")
    if caught:
        verbs = "fails on base and passes" if caught == 1 else "fail on base and pass"
        return 0, "caught", f"{caught} of {total} {verbs} on the head: the tests catch the change."
    if unchecked:
        summary = f"No changed test file fails on base, and {unchecked} of {len(results)} could "
        return 3, "inconclusive", summary + "not be checked; see above."
    summary = "No changed test file fails on base: the tests pass without the rest of the change, "
    return 1, "not-caught", summary + "so they do not show that it fixes or adds anything."


def report(results: list[Result], found: list[Finding], summary: str) -> None:
    if results:
        width = max(len(display(result.path)) for result in results)
        print("\nResults:")
        for result in results:
            print(f"  {display(result.path):<{width}}  {result.note}")
    if found:
        print("\nWarnings:")
        for finding in found:
            print(display(f"  {finding.path}:{finding.line}  {finding.title}: {finding.text}"))
    print(f"\n{summary}")


def job_summary(path: str, results: list[Result], found: list[Finding], summary: str) -> None:
    text = ["", "### fails-first", "", markdown(summary), ""]
    if results:
        text += ["| Test file | Result |", "| --- | --- |"]
        text += [f"| {markdown(result.path)} | {markdown(result.note)} |" for result in results]
        text.append("")
    if found:
        text += ["Warnings:", ""]
        for finding in found:
            where = markdown(f"{finding.path}:{finding.line}")
            text.append(f"- {where} {markdown(finding.title)}: {markdown(finding.text)}")
        text.append("")
    with open(path, "a", encoding="utf-8") as file:
        file.write("\n".join(text))


def lines(values: list[str]) -> list[str]:
    """The entries of a repeatable option; a value may hold several, one per line, as the
    action's inputs do."""
    return [line.strip() for value in values for line in value.splitlines() if line.strip()]


def runs_pytest(command: list[str]) -> bool:
    return any(PurePosixPath(word).name in ("pytest", "py.test") for word in command)


def check(args: Namespace) -> int:
    if args.github and os.environ.get("GITHUB_EVENT_NAME") == "pull_request_target":
        raise Failure(
            "refusing to run on pull_request_target, where the pull request's code would run "
            "with the repository's secrets and a token that can write; use pull_request"
        )
    if not args.base.strip():
        raise Failure("--base is empty (the action sets it only on pull_request events)")
    try:
        command = shlex.split(args.command)
    except ValueError as exc:
        raise Failure(f"cannot split --command into words: {exc}") from exc
    if not command:
        raise Failure("--command is empty")
    pytest = args.runner == "pytest" or (args.runner == "auto" and runs_pytest(command))

    # In a subfolder, such as a project inside a larger repository, patterns and links are
    # relative to it, and paths from git relative to the top.
    where = git(Path(), "rev-parse", "--show-toplevel", "--show-prefix").stdout
    top, folder = os.fsdecode(where).split("\n")[:2]
    repo = Path(top)
    literal = re.sub(r"([*?[\\])", r"\\\1", folder)  # the folder's name is not a pattern
    globs = [literal + glob for glob in lines(args.tests) or DEFAULT_TESTS]
    support_globs = [literal + glob for glob in lines(args.support)]
    links = [relative(folder, path, "--link") for path in lines(args.link)]
    head = commit(repo, args.head)
    merge_base = git(repo, "merge-base", commit(repo, args.base), head, ok=(0, 1))
    base = merge_base.stdout.decode().strip()
    if not base:
        history = "in a shallow clone, fetch more of it"
        raise Failure(f"{args.base} and {args.head} have no common history ({history})")
    changes = changed_files(repo, base, head, globs)
    found = findings(repo, base, head, changes)
    if args.github:
        for finding in found:
            annotate("warning", finding.title, finding.text, finding.path, finding.line)
    merge = f"merge base of {args.base} and {args.head}"
    print(display(f"fails-first: base {base[:12]} ({merge}), head {head[:12]}"), flush=True)

    tests = [change for change in changes if change.status != "D"]
    paths = {change.path for change in tests}
    support = [
        change
        for change in changed_files(repo, base, head, support_globs)
        if change.status != "D" and change.mode in REGULAR_FILE and change.path not in paths
    ]
    results: list[Result] = []
    if not changes:
        status, result = 0, "no-tests"
        summary = "No test file was added or changed: nothing to run."
    elif not tests:
        status, result = 3, "inconclusive"
        summary = "The change only deletes test files, so no test shows what it does."
    elif len(tests) > args.max_files:
        status, result = 3, "inconclusive"
        changed = count(len(tests), "test file")
        summary = f"{changed} changed, more than --max-files {args.max_files}: none were run."
    else:
        results = run_tests(repo, base, head, tests, support, folder, command, links, pytest, args)
        status, result, summary = verdict(results)
    with verbatim(args.github, sys.stdout):
        report(results, found, summary)
    if args.github:
        if status:
            annotate("error", "fails-first", summary)
        caught = sum(result.state == "caught" for result in results)
        if output := os.environ.get("GITHUB_OUTPUT"):
            with open(output, "a", encoding="utf-8") as file:
                file.write(f"result={result}\ncaught={caught}\nwarnings={len(found)}\n")
        if step_summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            job_summary(step_summary, results, found, summary)
    return status


def positive(text: str) -> int:
    try:
        number = int(text)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"expected a whole number above 0, got {text!r}")
    return number


def package_version() -> str:
    try:
        return version("isumitjha-fails-first")
    except PackageNotFoundError:  # run straight from a checkout, as the action does
        return "unknown"


def stop(signum: int, _frame: FrameType | None) -> None:
    raise SystemExit(128 + signum)  # so that the worktrees are removed on a cancelled job


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fails-first",
        description="Run the test files that a change adds or edits on its head and, with only "
        "those files copied in, on its merge base with --base, each in a temporary git worktree. "
        "At least one must fail on base and pass on the head.",
        epilog="Exit status: 0 if a changed test file fails on base and passes on the head, or no "
        "test file changed; 1 if every changed test file passes on base; 2 on errors; 3 if none "
        "fails on base and some could not be checked.",
    )
    parser.add_argument("--base", required=True, help="the branch or commit the change is for")
    parser.add_argument("--head", default="HEAD", help="the commit with the change (default: HEAD)")
    parser.add_argument(
        "--command",
        required=True,
        help="the test command; each test file's path is added at the end. It is split into "
        "words like a shell would, but never run by one",
    )
    parser.add_argument(
        "--tests",
        action="append",
        default=[],
        metavar="GLOB",
        help="a pattern for test files, such as 'tests/**/test_*.py', instead of the defaults "
        "for pytest, Jest and Vitest (repeatable)",
    )
    parser.add_argument(
        "--support",
        action="append",
        default=[],
        metavar="GLOB",
        help="a pattern for other files the tests need, such as '**/conftest.py': changed ones "
        "are copied to base as well, but not run (repeatable)",
    )
    parser.add_argument(
        "--link",
        action="append",
        default=[],
        metavar="PATH",
        help="an untracked folder of the checkout, such as node_modules, to symlink into both "
        "worktrees (repeatable)",
    )
    parser.add_argument(
        "--runner",
        choices=("auto", "pytest", "other"),
        default="auto",
        help="pytest: exit codes 2 to 5 mean the tests could not run, not that they failed. "
        "auto (default) picks pytest when the command runs pytest",
    )
    parser.add_argument(
        "--timeout",
        type=positive,
        default=300,
        metavar="SECONDS",
        help="how long each run of the command may take (default: 300)",
    )
    parser.add_argument(
        "--max-files",
        type=positive,
        default=50,
        metavar="N",
        help="run nothing when more test files changed (default: 50)",
    )
    parser.add_argument(
        "--github",
        action="store_true",
        help="add GitHub annotations, log groups, outputs and a job summary",
    )
    parser.add_argument("--version", action="version", version=package_version())
    args = parser.parse_args(argv)
    previous = signal.signal(signal.SIGTERM, stop)
    try:
        return check(args)
    except Failure as exc:
        with verbatim(args.github, sys.stderr):
            print(f"fails-first: {display(str(exc))}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("fails-first: interrupted", file=sys.stderr)
        return 130
    finally:
        signal.signal(signal.SIGTERM, previous or signal.SIG_DFL)


if __name__ == "__main__":
    raise SystemExit(main())
