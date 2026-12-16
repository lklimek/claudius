"""Tests for scripts/gated_push.py — mechanical pre-push gates plus a verified push.

Real temp repos with a bare local remote; ``gh`` and the bot gate are injected.
Invariants: every refusal leaves the remote untouched, HOLD has its own exit
code, an unknown gate is not a pass, and a push is only reported after
``git ls-remote`` shows the pushed SHA.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import gated_push as gp  # noqa: E402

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


class FakeGh:
    """PR 7: feature -> main; records calls."""

    def __init__(self, head: str = "feature", base: str = "main", head_repo="o/r"):
        owner, name = head_repo.split("/")
        self.pr = {
            "baseRefName": base,
            "headRefName": head,
            "url": "https://github.com/o/r/pull/7",
            "headRepository": {"name": name},
            "headRepositoryOwner": {"login": owner},
        }
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], cwd: str):
        self.calls.append(args)
        if args[:2] == ["pr", "view"]:
            return 0, json.dumps(self.pr), ""
        raise AssertionError(f"unexpected gh call {args}")


class FakeGate:
    def __init__(self, rc: int = 0, out: str = "feed: none\ngate: t idle"):
        self.rc, self.out = rc, out
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], cwd: str):
        self.calls.append(args)
        return self.rc, self.out, ""


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in GIT_ISOLATION.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("GATE_BOT", raising=False)


@pytest.fixture
def repo(tmp_path: Path) -> dict:
    """Bare origin with main; clone `work` on pushed `feature` + one local commit."""
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q")
    commit(seed, "a.txt", "a\n", "one")
    git(tmp_path, "clone", "-q", "--bare", str(seed), "origin.git")
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "-q", str(origin), "work")
    work = tmp_path / "work"
    git(work, "switch", "-qc", "feature")
    commit(work, "f.txt", "f\n", "feat")
    git(work, "push", "-qu", "origin", "feature")
    commit(work, "g.txt", "g\n", "local work")
    # origin looks like github.com/o/r (PR repo checks) but resolves to the bare repo
    git(work, "config", f"url.{origin}.insteadOf", "https://github.com/o/r")
    git(work, "remote", "set-url", "origin", "https://github.com/o/r")
    return {"tmp": tmp_path, "origin": origin, "work": work}


def remote(repo: dict, branch: str = "feature") -> str:
    return git(repo["origin"], "rev-parse", "--verify", "--quiet", branch, check=False)


def head(repo: dict) -> str:
    return git(repo["work"], "rev-parse", "HEAD")


def run(capsys, repo: dict, *argv: str, gh=None, gate=None) -> tuple[int, str]:
    code = gp.main(["-C", str(repo["work"]), *argv], gh or FakeGh(), gate or FakeGate())
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def test_fast_forward_push_is_verified(repo: dict, capsys) -> None:
    code, out = run(capsys, repo)
    assert code == 0
    assert remote(repo) == head(repo)
    assert f"pushed {head(repo)} verified" in out


def test_dry_run_prints_plan_without_pushing(repo: dict, capsys) -> None:
    before = remote(repo)
    code, out = run(capsys, repo, "--dry-run")
    assert code == 0
    assert "dry-run" in out and "git push" in out
    assert remote(repo) == before


def test_already_pushed_is_success_without_push(repo: dict, capsys) -> None:
    git(repo["work"], "push", "-q", "origin", "feature")
    code, out = run(capsys, repo)
    assert code == 0 and "already" in out


def test_new_branch_is_created(repo: dict, capsys) -> None:
    git(repo["work"], "switch", "-qc", "fresh")
    code, out = run(capsys, repo)
    assert code == 0
    assert remote(repo, "fresh") == head(repo)


@pytest.mark.parametrize("branch", ["main", "master", "dev", "v1.0-dev"])
def test_refuses_base_branches(repo: dict, capsys, branch: str) -> None:
    git(repo["work"], "switch", "-qC", branch)
    before = remote(repo, branch)
    code, out = run(capsys, repo, "--base", "main")
    assert code == gp.EXIT_REFUSED and "base branch" in out
    assert remote(repo, branch) == before


def test_refuses_branch_equal_to_pr_base(repo: dict, capsys) -> None:
    git(repo["work"], "switch", "-qc", "release")
    code, out = run(capsys, repo, "--base", "release")
    assert code == gp.EXIT_REFUSED and "base branch" in out


def test_refuses_dirty_tracked_and_untracked(repo: dict, capsys) -> None:
    (repo["work"] / "g.txt").write_text("changed\n", encoding="utf-8")
    code, out = run(capsys, repo)
    assert code == gp.EXIT_REFUSED and "dirty" in out
    git(repo["work"], "checkout", "--", "g.txt")
    (repo["work"] / "forgotten.txt").write_text("new\n", encoding="utf-8")
    before = remote(repo)
    code, out = run(capsys, repo)
    assert code == gp.EXIT_REFUSED and "dirty" in out
    assert remote(repo) == before


def test_refuses_unexpected_head(repo: dict, capsys) -> None:
    reviewed = git(repo["work"], "rev-parse", "HEAD~1")
    code, out = run(capsys, repo, "--expect-head", reviewed)
    assert code == gp.EXIT_REFUSED and "expected" in out
    code, out = run(capsys, repo, "--expect-head", head(repo)[:12])
    assert code == 0


def test_refuses_when_fetched_base_is_not_ancestor(repo: dict, capsys) -> None:
    git(repo["tmp"], "clone", "-q", str(repo["origin"]), "other")
    commit(repo["tmp"] / "other", "b.txt", "b\n", "base moved")
    git(repo["tmp"] / "other", "push", "-q", "origin", "main")
    before = remote(repo)
    code, out = run(capsys, repo)  # base is fetched: a stale tracking ref is no pass
    assert code == gp.EXIT_REFUSED and "not an ancestor" in out
    assert remote(repo) == before


def test_stacked_push_does_not_need_the_moved_parent(repo: dict, capsys) -> None:
    git(repo["tmp"], "clone", "-q", str(repo["origin"]), "other")
    commit(repo["tmp"] / "other", "b.txt", "b\n", "parent moved")
    git(repo["tmp"] / "other", "push", "-q", "origin", "main")
    code, out = run(capsys, repo, "--stacked")
    assert code == 0 and "parent not required" in out
    assert remote(repo) == head(repo)


def test_stacked_push_skips_the_base_fetch(repo: dict, capsys) -> None:
    code, out = run(capsys, repo, "--base", "no-such-branch")
    assert code == gp.EXIT_REFUSED and "fetch" in out
    code, out = run(capsys, repo, "--base", "no-such-branch", "--stacked")
    assert code == 0 and remote(repo) == head(repo)


def test_stacked_push_refuses_a_diverged_remote_tip(repo: dict, capsys) -> None:
    work = repo["work"]
    tip = remote(repo)
    git(work, "reset", "-q", "--hard", "HEAD~2")
    commit(work, "r.txt", "r\n", "rewritten")
    code, out = run(capsys, repo, "--stacked")
    assert code == gp.EXIT_REFUSED and "non-fast-forward" in out
    assert "--lease" not in out and remote(repo) == tip


def test_stacked_push_never_forces(repo: dict, capsys) -> None:
    with pytest.raises(SystemExit):
        run(capsys, repo, "--stacked", "--lease", head(repo))


def test_non_fast_forward_needs_lease(repo: dict, capsys) -> None:
    work = repo["work"]
    tip = remote(repo)
    git(work, "reset", "-q", "--hard", "HEAD~2")
    commit(work, "r.txt", "r\n", "rewritten")
    code, out = run(capsys, repo)
    assert code == gp.EXIT_REFUSED and "--lease" in out
    assert remote(repo) == tip
    code, out = run(capsys, repo, "--lease", "0" * 40)
    assert code == gp.EXIT_REFUSED and "lease" in out
    assert remote(repo) == tip
    code, out = run(capsys, repo, "--lease", tip)
    assert code == 0 and remote(repo) == head(repo)


def test_unreachable_remote_refuses(repo: dict, capsys) -> None:
    git(repo["work"], "remote", "set-url", "origin", str(repo["tmp"] / "gone"))
    code, out = run(capsys, repo, "--base", "main")
    assert code == gp.EXIT_REFUSED


def test_gate_reviewing_holds(repo: dict, capsys) -> None:
    before = remote(repo)
    gate = FakeGate(3, "feed: x\ngate: t Review in progress")
    code, out = run(capsys, repo, "--pr", "7", "--gate-bot", "bot", gate=gate)
    assert code == gp.EXIT_HOLD and "HOLD" in out
    assert remote(repo) == before
    assert gate.calls[0][-1] == "7" and "--gate-bot" in gate.calls[0]
    assert "o/r" in gate.calls[0]


def test_gate_unknown_is_not_a_pass(repo: dict, capsys) -> None:
    before = remote(repo)
    code, out = run(
        capsys,
        repo,
        "--pr",
        "7",
        "--gate-bot",
        "bot",
        gate=FakeGate(2, "state: unknown"),
    )
    assert code == gp.EXIT_REFUSED and "unknown" in out
    assert remote(repo) == before


def test_gate_idle_pushes(repo: dict, capsys) -> None:
    code, _ = run(capsys, repo, "--pr", "7", "--gate-bot", "bot")
    assert code == 0 and remote(repo) == head(repo)


def test_gate_bot_requires_pr(repo: dict, capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        gp.main(["-C", str(repo["work"]), "--gate-bot", "bot"], FakeGh(), FakeGate())
    assert exc.value.code == 2


def test_pr_head_must_match_branch(repo: dict, capsys) -> None:
    code, out = run(capsys, repo, "--pr", "7", gh=FakeGh(head="other"))
    assert code == gp.EXIT_REFUSED and "other" in out


def test_pr_base_is_used(repo: dict, capsys) -> None:
    code, out = run(capsys, repo, "--pr", "7", gh=FakeGh(base="feature"))
    assert code == gp.EXIT_REFUSED and "base branch" in out  # head == base name


def test_only_reads_the_pr(repo: dict, capsys) -> None:
    """May run under ghsudo: push and verify only, never edit the PR."""
    gh = FakeGh()
    code, _ = run(capsys, repo, "--pr", "7", gh=gh)
    assert code == 0
    assert all(c[:2] == ["pr", "view"] for c in gh.calls)


def test_rejected_push_is_failure(repo: dict, capsys) -> None:
    hook = repo["origin"] / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho denied >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    code, out = run(capsys, repo)
    assert code == gp.EXIT_PUSH_FAILED
    assert "verified" not in out


def test_never_plain_force(repo: dict, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    real = gp.git

    def spy(cwd, *args, **kw):
        seen.append(list(args))
        return real(cwd, *args, **kw)

    monkeypatch.setattr(gp, "git", spy)
    tip = remote(repo)
    git(repo["work"], "reset", "-q", "--hard", "HEAD~2")
    commit(repo["work"], "r.txt", "r\n", "rewritten")
    run(capsys, repo, "--lease", tip)
    pushes = [a for a in seen if a and a[0] == "push"]
    assert pushes and all("--force" not in a and "-f" not in a for a in pushes)


def test_refuses_remote_default_branch_even_with_explicit_base(
    repo: dict, capsys
) -> None:
    work = repo["work"]
    git(work, "switch", "-qc", "prod", "origin/main")
    git(work, "push", "-q", "origin", "prod")
    git(repo["origin"], "symbolic-ref", "HEAD", "refs/heads/prod")
    commit(work, "p.txt", "p\n", "on prod")
    before = remote(repo, "prod")
    code, out = run(capsys, repo, "--base", "main")
    assert code == gp.EXIT_REFUSED and "default branch" in out
    assert remote(repo, "prod") == before


def test_gate_bot_env_without_pr_is_refused(
    repo: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GATE_BOT", "bot")
    before = remote(repo)
    with pytest.raises(SystemExit) as exc:
        gp.main(["-C", str(repo["work"])], FakeGh(), FakeGate())
    assert exc.value.code == 2
    assert remote(repo) == before


def test_push_never_publishes_tags(repo: dict, capsys) -> None:
    work = repo["work"]
    git(work, "config", "push.followTags", "true")
    git(work, "tag", "-a", "v9.9", "-m", "release")
    code, _ = run(capsys, repo)
    assert code == 0 and remote(repo) == head(repo)
    assert git(repo["origin"], "tag", "--list") == ""


def test_pr_head_repository_must_be_the_push_remote(repo: dict, capsys) -> None:
    before = remote(repo)
    code, out = run(capsys, repo, "--pr", "7", gh=FakeGh(head_repo="someone/fork"))
    assert code == gp.EXIT_REFUSED and "someone/fork" in out
    assert remote(repo) == before
    code, _ = run(capsys, repo, "--pr", "7", gh=FakeGh(head_repo="O/R"))
    assert code == 0  # owner/name compare ignores case


def test_pr_with_non_github_remote_is_refused(repo: dict, capsys) -> None:
    git(repo["work"], "remote", "set-url", "origin", str(repo["origin"]))
    code, out = run(capsys, repo, "--pr", "7")
    assert code == gp.EXIT_REFUSED and "remote" in out


@pytest.mark.parametrize("ref", ["HEAD", "feature", "origin/feature"])
def test_expect_head_must_be_a_sha(repo: dict, capsys, ref: str) -> None:
    code, out = run(capsys, repo, "--expect-head", ref, "--dry-run")
    assert code == gp.EXIT_REFUSED and "SHA" in out


def test_missing_remote_head_symref_names_the_cause(repo: dict, capsys) -> None:
    git(repo["origin"], "symbolic-ref", "HEAD", "refs/heads/nope")
    code, out = run(capsys, repo, "--base", "main")
    assert code == gp.EXIT_REFUSED
    assert "HEAD symref" in out and "--base" not in out


def bare_copy(repo: dict, name: str) -> Path:
    git(repo["tmp"], "clone", "-q", "--bare", str(repo["origin"]), name)
    return repo["tmp"] / name


@pytest.mark.parametrize("how", ["pushurl", "pushInsteadOf"])
def test_tip_and_verify_use_the_push_destination(repo: dict, capsys, how) -> None:
    work = repo["work"]
    git(work, "push", "-q", "origin", "feature")  # fetch URL is up to date
    mirror = bare_copy(repo, "mirror.git")
    git(mirror, "branch", "-f", "feature", git(work, "rev-parse", "HEAD~1"))
    if how == "pushurl":
        git(work, "config", "remote.origin.pushurl", str(mirror))
    else:
        git(work, "config", f"url.{mirror}.pushInsteadOf", "https://github.com/o/r")
    code, out = run(capsys, repo)
    assert code == 0, out
    assert git(mirror, "rev-parse", "feature") == head(repo)
    assert "verified" in out


def test_multiple_push_urls_are_refused(repo: dict, capsys) -> None:
    work = repo["work"]
    mirror = bare_copy(repo, "mirror.git")
    git(work, "config", "--add", "remote.origin.pushurl", str(repo["origin"]))
    git(work, "config", "--add", "remote.origin.pushurl", str(mirror))
    before = remote(repo)
    code, out = run(capsys, repo)
    assert code == gp.EXIT_REFUSED and "push URL" in out
    assert remote(repo) == before
    assert git(mirror, "rev-parse", "feature") == before


@pytest.mark.parametrize(
    "url",
    [
        "https://notgithub.com/o/r.git",
        "https://example.invalid/github.com/o/r.git",
        "https://github.com.example.invalid/o/r.git",
        "git@notgithub.com:o/r.git",
        "https://github.com/o/r/extra",
        "https://evil.invalid#@github.com/o/r",
        "https://evil.invalid?@github.com/o/r",
        "https://evil.invalid\\@github.com/o/r",
        "ssh://evil.invalid#@github.com/o/r",
    ],
)
def test_pr_remote_must_be_exactly_github(repo: dict, capsys, url: str) -> None:
    work = repo["work"]
    git(work, "config", f"url.{repo['origin']}.insteadOf", url)
    git(work, "remote", "set-url", "origin", url)
    before = remote(repo)
    code, out = run(capsys, repo, "--pr", "7")
    assert code == gp.EXIT_REFUSED and "not a GitHub URL" in out
    assert remote(repo) == before


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/o/r",
        "https://github.com/o/r.git",
        "https://user@GitHub.com/o/r/",
        "git@github.com:o/r.git",
        "github.com:o/r",
        "ssh://git@github.com/o/r.git",
        "ssh://git@github.com:22/o/r",
    ],
)
def test_github_url_forms(url: str) -> None:
    assert gp.github_repo(url) == "o/r"


def fork_pr_repo(repo: dict) -> Path:
    """Push remote = someone/fork (its own bare repo); the PR targets o/r."""
    work = repo["work"]
    fork = bare_copy(repo, "fork.git")
    git(work, "config", f"url.{fork}.insteadOf", "https://github.com/someone/fork")
    git(work, "remote", "set-url", "origin", "https://github.com/someone/fork")
    return fork


def test_fork_pr_base_is_fetched_from_the_target_repo(repo: dict, capsys) -> None:
    fork = fork_pr_repo(repo)
    git(repo["tmp"], "clone", "-q", str(repo["origin"]), "other")
    commit(repo["tmp"] / "other", "b.txt", "b\n", "target base moved")
    git(repo["tmp"] / "other", "push", "-q", "origin", "main")
    before = git(fork, "rev-parse", "feature")
    code, out = run(capsys, repo, "--pr", "7", gh=FakeGh(head_repo="someone/fork"))
    assert code == gp.EXIT_REFUSED and "not an ancestor" in out  # fork main is stale
    assert git(fork, "rev-parse", "feature") == before


def test_fork_pr_base_absent_from_fork_is_not_needed(repo: dict, capsys) -> None:
    fork = fork_pr_repo(repo)
    git(repo["origin"], "branch", "release", "main")
    gh = FakeGh(head_repo="someone/fork", base="release")
    code, out = run(capsys, repo, "--pr", "7", gh=gh)
    assert code == 0, out
    assert git(fork, "rev-parse", "feature") == head(repo)


def test_hex_named_branch_is_not_an_expected_head(repo: dict, capsys) -> None:
    git(repo["work"], "branch", "deadbee0", "HEAD")
    before = remote(repo)
    code, out = run(capsys, repo, "--expect-head", "deadbee0")
    assert code == gp.EXIT_REFUSED and "expected" in out
    assert remote(repo) == before


def test_hex_named_branch_is_not_a_lease(repo: dict, capsys) -> None:
    work = repo["work"]
    tip = remote(repo)
    git(work, "reset", "-q", "--hard", "HEAD~2")
    commit(work, "r.txt", "r\n", "rewritten")
    git(work, "branch", "deadbee0", tip)
    code, out = run(capsys, repo, "--lease", "deadbee0")
    assert code == gp.EXIT_REFUSED and "lease" in out
    assert remote(repo) == tip
    code, _ = run(capsys, repo, "--lease", tip[:12])  # a real short SHA still works
    assert code == 0 and remote(repo) == head(repo)


def test_refuses_unfinished_cherry_pick_sequence(repo: dict, capsys) -> None:
    work = repo["work"]
    git(work, "switch", "-qc", "side")
    commit(work, "g.txt", "side\n", "s1")
    commit(work, "h.txt", "h\n", "s2")
    git(work, "switch", "-q", "feature")
    commit(work, "g.txt", "mine\n", "m")
    git(work, "cherry-pick", "side~1", "side", check=False)  # s1 conflicts
    (work / "g.txt").write_text("resolved\n", encoding="utf-8")
    git(work, "add", "g.txt")
    git(work, "commit", "-q", "--no-edit")  # drops CHERRY_PICK_HEAD, keeps sequencer
    assert git(work, "status", "--porcelain") == ""
    before = remote(repo)
    code, out = run(capsys, repo)
    assert code == gp.EXIT_REFUSED and "in progress" in out
    assert remote(repo) == before


def test_refuses_during_bisect(repo: dict, capsys) -> None:
    git(repo["work"], "bisect", "start")  # stays on feature, worktree clean
    before = remote(repo)
    code, out = run(capsys, repo)
    assert code == gp.EXIT_REFUSED and "bisect in progress" in out
    assert remote(repo) == before


def test_same_repo_pr_base_is_fetched_from_the_push_url(repo: dict, capsys) -> None:
    work = repo["work"]
    stale = bare_copy(repo, "stale.git")  # fetch URL: an old copy of o/r
    git(work, "config", "remote.origin.pushurl", "https://github.com/o/r")
    git(work, "config", "remote.origin.url", str(stale))
    git(repo["tmp"], "clone", "-q", str(repo["origin"]), "other")
    commit(repo["tmp"] / "other", "b.txt", "b\n", "target base moved")
    git(repo["tmp"] / "other", "push", "-q", "origin", "main")
    before = remote(repo)
    code, out = run(capsys, repo, "--pr", "7")
    assert code == gp.EXIT_REFUSED and "not an ancestor" in out
    assert remote(repo) == before
