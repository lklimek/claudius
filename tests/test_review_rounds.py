"""Review-round count contract (`delegate` § Review-Round Escalation)."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import review_rounds as rr  # noqa: E402

AUTHOR = "alice"
HEAD = "f" * 40


def review(rid, commit, state="COMMENTED", body="", login="bot"):
    return {
        "id": rid,
        "login": login,
        "state": state,
        "commit_id": commit,
        "body": body,
    }


def test_changes_requested_counts_without_body_or_inline():
    assert rr.count_rounds(AUTHOR, [review(1, "c1", "CHANGES_REQUESTED")], set()) == 1


@pytest.mark.parametrize("state", ["APPROVED", "DISMISSED", "PENDING"])
def test_non_round_states_never_count(state):
    rows = [review(1, "c1", state, body="looks good")]
    assert rr.count_rounds(AUTHOR, rows, {1}) == 0


def test_commented_needs_body_or_inline_comment():
    rows = [
        review(1, "c1"),
        review(2, "c2", body="   \n"),
        review(3, "c3", body="Please fix X"),
        review(4, "c4"),
    ]
    assert rr.count_rounds(AUTHOR, rows, {4}) == 2


def test_author_reviews_are_excluded():
    rows = [review(1, "c1", "COMMENTED", body="reply", login=AUTHOR)]
    assert rr.count_rounds(AUTHOR, rows, {1}) == 0


def test_deleted_user_is_not_the_author():
    rows = [review(1, "c1", "CHANGES_REQUESTED", login=None)]
    assert rr.count_rounds(AUTHOR, rows, set()) == 1


def test_qualifying_reviews_on_one_head_count_once():
    rows = [
        review(1, "c1", "CHANGES_REQUESTED", login="bot-a"),
        review(2, "c1", body="nit", login="bot-b"),
        review(3, "c2", "CHANGES_REQUESTED"),
    ]
    assert rr.count_rounds(AUTHOR, rows, set()) == 2


def test_null_commit_ids_count_per_review():
    rows = [
        review(1, None, "CHANGES_REQUESTED"),
        review(2, None, "CHANGES_REQUESTED"),
        review(3, "c1", "CHANGES_REQUESTED"),
    ]
    assert rr.count_rounds(AUTHOR, rows, set()) == 3


# --- CLI over raw API-shaped payloads, through the script's real --jq filters.

JQ = shutil.which("jq")
needs_jq = pytest.mark.skipif(JQ is None, reason="jq applies the script's --jq filters")


def api_review(rid, commit, state="COMMENTED", body="", login="bot"):
    user = None if login is None else {"login": login, "id": 1}
    return {"id": rid, "user": user, "state": state, "commit_id": commit, "body": body}


def api_comment(cid, review_id, reply_to=None, login="bot"):
    return {
        "id": cid,
        "pull_request_review_id": review_id,
        "in_reply_to_id": reply_to,
        "user": {"login": login},
        "body": "x",
    }


class RawGh:
    """Serve raw REST payloads, applying the requested --jq filter like `gh api`."""

    def __init__(self, reviews=(), comments=(), fail=None):
        self.payloads = {
            "/pulls/7": {"user": {"login": AUTHOR}, "head": {"sha": HEAD}},
            "/reviews": list(reviews),
            "/comments": list(comments),
        }
        self.fail = fail or {}
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        assert args[0] == "api" and "--jq" in args, args
        suffix = next(k for k in self.payloads if args[1].endswith(k))
        if suffix in self.fail:
            return self.fail[suffix]
        jq = args[args.index("--jq") + 1]
        out = subprocess.run(
            [JQ, "-c", jq],
            input=json.dumps(self.payloads[suffix]),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        return 0, out, ""


@needs_jq
def test_cli_prints_tracking_line(capsys):
    gh = RawGh(
        reviews=[
            api_review(10, "c1", "CHANGES_REQUESTED"),
            api_review(11, "c2"),  # inline-only review
            api_review(12, "c3", "APPROVED", body="lgtm"),
            api_review(13, "c4", body="author note", login=AUTHOR),
            api_review(14, "c5", login=None, body="ghost"),
        ],
        comments=[api_comment(500, 11), api_comment(501, 13, login=AUTHOR)],
    )
    assert rr.main(["owner/repo", "7"], gh) == 0
    assert capsys.readouterr().out == f"review_rounds: 3 @ {HEAD}" + "\n"
    assert all("--paginate" in c for c in gh.calls if c[1].endswith("s"))


@needs_jq
def test_thread_replies_are_not_rounds(capsys):
    gh = RawGh(
        reviews=[api_review(10, "c1", "CHANGES_REQUESTED"), api_review(20, "c2")],
        comments=[api_comment(500, 10), api_comment(501, 20, reply_to=500)],
    )
    assert rr.main(["owner/repo", "7"], gh) == 0
    assert capsys.readouterr().out == f"review_rounds: 1 @ {HEAD}" + "\n"


@needs_jq
@pytest.mark.parametrize("char", ["\x85", "\u2028", "\u2029", "\x1c"])
def test_bodies_with_unicode_line_breaks_parse(char, capsys):
    gh = RawGh(reviews=[api_review(10, "c1", body=f"a{char}b")])
    assert rr.main(["owner/repo", "7"], gh) == 0
    assert capsys.readouterr().out == f"review_rounds: 1 @ {HEAD}" + "\n"


@needs_jq
def test_cli_reports_gh_failure(capsys):
    gh = RawGh(fail={"/pulls/7": (1, "", "HTTP 404: Not Found\n")})
    assert rr.main(["owner/repo", "7"], gh) == 1
    assert "HTTP 404" in capsys.readouterr().err


@pytest.mark.parametrize("payload", ["not json\n", "[1, 2]\n"])
def test_cli_rejects_unexpected_output(payload, capsys):
    def gh(args):
        if args[1].endswith("/pulls/7"):
            return 0, json.dumps({"author": AUTHOR, "head": HEAD}), ""
        return 0, payload, ""

    assert rr.main(["owner/repo", "7"], gh) == 1
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("args", [["owner", "7"], ["owner/repo", "0"], ["o/r", "x"]])
def test_cli_rejects_bad_arguments(args):
    with pytest.raises(SystemExit) as exc:
        rr.main(args, lambda a: (1, "", "unexpected call"))
    assert exc.value.code == 2
