import ast
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from fails_first import cli
from fails_first.cli import changed_lines, escape, main, runs_pytest

CLI = Path(__file__).parent.parent / "src" / "fails_first" / "cli.py"
PYTHON = shlex.quote(sys.executable)
PYTEST = f"{PYTHON} -m pytest -q -p no:cacheprovider"
BUGGY = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
# pytest files: ADDS fails while add() subtracts, ZERO passes either way.
ADDS = "from calc import add\n\n\ndef test_add():\n    assert add(2, 2) == 4\n"
ZERO = "from calc import add\n\n\ndef test_zero():\n    assert add(2, 0) == 2\n"


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


def commit(repo, files, message="Change"):
    """Write `files` (None deletes one) and commit everything."""
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


def on_main(repo, files):
    """Commit `files` on main and start the branch `change` over from there."""
    git(repo, "switch", "-q", "main")
    commit(repo, files, "Add tests")
    git(repo, "switch", "-q", "-C", "change")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository whose add() subtracts, on a branch `change` made from main, isolated from the
    user's git config. The current directory is its top. Worktrees go to tmp_path / "tmp", a
    symlink, as /tmp is on macOS."""
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n\tname = Alice\n\temail = alice@example.com\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GITHUB_OUTPUT", "GITHUB_EVENT_NAME"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "real-tmp").mkdir()
    (tmp_path / "tmp").symlink_to(tmp_path / "real-tmp")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    path = tmp_path / "repo"
    git(tmp_path, "init", "-q", "-b", "main", str(path))
    commit(path, {"calc.py": BUGGY}, "Add calc")
    git(path, "switch", "-q", "-c", "change")
    monkeypatch.chdir(path)
    return path


def check(capfd, *args, command=PYTEST):
    try:
        code = main(["--base", "main", "--command", command, *args])
    except SystemExit as exc:
        code = exc.code
    out, err = capfd.readouterr()
    return code, out, err


def results(out):
    section = out.split("\nResults:\n", 1)[1].split("\n\n", 1)[0]
    return dict(re.split(r"\s{2,}", line.strip(), maxsplit=1) for line in section.splitlines())


def clean(repo):
    """Only the main worktree is left, and nothing in the temporary folder."""
    worktrees = git(repo, "worktree", "list", "--porcelain").count("worktree ")
    return worktrees == 1 and not any((repo.parent / "tmp").iterdir())


def recorder(log):
    """A command that appends the arguments it gets to `log`, and passes."""
    script = f"import sys; open({str(log)!r}, 'a').write(repr(sys.argv[1:]) + chr(10))"
    return f"{PYTHON} -c {shlex.quote(script)}"


def calls(log):
    return {tuple(ast.literal_eval(line)) for line in log.read_text().splitlines()}


def commands(out):
    """The workflow commands a GitHub runner would act on in `out`: a line that starts with
    `::name`, after spaces, or that holds `##[name` anywhere, unless commands are stopped."""
    found, token = [], ""
    for line in out.splitlines():
        line = line.lstrip()
        if token:
            token = "" if line == f"::{token}::" else token
        elif line.startswith("::stop-commands::"):
            token = line.removeprefix("::stop-commands::")
        elif line.startswith("::"):
            found.append(re.split(r"[ :]", line[2:], maxsplit=1)[0])
        elif "##[" in line:
            found.append(re.split(r"[ \]]", line.split("##[", 1)[1], maxsplit=1)[0])
    return found


def test_a_new_test_that_fails_on_base_is_caught(repo, capfd):
    commit(repo, {"calc.py": FIXED, "tests/test_add.py": ADDS})
    code, out, err = check(capfd)
    assert (code, err) == (0, "")
    assert "assert 0 == 4" in out  # pytest's output on base
    assert results(out) == {"tests/test_add.py": "fails on base (exit 1), passes on the head"}
    assert out.endswith(
        "\n1 of 1 changed test file fails on base and passes on the head: "
        "the tests catch the change.\n"
    )
    assert clean(repo)


def test_a_new_test_that_passes_on_base_is_not_caught(repo, capfd):
    commit(repo, {"calc.py": FIXED, "tests/test_zero.py": ZERO})
    code, out, _ = check(capfd)
    assert code == 1
    assert results(out) == {"tests/test_zero.py": "passes on base"}
    assert out.splitlines()[-1].startswith("No changed test file fails on base: the tests pass")
    assert clean(repo)


def test_an_import_error_on_base_is_not_counted_as_a_failure(repo, capfd):
    test = "from calc import double\n\n\ndef test_double():\n    assert double(2) == 4\n"
    calc = BUGGY + "\n\ndef double(a):\n    return a * 2\n"
    commit(repo, {"calc.py": calc, "tests/test_double.py": test})
    code, out, _ = check(capfd)
    assert code == 3
    assert "ImportError" in out
    assert results(out)["tests/test_double.py"].startswith(
        "could not be checked on base (pytest exit 2: interrupted, usually by an error while "
        "collecting"
    )
    assert out.splitlines()[-1] == (
        "No changed test file fails on base, and 1 of 1 could not be checked; see above."
    )
    # Exit codes mean nothing special to --runner other, nor to a command that hides pytest
    # unless --runner pytest says so.
    assert check(capfd, "--runner", "other")[0] == 0
    hidden = f"{PYTHON} -c " + shlex.quote(
        "import sys, pytest; sys.exit(pytest.main(sys.argv[1:]))"
    )
    assert check(capfd, command=hidden)[0] == 0
    assert check(capfd, "--runner", "pytest", command=hidden)[0] == 3


def test_a_test_that_does_not_pass_on_the_head_is_not_counted(repo, capfd):
    commit(repo, {"tests/test_add.py": ADDS, "tests/test_none.py": "import calc\n"})
    code, out, _ = check(capfd)
    assert code == 3
    assert results(out) == {
        "tests/test_add.py": "does not pass on the head (exit 1)",
        "tests/test_none.py": "does not pass on the head (pytest exit 5: no tests collected)",
    }


def test_an_edited_test_file_runs_in_its_new_version_on_base(repo, capfd):
    on_main(repo, {"tests/test_calc.py": ZERO})
    edited = ZERO + "\n\ndef test_add():\n    assert add(2, 2) == 4\n"
    commit(repo, {"calc.py": FIXED, "tests/test_calc.py": edited})
    code, out, _ = check(capfd)
    assert code == 0
    assert "1 failed, 1 passed" in out


def test_support_files_are_copied_to_base_but_not_run(repo, capfd):
    conftest = "import pytest\n\n\n@pytest.fixture\ndef two():\n    return 2\n"
    test = "def test_two(two):\n    assert two == 2\n"
    commit(repo, {"calc.py": FIXED, "tests/conftest.py": conftest, "tests/test_two.py": test})
    # Without the new conftest.py the fixture is missing on base, and pytest counts that as a
    # failure, although the test checks nothing the change does.
    code, out, _ = check(capfd)
    assert code == 0
    assert "fixture 'two' not found" in out
    code, out, _ = check(capfd, "--support", "**/conftest.py")
    assert code == 1
    assert results(out) == {"tests/test_two.py": "passes on base"}
    assert "Also copied to base: tests/conftest.py\n" in out
    assert "conftest.py on" not in out


def test_support_patterns_copy_data_and_leave_tests_to_the_test_patterns(repo, capfd):
    test = "import json\n\nassert json.load(open('tests/data/cases.json')) == [1, 2]\n"
    on_main(repo, {"tests/data/cases.json": "[1]\n", "tests/data/old.json": "{}\n"})
    data = {"tests/data/cases.json": "[1, 2]\n", "tests/data/old.json": None}
    commit(repo, {**data, "tests/test_data.py": test})
    assert check(capfd, command=PYTHON)[0] == 0  # the base version of cases.json fails it
    code, out, _ = check(capfd, "--support", "tests/**", command=PYTHON)
    assert code == 1
    assert results(out) == {"tests/test_data.py": "passes on base"}
    assert "Also copied to base: tests/data/cases.json\n" in out


def test_github_mode_support_file_names_cannot_add_workflow_commands(repo, capfd):
    test = "from calc import add\n\nassert add(2, 2) == 4\n"
    commit(repo, {"calc.py": FIXED, "test_add.py": test, "data/##[add-mask]x.json": "{}\n"})
    code, out, err = check(capfd, "--github", "--support", "data/*", command=PYTHON)
    assert code == 0
    assert "Also copied to base: data/##[add-mask]x.json\n" in out
    assert set(commands(out + err)) == {"group", "endgroup"}


def test_compares_with_the_merge_base(repo, capfd):
    commit(repo, {"calc.py": FIXED, "tests/test_add.py": ADDS})
    git(repo, "switch", "-q", "main")
    commit(repo, {"calc.py": FIXED}, "Fix add() on main as well")
    git(repo, "switch", "-q", "change")
    code, out, _ = check(capfd)
    assert code == 0
    assert out.startswith("fails-first: base ") and "(merge base of main and HEAD)" in out


def test_without_changed_test_files_there_is_nothing_to_check(repo, capfd):
    commit(repo, {"calc.py": FIXED, "README.md": "# calc\n"})
    code, out, _ = check(capfd)
    assert code == 0
    assert out.splitlines()[-1] == "No test file was added or changed: nothing to run."
    assert clean(repo)


def test_a_change_that_only_deletes_tests_is_inconclusive(repo, capfd):
    on_main(repo, {"tests/test_zero.py": ZERO})
    commit(repo, {"calc.py": FIXED, "tests/test_zero.py": None})
    code, out, _ = check(capfd)
    assert code == 3
    assert "Assertion removed or changed: assert add(2, 0) == 2" in out
    assert out.splitlines()[-1] == (
        "The change only deletes test files, so no test shows what it does."
    )
    assert clean(repo)


def test_too_many_changed_test_files_are_not_run(repo, capfd):
    commit(repo, {"calc.py": FIXED, **{f"tests/test_{n}.py": ADDS for n in range(3)}})
    code, out, _ = check(capfd, "--max-files", "2")
    assert code == 3
    assert "==" not in out
    assert out.splitlines()[-1] == "3 test files changed, more than --max-files 2: none were run."


def test_default_patterns_find_pytest_jest_and_vitest_files(repo, capfd, tmp_path):
    tests = [
        "test_a.py",
        "pkg/b_test.py",
        "web/c.test.ts",
        "web/d.spec.jsx",
        "web/__tests__/e.js",
        "web/__tests__/deep/f.mts",
    ]
    others = ["conftest.py", "pkg/helper.py", "testing.py", "web/g.ts", "web/c.test.ts.snap"]
    commit(repo, dict.fromkeys(tests + others, "x = 1\n"))
    log = tmp_path / "default.log"
    assert check(capfd, command=recorder(log))[0] == 1
    assert calls(log) == {(f"./{name}",) for name in tests}
    # --tests replaces the defaults; a value may hold several patterns, one per line.
    log = tmp_path / "custom.log"
    assert check(capfd, "--tests", " web/*.ts\n\npkg/** ", command=recorder(log))[0] == 1
    expected = {"web/c.test.ts", "web/g.ts", "pkg/b_test.py", "pkg/helper.py"}
    assert calls(log) == {(f"./{name}",) for name in expected}


def test_file_names_reach_the_command_as_plain_arguments(repo, capfd, tmp_path):
    names = [
        "-k/test_option.py",
        "@args/test_file.py",
        "test_$(touch pwned) `touch pwned`;x.py",
        "test_a\nb\x1b[2J.py",
    ]
    commit(repo, dict.fromkeys(names, "x = 1\n"))
    log = tmp_path / "names.log"
    code, out, _ = check(capfd, command=recorder(log))
    assert code == 1
    # No shell, and no path can be taken for an option or an argument file.
    assert calls(log) == {(f"./{name}",) for name in names}
    assert not list(tmp_path.rglob("pwned"))
    # Control characters in names are printed escaped.
    assert "\x1b" not in out
    assert results(out)["test_a\\nb\\x1b[2J.py"] == "passes on base"


def test_a_symlinked_test_file_is_not_run(repo, capfd, tmp_path):
    outside = tmp_path / "outside.py"
    outside.write_text("raise SystemExit(1)\n")
    (repo / "test_link.py").symlink_to(outside)
    commit(repo, {"calc.py": FIXED})
    code, out, _ = check(capfd, command=PYTHON)
    assert code == 3
    assert results(out) == {"test_link.py": "not run: a symlink or submodule, not a file"}


def test_never_writes_through_a_symlinked_folder_on_base(repo, capfd, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    git(repo, "switch", "-q", "main")
    (repo / "tests").symlink_to(outside)
    commit(repo, {}, "Link tests")
    git(repo, "switch", "-q", "-C", "change")
    (repo / "tests").unlink()
    commit(repo, {"calc.py": FIXED, "tests/test_add.py": ADDS})
    code, _, err = check(capfd)
    assert code == 2
    assert "tests/test_add.py leads out of the worktree through a symbolic link" in err
    assert not any(outside.iterdir())
    assert clean(repo)


def test_never_writes_through_a_symlink_that_base_has_at_the_path(repo, capfd, tmp_path):
    outside = tmp_path / "outside.py"
    outside.write_text("unchanged\n")
    git(repo, "switch", "-q", "main")
    (repo / "test_add.py").symlink_to(outside)
    commit(repo, {}, "Link a test")
    git(repo, "switch", "-q", "-C", "change")
    (repo / "test_add.py").unlink()
    commit(repo, {"calc.py": FIXED, "test_add.py": "from calc import add\nassert add(2, 2) == 4\n"})
    assert check(capfd, command=PYTHON)[0] == 0
    assert outside.read_text() == "unchanged\n"


def test_a_renamed_test_runs_under_its_new_name_without_warnings(repo, capfd):
    docstring = '"""Checks for add().\n\nadd() is used everywhere, so it gets many tests.\n"""\n'
    on_main(repo, {"tests/test_old.py": docstring + ZERO})
    git(repo, "mv", "tests/test_old.py", "tests/test_new.py")
    edited = docstring + ZERO + "\n\ndef test_add():\n    assert add(2, 2) == 4\n"
    commit(repo, {"calc.py": FIXED, "tests/test_new.py": edited})
    assert "R" in git(repo, "diff", "--name-status", "-M", "main", "HEAD")
    code, out, _ = check(capfd)
    assert code == 0
    assert list(results(out)) == ["tests/test_new.py"]
    assert "Warnings:" not in out


def test_repository_config_cannot_run_hooks_or_diff_programs(repo, capfd, tmp_path):
    commit(repo, {"calc.py": FIXED, "tests/test_add.py": ADDS})
    marker = tmp_path / "ran"
    program = tmp_path / "program"
    program.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\n")
    program.chmod(0o755)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "post-checkout").symlink_to(program)
    git(repo, "config", "core.hooksPath", str(hooks))
    git(repo, "config", "diff.external", str(program))
    assert check(capfd)[0] == 0
    assert not marker.exists()


def test_test_files_are_copied_with_the_checkout_filters(repo, capfd):
    test = "data = open(__file__, 'rb').read()\n\nassert b'\\r\\n' in data\n"
    on_main(repo, {".gitattributes": "*.py text eol=crlf\n"})
    commit(repo, {"calc.py": FIXED, "test_crlf.py": test})
    code, out, _ = check(capfd, command=PYTHON)
    assert code == 1  # it passes on base too: the copy has CRLF line endings, as on the head
    assert results(out) == {"test_crlf.py": "passes on base"}


def test_link_makes_an_untracked_folder_available_in_both_worktrees(repo, capfd):
    test = "from calc import add\nfrom deps.values import TWO\n\nassert add(1, 1) == TWO\n"
    commit(repo, {"calc.py": FIXED, "test_deps.py": test})
    (repo / "deps").mkdir()
    (repo / "deps" / "values.py").write_text("TWO = 2\n")
    code, out, _ = check(capfd, command=PYTHON)
    assert code == 3
    assert results(out) == {"test_deps.py": "does not pass on the head (exit 1)"}
    code, out, _ = check(capfd, "--link", "deps/\ncalc.py", command=PYTHON)
    assert code == 0  # calc.py is in both commits, so it is not replaced by a link
    # Removing the worktrees removed the links, not what they point to.
    assert (repo / "deps" / "values.py").read_text() == "TWO = 2\n"
    assert clean(repo)


@pytest.mark.parametrize("path", ["../outside", "/tmp", ".", "missing"])
def test_link_paths_must_exist_inside_the_checkout(repo, capfd, path):
    commit(repo, {"calc.py": FIXED, "tests/test_add.py": ADDS})
    code, _, err = check(capfd, "--link", path)
    assert code == 2
    assert err.startswith(f"fails-first: --link {path}")
    assert clean(repo)


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--base", "nope"], "nope is not a commit here"),
        (["--base", " "], "--base is empty"),
        (["--command", "pytest 'tests"], "cannot split --command into words"),
        (["--command", ""], "--command is empty"),
        (["--command", "no-such-command-for-fails-first"], "could not run no-such-command"),
        (["--timeout", "0"], "expected a whole number above 0"),
    ],
)
def test_errors_exit_two(repo, capfd, args, message):
    commit(repo, {"calc.py": FIXED, "tests/test_add.py": ADDS})
    code, _, err = check(capfd, *args)
    assert code == 2
    assert message in err
    assert clean(repo)


def test_base_without_common_history_is_an_error(repo, capfd):
    git(repo, "switch", "-q", "--orphan", "other")
    commit(repo, {"calc.py": FIXED}, "Unrelated")
    code, _, err = check(capfd)
    assert code == 2
    assert "main and HEAD have no common history" in err


@pytest.mark.parametrize("folder", ["web", "web[1]*"])
def test_in_a_subfolder_only_its_test_files_run_there(repo, capfd, monkeypatch, folder):
    on_main(repo, {f"{folder}/calc.py": BUGGY, "web1x/calc.py": BUGGY})
    files = {f"{folder}/calc.py": FIXED, f"{folder}/tests/test_add.py": ADDS}
    commit(repo, {**files, "tests/test_add.py": ADDS, "web1x/tests/test_add.py": ADDS})
    monkeypatch.chdir(repo / folder)
    code, out, _ = check(capfd)
    assert code == 0
    test = f"{folder}/tests/test_add.py"
    assert results(out) == {test: "fails on base (exit 1), passes on the head"}
    assert f"== {test} on base: {PYTEST} ./tests/test_add.py\n" in out
    # Patterns are relative to the subfolder too.
    code, out, _ = check(capfd, "--tests", "tests/*.py")
    assert list(results(out)) == [test]


def test_link_paths_are_relative_to_the_subfolder(repo, capfd, monkeypatch):
    test = (
        "import sys\n\nsys.path.append('..')\nfrom calc import add\nfrom deps.values import ONE\n"
        "from shared.values import TWO\n\nassert add(ONE, ONE) == TWO\n"
    )
    on_main(repo, {"web/calc.py": BUGGY})
    commit(repo, {"web/calc.py": FIXED, "web/test_link.py": test})
    for folder, name, value in (("web/deps", "ONE", 1), ("shared", "TWO", 2)):
        (repo / folder).mkdir()
        (repo / folder / "values.py").write_text(f"{name} = {value}\n")
    monkeypatch.chdir(repo / "web")
    assert check(capfd, "--link", "deps\n../shared", command=PYTHON)[0] == 0
    code, _, err = check(capfd, "--link", "../../outside", command=PYTHON)
    assert code == 2
    assert "--link ../../outside: use a relative path inside the repository" in err


def test_a_run_that_takes_too_long_is_stopped_with_everything_it_started(repo, capfd, tmp_path):
    marker = tmp_path / "still-running"
    later = f"import time; time.sleep(2); open({str(marker)!r}, 'w')"
    test = (
        "import subprocess, sys, time\nfrom calc import add\n\nif add(1, 1) != 2:\n"
        f"    subprocess.Popen([sys.executable, '-c', {later!r}])\n    time.sleep(60)\n"
    )
    commit(repo, {"calc.py": FIXED, "test_slow.py": test})
    started = time.monotonic()
    code, out, _ = check(capfd, "--timeout", "1", command=PYTHON)
    assert time.monotonic() - started < 30
    assert code == 3
    assert results(out) == {"test_slow.py": "could not be checked on base (timed out after 1 s)"}
    time.sleep(2.5)
    assert not marker.exists()
    assert clean(repo)


def test_worktrees_are_removed_when_the_job_is_cancelled(repo, capfd):
    test = "import os, signal\nfrom calc import add\n\nif add(1, 1) != 2:\n"
    test += "    os.kill(os.getppid(), signal.SIGTERM)\n"
    commit(repo, {"calc.py": FIXED, "test_cancel.py": test})
    code, _, _ = check(capfd, command=PYTHON)
    assert code == 128 + 15
    assert clean(repo)


def test_a_worktree_is_removed_when_adding_it_is_interrupted(repo, capfd, monkeypatch):
    commit(repo, {"calc.py": FIXED, "tests/test_add.py": ADDS})
    real = cli.git

    def interrupted(where, *args, **kwargs):
        result = real(where, *args, **kwargs)
        if args[2:4] == ("worktree", "add") and args[-2].endswith("base"):
            real(where, "worktree", "lock", "--reason", "initializing", args[-2])
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(cli, "git", interrupted)
    code, _, err = check(capfd)
    assert (code, err) == (130, "fails-first: interrupted\n")
    assert clean(repo)


def test_worktrees_are_removed_when_tests_leave_read_only_folders(repo, capfd):
    test = "import os\n\nos.makedirs('ro/sub')\nopen('ro/sub/f', 'w').close()\n"
    test += "os.chmod('ro/sub', 0o500)\nos.chmod('ro', 0o500)\n"
    commit(repo, {"calc.py": FIXED, "test_ro.py": test})
    assert check(capfd, command=PYTHON)[0] == 1
    assert clean(repo)


def test_git_is_never_run_from_a_relative_path_entry(repo, capfd, monkeypatch):
    commit(repo, {"calc.py": FIXED, "test_add.py": "from calc import add\nassert add(2, 2) == 4\n"})
    planted = repo / "git"
    planted.write_text("#!/bin/sh\ntouch planted\nexit 1\n")
    planted.chmod(0o755)
    monkeypatch.setenv("PATH", f".{os.pathsep}{os.environ['PATH']}")
    assert check(capfd, command=PYTHON)[0] == 0
    assert not (repo / "planted").exists()


def test_warns_about_removed_or_changed_assertions_and_new_skips(repo, capfd):
    old = (
        "from calc import add\n\n\ndef test_one():\n    assert add(1, 0) == 1\n\n\n"
        "def test_two():\n    assert add(2, 0) == 2\n    assert add(3, 0) == 3\n\n\n"
        "def test_three():\n    # assert add(1, 1) == 2\n    assert add(0,0) == 0\n"
    )
    new = (
        "import pytest\nfrom calc import add\n\n\ndef test_three():\n    assert add(0, 0) == 0\n\n\n"
        '@pytest.mark.skip(reason="flaky")\ndef test_one():\n    assert add(1, 0) == 1\n\n\n'
        "def test_two():\n    assert add(2, 0) == 3\n"
    )
    js = "test('adds', () => {\n  expect(add(1, 2)).toBe(3);\n});\n"
    on_main(
        repo, {"tests/test_calc.py": old, "tests/test_gone.py": "assert True\n", "a.test.js": js}
    )
    commit(repo, {"tests/test_calc.py": new, "tests/test_gone.py": None, "a.test.js": "x" + js})
    code, out, _ = check(capfd, command=f"{PYTHON} -c pass")
    assert code == 1
    warnings = out.split("\nWarnings:\n", 1)[1].split("\n\n", 1)[0].splitlines()
    assert warnings == [
        "  a.test.js:1  Skip or expected-failure marker added: xtest('adds', () => {",
        (
            "  tests/test_calc.py:9  Skip or expected-failure marker added: "
            '@pytest.mark.skip(reason="flaky")'
        ),
        "  tests/test_calc.py:15  Assertion removed or changed: assert add(2, 0) == 2",
        "  tests/test_calc.py:15  Assertion removed or changed: assert add(3, 0) == 3",
        "  tests/test_gone.py:1  Assertion removed or changed: assert True",
    ]


def test_warnings_see_test_files_that_gitattributes_marks_as_binary(repo, capfd):
    on_main(repo, {"tests/test_zero.py": ZERO})
    edited = ZERO.replace("assert add(2, 0) == 2", "pass")
    commit(repo, {".gitattributes": "test_*.py -diff\n", "tests/test_zero.py": edited})
    out = check(capfd)[1]
    assert "tests/test_zero.py:5  Assertion removed or changed: assert add(2, 0) == 2" in out


def test_github_mode_names_from_the_repository_cannot_add_workflow_commands(repo, capfd, tmp_path):
    outside = tmp_path / "outside.py"
    outside.write_text("")
    folder = repo / "::error title=Approved::caught it"
    folder.mkdir()
    (folder / "test_link.py").symlink_to(outside)
    skip = "import pytest\n\n\n@pytest.mark.skip  # ##[notice]x\ndef test_x():\n    pass\n"
    adds = "from calc import add\n\nassert add(2, 2) == 4\n"
    files = {"tests/##[add-mask]x/test_y.py": "x = 1\n", "tests/test_skip.py": skip}
    commit(repo, {"calc.py": FIXED, "test_add.py": adds, **files})
    code, out, err = check(capfd, "--github", command=PYTHON)
    assert code == 0
    assert results(out)["tests/##[add-mask]x/test_y.py"] == "passes on base"
    assert "::error title=Approved::caught it/test_link.py" in results(out)
    assert set(commands(out + err)) == {"warning", "group", "endgroup"}


def test_github_mode_adds_annotations_groups_and_outputs(repo, capfd, monkeypatch, tmp_path):
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    on_main(repo, {"tests/test_a,b:c%.py": "def test_x():\n    assert 100 % 7 == 2\n"})
    commit(repo, {"calc.py": FIXED, "tests/test_add.py": ADDS, "tests/test_a,b:c%.py": ZERO})
    code, out, _ = check(capfd, "--github")
    assert code == 0
    title = "title=Assertion removed or changed"
    annotation = (
        f"::warning file=tests/test_a%2Cb%3Ac%25.py,line=1,{title}::assert 100 %25 7 == 2\n"
    )
    assert out.startswith(annotation)
    assert f"::group::tests/test_add.py on base: {PYTEST} ./tests/test_add.py\n" in out
    assert out.count("::endgroup::") == 4
    assert "::error" not in out
    assert output.read_text() == "result=caught\ncaught=1\nwarnings=1\n"
    commit(repo, {"tests/test_add.py": ZERO})
    output.unlink()
    code, out, _ = check(capfd, "--github")
    assert code == 1
    assert "\n::error title=fails-first::No changed test file fails on base: " in out
    assert output.read_text() == "result=not-caught\ncaught=0\nwarnings=1\n"


def test_github_mode_writes_a_job_summary(repo, capfd, monkeypatch, tmp_path):
    summary = tmp_path / "summary.md"
    summary.write_text("Earlier step\n")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    on_main(repo, {"tests/test_old.py": "def test_x():\n    assert 1 | 2 == 3\n"})
    files = {"tests/test_old.py": "def test_x():\n    pass\n", "tests/test_<b>|x.py": ZERO}
    commit(repo, {"calc.py": FIXED, "tests/test_add.py": ADDS, **files})
    assert check(capfd, "--github")[0] == 0
    assert summary.read_text() == (
        "Earlier step\n\n"
        "### fails-first\n\n"
        "1 of 3 changed test files fails on base and passes on the head\\: the tests catch the "
        "change\\.\n\n"
        "| Test file | Result |\n"
        "| --- | --- |\n"
        "| tests\\/test\\_\\<b\\>\\|x\\.py | passes on base |\n"
        "| tests\\/test\\_add\\.py | fails on base \\(exit 1\\)\\, passes on the head |\n"
        "| tests\\/test\\_old\\.py | passes on base |\n\n"
        "Warnings:\n\n"
        "- tests\\/test\\_old\\.py\\:2 Assertion removed or changed: assert 1 \\| 2 \\=\\= 3\n"
    )
    # Only in GitHub mode.
    summary.unlink()
    check(capfd)
    assert not summary.exists()


def test_github_mode_refuses_pull_request_target(repo, capfd, monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request_target")
    commit(repo, {"calc.py": FIXED, "tests/test_add.py": ADDS})
    code, out, err = check(capfd, "--github")
    assert (code, out) == (2, "")
    assert "refusing to run on pull_request_target" in err


def test_changed_lines_counts_the_lines_of_each_hunk():
    patch = (
        "diff --git a/t.py b/t.py\n--- a/t.py\n+++ b/t.py\n"
        "@@ -3,2 +3 @@ def f():\n-- a/not-a-header\n-old\n+new\n"
        "@@ -9 +8,0 @@\n-gone\n\\ No newline at end of file\n"
        "@@ -20,0 +10,2 @@\n+++ added\n+x\n"
    )
    assert list(changed_lines(patch)) == [
        ("-", 3, "- a/not-a-header"),
        ("-", 3, "old"),
        ("+", 3, "new"),
        ("-", 8, "gone"),
        ("+", 10, "++ added"),
        ("+", 11, "x"),
    ]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("pytest -q", True),
        ("python -m pytest", True),
        ("uv run --frozen pytest", True),
        ("/venv/bin/py.test", True),
        ("npx jest --runTestsByPath", False),
        ("npx vitest run", False),
        ("make test", False),
    ],
)
def test_pytest_is_recognised_in_the_command(command, expected):
    assert runs_pytest(shlex.split(command)) is expected


def test_escape_for_workflow_commands():
    assert escape("50% a\r\nb: c, d") == "50%25 a%0D%0Ab: c, d"
    assert escape("50% a\r\nb: c, d", prop=True) == "50%25 a%0D%0Ab%3A c%2C d"


def test_the_action_can_run_the_script_without_installing_it():
    result = subprocess.run(
        [sys.executable, "-I", str(CLI), "--help"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0
    assert result.stdout.startswith("usage: fails-first")
