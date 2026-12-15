from unittest.mock import MagicMock

import pytest
import requests

from bmsdna.devtools.cli_tools import EXIT_NEEDS_APPROVAL
from bmsdna.devtools.gitrepo import AdoRemote
from bmsdna.devtools.pr_build import (
    _poll_or_exit,
    approval_stage_name,
    avg_build_time_hint,
    build_is_current,
    build_web_url,
    draft_notice,
    find_pending_approvals,
    get_pr_by_id,
    link_work_item,
    merge_conflict_message,
    pending_approval_records,
    policy_configs_include_branch,
    pr_web_url,
    retry_hint,
    run,
)

REMOTE = AdoRemote("myorg", "MyProj", "myrepo")
REPO_ID = "0cd3a822-389e-416e-a4fa-b73f988c2930"

# Shape captured from a real `.../_apis/policy/configurations` response.
BUILD_POLICY_ON_MAIN = {
    "isEnabled": True,
    "isDeleted": False,
    "type": {"id": "0609b952-1397-4640-95ec-e00a01b2c241", "displayName": "Build"},
    "settings": {
        "scope": [{"refName": "refs/heads/main", "matchKind": "Exact", "repositoryId": REPO_ID}],
    },
}
REVIEWER_POLICY_ON_EMERGENCY_RELEASE = {
    "isEnabled": True,
    "isDeleted": False,
    "type": {"id": "fd2167ab-b0be-447a-8ec8-39368250530e", "displayName": "Minimum number of reviewers"},
    "settings": {
        "scope": [{"refName": "refs/heads/emergency-release", "matchKind": "Exact", "repositoryId": REPO_ID}],
    },
}


@pytest.mark.parametrize("merge_status", ["notSet", "queued", "succeeded"])
def test_merge_conflict_message_none_when_mergeable(merge_status: str) -> None:
    assert merge_conflict_message({"pullRequestId": 1, "title": "x", "mergeStatus": merge_status}) is None


def test_merge_conflict_message_missing_field_is_fine() -> None:
    assert merge_conflict_message({"pullRequestId": 1, "title": "x"}) is None


def test_merge_conflict_message_conflicts() -> None:
    pr = {"pullRequestId": 42, "title": "feat: widgets", "mergeStatus": "conflicts"}
    msg = merge_conflict_message(pr)
    assert msg is not None
    assert "PR #42" in msg
    assert "conflicts" in msg


def test_merge_conflict_message_uses_failure_message_when_present() -> None:
    pr = {
        "pullRequestId": 7,
        "title": "fix: x",
        "mergeStatus": "failure",
        "mergeFailureMessage": "object too large to merge",
    }
    msg = merge_conflict_message(pr)
    assert msg is not None
    assert "object too large to merge" in msg


@pytest.mark.parametrize("merge_status", ["conflicts", "failure", "rejectedByPolicy"])
def test_merge_conflict_message_covers_all_bad_statuses(merge_status: str) -> None:
    pr = {"pullRequestId": 1, "title": "x", "mergeStatus": merge_status}
    assert merge_conflict_message(pr) is not None


def test_draft_notice_none_when_not_draft(monkeypatch) -> None:
    monkeypatch.delenv("CLAUDECODE", raising=False)
    pr = {"pullRequestId": 1, "title": "x", "isDraft": False}
    assert draft_notice(pr) is None


def test_draft_notice_when_draft(monkeypatch) -> None:
    monkeypatch.delenv("CLAUDECODE", raising=False)
    pr = {"pullRequestId": 42, "title": "feat: widgets", "isDraft": True}
    msg = draft_notice(pr)
    assert msg is not None
    assert "PR #42" in msg
    assert "bdt pr publish" in msg
    assert "/code-review" not in msg


def test_draft_notice_tells_claude_code_to_review_first(monkeypatch) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    pr = {"pullRequestId": 42, "title": "feat: widgets", "isDraft": True}
    msg = draft_notice(pr)
    assert msg is not None
    assert "PR #42" in msg
    assert "/code-review" in msg
    assert "bdt pr publish" in msg


def test_retry_hint_names_the_command(monkeypatch) -> None:
    monkeypatch.delenv("CLAUDECODE", raising=False)
    msg = retry_hint()
    assert "bdt pr retry" in msg


def test_retry_hint_tells_claude_code_to_run_it(monkeypatch) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    msg = retry_hint()
    assert "bdt pr retry" in msg


def test_policy_configs_include_branch_matches_build_policy_on_scoped_branch() -> None:
    configs = [BUILD_POLICY_ON_MAIN, REVIEWER_POLICY_ON_EMERGENCY_RELEASE]
    assert policy_configs_include_branch(configs, REPO_ID, "main", "refs/heads/main") is True


def test_policy_configs_include_branch_false_for_unscoped_branch() -> None:
    configs = [BUILD_POLICY_ON_MAIN, REVIEWER_POLICY_ON_EMERGENCY_RELEASE]
    assert policy_configs_include_branch(configs, REPO_ID, "test", "refs/heads/main") is False


def test_policy_configs_include_branch_ignores_non_build_policy_types() -> None:
    assert (
        policy_configs_include_branch(
            [REVIEWER_POLICY_ON_EMERGENCY_RELEASE], REPO_ID, "emergency-release", "refs/heads/main"
        )
        is False
    )


def test_policy_configs_include_branch_ignores_disabled_policy() -> None:
    disabled = {**BUILD_POLICY_ON_MAIN, "isEnabled": False}
    assert policy_configs_include_branch([disabled], REPO_ID, "main", "refs/heads/main") is False


def test_policy_configs_include_branch_ignores_deleted_policy() -> None:
    deleted = {**BUILD_POLICY_ON_MAIN, "isDeleted": True}
    assert policy_configs_include_branch([deleted], REPO_ID, "main", "refs/heads/main") is False


def test_policy_configs_include_branch_ignores_other_repo() -> None:
    assert (
        policy_configs_include_branch([BUILD_POLICY_ON_MAIN], "some-other-repo-id", "main", "refs/heads/main") is False
    )


def test_policy_configs_include_branch_matches_default_branch_scope() -> None:
    default_branch_policy = {
        "isEnabled": True,
        "isDeleted": False,
        "type": {"id": "0609b952-1397-4640-95ec-e00a01b2c241"},
        "settings": {"scope": [{"matchKind": "DefaultBranch", "repositoryId": REPO_ID}]},
    }
    assert policy_configs_include_branch([default_branch_policy], REPO_ID, "main", "refs/heads/main") is True
    assert policy_configs_include_branch([default_branch_policy], REPO_ID, "test", "refs/heads/main") is False


def test_pr_web_url_is_the_browsable_page_not_the_rest_api_url() -> None:
    remote = AdoRemote("bmeurope", "BMS - CCMT2", "BMS - CCMT2")
    assert (
        pr_web_url(remote, 123) == "https://dev.azure.com/bmeurope/BMS%20-%20CCMT2/_git/BMS%20-%20CCMT2/pullrequest/123"
    )


class FakeTimelineResponse:
    def __init__(self, records: list) -> None:
        self._records = records

    def json(self) -> dict:
        return {"records": self._records}

    def raise_for_status(self) -> None:
        pass


def test_build_web_url_is_the_browsable_results_page() -> None:
    remote = AdoRemote("bmeurope", "BMS - CCMT2", "BMS - CCMT2")
    assert (
        build_web_url(remote, 456)
        == "https://dev.azure.com/bmeurope/BMS%20-%20CCMT2/_build/results?buildId=456&view=results"
    )


# Shape captured from a real `.../_apis/build/builds/{id}/timeline` response for a YAML
# pipeline paused on a stage's manual approval check.
STAGE_RECORD = {"id": "stage-1", "type": "Stage", "name": "Deploy to Production", "state": "inProgress"}
CHECKPOINT_RECORD = {"id": "checkpoint-1", "type": "Checkpoint", "parentId": "stage-1", "state": "inProgress"}
PENDING_APPROVAL_RECORD = {
    "id": "approval-1",
    "type": "Checkpoint.Approval",
    "name": "Checkpoint.Approval",
    "parentId": "checkpoint-1",
    "state": "inProgress",
}
APPROVED_APPROVAL_RECORD = {**PENDING_APPROVAL_RECORD, "id": "approval-2", "state": "completed"}
TASK_RECORD = {"id": "task-1", "type": "Task", "name": "npm install", "state": "inProgress"}


def test_pending_approval_records_finds_open_checkpoint_approval() -> None:
    records = [STAGE_RECORD, CHECKPOINT_RECORD, PENDING_APPROVAL_RECORD, TASK_RECORD]
    assert pending_approval_records(records) == [PENDING_APPROVAL_RECORD]


def test_pending_approval_records_ignores_completed_approval() -> None:
    records = [STAGE_RECORD, CHECKPOINT_RECORD, APPROVED_APPROVAL_RECORD]
    assert pending_approval_records(records) == []


def test_pending_approval_records_ignores_ordinary_in_progress_steps() -> None:
    assert pending_approval_records([TASK_RECORD]) == []


def test_approval_stage_name_walks_parent_chain() -> None:
    records = [STAGE_RECORD, CHECKPOINT_RECORD, PENDING_APPROVAL_RECORD]
    assert approval_stage_name(records, PENDING_APPROVAL_RECORD) == "Deploy to Production"


def test_approval_stage_name_falls_back_when_chain_is_missing() -> None:
    orphan = {"id": "approval-1", "name": "Checkpoint.Approval", "parentId": "missing", "state": "inProgress"}
    assert approval_stage_name([orphan], orphan) == "Checkpoint.Approval"


def test_find_pending_approvals_skips_completed_builds() -> None:
    remote = AdoRemote("myorg", "MyProj", "myrepo")
    session = MagicMock()
    session.get.return_value = FakeTimelineResponse([PENDING_APPROVAL_RECORD])

    result = find_pending_approvals(session, remote, [{"id": 1, "status": "completed"}])

    assert result == []
    session.get.assert_not_called()


@pytest.mark.parametrize("status", ["notStarted", "postponed", "none"])
def test_find_pending_approvals_skips_builds_with_no_timeline_yet(status: str) -> None:
    """A build that hasn't started running yet has no timeline — fetching it would 404."""
    remote = AdoRemote("myorg", "MyProj", "myrepo")
    session = MagicMock()
    session.get.return_value = FakeTimelineResponse([PENDING_APPROVAL_RECORD])

    result = find_pending_approvals(session, remote, [{"id": 1, "status": status}])

    assert result == []
    session.get.assert_not_called()


def test_find_pending_approvals_reports_blocked_build() -> None:
    remote = AdoRemote("myorg", "MyProj", "myrepo")
    session = MagicMock()
    session.get.return_value = FakeTimelineResponse([STAGE_RECORD, CHECKPOINT_RECORD, PENDING_APPROVAL_RECORD])

    build = {"id": 1, "status": "inProgress", "definition": {"name": "deploy"}}
    result = find_pending_approvals(session, remote, [build])

    assert len(result) == 1
    found_build, records, approvals = result[0]
    assert found_build is build
    assert approvals == [PENDING_APPROVAL_RECORD]
    assert approval_stage_name(records, approvals[0]) == "Deploy to Production"


def test_find_pending_approvals_fails_open_on_404_from_timeline_not_ready_yet() -> None:
    """A build can briefly report "inProgress" before Azure DevOps has created its timeline
    document yet -- that request failure must not crash --wait, just skip this build for now.
    """
    remote = AdoRemote("myorg", "MyProj", "myrepo")
    session = MagicMock()
    session.get.side_effect = requests.HTTPError("404 Not Found")

    build = {"id": 1, "status": "inProgress", "definition": {"name": "deploy"}}
    result = find_pending_approvals(session, remote, [build])

    assert result == []


class _BuildsSequence:
    """First call (baseline, before the polling loop starts) returns builds one id behind the
    ones returned on every later call — so `run()`'s staleness check ("only accept builds newer
    than baseline") doesn't itself treat the loop's builds as stale and keep --wait spinning.
    """

    def __init__(self, baseline: list, polled: list) -> None:
        self._baseline = baseline
        self._polled = polled
        self._calls = 0

    def __call__(self, *args, **kwargs) -> list:
        self._calls += 1
        return self._baseline if self._calls == 1 else self._polled


def test_run_wait_detects_approval_when_build_was_already_in_progress_at_invocation(monkeypatch) -> None:
    """Regression: if the pipeline was already inProgress (and blocked on approval) *before*
    `--wait` was invoked -- not just-started -- the baseline snapshot sees that same build,
    still inProgress, and must not treat it as "stale, waiting for a new build to start": a
    running build keeps the same id for its whole life, so that would make the staleness gate
    block forever, never reaching the approval check at all.
    """
    remote = AdoRemote("myorg", "MyProj", "myrepo")
    pr = {"pullRequestId": 42, "title": "feat: widgets", "status": "active", "isDraft": False}
    blocked_build = {"id": 200, "status": "inProgress", "result": None, "definition": {"id": 2, "name": "deploy"}}

    monkeypatch.setattr("bmsdna.devtools.pr_build.current_branch", lambda: "feature-x")
    monkeypatch.setattr("bmsdna.devtools.ado_auth.auth_header", lambda pat: {})
    monkeypatch.setattr("bmsdna.devtools.pr_build.get_pr", lambda *a, **k: pr)
    # Same build, same id, on every call -- baseline capture and every poll iteration alike.
    monkeypatch.setattr("bmsdna.devtools.pr_build.get_builds_for_pr", lambda *a, **k: [blocked_build])
    monkeypatch.setattr(
        "bmsdna.devtools.pr_build.find_pending_approvals",
        lambda session, remote, builds: [(blocked_build, [PENDING_APPROVAL_RECORD], [PENDING_APPROVAL_RECORD])],
    )
    monkeypatch.setattr(
        "bmsdna.devtools.pr_build.time.sleep", lambda s: pytest.fail("must not poll — would hang --wait forever")
    )

    with pytest.raises(SystemExit) as exc_info:
        run(remote, pat=None, target_branch="main", wait=True)

    assert exc_info.value.code == EXIT_NEEDS_APPROVAL


def test_run_wait_exits_1_not_2_when_a_pipeline_already_failed_and_another_needs_approval(monkeypatch, capsys) -> None:
    """Regression: an already-failed pipeline elsewhere in the PR must still end --wait even
    when another pipeline is separately blocked on approval — and must report the failure
    (exit 1), not silently prioritize the approval prompt (exit 2) or hang waiting for the
    blocked pipeline to complete on its own (which it never will without a human).
    """
    remote = AdoRemote("myorg", "MyProj", "myrepo")
    pr = {"pullRequestId": 42, "title": "feat: widgets", "status": "active", "isDraft": False}
    failed_build = {"id": 100, "status": "completed", "result": "failed", "definition": {"id": 1, "name": "build"}}
    blocked_build = {"id": 200, "status": "inProgress", "result": None, "definition": {"id": 2, "name": "deploy"}}

    monkeypatch.setattr("bmsdna.devtools.pr_build.current_branch", lambda: "feature-x")
    monkeypatch.setattr("bmsdna.devtools.ado_auth.auth_header", lambda pat: {})
    monkeypatch.setattr("bmsdna.devtools.pr_build.get_pr", lambda *a, **k: pr)
    monkeypatch.setattr(
        "bmsdna.devtools.pr_build.get_builds_for_pr",
        _BuildsSequence(
            baseline=[{**failed_build, "id": 99}, {**blocked_build, "id": 199}], polled=[failed_build, blocked_build]
        ),
    )
    monkeypatch.setattr(
        "bmsdna.devtools.pr_build.find_pending_approvals",
        lambda session, remote, builds: [(blocked_build, [PENDING_APPROVAL_RECORD], [PENDING_APPROVAL_RECORD])],
    )
    monkeypatch.setattr("bmsdna.devtools.pr_build.print_build", lambda session, remote, build: None)

    with pytest.raises(SystemExit) as exc_info:
        run(remote, pat=None, target_branch="main", wait=True)

    assert exc_info.value.code == 1
    assert "bdt pr retry" in capsys.readouterr().out


def test_poll_or_exit_converts_request_exception_to_clear_message() -> None:
    """Regression: a stalled/failed Azure DevOps request made by a `--wait` poll loop
    (`run`/`run_watch_deploy`) must exit with a clear message, not an uncaught
    `requests` traceback -- the raw `RequestException` (e.g. `ReadTimeout` from the
    timeouts added alongside this) isn't something the CLI's caller can act on.
    """

    def boom(*args, **kwargs):
        raise requests.exceptions.ReadTimeout("Read timed out.")

    with pytest.raises(SystemExit) as exc_info:
        _poll_or_exit(boom)

    assert "timed out" in str(exc_info.value)


def test_poll_or_exit_returns_the_wrapped_call_on_success() -> None:
    assert _poll_or_exit(lambda x: x * 2, 21) == 42


def test_run_exits_cleanly_when_get_pr_request_times_out(monkeypatch) -> None:
    """Regression: `run()`'s poll loop calls `get_pr` every iteration without catching
    a network/timeout failure -- must convert it to a clean exit (via `_poll_or_exit`),
    not crash the whole `--wait` command with a raw `requests` traceback.
    """
    remote = AdoRemote("myorg", "MyProj", "myrepo")

    def timed_out_get_pr(*args, **kwargs):
        raise requests.exceptions.ConnectTimeout("Connection timed out.")

    monkeypatch.setattr("bmsdna.devtools.pr_build.current_branch", lambda: "feature-x")
    monkeypatch.setattr("bmsdna.devtools.ado_auth.auth_header", lambda pat: {})
    monkeypatch.setattr("bmsdna.devtools.pr_build.get_pr", timed_out_get_pr)

    with pytest.raises(SystemExit) as exc_info:
        run(remote, pat=None, target_branch="main", wait=False)

    assert "timed out" in str(exc_info.value)


# -- get_pr_by_id --------------------------------------------------------------


def test_get_pr_by_id_queries_the_pr_endpoint_directly_by_id() -> None:
    """Unlike `get_pr` (which searches by source/target branch), `--pr-id` needs the PR
    resolved by its own id -- no branch involved at all, so it works even when the PR's
    branch isn't checked out locally.
    """
    remote = AdoRemote("myorg", "MyProj", "myrepo")
    session = MagicMock()
    pr = {"pullRequestId": 456, "title": "feat: widgets", "sourceRefName": "refs/heads/feature-x"}
    session.get.return_value = MagicMock(status_code=200, **{"json.return_value": pr})

    result = get_pr_by_id(session, remote, 456)

    assert result == pr
    url = session.get.call_args.args[0]
    assert url == "https://dev.azure.com/myorg/MyProj/_apis/git/repositories/myrepo/pullrequests/456"
    session.get.return_value.raise_for_status.assert_called_once()


def test_get_pr_by_id_exits_on_merge_conflict() -> None:
    remote = AdoRemote("myorg", "MyProj", "myrepo")
    session = MagicMock()
    pr = {"pullRequestId": 456, "title": "feat: widgets", "mergeStatus": "conflicts"}
    session.get.return_value = MagicMock(status_code=200, **{"json.return_value": pr})

    with pytest.raises(SystemExit) as exc_info:
        get_pr_by_id(session, remote, 456)

    assert "merge conflicts" in str(exc_info.value)


# -- link_work_item -----------------------------------------------------------


def test_link_work_item_raises_on_http_error() -> None:
    remote = AdoRemote("myorg", "MyProj", "myrepo")
    session = MagicMock()
    session.get.return_value = MagicMock(
        status_code=200, json=lambda: {"repository": {"id": "r", "project": {"id": "p"}}, "relations": []}
    )
    response = MagicMock(status_code=404)
    response.raise_for_status.side_effect = requests.HTTPError("not found")
    session.patch.return_value = response

    with pytest.raises(requests.HTTPError):
        link_work_item(session, remote, pr_id=456, work_item_id=99)


HEAD = "a" * 40
MERGE = "b" * 40
OLD_HEAD = "c" * 40
CURRENT_PR = {
    "pullRequestId": 42,
    "title": "feat: widgets",
    "status": "active",
    "isDraft": False,
    "lastMergeSourceCommit": {"commitId": HEAD},
    "lastMergeCommit": {"commitId": MERGE},
}


def _done(build_id: int, source_version: str | None, definition: int = 1) -> dict:
    return {
        "id": build_id,
        "status": "completed",
        "result": "succeeded",
        "sourceVersion": source_version,
        "definition": {"id": definition, "name": f"pipeline-{definition}"},
    }


@pytest.mark.parametrize(
    ("build", "pr", "head", "expected"),
    [
        (_done(1, MERGE), CURRENT_PR, HEAD, True),  # PR validation build of the current merge commit
        (_done(1, HEAD), CURRENT_PR, HEAD, True),  # branch build of the current head
        (_done(1, OLD_HEAD), CURRENT_PR, OLD_HEAD, True),  # branch build of the head, merge metadata not caught up yet
        (_done(1, "d" * 40), CURRENT_PR, HEAD, False),  # build of an older merge commit
        (_done(1, MERGE), CURRENT_PR, OLD_HEAD, False),  # the branch moved on, the PR merge is not recomputed yet
        (_done(1, HEAD), CURRENT_PR, OLD_HEAD, False),  # a branch build of the previous head
        (_done(1, MERGE), CURRENT_PR, None, False),  # head unknown: keep waiting like before
        (_done(1, MERGE), {**CURRENT_PR, "lastMergeSourceCommit": None}, HEAD, False),
    ],
)
def test_build_is_current(build, pr, head, expected) -> None:
    assert build_is_current(build, pr, head) is expected


def _wait_env(monkeypatch, builds: list[dict], head: str | None) -> None:
    monkeypatch.setattr("bmsdna.devtools.pr_build.current_branch", lambda: "feature-x")
    monkeypatch.setattr("bmsdna.devtools.ado_auth.auth_header", lambda pat: {})
    monkeypatch.setattr("bmsdna.devtools.pr_build.get_pr", lambda *a, **k: CURRENT_PR)
    monkeypatch.setattr("bmsdna.devtools.pr_build.get_builds_for_pr", lambda *a, **k: builds)
    monkeypatch.setattr("bmsdna.devtools.pr_build.target_tip", lambda *a, **k: head)
    monkeypatch.setattr("bmsdna.devtools.pr_build.target_drift_or_none", lambda *a, **k: None)
    monkeypatch.setattr("bmsdna.devtools.pr_build.find_pending_approvals", lambda *a, **k: [])
    monkeypatch.setattr("bmsdna.devtools.pr_build.print_build", lambda *a, **k: None)


def test_run_wait_reports_builds_that_finished_before_it_started(monkeypatch, capsys) -> None:
    """Regression: `--wait` started after the builds of the PR's current head had completed used to treat them as
    leftovers of an earlier push and wait for new builds that never come."""
    _wait_env(monkeypatch, [_done(11, MERGE, 1), _done(12, MERGE, 2)], HEAD)
    monkeypatch.setattr("bmsdna.devtools.pr_build.time.sleep", lambda s: pytest.fail("must not wait for a new build"))

    run(AdoRemote("myorg", "MyProj", "myrepo"), pat=None, target_branch="main", wait=True)

    assert "waiting for new build" not in capsys.readouterr().out


def test_run_wait_waits_when_the_branch_moved_past_the_finished_build(monkeypatch) -> None:
    """A push landed after the build of HEAD finished: the source tip is newer, so that build is a leftover."""

    class MovedOnError(Exception):
        pass

    def sleep(_: float) -> None:
        raise MovedOnError

    _wait_env(monkeypatch, [_done(11, HEAD)], OLD_HEAD)
    monkeypatch.setattr("bmsdna.devtools.pr_build.time.sleep", sleep)
    monkeypatch.setattr("bmsdna.devtools.cli_tools.time.sleep", sleep)

    with pytest.raises(MovedOnError):
        run(AdoRemote("myorg", "MyProj", "myrepo"), pat=None, target_branch="main", wait=True)


def test_run_wait_still_waits_past_builds_of_an_older_push(monkeypatch) -> None:
    class WaitedError(Exception):
        pass

    def sleep(_: float) -> None:
        raise WaitedError

    _wait_env(monkeypatch, [_done(11, "d" * 40)], HEAD)
    monkeypatch.setattr("bmsdna.devtools.pr_build.time.sleep", sleep)
    monkeypatch.setattr("bmsdna.devtools.cli_tools.time.sleep", sleep)

    with pytest.raises(WaitedError):
        run(AdoRemote("myorg", "MyProj", "myrepo"), pat=None, target_branch="main", wait=True)


def test_run_wait_on_a_merged_pr_reports_its_builds_instead_of_waiting(monkeypatch, capsys) -> None:
    """Regression: the source branch of a merged PR is gone (head unknown), so every finished build looked like a
    leftover of an earlier push and `--wait` waited for a new build that never comes."""
    _wait_env(monkeypatch, [_done(11, MERGE, 1)], None)
    monkeypatch.setattr("bmsdna.devtools.pr_build.get_pr", lambda *a, **k: {**CURRENT_PR, "status": "completed"})
    monkeypatch.setattr("bmsdna.devtools.pr_build.time.sleep", lambda s: pytest.fail("must not wait for a new build"))
    monkeypatch.setattr("bmsdna.devtools.cli_tools.time.sleep", lambda s: pytest.fail("must not wait for a new build"))

    run(AdoRemote("myorg", "MyProj", "myrepo"), pat=None, target_branch="main", wait=True)

    out = capsys.readouterr().out
    assert "waiting for new build" not in out
    assert "is merged" in out


def test_run_wait_on_a_merged_pr_without_builds_does_not_wait(monkeypatch, capsys) -> None:
    _wait_env(monkeypatch, [], None)
    monkeypatch.setattr("bmsdna.devtools.pr_build.get_pr", lambda *a, **k: {**CURRENT_PR, "status": "completed"})
    monkeypatch.setattr("bmsdna.devtools.pr_build.lacks_build_policy", lambda *a, **k: False)
    monkeypatch.setattr("bmsdna.devtools.pr_build.deploy_build_hint", lambda *a, **k: None)
    monkeypatch.setattr("bmsdna.devtools.pr_build.time.sleep", lambda s: pytest.fail("must not wait"))
    monkeypatch.setattr("bmsdna.devtools.cli_tools.time.sleep", lambda s: pytest.fail("must not wait"))

    run(AdoRemote("myorg", "MyProj", "myrepo"), pat=None, target_branch="main", wait=True)

    out = capsys.readouterr().out
    assert "No builds found" in out
    assert "is merged" in out


def _builds_response(*durations_secs: int) -> MagicMock:
    response = MagicMock()
    response.json.return_value = {
        "value": [
            {"startTime": "2026-12-14T10:00:00Z", "finishTime": f"2026-12-14T10:{s // 60:02d}:{s % 60:02d}Z"}
            for s in durations_secs
        ]
    }
    return response


def test_avg_build_time_hint_averages_pending_pipelines_only():
    session = MagicMock()
    session.get.return_value = _builds_response(60, 180)
    builds = [
        {"id": 2, "status": "inProgress", "definition": {"id": 7, "name": "CI"}},
        {"id": 1, "status": "completed", "definition": {"id": 8, "name": "Lint"}},
    ]

    hint = avg_build_time_hint(session, REMOTE, builds)

    assert hint is not None and "CI: 2 min 00 s (average of 2" in hint
    assert "Lint" not in hint
    assert session.get.call_count == 1


def test_avg_build_time_hint_is_none_without_history_or_on_request_failure():
    session = MagicMock()
    session.get.return_value = _builds_response()
    builds = [{"id": 2, "status": "inProgress", "definition": {"id": 7, "name": "CI"}}]
    assert avg_build_time_hint(session, REMOTE, builds) is None

    session.get.side_effect = requests.ConnectionError("down")
    assert avg_build_time_hint(session, REMOTE, builds) is None


def test_avg_build_time_hint_lists_every_pending_pipeline():
    session = MagicMock()
    session.get.side_effect = [_builds_response(60), _builds_response(120)]
    builds = [
        {"id": 3, "status": "inProgress", "definition": {"id": 7, "name": "CI"}},
        {"id": 2, "status": "notStarted", "definition": {"id": 9, "name": "E2E"}},
    ]

    hint = avg_build_time_hint(session, REMOTE, builds)

    assert hint is not None and "CI: 1 min 00 s" in hint and "E2E: 2 min 00 s" in hint
