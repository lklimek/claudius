"""Tests for scripts/branch_rebase.py — backup, rebase, range-diff, lease, test.

Real temp repos with a local file remote; ``gh`` is injected. Invariants: the
script never pushes, refuses unsafe starting states before touching history,
and leaves a conflict recoverable.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import branch_rebase as br  # noqa: E402

GIT_ISOLATION = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_AUTHOR_NAME": "T",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "T",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}
LINES = "".join(f"line{i}\n" for i in range(1, 11))


def git(cwd: Path, *args: str, check: bool = True) -> str:
    return subprocess.run(
        ["git", "-c", "init.defaultBranch=main", *args],
        cwd=cwd,
        check=check,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_ISOLATION},
    ).stdout.strip()


def commit(cwd: Path, name: str, text: str, msg: str) -> str:
    (cwd / name).write_text(text, encoding="utf-8")
    git(cwd, "add", name)
    git(cwd, "commit", "-qm", msg)
    return git(cwd, "rev-parse", "HEAD")


class FakeGh:
    """Not in a local stack, no PR — unless told otherwise."""

    def __init__(
        self,
        stack=(2, "", "not part of a stack"),
        pr=(1, "", "no pull requests found"),
        graphql=(0, '{"stack":null}', ""),
    ):
        self.answers = {"stack": stack, "pr": pr, "api": graphql}
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], cwd: str):
        self.calls.append(args)
        return self.answers[args[0]]


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    for key, value in GIT_ISOLATION.items():
        monkeypatch.setenv(key, value)


@pytest.fixture
def repo(tmp_path: Path) -> dict:
    """origin/main + clone on pushed `feature` (two commits); base then moves."""
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q")
    commit(origin, "a.txt", LINES, "one")
    git(tmp_path, "clone", "-q", str(origin), "work")
    work = tmp_path / "work"
    git(work, "switch", "-qc", "feature")
    commit(work, "a.txt", LINES.replace("line2\n", "LINE2\n"), "feat a")
    commit(work, "f.txt", "f\n", "feat f")
    git(work, "push", "-qu", "origin", "feature")
    return {"tmp": tmp_path, "origin": origin, "work": work}


def move_base(repo: dict, name: str = "b.txt", text: str = "b\n") -> None:
    commit(repo["origin"], name, text, "base moved")
    git(repo["work"], "fetch", "-q", "origin")


def run(capsys, repo: dict, *argv: str, gh=None) -> tuple[int, str]:
    code = br.main(["-C", str(repo["work"]), *argv], gh or FakeGh())
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def head(repo: dict) -> str:
    return git(repo["work"], "rev-parse", "HEAD")


def test_clean_rebase_reports_identical_and_lease(repo: dict, capsys) -> None:
    move_base(repo)
    old, remote = head(repo), git(repo["origin"], "rev-parse", "feature")
    code, out = run(capsys, repo, "origin/main")
    assert code == 0
    new = head(repo)
    assert (
        new != old
        and git(repo["work"], "merge-base", "--is-ancestor", "origin/main", "HEAD")
        == ""
    )
    assert f"old {old[:12]}" in out and f"new {new[:12]}" in out
    assert "range-diff: 2 identical, 0 changed, 0 dropped, 0 added" in out
    assert "patch: unchanged" in out
    assert f"lease: {remote}" in out
    backup = next(
        line.split()[1] for line in out.splitlines() if line.startswith("backup:")
    )
    assert git(repo["work"], "rev-parse", backup) == old
    assert git(repo["origin"], "rev-parse", "feature") == remote  # never pushes


def test_context_change_is_reported_as_changed(repo: dict, capsys) -> None:
    move_base(repo, "a.txt", LINES.replace("line4\n", "LINE4\n"))
    code, out = run(capsys, repo, "origin/main")
    assert code == 0
    assert "1 identical, 1 changed" in out
    assert "patch: CHANGED a.txt" in out


def test_commit_already_in_base_is_dropped(repo: dict, capsys) -> None:
    move_base(repo, "f.txt", "f\n")
    code, out = run(capsys, repo, "origin/main")
    assert code == 0
    assert "1 dropped" in out
    assert "patch: CHANGED f.txt" in out


def test_onto_form_rebases_only_own_commits(repo: dict, capsys) -> None:
    work = repo["work"]
    parent = git(work, "rev-parse", "HEAD~1")  # "feat a" plays the parent layer
    move_base(repo)
    code, out = run(capsys, repo, "origin/main", "--old-base", parent)
    assert code == 0
    assert "range-diff: 1 identical" in out
    assert git(work, "log", "--format=%s", "origin/main..HEAD") == "feat f"


def test_conflict_leaves_recoverable_state(repo: dict, capsys) -> None:
    old = head(repo)
    move_base(repo, "a.txt", LINES.replace("line2\n", "base2\n"))
    code, out = run(capsys, repo, "origin/main")
    assert code == br.EXIT_CONFLICT
    assert "a.txt" in out
    assert "rebase --continue" in out and "rebase --abort" in out
    assert (
        Path(git(repo["work"], "rev-parse", "--absolute-git-dir")) / "rebase-merge"
    ).exists()
    git(repo["work"], "rebase", "--abort")
    assert head(repo) == old


@pytest.mark.parametrize("branch", ["main", "master", "dev", "v1.2-dev"])
def test_refuses_base_branches(repo: dict, capsys, branch: str) -> None:
    git(repo["work"], "switch", "-qC", branch)
    old = head(repo)
    code, out = run(capsys, repo, "origin/main")
    assert code == br.EXIT_REFUSED
    assert "base branch" in out
    assert head(repo) == old


def test_refuses_dirty_tree(repo: dict, capsys) -> None:
    move_base(repo)
    (repo["work"] / "f.txt").write_text("dirty\n", encoding="utf-8")
    old = head(repo)
    code, out = run(capsys, repo, "origin/main")
    assert code == br.EXIT_REFUSED and "dirty" in out
    assert head(repo) == old


def test_refuses_operation_in_progress(repo: dict, capsys) -> None:
    move_base(repo, "a.txt", LINES.replace("line2\n", "base2\n"))
    git(repo["work"], "rebase", "origin/main", check=False)
    code, out = run(capsys, repo, "origin/main")
    assert code == br.EXIT_REFUSED and "in progress" in out


def test_refuses_native_stack_local(repo: dict, capsys) -> None:
    move_base(repo)
    code, out = run(capsys, repo, "origin/main", gh=FakeGh(stack=(0, "{}", "")))
    assert code == br.EXIT_REFUSED and "stacked-prs.md" in out


def test_gh_stack_auto_install_is_not_membership(repo: dict, capsys) -> None:
    """A first `gh stack` call may only install the extension and exit 0."""
    move_base(repo)
    gh = FakeGh(stack=(0, "", "Successfully installed github/gh-stack\n"))
    code, out = run(capsys, repo, "origin/main", gh=gh)
    assert code == br.EXIT_REFUSED and "unknown" in out and "installed" in out
    code, out = run(capsys, repo, "origin/main", "--assume-not-stacked", gh=gh)
    assert code == 0


def test_refuses_native_stack_on_github(repo: dict, capsys) -> None:
    move_base(repo)
    gh = FakeGh(
        pr=(0, '{"number":7,"url":"https://github.com/o/r/pull/7"}', ""),
        graphql=(0, '{"stack":{"number":3}}', ""),
    )
    code, out = run(capsys, repo, "origin/main", gh=gh)
    assert code == br.EXIT_REFUSED and "native stack" in out
    assert "o=o" in gh.calls[-1] and "n=7" in gh.calls[-1]


def test_unknown_stack_membership_refuses_unless_asserted(repo: dict, capsys) -> None:
    move_base(repo)
    gh = FakeGh(stack=(1, "", 'unknown command "stack"'))
    code, out = run(capsys, repo, "origin/main", gh=gh)
    assert code == br.EXIT_REFUSED and "unknown" in out
    code, out = run(capsys, repo, "origin/main", "--assume-not-stacked", gh=gh)
    assert code == 0


def test_refuses_when_remote_has_unintegrated_commits(repo: dict, capsys) -> None:
    git(repo["tmp"], "clone", "-q", "-b", "feature", str(repo["origin"]), "other")
    commit(repo["tmp"] / "other", "o.txt", "o\n", "someone else")
    git(repo["tmp"] / "other", "push", "-q", "origin", "feature")
    move_base(repo)
    old = head(repo)
    code, out = run(capsys, repo, "origin/main")
    assert code == br.EXIT_REFUSED and "not in local history" in out
    assert head(repo) == old


def test_refuses_when_remote_unreachable(repo: dict, capsys) -> None:
    move_base(repo)
    git(repo["work"], "remote", "set-url", "origin", str(repo["tmp"] / "gone"))
    old = head(repo)
    code, out = run(capsys, repo, "origin/main")
    assert code == br.EXIT_REFUSED and "unknown" in out
    assert head(repo) == old


def test_branch_not_on_remote_has_no_lease(repo: dict, capsys) -> None:
    git(repo["work"], "switch", "-qc", "local-only")
    move_base(repo)
    code, out = run(capsys, repo, "origin/main")
    assert code == 0
    assert "lease: none" in out


def test_test_command_pass_and_fail(repo: dict, capsys) -> None:
    move_base(repo)
    code, out = run(capsys, repo, "origin/main", "--test", "test -f b.txt")
    assert code == 0 and "test: PASS" in out
    git(repo["work"], "reset", "-q", "--hard", "origin/feature")
    code, out = run(capsys, repo, "origin/main", "--test", "echo boom; exit 3")
    assert code == br.EXIT_TEST_FAILED
    assert "test: FAIL exit 3" in out and "boom" in out


def test_fetch_flag_fetches_onto_remote(repo: dict, capsys) -> None:
    commit(repo["origin"], "b.txt", "b\n", "base moved")
    code, out = run(capsys, repo, "origin/main", "--fetch")
    assert code == 0
    assert (repo["work"] / "b.txt").exists()


def test_fast_forward_with_no_own_commits(repo: dict, capsys) -> None:
    git(repo["work"], "switch", "-qc", "empty", "origin/main")
    move_base(repo)
    code, out = run(capsys, repo, "origin/main")
    assert code == 0
    assert "range-diff: 0 identical, 0 changed, 0 dropped, 0 added" in out
    assert "patch: unchanged" in out
    assert head(repo) == git(repo["work"], "rev-parse", "origin/main")


def test_verification_failure_after_rebase_is_not_success(
    repo: dict, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    move_base(repo)

    def broken(*_args):
        raise br.GitError("boom")

    monkeypatch.setattr(br, "range_diff", broken)
    code, out = run(capsys, repo, "origin/main")
    assert code == br.EXIT_UNVERIFIED
    assert "boom" in out and "backup:" in out


@pytest.mark.parametrize("old_base", ["HEAD", "origin/feature", "feature"])
def test_old_base_equal_to_head_is_refused(repo: dict, capsys, old_base: str) -> None:
    move_base(repo)
    old = head(repo)
    code, out = run(capsys, repo, "origin/main", "--old-base", old_base)
    assert code == br.EXIT_REFUSED and "--old-base" in out
    assert head(repo) == old


def test_old_base_not_an_ancestor_is_refused(repo: dict, capsys) -> None:
    move_base(repo)
    old = head(repo)
    code, out = run(capsys, repo, "origin/main", "--old-base", "origin/main")
    assert code == br.EXIT_REFUSED and "--old-base" in out
    assert head(repo) == old


def conflict_and_continue(repo: dict, text: str) -> tuple[str, str]:
    """Conflicting rebase resolved with ``text``; returns (out, backup ref)."""
    move_base(repo, "a.txt", LINES.replace("line2\n", "base2\n"))
    code, out = run_cli(repo, "origin/main")
    assert code == br.EXIT_CONFLICT
    (repo["work"] / "a.txt").write_text(text, encoding="utf-8")
    git(repo["work"], "add", "a.txt")
    subprocess.run(
        ["git", "rebase", "--continue"],
        cwd=repo["work"],
        check=True,
        capture_output=True,
        env={**os.environ, **GIT_ISOLATION, "GIT_EDITOR": "true"},
    )
    backup = next(ln.split()[1] for ln in out.splitlines() if ln.startswith("backup:"))
    return out, backup


FAKE_GH = """#!/bin/sh
case "$1" in
  stack) echo 'not part of a stack' >&2; exit 2 ;;
  pr) echo 'no pull requests found for branch' >&2; exit 1 ;;
esac
exit 1
"""


def run_cli(repo: dict, *argv: str) -> tuple[int, str]:
    """The script as a subprocess, with a fake `gh` first on PATH (no network)."""
    fake = repo["tmp"] / "fakebin"
    fake.mkdir(exist_ok=True)
    (fake / "gh").write_text(FAKE_GH, encoding="utf-8")
    (fake / "gh").chmod(0o755)
    env = {**os.environ, **GIT_ISOLATION, "PATH": f"{fake}:{os.environ['PATH']}"}
    p = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "branch_rebase.py"),
         "-C", str(repo["work"]), *argv],
        capture_output=True, text=True, env=env,
    )  # fmt: skip
    return p.returncode, p.stdout + p.stderr


def test_conflict_prints_lease_and_verify_command(repo: dict, capsys) -> None:
    remote = git(repo["origin"], "rev-parse", "feature")
    out, backup = conflict_and_continue(repo, "garbage\n")
    assert f"lease: {remote}" in out
    assert f"--verify {backup}" in out


def test_verify_mode_reports_a_botched_resolution(repo: dict, capsys) -> None:
    remote = git(repo["origin"], "rev-parse", "feature")
    _, backup = conflict_and_continue(repo, "garbage\n")
    code, out = run(capsys, repo, "origin/main", "--verify", backup)
    assert code == 0
    assert (
        "range-diff: 1 identical" in out and "0 changed, 0 dropped, 0 added" not in out
    )
    assert "patch: CHANGED a.txt" in out
    assert f"lease: {remote}" in out  # remote tip is in the backup, not in HEAD


def test_verify_mode_refuses_head_not_on_onto(repo: dict, capsys) -> None:
    move_base(repo)
    git(repo["work"], "update-ref", "refs/backup/feature/x", "HEAD~1")
    code, out = run(capsys, repo, "origin/main", "--verify", "refs/backup/feature/x")
    assert code == br.EXIT_UNVERIFIED and "not on" in out


def test_rerun_after_rebase_points_to_the_backup(repo: dict, capsys) -> None:
    move_base(repo)
    code, out = run(capsys, repo, "origin/main")
    assert code == 0
    backup = next(ln.split()[1] for ln in out.splitlines() if ln.startswith("backup:"))
    code, out = run(capsys, repo, "origin/main")
    assert code == br.EXIT_REFUSED
    assert f"--verify {backup}" in out


def test_rebase_merges_config_does_not_keep_merges(repo: dict, capsys) -> None:
    work = repo["work"]
    git(work, "config", "rebase.rebaseMerges", "true")
    git(work, "switch", "-qc", "side", "origin/main")
    commit(work, "s.txt", "s\n", "side")
    git(work, "switch", "-q", "feature")
    git(work, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    git(work, "push", "-q", "origin", "feature")
    move_base(repo)
    code, _ = run(capsys, repo, "origin/main")
    assert code == 0
    assert git(work, "rev-list", "--merges", "origin/main..HEAD") == ""


def backup_refs(repo: dict) -> list[str]:
    out = git(repo["work"], "for-each-ref", "--format=%(refname)", "refs/backup/")
    return out.split()


def test_noop_rerun_after_conflict_points_to_the_backup(repo: dict, capsys) -> None:
    """Rerunning (not --verify) after --continue must not read as a verified rebase."""
    _, backup = conflict_and_continue(repo, "garbage\n")
    git(repo["work"], "branch", "--unset-upstream")
    git(repo["work"], "push", "-q", "origin", "--delete", "feature")
    refs = backup_refs(repo)
    for _ in range(2):  # the hint must survive repeated reruns
        code, out = run(capsys, repo, "origin/main")
        assert code == 0
        assert "nothing to rebase" in out
        assert f"--verify {backup}" in out
        assert "patch:" not in out and "range-diff:" not in out
    assert backup_refs(repo) == refs  # no backup of the already-rebased state


def test_noop_without_backups_says_nothing_to_rebase(repo: dict, capsys) -> None:
    git(repo["work"], "switch", "-qc", "fresh", "origin/main")
    commit(repo["work"], "n.txt", "n\n", "new")
    code, out = run(capsys, repo, "origin/main")
    assert code == 0 and "nothing to rebase" in out and "--verify" not in out
    assert backup_refs(repo) == []


@pytest.mark.parametrize("ref", ["origin/feature", "HEAD", "feature"])
def test_verify_accepts_only_backup_refs(repo: dict, capsys, ref: str) -> None:
    move_base(repo)
    code, out = run(capsys, repo, "origin/main", "--verify", ref)
    assert code == br.EXIT_REFUSED and "refs/backup/feature/" in out


def test_verify_refuses_backup_equal_to_head(repo: dict, capsys) -> None:
    git(repo["work"], "update-ref", "refs/backup/feature/x", "HEAD")
    code, out = run(capsys, repo, "origin/main", "--verify", "refs/backup/feature/x")
    assert code == br.EXIT_REFUSED and "HEAD" in out


def test_verify_refuses_other_branch_backup(repo: dict, capsys) -> None:
    git(repo["work"], "update-ref", "refs/backup/other/x", "HEAD~1")
    code, out = run(capsys, repo, "origin/main", "--verify", "refs/backup/other/x")
    assert code == br.EXIT_REFUSED


def test_fetch_refreshes_onto_excluded_by_fetch_refspec(repo: dict, capsys) -> None:
    git(
        repo["work"],
        "config",
        "remote.origin.fetch",
        "+refs/heads/feature:refs/remotes/origin/feature",
    )
    commit(repo["origin"], "b.txt", "b\n", "base moved")
    code, out = run(capsys, repo, "origin/main", "--fetch")
    assert code == 0 and "nothing to rebase" not in out
    assert (repo["work"] / "b.txt").exists()


def test_verify_with_fetch_checks_the_fresh_base(repo: dict, capsys) -> None:
    _, backup = conflict_and_continue(repo, "garbage\n")
    commit(repo["origin"], "c.txt", "c\n", "base moved again")
    code, out = run(capsys, repo, "origin/main", "--verify", backup, "--fetch")
    assert code == br.EXIT_UNVERIFIED and "not on" in out


def rebase_and_amend(repo: dict, branch: str, edit) -> str:
    """Backup ``branch``, rebase it onto origin/main, amend via ``edit``."""
    work = repo["work"]
    git(work, "update-ref", f"refs/backup/{branch}/x", "HEAD")
    git(work, "rebase", "-q", "origin/main")
    edit(work)
    git(work, "commit", "-qa", "--amend", "--no-edit")
    return f"refs/backup/{branch}/x"


BLOCK = "".join(f"same{i}\n" for i in range(9))
TWIN = "top\n" + BLOCK + "".join(f"mid{i}\n" for i in range(10)) + BLOCK + "end\n"


def edit_twin(which: int) -> str:
    """TWIN with the middle line of block ``which`` (0 or 1) edited."""
    head, sep, tail = TWIN.partition("mid0\n")
    blocks = [head, sep + tail]
    blocks[which] = blocks[which].replace("same4\n", "EDIT\n", 1)
    return "".join(blocks)


def test_edit_at_another_repeated_block_is_changed(repo: dict, capsys) -> None:
    move_base(repo, "r.txt", TWIN)
    work = repo["work"]
    git(work, "switch", "-qc", "twin", "origin/main")
    commit(work, "r.txt", edit_twin(0), "edit first block")
    move_base(repo)
    backup = rebase_and_amend(
        repo, "twin", lambda w: (w / "r.txt").write_text(edit_twin(1), encoding="utf-8")
    )
    code, out = run(capsys, repo, "origin/main", "--verify", backup)
    assert "patch: CHANGED r.txt" in out


def test_hunk_shifted_by_base_reads_unchanged(repo: dict, capsys) -> None:
    move_base(repo, "r.txt", TWIN)
    work = repo["work"]
    git(work, "switch", "-qc", "twin", "origin/main")
    commit(work, "r.txt", edit_twin(0), "edit first block")
    move_base(repo, "r.txt", "new1\nnew2\nnew3\nnew4\n" + TWIN)
    code, out = run(capsys, repo, "origin/main")
    assert code == 0 and "patch: unchanged" in out


def test_textconv_does_not_hide_a_changed_patch(repo: dict, capsys) -> None:
    work = repo["work"]
    git(work, "config", "diff.lossy.textconv", "cut -c1")
    info = Path(git(work, "rev-parse", "--absolute-git-dir")) / "info"
    info.mkdir(exist_ok=True)
    (info / "attributes").write_text("*.dat diff=lossy\n", encoding="utf-8")
    commit(work, "x.dat", "aaa\n", "dat")
    move_base(repo)
    backup = rebase_and_amend(
        repo, "feature", lambda w: (w / "x.dat").write_text("abb\n", encoding="utf-8")
    )
    code, out = run(capsys, repo, "origin/main", "--verify", backup)
    assert "patch: CHANGED x.dat" in out


def test_submodule_log_does_not_hide_a_changed_patch(repo: dict, capsys) -> None:
    work = repo["work"]
    git(work, "config", "diff.submodule", "log")
    first, second = git(work, "rev-parse", "HEAD~1"), git(work, "rev-parse", "HEAD")
    git(work, "update-index", "--add", "--cacheinfo", f"160000,{first},_sub")
    git(work, "commit", "-qm", "sub")
    move_base(repo)

    def repoint(w: Path) -> None:
        git(w, "update-index", "--cacheinfo", f"160000,{second},_sub")

    backup = rebase_and_amend(repo, "feature", repoint)
    code, out = run(capsys, repo, "origin/main", "--verify", backup)
    assert "patch: CHANGED _sub" in out


def test_printed_commands_survive_the_shell(repo: dict, capsys) -> None:
    """Paths with spaces and branch names with shell metacharacters."""
    work = repo["work"]
    git(work, "branch", "-q", "-m", "x;y$z")
    git(work, "switch", "-qc", "parking")
    wt = repo["tmp"] / "wt dir"
    git(work, "worktree", "add", "-q", str(wt), "x;y$z")
    repo = {**repo, "work": wt}
    old = head(repo)
    move_base(repo, "a.txt", LINES.replace("line2\n", "base2\n"))
    code, out = run_cli(repo, "origin/main")
    assert code == br.EXIT_CONFLICT
    lines = {
        ln.split(":", 1)[0]: ln.split(":", 1)[1] for ln in out.splitlines() if ":" in ln
    }
    assert shlex.quote(str(wt)) in lines["continue"]
    abort = lines["abort"].split("  (")[0]
    subprocess.run(
        ["bash", "-c", abort], check=True, env={**os.environ, **GIT_ISOLATION}
    )
    assert head(repo) == old
    code, out = run_cli(repo, "origin/main")
    assert code == br.EXIT_CONFLICT
    (wt / "a.txt").write_text("garbage\n", encoding="utf-8")
    git(wt, "add", "a.txt")
    subprocess.run(
        ["git", "rebase", "--continue"], cwd=wt, check=True, capture_output=True,
        env={**os.environ, **GIT_ISOLATION, "GIT_EDITOR": "true"},
    )  # fmt: skip
    verify = next(ln for ln in out.splitlines() if ln.startswith("verify after"))
    p = subprocess.run(
        ["bash", "-c", verify.split(": ", 1)[1]], capture_output=True, text=True,
        env={**os.environ, **GIT_ISOLATION},
    )  # fmt: skip
    assert p.returncode == 0, p.stdout + p.stderr
    assert "patch: CHANGED a.txt" in p.stdout


def test_refuses_mid_sequence_cherry_pick(repo: dict, capsys) -> None:
    work = repo["work"]
    git(work, "switch", "-qc", "other", "origin/main")
    first = commit(work, "a.txt", LINES.replace("line2\n", "other2\n"), "conflicting")
    second = commit(work, "g.txt", "g\n", "second")
    git(work, "switch", "-q", "feature")
    git(work, "cherry-pick", first, second, check=False)
    (work / "a.txt").write_text("resolved\n", encoding="utf-8")
    git(work, "add", "a.txt")
    git(work, "commit", "-q", "--no-edit")
    move_base(repo)
    old = head(repo)
    code, out = run(capsys, repo, "origin/main")
    assert code == br.EXIT_REFUSED and "in progress" in out
    assert head(repo) == old


@pytest.mark.parametrize("how", ["config", "gitmodules"])
def test_ignored_submodule_bump_lost_in_rebase_is_changed(
    repo: dict, capsys, how: str
) -> None:
    """diff.ignoreSubmodules / .gitmodules ignore=all must not hide a lost bump."""
    work, origin = repo["work"], repo["origin"]
    x = git(origin, "rev-parse", "HEAD")
    git(origin, "update-index", "--add", "--cacheinfo", f"160000,{x},_sub")
    if how == "gitmodules":
        (origin / ".gitmodules").write_text(
            '[submodule "_sub"]\n\tpath = _sub\n\turl = ./x\n\tignore = all\n',
            encoding="utf-8",
        )
        git(origin, "add", ".gitmodules")
    git(origin, "commit", "-qm", "add sub")
    git(work, "fetch", "-q", "origin")
    git(work, "rebase", "-q", "origin/main")
    y = git(work, "rev-parse", "HEAD~1")
    git(work, "update-index", "--cacheinfo", f"160000,{y},_sub")
    commit(work, "g.txt", "g\n", "bump sub + g")
    git(work, "push", "-qf", "origin", "feature")
    if how == "config":
        git(work, "config", "diff.ignoreSubmodules", "all")
    move_base(repo)

    def lose_bump(w: Path) -> None:
        git(w, "update-index", "--cacheinfo", f"160000,{x},_sub")

    backup = rebase_and_amend(repo, "feature", lose_bump)
    code, out = run(capsys, repo, "origin/main", "--verify", backup)
    assert "range-diff: 3 identical" not in out
    assert "patch: CHANGED _sub" in out


@pytest.mark.parametrize("pushed", [True, False])
def test_backup_hints_are_shell_quoted(repo: dict, capsys, pushed: bool) -> None:
    work = repo["work"]
    git(work, "branch", "-q", "-m", "x;y$z")
    if pushed:
        git(work, "push", "-qu", "origin", "x;y$z")
    move_base(repo)
    code, out = run(capsys, repo, "origin/main")
    assert code == 0, out
    backup = next(ln.split()[1] for ln in out.splitlines() if ln.startswith("backup:"))
    _, out = run(capsys, repo, "origin/main")
    assert f"--verify {shlex.quote(backup)}" in out
