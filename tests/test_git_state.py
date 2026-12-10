"""Tests for scripts/git_state.py — compact multi-worktree git state.

Real temp repos with a local file remote: ls-remote and fetch never touch the
network. The headline invariant: an unreachable remote reads "unknown" and exits
non-zero, never "= local".
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import git_state as gs  # noqa: E402

GIT_ISOLATION = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_AUTHOR_NAME": "T",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "T",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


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


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in GIT_ISOLATION.items():
        monkeypatch.setenv(key, value)


@pytest.fixture
def repo(tmp_path: Path) -> dict:
    """origin (main) + clone `work` on `feature` tracking origin/feature."""
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q")
    commit(origin, "a.txt", "one\n", "one")
    git(origin, "config", "receive.denyCurrentBranch", "ignore")
    git(tmp_path, "clone", "-q", str(origin), "work")
    work = tmp_path / "work"
    git(work, "switch", "-qc", "feature")
    commit(work, "f.txt", "f\n", "feat")
    git(work, "push", "-qu", "origin", "feature")
    return {"tmp": tmp_path, "origin": origin, "work": work}


def run(capsys: pytest.CaptureFixture, *argv: str) -> tuple[int, str]:
    code = gs.main(list(argv))
    return code, capsys.readouterr().out


def short(cwd: Path, ref: str = "HEAD") -> str:
    return git(cwd, "rev-parse", "--short=7", ref)


def test_in_sync_feature_reports_all_fields(repo: dict, capsys) -> None:
    code, out = run(capsys, str(repo["work"]))
    assert code == 0
    assert "[feature]" in out and short(repo["work"]) in out
    assert "up origin/feature +0 -0" in out
    assert "base origin/main +1 -0" in out
    assert "clean" in out
    assert f"remote {short(repo['work'])} = local" in out


def test_base_moved_shows_behind_without_fetching(repo: dict, capsys) -> None:
    git(repo["origin"], "switch", "-q", "main")
    commit(repo["origin"], "b.txt", "b\n", "base moved")
    before = git(repo["work"], "rev-parse", "origin/main")
    code, out = run(capsys, str(repo["work"]))
    assert "base origin/main +1 -0" in out  # tracking ref is stale: no fetch
    assert git(repo["work"], "rev-parse", "origin/main") == before
    code, out = run(capsys, "--fetch", str(repo["work"]))
    assert code == 0
    assert "base origin/main +1 -1" in out


def test_dirty_counts_tracked_and_untracked(repo: dict, capsys) -> None:
    (repo["work"] / "f.txt").write_text("changed\n", encoding="utf-8")
    (repo["work"] / "new.txt").write_text("n\n", encoding="utf-8")
    _, out = run(capsys, str(repo["work"]))
    assert "dirty 2 (1 untracked)" in out


def test_rebase_in_progress_is_reported(repo: dict, capsys) -> None:
    work = repo["work"]
    git(work, "switch", "-qc", "other", "main")
    commit(work, "f.txt", "other\n", "conflicting")
    git(work, "switch", "-q", "feature")
    git(work, "rebase", "other", check=False)
    _, out = run(capsys, str(work))
    assert "REBASE in progress" in out


def test_merge_and_cherry_pick_in_progress(repo: dict, capsys) -> None:
    work = repo["work"]
    git(work, "switch", "-qc", "other", "main")
    pick = commit(work, "f.txt", "other\n", "conflicting")
    git(work, "switch", "-q", "feature")
    git(work, "merge", "other", check=False)
    _, out = run(capsys, str(work))
    assert "MERGE in progress" in out
    git(work, "merge", "--abort")
    git(work, "cherry-pick", pick, check=False)
    _, out = run(capsys, str(work))
    assert "CHERRY-PICK in progress" in out


def test_unreachable_remote_is_unknown_and_nonzero(repo: dict, capsys) -> None:
    git(repo["work"], "remote", "set-url", "origin", str(repo["tmp"] / "gone"))
    code, out = run(capsys, str(repo["work"]))
    assert code == 1
    assert "remote unknown" in out
    assert "= local" not in out


def test_remote_ahead_unfetched_then_fetched(repo: dict, capsys) -> None:
    git(repo["tmp"], "clone", "-q", "-b", "feature", str(repo["origin"]), "other")
    other = repo["tmp"] / "other"
    pushed = commit(other, "o.txt", "o\n", "someone else")
    git(other, "push", "-q", "origin", "feature")
    code, out = run(capsys, str(repo["work"]))
    assert code == 0
    assert f"remote {pushed[:7]} not fetched" in out
    assert "tracking stale" in out
    _, out = run(capsys, "--fetch", str(repo["work"]))
    assert f"remote {pushed[:7]} remote ahead" in out
    assert "up origin/feature +0 -1" in out


def test_local_ahead_and_diverged(repo: dict, capsys) -> None:
    work = repo["work"]
    commit(work, "l.txt", "l\n", "unpushed")
    _, out = run(capsys, str(work))
    assert "local ahead" in out
    remote_tip = git(work, "rev-parse", "origin/feature")
    git(work, "reset", "-q", "--hard", "HEAD~2")
    commit(work, "x.txt", "x\n", "rewrite")
    _, out = run(capsys, str(work))
    assert f"remote {remote_tip[:7]} diverged" in out


def test_branch_not_on_remote_is_absent(repo: dict, capsys) -> None:
    git(repo["work"], "switch", "-qc", "local-only")
    code, out = run(capsys, str(repo["work"]))
    assert code == 0
    assert "up none" in out
    assert "remote absent" in out


def test_detached_head(repo: dict, capsys) -> None:
    git(repo["work"], "switch", "-q", "--detach")
    code, out = run(capsys, str(repo["work"]))
    assert code == 0
    assert "[detached]" in out and "remote n/a" in out


def test_default_lists_every_worktree(
    repo: dict, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    wt = repo["tmp"] / "wt"
    git(repo["work"], "worktree", "add", "-q", "-b", "side", str(wt), "main")
    monkeypatch.chdir(wt)
    code, out = run(capsys)
    assert code == 0
    assert "[feature]" in out and "[side]" in out
    assert str(wt) in out and str(repo["work"]) in out


def test_limit_says_what_was_cut(
    repo: dict, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(3):
        wt = repo["tmp"] / f"wt{i}"
        git(repo["work"], "worktree", "add", "-q", "-b", f"s{i}", str(wt), "main")
    monkeypatch.chdir(repo["work"])
    code, out = run(capsys, "--limit", "2")
    assert code == 1  # a partial listing is never a complete answer
    assert out.count("\n  ") == 2
    assert "2 more worktrees not shown" in out


def test_explicit_base(repo: dict, capsys) -> None:
    _, out = run(capsys, "--base", "origin/feature", str(repo["work"]))
    assert "base origin/feature +0 -0" in out


def test_not_a_repo_exits_2(tmp_path: Path, capsys) -> None:
    code, out = run(capsys, str(tmp_path))
    assert code == 2


def test_branch_tracking_base_compares_its_own_remote_ref(repo: dict, capsys) -> None:
    """`git switch -c x origin/main` tracks main; the publish target is still x."""
    git(repo["work"], "switch", "-qc", "x", "origin/main")
    _, out = run(capsys, str(repo["work"]))
    assert "up origin/main +0 -0" in out
    assert "remote absent" in out


def test_unresolvable_base_is_unknown(repo: dict, capsys) -> None:
    code, out = run(capsys, "--base", "origin/nope", str(repo["work"]))
    assert code == 1
    assert "base origin/nope unknown" in out


def test_fetch_fetches_the_base_remote(repo: dict, capsys) -> None:
    """--base on another remote (fork/upstream setup) is fetched too."""
    git(repo["tmp"], "clone", "-q", "--bare", str(repo["origin"]), "up.git")
    up = repo["tmp"] / "up.git"
    git(repo["work"], "remote", "add", "upstream", str(up))
    git(repo["work"], "fetch", "-q", "upstream")
    git(repo["tmp"], "clone", "-q", str(up), "upwork")
    commit(repo["tmp"] / "upwork", "u.txt", "u\n", "upstream moved")
    git(repo["tmp"] / "upwork", "push", "-q", "origin", "main")
    code, out = run(capsys, "--fetch", "--base", "upstream/main", str(repo["work"]))
    assert code == 0
    assert "base upstream/main +1 -1" in out


def test_fetch_with_local_base_is_unknown(repo: dict, capsys) -> None:
    code, out = run(capsys, "--fetch", "--base", "main", str(repo["work"]))
    assert code == 1
    assert "not fetched" in out


def test_fetch_detached_worktree_fetches_base(repo: dict, capsys) -> None:
    git(repo["work"], "switch", "-q", "--detach")
    git(repo["origin"], "switch", "-q", "main")
    commit(repo["origin"], "b.txt", "b\n", "base moved")
    _, out = run(capsys, "--fetch", str(repo["work"]))
    assert "base origin/main +1 -1" in out


def test_paths_from_different_repos_use_their_own_remote(
    repo: dict, capsys, tmp_path: Path
) -> None:
    other = tmp_path / "second"
    other.mkdir()
    (other / "origin").mkdir()
    git(other / "origin", "init", "-q")
    commit(other / "origin", "x.txt", "x\n", "x")
    git(other, "clone", "-q", str(other / "origin"), "work")
    git(other / "work", "switch", "-qc", "only-in-second")
    sha = commit(other / "work", "y.txt", "y\n", "y")
    git(other / "work", "push", "-q", "origin", "only-in-second")
    code, out = run(capsys, str(repo["work"]), str(other / "work"))
    assert code == 0
    assert f"remote {sha[:7]} = local" in out


@pytest.mark.parametrize("base", [(), ("--base", "origin/main")])
def test_fetch_refreshes_base_excluded_by_fetch_refspec(
    repo: dict, capsys, base: tuple
) -> None:
    """A narrow remote.<name>.fetch must not leave the base stale."""
    work = repo["work"]
    git(
        work,
        "config",
        "remote.origin.fetch",
        "+refs/heads/feature:refs/remotes/origin/feature",
    )
    git(repo["origin"], "switch", "-q", "main")
    commit(repo["origin"], "b.txt", "b\n", "base moved")
    code, out = run(capsys, "--fetch", *base, str(work))
    assert "base origin/main +1 -1" in out
    assert code == 0


def test_missing_worktree_is_unknown(
    repo: dict, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    wt = repo["tmp"] / "wt"
    git(repo["work"], "worktree", "add", "-q", "-b", "side", str(wt), "main")
    subprocess.run(["rm", "-rf", str(wt)], check=True)
    monkeypatch.chdir(repo["work"])
    code, out = run(capsys)
    assert "MISSING" in out
    assert code == 1  # its HEAD, dirty state and operations were never inspected


def test_multi_pick_between_commits_is_in_progress(repo: dict, capsys) -> None:
    """After the first conflicting pick is committed, only sequencer/ remains."""
    work = repo["work"]
    git(work, "switch", "-qc", "other", "main")
    first = commit(work, "f.txt", "other\n", "conflicting")
    second = commit(work, "g.txt", "g\n", "second")
    git(work, "switch", "-q", "feature")
    git(work, "cherry-pick", first, second, check=False)
    (work / "f.txt").write_text("resolved\n", encoding="utf-8")
    git(work, "add", "f.txt")
    git(work, "commit", "-q", "--no-edit")
    _, out = run(capsys, str(work))
    assert "SEQUENCER in progress" in out


def test_bisect_in_progress(repo: dict, capsys) -> None:
    git(repo["work"], "bisect", "start")
    _, out = run(capsys, str(repo["work"]))
    assert "BISECT in progress" in out
