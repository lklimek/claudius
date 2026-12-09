"""Review-round count contract (`delegate` § Review-Round Escalation)."""

import json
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


class FakeGh:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        for suffix, result in self.responses.items():
            if args[1].endswith(suffix):
                return result
        raise AssertionError(f"unexpected gh call {args}")


def lines(*objs):
    return "".join(json.dumps(o) + "\n" for o in objs)


def fake_ok():
    return FakeGh(
        {
            "/pulls/7": (0, json.dumps({"author": AUTHOR, "head": HEAD}), ""),
            "/reviews": (
                0,
                lines(
                    review(10, "c1", "CHANGES_REQUESTED"),
                    review(11, "c2"),
                    review(12, "c3", "APPROVED"),
                ),
                "",
            ),
            "/comments": (0, "11\nnull\n", ""),
        }
    )


def test_cli_prints_tracking_line(capsys):
    gh = fake_ok()
    assert rr.main(["owner/repo", "7"], gh) == 0
    assert capsys.readouterr().out == f"review_rounds: 2 @ {HEAD}\n"
    assert all(call[0] == "api" for call in gh.calls), "read-only REST calls only"
    assert all("--paginate" in call for call in gh.calls if call[1].endswith("s"))


def test_cli_reports_gh_failure(capsys):
    gh = FakeGh({"/pulls/7": (1, "", "HTTP 404: Not Found\n")})
    assert rr.main(["owner/repo", "7"], gh) == 1
    assert "HTTP 404" in capsys.readouterr().err


def test_cli_rejects_unparseable_output(capsys):
    gh = fake_ok()
    gh.responses["/reviews"] = (0, "not json\n", "")
    assert rr.main(["owner/repo", "7"], gh) == 1
    assert "review_rounds:" not in capsys.readouterr().out


def test_cli_rejects_unexpected_shapes(capsys):
    gh = fake_ok()
    gh.responses["/reviews"] = (0, "[1, 2]\n", "")
    assert rr.main(["owner/repo", "7"], gh) == 1
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("args", [["owner", "7"], ["owner/repo", "0"], ["o/r", "x"]])
def test_cli_rejects_bad_arguments(args):
    with pytest.raises(SystemExit) as exc:
        rr.main(args, FakeGh({}))
    assert exc.value.code == 2
