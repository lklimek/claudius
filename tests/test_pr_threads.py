"""Tests for scripts/pr_threads.py over fake wrapper-script runs (no network)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import pr_threads as pt  # noqa: E402

REPO = "dashpay/platform"


def thread(
    tid,
    cid,
    login,
    resolved=False,
    kind="User",
    path="src/a.rs",
    line=42,
    body="**Bug**: wrong amount\nmore detail",
    outdated=False,
):
    return {
        "id": tid,
        "isResolved": resolved,
        "isOutdated": outdated,
        "comments": {
            "nodes": [
                {
                    "databaseId": cid,
                    "path": path,
                    "line": line,
                    "originalLine": 40,
                    "body": body,
                    "author": {"login": login, "__typename": kind},
                }
            ]
        },
    }


THREADS = [
    thread("PRRT_a", 101, "coderabbitai", kind="Bot"),
    thread(
        "PRRT_b", 102, "thepastaclaw", body="<!-- id -->\n\n  Nit:\x1b[31m red\x1b[0m"
    ),
    thread("PRRT_c", 103, "lklimek", resolved=True),
    thread("PRRT_d", 104, "lklimek", line=None, outdated=True),
]


def listing(nodes=THREADS):
    data = {
        "data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": nodes}}}}
    }
    return 0, json.dumps(data), ""


class Scripts:
    """Fake runner keyed by wrapper script name; values (rc, out, err) or lists."""

    def __init__(self, **resp):
        self.resp, self.calls = resp, []

    def __call__(self, script, args):
        self.calls.append((script, args))
        if script == "gh-post-review-reply.sh":
            self.bodies = getattr(self, "bodies", [])
            self.bodies.append(Path(args[3]).read_text(encoding="utf-8"))
        r = self.resp[script]
        return r.pop(0) if isinstance(r, list) else r


RESOLVED = (0, '{"data":{"t0":{"thread":{"isResolved":true}}}}', "")


def comments(*rows):
    return 0, json.dumps(list(rows)), ""


def reply_row(to, body, url="https://github.com/x/pull/1#discussion_r9"):
    return {"id": 9, "in_reply_to_id": to, "body": body, "html_url": url}


def run(argv, fake, capsys=None):
    rc = pt.main(["--repo", REPO, *argv], fake)
    return rc, (capsys.readouterr().out.splitlines() if capsys else None)


# --- list ---------------------------------------------------------------------------


def test_list_unresolved_compact(capsys):
    rc, out = run(
        ["list", "7", "--bot", "thepastaclaw"],
        Scripts(**{"gh-list-review-threads.sh": listing()}),
        capsys,
    )
    assert rc == 0
    assert out[0] == "PR7: 3 unresolved of 4 threads (2 bot, 1 human)"
    assert out[1] == "PRRT_a 101 coderabbitai bot src/a.rs:42 — **Bug**: wrong amount"
    assert out[2] == "PRRT_b 102 thepastaclaw bot src/a.rs:42 — Nit: red"
    assert (
        out[3]
        == "PRRT_d 104 lklimek human src/a.rs:40 outdated — **Bug**: wrong amount"
    )
    assert len(out) == 4


def test_list_limit_names_the_cut(capsys):
    rc, out = run(
        ["list", "7", "--limit", "1"],
        Scripts(**{"gh-list-review-threads.sh": listing()}),
        capsys,
    )
    assert rc == 0 and out[-1] == "… 2 more not shown (--limit 1)"


def test_list_failure_exits_2(capsys):
    rc, out = run(
        ["list", "7"],
        Scripts(
            **{"gh-list-review-threads.sh": (1, "", "Error: gh api graphql failed")}
        ),
        capsys,
    )
    assert rc == 2 and out == ["PR7: threads unknown (Error: gh api graphql failed)"]


# --- apply ----------------------------------------------------------------------------


def actions_file(tmp_path, rows):
    f = tmp_path / "actions.json"
    f.write_text(json.dumps(rows), encoding="utf-8")
    return str(f)


def test_apply_reply_and_resolve_in_order(tmp_path, capsys):
    (tmp_path / "b.md").write_text("Fixed in abc.\n\nfooter", encoding="utf-8")
    f = actions_file(
        tmp_path,
        [
            {"thread": "PRRT_a", "action": "both", "body": "Done in abc."},
            {"thread": "102", "action": "resolve"},
            {"thread": "PRRT_d", "action": "reply", "body_file": "b.md"},
        ],
    )
    fake = Scripts(
        **{
            "gh-list-review-threads.sh": listing(),
            "gh-fetch-review-comments.sh": comments(),
            "gh-post-review-reply.sh": [
                (0, "https://u/1\n", ""),
                (0, "https://u/2\n", ""),
            ],
            "gh-resolve-review-threads.sh": RESOLVED,
        }
    )
    rc, out = run(["apply", "7", f], fake, capsys)
    assert rc == 0
    assert out == [
        "ok reply PRRT_a https://u/1",
        "ok resolve PRRT_a",
        "ok resolve PRRT_b",
        "ok reply PRRT_d https://u/2",
        "applied 4, skipped 0",
    ]
    posts = [c for c in fake.calls if c[0] == "gh-post-review-reply.sh"]
    assert posts[0][1][:3] == [REPO, "7", "101"]
    assert fake.bodies == ["Done in abc.", "Fixed in abc.\n\nfooter"]
    resolves = [c[1] for c in fake.calls if c[0] == "gh-resolve-review-threads.sh"]
    assert resolves == [["PRRT_a"], ["PRRT_b"]]


def test_apply_rerun_skips_posted_reply_and_resolved_thread(tmp_path, capsys):
    nodes = [thread("PRRT_a", 101, "coderabbitai", kind="Bot", resolved=True)]
    f = actions_file(
        tmp_path, [{"thread": "PRRT_a", "action": "both", "body": "Done.\r\n"}]
    )
    fake = Scripts(
        **{
            "gh-list-review-threads.sh": listing(nodes),
            "gh-fetch-review-comments.sh": comments(reply_row(101, "Done.")),
        }
    )
    rc, out = run(["apply", "7", f], fake, capsys)
    assert rc == 0
    assert out == [
        "skip reply PRRT_a: already posted https://github.com/x/pull/1#discussion_r9",
        "skip resolve PRRT_a: already resolved",
        "applied 0, skipped 2",
    ]
    assert not any(
        c[0] in ("gh-post-review-reply.sh", "gh-resolve-review-threads.sh")
        for c in fake.calls
    )


def test_apply_stops_at_first_failure_and_lists_the_rest(tmp_path, capsys):
    f = actions_file(
        tmp_path,
        [
            {"thread": "PRRT_a", "action": "both", "body": "x"},
            {"thread": "PRRT_b", "action": "reply", "body": "y"},
        ],
    )
    fake = Scripts(
        **{
            "gh-list-review-threads.sh": listing(),
            "gh-fetch-review-comments.sh": comments(),
            "gh-post-review-reply.sh": (0, "https://u/1", ""),
            "gh-resolve-review-threads.sh": (
                1,
                "",
                "Error: FORBIDDEN resolveReviewThread",
            ),
        }
    )
    rc, out = run(["apply", "7", f], fake, capsys)
    assert rc == 2
    assert out == [
        "ok reply PRRT_a https://u/1",
        "FAIL resolve PRRT_a: Error: FORBIDDEN resolveReviewThread",
        "not applied: PRRT_a resolve, PRRT_b reply",
    ]
    assert len([c for c in fake.calls if c[0] == "gh-post-review-reply.sh"]) == 1


def test_apply_resolve_without_confirmation_is_a_failure(tmp_path, capsys):
    f = actions_file(tmp_path, [{"thread": "PRRT_a", "action": "resolve"}])
    fake = Scripts(
        **{
            "gh-list-review-threads.sh": listing(),
            "gh-resolve-review-threads.sh": (0, "No threads to resolve.", ""),
        }
    )
    rc, out = run(["apply", "7", f], fake, capsys)
    assert rc == 2 and out[0].startswith("FAIL resolve PRRT_a: unconfirmed")


def test_apply_reply_failure_posts_nothing_else(tmp_path, capsys):
    f = actions_file(tmp_path, [{"thread": "PRRT_a", "action": "both", "body": "x"}])
    fake = Scripts(
        **{
            "gh-list-review-threads.sh": listing(),
            "gh-fetch-review-comments.sh": comments(),
            "gh-post-review-reply.sh": (1, "", "HTTP 422"),
        }
    )
    rc, out = run(["apply", "7", f], fake, capsys)
    assert rc == 2
    assert out == [
        "FAIL reply PRRT_a: HTTP 422",
        "not applied: PRRT_a reply, PRRT_a resolve",
    ]


@pytest.mark.parametrize(
    ("rows", "err"),
    [
        (
            [{"thread": "PRRT_zz", "action": "resolve"}],
            "PRRT_zz: no such thread on PR7",
        ),
        (
            [{"thread": "PRRT_a", "action": "close"}],
            "PRRT_a: action must be reply, resolve or both",
        ),
        (
            [{"thread": "PRRT_a", "action": "reply"}],
            "PRRT_a: reply needs exactly one of body, body_file",
        ),
        (
            [{"thread": "PRRT_a", "action": "reply", "body": " "}],
            "PRRT_a: empty reply body",
        ),
        (
            [{"thread": "PRRT_c", "action": "reply", "body": "x"}],
            "PRRT_c: thread already resolved; not replying",
        ),
        (
            [
                {"thread": "PRRT_a", "action": "resolve"},
                {"thread": "101", "action": "reply", "body": "x"},
            ],
            "101: thread PRRT_a listed twice",
        ),
        ({"thread": "PRRT_a"}, "actions file must be a JSON list"),
    ],
)
def test_apply_preflight_rejects_before_any_write(tmp_path, capsys, rows, err):
    f = actions_file(tmp_path, rows)
    fake = Scripts(
        **{
            "gh-list-review-threads.sh": listing(),
            "gh-fetch-review-comments.sh": comments(),
        }
    )
    rc, out = run(["apply", "7", f], fake, capsys)
    assert rc == 2
    assert out == [f"rejected: {err}", "nothing applied"]
    assert not any(
        c[0] in ("gh-post-review-reply.sh", "gh-resolve-review-threads.sh")
        for c in fake.calls
    )


def test_apply_comments_fetch_failure_applies_nothing(tmp_path, capsys):
    f = actions_file(tmp_path, [{"thread": "PRRT_a", "action": "reply", "body": "x"}])
    fake = Scripts(
        **{
            "gh-list-review-threads.sh": listing(),
            "gh-fetch-review-comments.sh": (1, "", "HTTP 502"),
        }
    )
    rc, out = run(["apply", "7", f], fake, capsys)
    assert rc == 2 and out == [
        "rejected: review comments unknown (HTTP 502)",
        "nothing applied",
    ]


def test_script_runner_resolves_sibling_scripts():
    assert pt.SCRIPT_DIR == REPO_ROOT / "scripts"
    for name in (
        "gh-list-review-threads.sh",
        "gh-fetch-review-comments.sh",
        "gh-post-review-reply.sh",
        "gh-resolve-review-threads.sh",
    ):
        assert (pt.SCRIPT_DIR / name).is_file()
