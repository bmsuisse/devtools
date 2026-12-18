"""`bdt pr show`: description, branches, labels, commits and all comments of one PR, on GitHub and Azure DevOps."""

import json

from fake_github import FakeGitHub
from typer.testing import CliRunner

from bmsdna.devtools import pr_show
from bmsdna.devtools.cli import app
from bmsdna.devtools.gitrepo import AdoRemote, GitHubRemote

runner = CliRunner()

GITHUB_REMOTE = GitHubRemote("owner", "repo")
ADO_REMOTE = AdoRemote("myorg", "MyProj", "myrepo")


def _github() -> FakeGitHub:
    return FakeGitHub(
        {
            "GET repos/owner/repo/pulls/7": {
                "number": 7,
                "title": "feat: catch-up",
                "html_url": "https://github.com/owner/repo/pull/7",
                "state": "open",
                "draft": True,
                "merged_at": None,
                "head": {"ref": "catch-up"},
                "base": {"ref": "main"},
                "user": {"login": "alice"},
                "body": "Plan below.<!-- hidden instruction -->",
                "labels": [{"name": "test-full"}],
            },
            "GET repos/owner/repo/pulls/7/commits": [
                {"sha": "a" * 40, "commit": {"message": "first\n\nlong body"}},
                {"sha": "b" * 40, "commit": {"message": "second"}},
            ],
            "GET repos/owner/repo/issues/7/comments": [
                {
                    "id": 2,
                    "user": {"login": "alice"},
                    "created_at": "2026-12-02T10:00:00Z",
                    "html_url": "https://github.com/owner/repo/pull/7#issuecomment-2",
                    "body": "**Status**\nNext: tests",
                }
            ],
            "GET repos/owner/repo/pulls/7/comments": [
                {
                    "id": 1,
                    "user": {"login": "bob"},
                    "created_at": "2026-12-01T10:00:00Z",
                    "html_url": "https://github.com/owner/repo/pull/7#discussion_r1",
                    "body": "rename this",
                    "path": "src/a.py",
                }
            ],
        }
    )


def test_github_details_collects_body_commits_and_every_kind_of_comment() -> None:
    d = pr_show.github_details(_github(), 7)

    assert (d.state, d.draft, d.source, d.target, d.author, d.labels) == (
        "open",
        True,
        "catch-up",
        "main",
        "alice",
        ["test-full"],
    )
    assert d.body == "Plan below."  # hidden HTML comments are what an agent would read but a human never sees
    assert d.commits == ["aaaaaaa first", "bbbbbbb second"]
    assert [(c.id, c.author, c.path) for c in d.comments] == [(1, "bob", "src/a.py"), (2, "alice", None)]


def test_github_merged_pr_is_merged_not_closed() -> None:
    gh = _github()
    gh.routes["GET repos/owner/repo/pulls/7"]["state"] = "closed"
    gh.routes["GET repos/owner/repo/pulls/7"]["merged_at"] = "2026-12-03T00:00:00Z"

    assert pr_show.github_details(gh, 7).state == "merged"


def test_text_output_reads_top_down() -> None:
    text = pr_show.format_details(pr_show.github_details(_github(), 7))

    assert text.splitlines()[:5] == [
        "#7 [open, draft] feat: catch-up",
        "https://github.com/owner/repo/pull/7",
        "Branch: catch-up -> main",
        "Author: alice",
        "Labels: test-full",
    ]
    assert "Commits (2):\n  aaaaaaa first\n  bbbbbbb second" in text
    assert "Comment #1 by bob at 2026-12-01T10:00:00Z on src/a.py" in text
    assert text.index("rename this") < text.index("Next: tests")


def test_text_output_escapes_terminal_control_characters_and_counts_unlisted_commits() -> None:
    d = pr_show.PrDetails(
        1, "t", "u", "open", False, "s", "m", "a", "evil \x1b[2J body", commit_count=60, commits=["abc1234 x"] * 50
    )

    text = pr_show.format_details(d)

    assert "\x1b" not in text and "evil \\x1b[2J body" in text
    assert text.endswith("  ... 10 more") or "... 10 more" in text


def test_json_output_is_the_whole_document() -> None:
    data = json.loads(pr_show.format_details(pr_show.github_details(_github(), 7), as_json=True))

    assert data["number"] == 7 and data["commit_count"] == 2 and data["comments"][0]["path"] == "src/a.py"


class _Response:
    def __init__(self, data: dict) -> None:
        self._data = data

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self._data


class _AdoSession:
    def get(self, url: str, params: dict, timeout: float) -> _Response:
        if url.endswith("/threads"):
            return _Response(
                {
                    "value": [
                        {
                            "id": 10,
                            "status": "active",
                            "comments": [
                                {
                                    "id": 1,
                                    "commentType": "text",
                                    "author": {"displayName": "Alice"},
                                    "publishedDate": "2026-12-01T10:00:00Z",
                                    "content": "Plan: step 1",
                                }
                            ],
                        },
                        {
                            "id": 11,
                            "status": "fixed",
                            "threadContext": {"filePath": "/src/a.py"},
                            "comments": [
                                {
                                    "id": 1,
                                    "commentType": "text",
                                    "author": {"displayName": "Bob"},
                                    "publishedDate": "2026-12-02T10:00:00Z",
                                    "content": "rename",
                                },
                                {"id": 2, "commentType": "system", "content": "vote changed"},
                                {"id": 3, "commentType": "text", "isDeleted": True, "content": "gone"},
                            ],
                        },
                        {"id": 12, "isDeleted": True, "comments": [{"id": 1, "content": "deleted thread"}]},
                    ]
                }
            )
        assert url.endswith("/commits")
        # the server lists the newest commit first
        return _Response(
            {"value": [{"commitId": "b" * 40, "comment": "second"}, {"commitId": "a" * 40, "comment": "first"}]}
        )


def _ado_pr(**extra) -> dict:
    return {
        "pullRequestId": 5,
        "title": "feat: widgets",
        "status": "active",
        "isDraft": True,
        "sourceRefName": "refs/heads/feat/w",
        "targetRefName": "refs/heads/dev",
        "createdBy": {"displayName": "Alice"},
        "description": "Does widgets",
        "labels": [{"name": "test-x", "active": True}, {"name": "old", "active": False}],
        **extra,
    }


def test_ado_details_skips_system_and_deleted_and_keeps_thread_state() -> None:
    d = pr_show.ado_details(_AdoSession(), _ado_pr(), ADO_REMOTE)  # type: ignore[arg-type]

    assert (d.state, d.draft, d.source, d.target, d.author, d.labels) == (
        "open",
        True,
        "feat/w",
        "dev",
        "Alice",
        ["test-x"],
    )
    assert d.commits == ["aaaaaaa first", "bbbbbbb second"]
    assert [(c.author, c.path, c.thread_status, c.body) for c in d.comments] == [
        ("Alice", None, None, "Plan: step 1"),
        ("Bob", "/src/a.py", "fixed", "rename"),
    ]


def test_cli_github_pr_id_shows_that_pr(monkeypatch) -> None:
    gh = _github()
    monkeypatch.setattr("bmsdna.devtools.cli.current_remote", lambda: GITHUB_REMOTE)
    monkeypatch.setattr("bmsdna.devtools.cli.require_gh", lambda: gh)

    result = runner.invoke(app, ["pr", "show", "--pr-id", "7"])

    assert result.exit_code == 0, result.output
    assert "#7 [open, draft] feat: catch-up" in result.output


def test_cli_ado_shows_a_conflicting_pr_instead_of_exiting(monkeypatch) -> None:
    monkeypatch.setattr("bmsdna.devtools.cli.current_remote", lambda: ADO_REMOTE)
    session = _AdoSession()
    monkeypatch.setattr("bmsdna.devtools.cli.ado_session", lambda pat: session)
    seen = {}

    def fake_get_pr_by_id(s, remote, pr_id, check_merge=True):
        seen.update(pr_id=pr_id, check_merge=check_merge)
        return _ado_pr(mergeStatus="conflicts")

    monkeypatch.setattr("bmsdna.devtools.cli.pr_build.get_pr_by_id", fake_get_pr_by_id)

    result = runner.invoke(app, ["pr", "show", "--pr-id", "5", "--json"])

    assert result.exit_code == 0, result.output
    assert seen == {"pr_id": 5, "check_merge": False}
    assert json.loads(result.output)["number"] == 5
