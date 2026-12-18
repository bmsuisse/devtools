"""`bdt pr info` (polled by status integrations) and `bdt issue take` (GitHub issue #68)."""

import json
from collections.abc import Collection

import pytest
import requests
from fake_github import FakeGitHub
from typer.testing import CliRunner

from bmsdna.devtools import pr_info, pr_ref
from bmsdna.devtools.cli import app
from bmsdna.devtools.gitrepo import AdoRemote, GitHubRemote, UnknownRemoteError

runner = CliRunner()

GITHUB_REMOTE = GitHubRemote("owner", "repo")
ADO_REMOTE = AdoRemote("myorg", "MyProj", "myrepo")

PASS = {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS", "name": "a"}
SKIPPED = {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SKIPPED", "name": "b"}
FAIL = {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "FAILURE", "name": "c"}
CANCELLED = {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "CANCELLED", "name": "d"}
RUNNING = {"__typename": "CheckRun", "status": "IN_PROGRESS", "name": "e"}
WAITING = {"__typename": "CheckRun", "status": "WAITING", "name": "f"}


@pytest.mark.parametrize(
    "checks,expected",
    [
        ([], pr_info.BUILD_NONE),
        ([SKIPPED], pr_info.BUILD_NONE),
        ([PASS, SKIPPED], pr_info.BUILD_PASSING),
        ([PASS, RUNNING], pr_info.BUILD_PENDING),
        ([PASS, WAITING], pr_info.BUILD_WAITING),
        ([RUNNING, WAITING], pr_info.BUILD_WAITING),
        ([PASS, FAIL, RUNNING, WAITING], pr_info.BUILD_FAILING),
        # same as `bdt pr status`, which exits 0 for a PR whose only odd check was cancelled
        ([PASS, CANCELLED], pr_info.BUILD_PASSING),
    ],
)
def test_build_state_worst_state_wins(checks, expected) -> None:
    assert pr_info.build_state(checks) == expected


GH_PR = {
    "number": 69,
    "title": "feat: mod",
    "url": "https://github.com/owner/repo/pull/69",
    "state": "OPEN",
    "isDraft": True,
    "closingIssuesReferences": [
        {"number": 68, "url": "https://github.com/owner/repo/issues/68", "repository": {"name": "repo"}}
    ],
    "statusCheckRollup": [PASS, RUNNING],
}


def test_github_info_links_pr_and_closed_issue() -> None:
    info = pr_info.github_info(GH_PR, GITHUB_REMOTE)

    assert info.to_json_dict() == {
        "number": 69,
        "title": "feat: mod",
        "url": "https://github.com/owner/repo/pull/69",
        "state": "open",
        "draft": True,
        "build": "pending",
        "issues": [{"number": 68, "url": "https://github.com/owner/repo/issues/68"}],
        "merge": "clean",
        "target": "",
        "conflicts": [],
        "target_behind": None,
        "cancel_reason": None,
        "cancel_session": None,
        "abandon_reason": None,
        "abandon_session": None,
        "repo": "owner/repo",
    }


def test_github_info_without_closing_issue_has_no_issues() -> None:
    assert pr_info.github_info({**GH_PR, "closingIssuesReferences": []}, GITHUB_REMOTE).issues == []


def test_github_info_ignores_closed_issues_of_other_repos() -> None:
    other = {"number": 9, "url": "https://github.com/owner/other/issues/9", "repository": {"name": "other"}}
    assert pr_info.github_info({**GH_PR, "closingIssuesReferences": [other]}, GITHUB_REMOTE).issues == []


def test_github_info_ignores_same_named_repo_of_another_owner() -> None:
    other = {
        "number": 9,
        "url": "https://github.com/otherorg/repo/issues/9",
        "repository": {"name": "repo", "owner": {"login": "otherorg"}},
    }
    mine = {
        "number": 8,
        "url": "https://github.com/Owner/repo/issues/8",
        "repository": {"name": "repo", "owner": {"login": "Owner"}},
    }
    info = pr_info.github_info({**GH_PR, "closingIssuesReferences": [other, mine]}, GITHUB_REMOTE)
    assert [i.number for i in info.issues] == [8]


def test_github_info_strips_terminal_escapes_from_title() -> None:
    info = pr_info.github_info({**GH_PR, "title": "evil\x1b]8;;http://x\x07 \u202etitle"}, GITHUB_REMOTE)
    assert info.title == "evil]8;;http://x title"


ADO_PR = {
    "pullRequestId": 42,
    "title": "feat: widgets",
    "status": "active",
    "isDraft": False,
    "sourceRefName": "refs/heads/feat/widgets",
    "description": "see https://dev.azure.com/myorg/MyProj/_workitems/edit/7",
}


def _build(status: str, result: str | None = None, pipeline: int = 1) -> dict:
    return {
        "id": 100 + pipeline,
        "definition": {"id": pipeline, "name": f"p{pipeline}"},
        "status": status,
        "result": result,
    }


@pytest.mark.parametrize(
    "builds,approval,expected",
    [
        ([], False, pr_info.BUILD_NONE),
        ([_build("completed", "succeeded"), _build("completed", "canceled", 2)], False, pr_info.BUILD_CANCELLED),
        ([_build("completed", "succeeded"), _build("inProgress", None, 2)], False, pr_info.BUILD_PENDING),
        ([_build("notStarted")], False, pr_info.BUILD_PENDING),
        ([_build("inProgress")], True, pr_info.BUILD_WAITING),
        ([_build("completed", "failed"), _build("inProgress", None, 2)], True, pr_info.BUILD_FAILING),
    ],
)
def test_ado_build_state_matches_pr_status(builds, approval, expected) -> None:
    assert pr_info.ado_build_state(builds, approval) == expected


def _ado_builds(monkeypatch, builds: list[dict], approvals: list | None = None) -> list[str]:
    """Stub the ADO build lookups; returns the source branches asked about."""
    asked: list[str] = []
    monkeypatch.setattr(
        "bmsdna.devtools.pr_info.pr_build.get_builds_for_pr", lambda s, r, branch, pr_id: asked.append(branch) or builds
    )
    monkeypatch.setattr("bmsdna.devtools.pr_info.pr_build.find_pending_approvals", lambda s, r, b: approvals or [])
    return asked


def test_ado_info_links_pr_and_work_item_and_judges_builds(monkeypatch) -> None:
    asked = _ado_builds(monkeypatch, [_build("completed", "succeeded"), _build("completed", "failed", 2)])

    info = pr_info.ado_info(None, ADO_PR, ADO_REMOTE)  # ty: ignore[invalid-argument-type]

    assert asked == ["feat/widgets"]
    assert info.build == pr_info.BUILD_FAILING
    assert info.state == "open"
    assert info.url == "https://dev.azure.com/myorg/MyProj/_git/myrepo/pullrequest/42"
    assert [i.number for i in info.issues] == [7]
    assert info.issues[0].url == "https://dev.azure.com/myorg/MyProj/_workitems/edit/7"


def test_ado_info_running_build_blocked_on_approval_is_waiting(monkeypatch) -> None:
    _ado_builds(monkeypatch, [_build("inProgress")], approvals=[("build", [], [])])

    assert pr_info.ado_info(None, ADO_PR, ADO_REMOTE).build == pr_info.BUILD_WAITING  # ty: ignore[invalid-argument-type]


def test_ado_info_unknown_build_when_ado_cannot_be_asked(monkeypatch) -> None:
    def boom(*a):
        raise requests.ConnectionError("down")

    monkeypatch.setattr("bmsdna.devtools.pr_info.pr_build.get_builds_for_pr", boom)

    assert pr_info.ado_info(None, ADO_PR, ADO_REMOTE).build == pr_info.BUILD_UNKNOWN  # ty: ignore[invalid-argument-type]


def _github_cli(monkeypatch) -> None:
    monkeypatch.setattr("bmsdna.devtools.cli.current_remote", lambda: GITHUB_REMOTE)
    monkeypatch.setattr("bmsdna.devtools.cli.require_gh", lambda: "gh")
    monkeypatch.setattr("bmsdna.devtools.cli.gh_pr.resolve_pr_id", lambda gh, pr_id, target=None: pr_id)
    monkeypatch.setattr("bmsdna.devtools.cli.gh_pr.get_pr", lambda gh, pr_id=None, fields="": GH_PR)


def test_pr_info_json(monkeypatch) -> None:
    _github_cli(monkeypatch)

    result = runner.invoke(app, ["pr", "info", "--json"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["number"] == 69 and data["build"] == "pending" and data["issues"][0]["number"] == 68


def test_pr_info_text_mentions_pr_and_issue_links(monkeypatch) -> None:
    _github_cli(monkeypatch)

    result = runner.invoke(app, ["pr", "info"])

    assert result.exit_code == 0, result.output
    assert "https://github.com/owner/repo/pull/69" in result.output
    assert "https://github.com/owner/repo/issues/68" in result.output


def test_pr_info_passes_pr_id(monkeypatch) -> None:
    monkeypatch.setattr("bmsdna.devtools.cli.current_remote", lambda: GITHUB_REMOTE)
    monkeypatch.setattr("bmsdna.devtools.cli.require_gh", lambda: "gh")
    seen = {}
    monkeypatch.setattr(
        "bmsdna.devtools.cli.gh_pr.get_pr", lambda gh, pr_id=None, fields="": seen.update(pr_id=pr_id) or GH_PR
    )

    assert runner.invoke(app, ["pr", "info", "--json", "--pr-id", "5"]).exit_code == 0
    assert seen == {"pr_id": 5}


def _two_open_prs(monkeypatch) -> list[int | None]:
    """GitHub remote whose branch has PRs 69 and 70 open; returns the `(number, target)` lookups made."""
    monkeypatch.setattr("bmsdna.devtools.cli.current_remote", lambda: GITHUB_REMOTE)
    monkeypatch.setattr("bmsdna.devtools.cli.require_gh", lambda: "gh")
    monkeypatch.setattr("bmsdna.devtools.cli.gh_pr.open_pr_numbers", lambda gh, target=None: [69, 70])
    seen: list[int | None] = []

    def get_pr(gh, pr_id=None, fields=""):
        seen.append(pr_id)
        return {**GH_PR, "number": pr_id, "title": f"PR {pr_id}", "isDraft": pr_id == 70}

    monkeypatch.setattr("bmsdna.devtools.cli.gh_pr.get_pr", get_pr)
    return seen


def test_pr_info_all_json_lists_every_open_pr(monkeypatch) -> None:
    seen = _two_open_prs(monkeypatch)

    result = runner.invoke(app, ["pr", "info", "--json", "--all"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert [(d["number"], d["title"], d["draft"]) for d in data] == [(69, "PR 69", False), (70, "PR 70", True)]
    assert set(data[0]) == set(pr_info.PrInfo(1, "", "", "open", False, "none").to_json_dict())
    assert seen == [69, 70]


def test_pr_info_all_text_separates_the_prs(monkeypatch) -> None:
    _two_open_prs(monkeypatch)

    result = runner.invoke(app, ["pr", "info", "--all"])

    assert result.exit_code == 0, result.output
    first, second = result.output.strip().split("\n\n")
    assert first.startswith("PR #69: PR 69") and second.startswith("PR #70: PR 70 (open, draft")


def test_pr_info_all_without_pr_is_an_empty_list(monkeypatch) -> None:
    monkeypatch.setattr("bmsdna.devtools.cli.current_remote", lambda: GITHUB_REMOTE)
    monkeypatch.setattr("bmsdna.devtools.cli.require_gh", lambda: "gh")
    monkeypatch.setattr("bmsdna.devtools.cli.gh_pr.open_pr_numbers", lambda gh, target=None: [])

    result = runner.invoke(app, ["pr", "info", "--json", "--all"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == []


def test_pr_info_all_passes_target_branch(monkeypatch) -> None:
    monkeypatch.setattr("bmsdna.devtools.cli.current_remote", lambda: GITHUB_REMOTE)
    monkeypatch.setattr("bmsdna.devtools.cli.require_gh", lambda: "gh")
    targets: list = []
    monkeypatch.setattr(
        "bmsdna.devtools.cli.gh_pr.open_pr_numbers", lambda gh, target=None: targets.append(target) or []
    )

    assert runner.invoke(app, ["pr", "info", "--json", "--all", "--target-branch", "main"]).exit_code == 0
    assert targets == ["main"]


def test_pr_info_all_rejects_pr_id(monkeypatch) -> None:
    # a usage error (exit 2) before any lookup: nothing is stubbed here. The message is a rich-wrapped box, so not matched on
    result = runner.invoke(app, ["pr", "info", "--all", "--pr-id", "5"])

    assert result.exit_code == 2


def test_pr_info_all_on_azure_devops_lists_active_prs(monkeypatch) -> None:
    monkeypatch.setattr("bmsdna.devtools.cli.current_remote", lambda: ADO_REMOTE)
    monkeypatch.setattr("bmsdna.devtools.ado_auth.auth_header", lambda pat: {})
    monkeypatch.setattr("bmsdna.devtools.cli.current_branch", lambda: "feat/widgets")
    asked: list = []
    monkeypatch.setattr(
        "bmsdna.devtools.cli.pr_build.get_active_prs",
        lambda session, remote, source, target: (
            asked.append((source, target)) or [ADO_PR, {**ADO_PR, "pullRequestId": 43}]
        ),
    )
    _ado_builds(monkeypatch, [_build("completed", "succeeded")])

    result = runner.invoke(app, ["pr", "info", "--json", "--all", "--target-branch", "main"])

    assert result.exit_code == 0, result.output
    assert [d["number"] for d in json.loads(result.output)] == [42, 43]
    assert asked == [("feat/widgets", "main")]


def test_gh_open_pr_numbers_lists_open_prs_of_the_branch(monkeypatch) -> None:
    from bmsdna.devtools import gh_pr

    monkeypatch.setattr(gh_pr, "current_branch", lambda: "feat")
    asked: list = []
    monkeypatch.setattr(
        gh_pr,
        "_branch_prs",
        lambda gh, branch, state="all", base=None: (
            asked.append((branch, state, base)) or [{"number": 3}, {"number": 2}]
        ),
    )

    assert gh_pr.open_pr_numbers(None, "main") == [3, 2]  # ty: ignore[invalid-argument-type]
    assert asked == [("feat", "open", "main")]


def test_ado_get_active_prs_asks_for_active_prs_of_the_branch() -> None:
    from bmsdna.devtools import pr_build

    class Session:
        def get(self, url, params, timeout):
            self.params = params

            class R:
                def raise_for_status(self): ...
                def json(self):
                    return {"value": [{"pullRequestId": 1}]}

            return R()

    session = Session()
    assert pr_build.get_active_prs(session, ADO_REMOTE, "feat", None) == [{"pullRequestId": 1}]  # ty: ignore[invalid-argument-type]
    assert session.params["searchCriteria.status"] == "active"
    assert session.params["searchCriteria.sourceRefName"] == "refs/heads/feat"
    assert "searchCriteria.targetRefName" not in session.params


# -- --pr-id: several PRs, of this or other repos ----------------------------


def _parse(text: str, here=GITHUB_REMOTE) -> pr_ref.PrRef:
    return pr_ref.parse_pr_ref(text, lambda: here)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("12", pr_ref.PrRef(12, None)),
        ("#12", pr_ref.PrRef(12, None)),
        ("other/api#7", pr_ref.PrRef(7, GitHubRemote("other", "api"))),
        ("https://github.com/other/api/pull/7", pr_ref.PrRef(7, GitHubRemote("other", "api"))),
        ("https://github.com/other/api/pull/7/files#diff", pr_ref.PrRef(7, GitHubRemote("other", "api"))),
    ],
)
def test_parse_pr_ref_on_a_github_checkout(text, expected) -> None:
    assert _parse(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("12", pr_ref.PrRef(12, None)),
        ("OtherProj/api#7", pr_ref.PrRef(7, AdoRemote("myorg", "OtherProj", "api"))),
        ("otherorg/OtherProj/api#7", pr_ref.PrRef(7, AdoRemote("otherorg", "OtherProj", "api"))),
        (
            "https://dev.azure.com/otherorg/BMS%20-%20Data/_git/api/pullrequest/7",
            pr_ref.PrRef(7, AdoRemote("otherorg", "BMS - Data", "api")),
        ),
        (
            "https://otherorg.visualstudio.com/Proj/_git/api/pullrequest/7?_a=files",
            pr_ref.PrRef(7, AdoRemote("otherorg", "Proj", "api")),
        ),
        (
            "https://otherorg.visualstudio.com/DefaultCollection/Proj/_git/api/pullrequest/7",
            pr_ref.PrRef(7, AdoRemote("otherorg", "Proj", "api")),
        ),
        ("https://github.com/other/api/pull/7", pr_ref.PrRef(7, GitHubRemote("other", "api"))),
    ],
)
def test_parse_pr_ref_on_an_azure_devops_checkout(text, expected) -> None:
    assert _parse(text, ADO_REMOTE) == expected


@pytest.mark.parametrize(
    "text",
    [
        "abc",
        "owner/repo",
        "owner/repo#",
        "a/b/c/d#1",
        "/repo#1",
        "https://example.com/x/y/pull/1",
        "https://github.com/o/r/issues/1",
    ],
)
def test_parse_pr_ref_rejects_what_is_not_a_pr(text) -> None:
    with pytest.raises(pr_ref.PrRefError, match="can't read"):
        _parse(text)


def test_parse_pr_ref_three_part_shorthand_is_azure_devops_only() -> None:
    with pytest.raises(pr_ref.PrRefError, match="owner/repo#N"):
        _parse("a/b/c#1")


def test_parse_pr_ref_shorthand_needs_a_checkout_but_a_url_does_not() -> None:
    def no_checkout():
        raise SystemExit("fatal: not a git repository")

    with pytest.raises(pr_ref.PrRefError, match="use the PR's URL"):
        pr_ref.parse_pr_ref("other/api#7", no_checkout)
    assert pr_ref.parse_pr_ref("https://github.com/other/api/pull/7", no_checkout).pr_id == 7
    assert pr_ref.parse_pr_ref("7", no_checkout).remote is None


def test_split_values_takes_repeated_and_comma_separated() -> None:
    assert pr_ref.split_values(["1, 2", "o/r#3", " ", "4,"]) == ["1", "2", "o/r#3", "4"]


def _ref_cli(monkeypatch, missing: Collection[str] = ()) -> list[tuple]:
    """GitHub remote; PRs are answered per (owner/repo, number), those in `missing` fail like GitHub's 404 does."""
    monkeypatch.setattr("bmsdna.devtools.cli.current_remote", lambda: GITHUB_REMOTE)
    monkeypatch.setattr("bmsdna.devtools.cli._current_remote_or_none", lambda: GITHUB_REMOTE)

    class Client:
        def __init__(self, owner="owner", repo="repo"):
            self.owner, self.repo = owner, repo

        def for_repo(self, owner, repo):
            return Client(owner, repo)

    monkeypatch.setattr("bmsdna.devtools.cli.require_gh", Client)
    seen: list[tuple] = []

    def get_pr(gh, pr_id=None, fields=""):
        key = f"{gh.owner}/{gh.repo}#{pr_id}"
        seen.append((gh.owner, gh.repo, pr_id))
        if key in missing:
            raise SystemExit(f"Pull request #{pr_id} not found in {gh.owner}/{gh.repo}")
        return {**GH_PR, "number": pr_id, "title": f"PR {key}"}

    monkeypatch.setattr("bmsdna.devtools.cli.gh_pr.get_pr", get_pr)
    return seen


def test_pr_id_single_cross_repo_entry_is_one_object_with_its_repo(monkeypatch) -> None:
    seen = _ref_cli(monkeypatch)

    result = runner.invoke(app, ["pr", "info", "--json", "--pr-id", "other/api#7"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["number"] == 7 and data["repo"] == "other/api" and data["title"] == "PR other/api#7"
    assert seen == [("other", "api", 7)]


def test_pr_id_several_entries_are_a_list_in_order_whatever_the_repo(monkeypatch) -> None:
    seen = _ref_cli(monkeypatch)

    result = runner.invoke(
        app,
        [
            "pr",
            "info",
            "--json",
            "--pr-id",
            "5,other/api#7",
            "--pr-id",
            "https://github.com/third/web/pull/9",
            "--pr-id",
            "5",
        ],
    )

    assert result.exit_code == 0, result.output
    assert [(d["repo"], d["number"]) for d in json.loads(result.output)] == [
        ("owner/repo", 5),
        ("other/api", 7),
        ("third/web", 9),
    ]
    assert seen == [("owner", "repo", 5), ("other", "api", 7), ("third", "web", 9)]  # the duplicate asked once


def test_pr_id_several_entries_text_names_the_repo(monkeypatch) -> None:
    _ref_cli(monkeypatch)

    result = runner.invoke(app, ["pr", "info", "--pr-id", "5", "--pr-id", "other/api#7"])

    assert result.exit_code == 0, result.output
    assert "PR owner/repo#5: PR owner/repo#5" in result.output and "PR other/api#7: " in result.output


def test_pr_id_one_failing_entry_does_not_hide_the_others(monkeypatch) -> None:
    _ref_cli(monkeypatch, missing={"other/api#7"})

    result = runner.invoke(app, ["pr", "info", "--json", "--pr-id", "5", "--pr-id", "other/api#7", "--pr-id", "6"])

    assert result.exit_code == 1
    assert result.stdout.strip().startswith("[") and [
        d["number"] for d in json.loads(result.stdout.splitlines()[0])
    ] == [5, 6]
    assert "error: other/api#7: Pull request #7 not found in other/api" in result.stderr


def test_pr_id_same_pr_twice_is_a_list_of_one_even_when_spelled_differently(monkeypatch) -> None:
    seen = _ref_cli(monkeypatch)

    for spec in ("5,5", "5,Owner/Repo#5", "5,https://github.com/owner/repo/pull/5", "x/y#1,X/Y#1"):
        seen.clear()
        result = runner.invoke(app, ["pr", "info", "--json", "--pr-id", spec])

        assert result.exit_code == 0, result.output
        assert len(json.loads(result.output)) == 1
        assert len(seen) == 1


def test_pr_id_unusable_checkout_only_fails_the_entries_that_need_it(monkeypatch) -> None:
    seen = _ref_cli(monkeypatch)

    def no_origin():
        raise UnknownRemoteError("'x' doesn't look like a GitHub or Azure DevOps remote")

    monkeypatch.setattr("bmsdna.devtools.cli.current_remote", no_origin)
    monkeypatch.setattr("bmsdna.devtools.cli._current_remote_or_none", lambda: None)

    result = runner.invoke(app, ["pr", "info", "--json", "--pr-id", "5,https://github.com/other/api/pull/7"])

    assert result.exit_code == 1
    assert [d["number"] for d in json.loads(result.stdout.splitlines()[0])] == [7]
    assert "error: #5: " in result.stderr
    assert seen == [("other", "api", 7)]


def test_current_remote_or_none_is_quiet_outside_a_checkout(tmp_path, monkeypatch, capfd) -> None:
    from bmsdna.devtools import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))

    assert cli._current_remote_or_none() is None
    assert capfd.readouterr().err == ""


def test_pr_id_single_failing_cross_repo_entry_is_an_error_without_output(monkeypatch) -> None:
    _ref_cli(monkeypatch, missing={"other/api#7"})

    result = runner.invoke(app, ["pr", "info", "--json", "--pr-id", "other/api#7"])

    assert result.exit_code == 1
    assert result.stdout == "" and "error: other/api#7: " in result.stderr


def test_pr_id_unreadable_entry_is_a_usage_error_before_any_lookup(monkeypatch) -> None:
    seen = _ref_cli(monkeypatch)

    result = runner.invoke(app, ["pr", "info", "--pr-id", "5", "--pr-id", "nonsense"])

    assert result.exit_code == 2
    assert seen == []


def test_pr_id_on_azure_devops_resolves_each_repo(monkeypatch) -> None:
    monkeypatch.setattr("bmsdna.devtools.cli.current_remote", lambda: ADO_REMOTE)
    monkeypatch.setattr("bmsdna.devtools.ado_auth.auth_header", lambda pat: {})
    asked: list = []
    monkeypatch.setattr(
        "bmsdna.devtools.cli.pr_build.get_pr_by_id",
        lambda session, remote, pr_id: asked.append((remote, pr_id)) or {**ADO_PR, "pullRequestId": pr_id},
    )
    _ado_builds(monkeypatch, [_build("completed", "succeeded")])

    result = runner.invoke(app, ["pr", "info", "--json", "--pr-id", "42", "--pr-id", "Other/api#7"])

    assert result.exit_code == 0, result.output
    assert [d["repo"] for d in json.loads(result.output)] == ["myorg/MyProj/myrepo", "myorg/Other/api"]
    assert asked == [(ADO_REMOTE, 42), (AdoRemote("myorg", "Other", "api"), 7)]


def test_pr_id_cannot_be_combined_with_all() -> None:
    assert runner.invoke(app, ["pr", "info", "--all", "--pr-id", "5"]).exit_code == 2
    assert runner.invoke(app, ["pr", "info", "--all", "--pr-id", "o/r#5"]).exit_code == 2


def test_github_client_for_repo_keeps_the_credentials() -> None:
    from bmsdna.devtools.github_api import GitHubClient

    other = GitHubClient("tok", "o", "r").for_repo("x", "y")

    assert (other.owner, other.repo) == ("x", "y") and other.session.headers["Authorization"] == "Bearer tok"


# -- bdt issue take ---------------------------------------------------------


def _take_cli(monkeypatch, *, user: str = "octocat") -> list[tuple]:
    """GitHub remote with `gh api user` answering `user`; returns the recorded `gh_issue.comment` calls."""
    _github_cli(monkeypatch)
    monkeypatch.setattr("bmsdna.devtools.cli._current_user", lambda remote: user)
    calls: list[tuple] = []
    monkeypatch.setattr("bmsdna.devtools.cli.gh_issue.comment", lambda *args, **kw: calls.append(args))
    monkeypatch.setattr("bmsdna.devtools.cli.gh_issue.last_comment", lambda *args: None)
    return calls


def test_issue_take_with_number_comments_taken_by(monkeypatch) -> None:
    calls = _take_cli(monkeypatch)

    result = runner.invoke(app, ["issue", "take", "12"])

    assert result.exit_code == 0, result.output
    assert calls == [("gh", "owner", "repo", 12, "Taken by octocat", [])]


def test_issue_take_without_number_uses_issue_the_pr_closes(monkeypatch) -> None:
    calls = _take_cli(monkeypatch)

    result = runner.invoke(app, ["issue", "take"])

    assert result.exit_code == 0, result.output
    assert calls[0][3] == 68


def test_issue_take_without_number_and_without_pr_issue_fails(monkeypatch) -> None:
    calls = _take_cli(monkeypatch)
    monkeypatch.setattr(
        "bmsdna.devtools.cli.gh_pr.get_pr", lambda gh, pr_id=None, fields="": {**GH_PR, "closingIssuesReferences": []}
    )

    result = runner.invoke(app, ["issue", "take"])

    assert result.exit_code != 0
    assert calls == []


def test_issue_take_with_several_closed_issues_is_ambiguous(monkeypatch) -> None:
    calls = _take_cli(monkeypatch)
    monkeypatch.setattr(
        "bmsdna.devtools.cli.gh_pr.get_pr",
        lambda gh, pr_id=None, fields="": {
            **GH_PR,
            "closingIssuesReferences": [
                {"number": 1, "url": "u1", "repository": {"name": "repo"}},
                {"number": 2, "url": "u2", "repository": {"name": "repo"}},
            ],
        },
    )

    result = runner.invoke(app, ["issue", "take"])

    assert result.exit_code != 0
    assert calls == []


def test_issue_take_note_includes_session_link_under_claude(monkeypatch) -> None:
    """The session URL comes from `gh_issue.comment`'s own agent-session note (same as every other
    bdt comment), so `take` needs no session handling of its own -- verify that end to end."""
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_BRIDGE_SESSION_ID", "session_abc")
    _github_cli(monkeypatch)
    monkeypatch.setattr("bmsdna.devtools.cli._current_user", lambda remote: "octocat")
    monkeypatch.setattr("bmsdna.devtools.cli.gh_issue.last_comment", lambda *args: None)
    fake = FakeGitHub(
        {"POST repos/owner/repo/issues/12/comments": {"id": 1, "html_url": "https://x/issues/12#issuecomment-1"}}
    )
    monkeypatch.setattr("bmsdna.devtools.cli.require_gh", lambda: fake)

    result = runner.invoke(app, ["issue", "take", "12"])

    assert result.exit_code == 0, result.output
    assert [p["body"] for p in fake.calls_to("POST")] == [
        "Taken by octocat\n\nClaude Session: https://claude.ai/code/session_abc"
    ]


def test_pr_info_on_azure_devops_passes_the_session_through(monkeypatch) -> None:
    monkeypatch.setattr("bmsdna.devtools.cli.current_remote", lambda: ADO_REMOTE)
    monkeypatch.setattr(
        "bmsdna.devtools.cli._resolve_ado_pr", lambda pat, remote, target, pr_id=None: ("session", ADO_PR)
    )
    seen = {}
    monkeypatch.setattr(
        "bmsdna.devtools.pr_info.pr_build.get_builds_for_pr",
        lambda s, r, branch, pr_id: seen.update(session=s) or [_build("completed", "succeeded")],
    )

    result = runner.invoke(app, ["pr", "info", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["build"] == "passing" and seen == {"session": "session"}


def _target_options(command, path=()):
    # duck-typed: typer vendors its own click, so there's no `click` to isinstance against
    if hasattr(command, "commands"):
        for name, sub in command.commands.items():
            yield from _target_options(sub, (*path, name))
        return
    for param in command.params:
        if param.name in ("target", "target_branch"):
            yield " ".join(path), param.default


def test_target_options_default_to_dev_except_lookups_which_do_not_filter() -> None:
    import typer.main

    found = dict(_target_options(typer.main.get_command(app)))

    assert {
        "pr create",
        "pr status",
        "pr info",
        "pr retry",
        "pr cancel-build",
        "pr requeue-build",
        "pr abandon",
        "pr publish",
        "pr update",
        "pr comment",
        "pr watch-deploy",
        "issue take",
    } <= set(found)
    # these only look an existing PR up (by the current branch): no target given means no filter on it, so a
    # PR into `main` is found without `--target main`. Only commands that create a PR or watch a branch need a target.
    lookups = {
        "pr status",
        "pr info",
        "pr show",
        "pr logs",
        "pr warnings",
        "pr retry",
        "pr cancel-build",
        "pr requeue-build",
        "pr abandon",
        "pr publish",
        "pr update",
        "pr comment",
        "issue take",
        "commit",
    }
    assert {k for k, v in found.items() if v is None} == lookups
    assert {k: v for k, v in found.items() if v is not None} == {"pr create": "dev", "pr watch-deploy": "dev"}


# -- bdt issue do takes the issue first ---------------------------------------


def _do_cli(monkeypatch, *, agent_env: bool = False) -> dict:
    """GitHub issue 12 with `gh` stubbed; records the posted comments and the started agent command."""
    monkeypatch.setattr("bmsdna.devtools.cli.current_remote", lambda: GITHUB_REMOTE)
    monkeypatch.setattr("bmsdna.devtools.cli._current_user", lambda remote: "octocat")
    monkeypatch.setattr("bmsdna.devtools.cli.issue_do_mod.fetch_github", lambda gh, n: ("add thing", "details"))
    monkeypatch.setattr("bmsdna.devtools.cli.gh_issue.last_comment", lambda *args: None)
    seen: dict = {"events": [], "bodies": []}

    def post_comment(payload):
        seen["events"].append("comment")
        seen["bodies"].append(payload["body"])
        return {"id": 1, "html_url": "https://x/issues/12#issuecomment-1"}

    fake = FakeGitHub({"POST repos/owner/repo/issues/12/comments": post_comment})
    monkeypatch.setattr("bmsdna.devtools.cli.require_gh", lambda: fake)

    def start(cmd, check=False):
        seen["events"].append("agent")
        seen["cmd"] = cmd
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr("bmsdna.devtools.issue_do.shutil.which", lambda a: "/bin/" + a)
    monkeypatch.setattr("bmsdna.devtools.issue_do.subprocess.run", start)
    if agent_env:
        monkeypatch.setenv("CLAUDECODE", "1")
        monkeypatch.setenv("CLAUDE_CODE_BRIDGE_SESSION_ID", "session_OUTER")
    return seen


def test_issue_do_takes_the_issue_with_the_new_session_before_starting_the_agent(monkeypatch) -> None:
    seen = _do_cli(monkeypatch)

    result = runner.invoke(app, ["issue", "do", "12"])

    assert seen["events"] == ["comment", "agent"], result.output
    session_id = seen["cmd"][seen["cmd"].index("--session-id") + 1]
    assert seen["bodies"] == [
        f"Taken by octocat\n\nClaude Session: {session_id} (resume with `claude --resume {session_id}`)"
    ]
    assert "bdt issue take" in seen["cmd"][2]  # the prompt says not to run it again


def test_issue_do_does_not_credit_the_outer_agent_session(monkeypatch) -> None:
    """`bdt issue do` can itself run inside an agent; that session must not end up on the comment."""
    seen = _do_cli(monkeypatch, agent_env=True)

    runner.invoke(app, ["issue", "do", "12"])

    assert "session_OUTER" not in seen["bodies"][0]


def test_issue_do_dry_run_posts_nothing(monkeypatch) -> None:
    seen = _do_cli(monkeypatch)

    result = runner.invoke(app, ["issue", "do", "12", "--dry-run"])

    assert result.exit_code == 0 and seen["events"] == []
    assert "--session-id" in result.output


def test_issue_do_other_agent_is_taken_without_a_session(monkeypatch) -> None:
    seen = _do_cli(monkeypatch)

    runner.invoke(app, ["issue", "do", "12", "--agent", "codex"])

    assert seen["bodies"] == ["Taken by octocat (via codex)"] and "--session-id" not in seen["cmd"]


# -- never take twice ---------------------------------------------------------


@pytest.mark.parametrize(
    "last",
    [
        "Taken by octocat",
        "Taken by octocat\n\nClaude Session: https://claude.ai/code/session_x",
        "  Taken by OctoCat (via codex)",
    ],
)
def test_issue_take_skips_when_the_last_comment_is_already_a_take(monkeypatch, last) -> None:
    calls = _take_cli(monkeypatch)
    monkeypatch.setattr("bmsdna.devtools.cli.gh_issue.last_comment", lambda *args: last)

    result = runner.invoke(app, ["issue", "take", "12"])

    assert result.exit_code == 0 and calls == []
    assert "already taken by you" in result.output


def test_issue_take_refuses_someone_elses_claim_without_force(monkeypatch) -> None:
    calls = _take_cli(monkeypatch)
    monkeypatch.setattr(
        "bmsdna.devtools.cli.gh_issue.last_comment", lambda *args: "Taken by someone-else\n\nClaude Session: x"
    )

    result = runner.invoke(app, ["issue", "take", "12"])

    assert result.exit_code == 1 and calls == []
    assert "already taken by someone-else" in result.output and "--force" in result.output


def test_issue_take_force_takes_over_someone_elses_claim(monkeypatch) -> None:
    calls = _take_cli(monkeypatch)
    monkeypatch.setattr("bmsdna.devtools.cli.gh_issue.last_comment", lambda *args: "Taken by someone-else")

    result = runner.invoke(app, ["issue", "take", "12", "--force"])

    assert result.exit_code == 0 and len(calls) == 1


def test_issue_take_comments_when_the_last_comment_is_something_else(monkeypatch) -> None:
    calls = _take_cli(monkeypatch)
    # an older take followed by a later discussion comment: the claim is no longer the latest word
    monkeypatch.setattr("bmsdna.devtools.cli.gh_issue.last_comment", lambda *args: "Looks good, who is on this?")

    assert runner.invoke(app, ["issue", "take", "12"]).exit_code == 0
    assert len(calls) == 1


def test_issue_take_on_azure_devops_reads_the_html_comment(monkeypatch) -> None:
    monkeypatch.setattr("bmsdna.devtools.cli.current_remote", lambda: ADO_REMOTE)
    monkeypatch.setattr("bmsdna.devtools.ado_auth.auth_header", lambda pat: {})
    monkeypatch.setattr("bmsdna.devtools.cli._current_user", lambda remote: "me")
    monkeypatch.setattr(
        "bmsdna.devtools.cli.ado_issue.last_comment", lambda session, remote, n: "<div>Taken by <b>someone</b></div>"
    )
    posted = []
    monkeypatch.setattr("bmsdna.devtools.cli.ado_issue.comment_with_screenshots", lambda *a, **k: posted.append(a))

    result = runner.invoke(app, ["issue", "take", "7"])

    assert result.exit_code == 1 and posted == [] and "already taken by someone" in result.output


def test_issue_do_does_not_start_the_agent_on_someone_elses_claim(monkeypatch) -> None:
    seen = _do_cli(monkeypatch)
    monkeypatch.setattr("bmsdna.devtools.cli.gh_issue.last_comment", lambda *args: "Taken by someone-else")

    result = runner.invoke(app, ["issue", "do", "12"])

    assert result.exit_code == 1 and seen["events"] == []

    runner.invoke(app, ["issue", "do", "12", "--force"])
    assert seen["events"] == ["comment", "agent"]


def test_issue_do_still_starts_the_agent_when_already_taken(monkeypatch) -> None:
    seen = _do_cli(monkeypatch)
    monkeypatch.setattr("bmsdna.devtools.cli.gh_issue.last_comment", lambda *args: "Taken by octocat")

    runner.invoke(app, ["issue", "do", "12"])

    assert seen["events"] == ["agent"]


def test_gh_last_comment_reads_graphql() -> None:
    from bmsdna.devtools import gh_issue

    seen = {}

    def handler(query, variables):
        seen.update(variables)
        return {"repository": {"issue": {"comments": {"nodes": [{"body": "Taken by x"}]}}}}

    assert gh_issue.last_comment(FakeGitHub(graphql=handler), "o", "r", 5) == "Taken by x"
    assert seen == {"owner": "o", "repo": "r", "number": 5}

    def empty(q, v):
        return {"repository": {"issue": {"comments": {"nodes": []}}}}

    assert gh_issue.last_comment(FakeGitHub(graphql=empty), "o", "r", 5) is None


def test_ado_last_comment_asks_for_newest_first() -> None:
    from unittest.mock import MagicMock

    from bmsdna.devtools import ado_issue

    session = MagicMock()
    session.get.return_value.json.return_value = {"comments": [{"text": "<p>Taken by x</p>"}]}

    assert ado_issue.last_comment(session, ADO_REMOTE, 7) == "<p>Taken by x</p>"
    params = session.get.call_args.kwargs["params"]
    assert params["order"] == "desc" and params["$top"] == 1
