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
    """PR 7: feature -> main; records calls; serves the body it was given."""

    def __init__(self, head: str = "feature", base: str = "main", edit_rc: int = 0):
        self.pr = {
            "baseRefName": base,
            "headRefName": head,
            "url": "https://github.com/o/r/pull/7",
        }
        self.body = "old"
        self.edit_rc = edit_rc
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], cwd: str):
        self.calls.append(args)
        if args[:2] == ["pr", "view"] and "body" in args:
            return 0, json.dumps({"body": self.body}), ""
        if args[:2] == ["pr", "view"]:
            return 0, json.dumps(self.pr), ""
        if args[:2] == ["pr", "edit"]:
            if self.edit_rc == 0:
                self.body = Path(args[args.index("--body-file") + 1]).read_text()
            return self.edit_rc, "", "HTTP 403" if self.edit_rc else ""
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


def test_body_applied_after_verified_push(repo: dict, capsys) -> None:
    body = repo["tmp"] / "body.md"
    body.write_text("new body\n", encoding="utf-8")
    gh = FakeGh()
    code, out = run(capsys, repo, "--pr", "7", "--body-file", str(body), gh=gh)
    assert code == 0 and "body" in out
    assert gh.body == "new body\n"
    edit = next(i for i, c in enumerate(gh.calls) if c[:2] == ["pr", "edit"])
    assert edit == len(gh.calls) - 2  # edit, then the verifying view


def test_body_failure_after_push_has_own_code(repo: dict, capsys) -> None:
    body = repo["tmp"] / "body.md"
    body.write_text("new body\n", encoding="utf-8")
    code, out = run(
        capsys, repo, "--pr", "7", "--body-file", str(body), gh=FakeGh(edit_rc=1)
    )
    assert code == gp.EXIT_BODY_FAILED
    assert remote(repo) == head(repo) and "pushed" in out


def test_body_file_requires_pr(repo: dict, capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        gp.main(["-C", str(repo["work"]), "--body-file", "x"], FakeGh(), FakeGate())
    assert exc.value.code == 2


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


def test_missing_body_file_is_a_usage_error_before_any_push(repo: dict) -> None:
    before = remote(repo)
    with pytest.raises(SystemExit) as exc:
        gp.main(
            [
                "-C",
                str(repo["work"]),
                "--pr",
                "7",
                "--body-file",
                str(repo["tmp"] / "nope"),
            ],
            FakeGh(),
            FakeGate(),
        )
    assert exc.value.code == 2
    assert remote(repo) == before
