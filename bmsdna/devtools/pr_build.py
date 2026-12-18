"""Azure DevOps PR build status: find the PR for the current branch and report its builds."""

from __future__ import annotations

import contextlib
import re
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NoReturn
from urllib.parse import quote

import requests

from bmsdna.devtools import build_warnings, pr_cancel, pr_drift
from bmsdna.devtools.ado_auth import AdoAuthError, ado_session
from bmsdna.devtools.cli_tools import (
    AVG_BUILD_DAYS,
    AVG_BUILD_MAX_BUILDS,
    EXIT_NEEDS_APPROVAL,
    EXIT_WAIT_TIMEOUT,
    HTTP_TIMEOUT_SECS,
    PollHeartbeat,
    WaitDeadline,
    avg_build_hint_text,
    avg_build_line,
    detect_agent_session,
    ensure_agent_session_note,
    exit_wait_timeout,
    is_claude_code,
    status_rerun_cmd,
)
from bmsdna.devtools.gitrepo import AdoRemote, current_branch, head_commit_subject
from bmsdna.devtools.pr_choice import PrCandidate, choose_pr
from bmsdna.devtools.pr_create_args import PrCreateOptions
from bmsdna.devtools.pr_markdown import build_attachments_section, build_comment_content, build_screenshots_section

# Matches an ISO 8601 timestamp at the start of a log line, e.g. 2024-03-21T15:01:23.1234567Z
TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s*")

# Timeline record name for a YAML pipeline stage's manual-approval check. Its `state` stays
# "inProgress" (like an ordinary running step) until someone approves/rejects it or it times
# out — indistinguishable from "still building" unless you look at the timeline specifically.
CHECKPOINT_APPROVAL_NAME = "Checkpoint.Approval"
# a first-time "permit this pipeline to use <secret / service connection>" gate; blocks a run just like an approval
CHECKPOINT_AUTHORIZATION_NAME = "Checkpoint.Authorization"

# `HTTP_TIMEOUT_SECS` is generous for a plain JSON GET/PATCH, but too tight for uploading a
# whole file's bytes (a screenshot/attachment) -- give those more room instead of failing an
# otherwise-fine upload just because it's slower than a metadata call.
HTTP_UPLOAD_TIMEOUT_SECS = HTTP_TIMEOUT_SECS * 4

# GitPullRequest.mergeStatus values (PullRequestAsyncStatus) that mean the PR
# can't be merged as-is — build status is moot until this is resolved.
BAD_MERGE_STATUSES = {
    "conflicts": "has merge conflicts with the target branch",
    "failure": "merge failed",
    "rejectedByPolicy": "merge was rejected by branch policy",
}

# a build whose steps reported warnings ends `partiallySucceeded`; it still passes policies and `succeeded()` conditions
SUCCESS_RESULTS = ("succeeded", "partiallySucceeded")


def _base_url(remote: AdoRemote) -> str:
    return f"https://dev.azure.com/{remote.org}/{quote(remote.project, safe='')}"


def _poll_or_exit[**P, R](fn: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    """Calls `fn(*args, **kwargs)`, converting a network/timeout failure into a clear exit
    message instead of an uncaught `requests` traceback -- for the calls a `--wait` poll
    loop (`run`/`run_watch_deploy`) makes every 30s, where a bare `raise` would otherwise
    surface as a raw stack trace the first time a request stalls or the connection drops.

    Deliberately not baked into `get_pr`/`get_builds_for_pr`/`get_builds_for_branch`
    themselves -- several best-effort callers (`has_build_policy`, `deploy_build_hint`,
    `find_pending_approvals`) already wrap those in their own `except requests.RequestException`
    to fail open, and converting the exception to `SystemExit` at the source would break that.
    """
    try:
        return fn(*args, **kwargs)
    except AdoAuthError:
        raise
    except requests.exceptions.RequestException as e:
        sys.exit(f"Azure DevOps request failed or timed out: {e}")


def pr_web_url(remote: AdoRemote, pr_id: int) -> str:
    """The browsable web page for a PR, as opposed to its REST API URL (which is all the
    `az repos pr create` JSON response otherwise gives you).
    """
    return f"{_base_url(remote)}/_git/{quote(remote.repo, safe='')}/pullrequest/{pr_id}"


# PolicyType.id for the built-in "Build" policy (branch policy requiring a
# build to pass) — same GUID across every ADO organization.
BUILD_POLICY_TYPE_ID = "0609b952-1397-4640-95ec-e00a01b2c241"


def _scope_matches(scope: dict, repo_id: str, target_ref: str, default_branch: str | None) -> bool:
    if scope.get("repositoryId") not in (None, repo_id):
        return False
    if scope.get("matchKind") == "DefaultBranch":
        return default_branch == target_ref
    return scope.get("refName") in (None, target_ref)


def policy_configs_include_branch(configs: list, repo_id: str, branch: str, default_branch: str | None) -> bool:
    """True if any enabled, non-deleted Build-type policy configuration's scope covers `branch`."""
    target_ref = f"refs/heads/{branch}"
    for config in configs:
        if not config.get("isEnabled") or config.get("isDeleted"):
            continue
        if config.get("type", {}).get("id") != BUILD_POLICY_TYPE_ID:
            continue
        scopes = config.get("settings", {}).get("scope", [])
        if any(_scope_matches(scope, repo_id, target_ref, default_branch) for scope in scopes):
            return True
    return False


def _build_policy_lookup(session: requests.Session, remote: AdoRemote, branch: str) -> bool:
    """Whether `branch` has an enabled Build policy. Raises on request failure."""
    r = session.get(
        f"{_base_url(remote)}/_apis/git/repositories/{quote(remote.repo, safe='')}",
        params={"api-version": "7.1"},
        timeout=HTTP_TIMEOUT_SECS,
    )
    r.raise_for_status()
    repo = r.json()

    r = session.get(
        f"{_base_url(remote)}/_apis/policy/configurations", params={"api-version": "7.1"}, timeout=HTTP_TIMEOUT_SECS
    )
    r.raise_for_status()
    configs = r.json().get("value", [])

    return policy_configs_include_branch(configs, repo.get("id"), branch, repo.get("defaultBranch"))


def has_build_policy(session: requests.Session, remote: AdoRemote, branch: str) -> bool:
    """Best-effort check for whether `branch` has an enabled Build policy configured.

    Only used to decide whether to print a `bdt pr status` reminder after
    `pr create` — failures here (auth, permissions, network) fail open
    (return False) rather than blocking PR creation.
    """
    try:
        return _build_policy_lookup(session, remote, branch)
    except requests.RequestException:
        return False


def lacks_build_policy(session: requests.Session, remote: AdoRemote, branch: str) -> bool:
    """True only when the policy lookup succeeded and `branch` has no enabled Build policy.

    The opposite fail-open of `has_build_policy`: `pr status --wait` uses it to give up on a
    PR that will never get a build, so a failed lookup (auth, permissions, network) must
    mean "unknown, keep polling" rather than aborting a wait that might be fine.
    """
    try:
        return not _build_policy_lookup(session, remote, branch)
    except requests.RequestException:
        return False


def merge_conflict_message(pr: dict) -> str | None:
    """None if the PR's mergeStatus is fine; else a human-readable description of the problem."""
    merge_status = pr.get("mergeStatus")
    if merge_status not in BAD_MERGE_STATUSES:
        return None
    pr_id = pr.get("pullRequestId")
    title = pr.get("title", "?")
    detail = pr.get("mergeFailureMessage") or BAD_MERGE_STATUSES[merge_status]
    return f"PR #{pr_id} ({title!r}) {detail} (mergeStatus={merge_status})"


def target_tip(session: requests.Session, remote: AdoRemote, target: str) -> str | None:
    """The commit branch `target` points at now; None if there is no such branch."""
    r = session.get(
        f"{_base_url(remote)}/_apis/git/repositories/{quote(remote.repo, safe='')}/refs",
        params={"filter": f"heads/{target}", "api-version": "7.1"},
        timeout=HTTP_TIMEOUT_SECS,
    )
    r.raise_for_status()
    return next(
        (ref["objectId"] for ref in r.json().get("value", []) if ref.get("name") == f"refs/heads/{target}"), None
    )


def target_drift(session: requests.Session, remote: AdoRemote, pr: dict) -> pr_drift.Drift | None:
    """`pr_drift.check` for `pr`: has its target branch moved since Azure DevOps computed `mergeStatus`, and does it still merge?
    Raises `requests.RequestException` when the target's tip can't be looked up: callers decide what "unknown" means for them."""
    moved = pr_drift.moved_target(pr)
    return pr_drift.check(remote, pr, target_tip(session, remote, moved[0])) if moved else None


def target_drift_or_none(session: requests.Session, remote: AdoRemote, pr: dict) -> pr_drift.Drift | None:
    """`target_drift`, best effort like `has_build_policy`: an extra check mustn't fail a status, so None when it can't be made."""
    try:
        return target_drift(session, remote, pr)
    except requests.RequestException:
        return None


def draft_notice(pr: dict) -> str | None:
    """None if the PR isn't a draft; else a heads-up that it is.

    Purely informational, not an error — review typically already happened before
    `pr status` is even run, so this doesn't block the rest of the command.
    """
    if not pr.get("isDraft"):
        return None
    pr_ref = f"PR #{pr.get('pullRequestId')} is a draft - no CI yet."
    if is_claude_code():
        return f"{pr_ref} Run `/code-review` first, then `bdt pr publish`."
    return f"{pr_ref} To publish, use command: `bdt pr publish` (but do an automatic code review first)"


def no_builds_message(session: requests.Session, remote: AdoRemote, pr: dict, nothing_to: str) -> str:
    """ "No builds found for PR #N -- nothing to <nothing_to>.", plus the likely reason when the PR's target branch has no
    build policy: then no PR build was ever queued (and `lacks_build_policy` fails open, so this never claims it wrongly)."""
    target = (pr.get("targetRefName") or "").removeprefix("refs/heads/")
    message = f"No builds found for PR #{pr['pullRequestId']} -- nothing to {nothing_to}."
    if target and lacks_build_policy(session, remote, target):
        message += f" The target branch '{target}' has no build policy, so no build is ever queued for a PR into it."
    return message


def retry_hint() -> str:
    """The command to tell someone to run after a failed build, to retry just its failed
    stage(s)/job(s) instead of queuing a whole new build.
    """
    if is_claude_code():
        return "Run `bdt pr retry` to retry just the failed stage(s)/job(s)."
    return "Hint: to retry just the failed stage(s)/job(s) instead of queuing a full rerun, run: `bdt pr retry`"


def get_pr(
    session: requests.Session,
    remote: AdoRemote,
    source_branch: str,
    target_branch: str | None,
    check_merge: bool = True,
) -> dict:
    """The PR from `source_branch` (active first, else the newest completed or abandoned one). `target_branch=None` doesn't filter on the target.

    Several active PRs from the branch (into different targets) are ambiguous: see `choose_pr`.
    """
    url = f"{_base_url(remote)}/_apis/git/repositories/{remote.repo}/pullrequests"
    for status in ["active", "all"]:
        r = session.get(
            url,
            params={
                "searchCriteria.sourceRefName": f"refs/heads/{source_branch}",
                **({"searchCriteria.targetRefName": f"refs/heads/{target_branch}"} if target_branch else {}),
                "searchCriteria.status": status,
                **({"$top": 10} if status != "active" else {}),
                "api-version": "7.1",
            },
            timeout=HTTP_TIMEOUT_SECS,
        )
        r.raise_for_status()
        items = r.json().get("value", [])
        if status != "active":  # the newest, whether it was completed or abandoned
            items = sorted(items, key=lambda i: i["pullRequestId"], reverse=True)[:1]
        if items:
            candidates = [
                PrCandidate(
                    i["pullRequestId"],
                    i.get("title", "?"),
                    i["targetRefName"].removeprefix("refs/heads/"),
                    pr_web_url(remote, i["pullRequestId"]),
                )
                for i in items
            ]
            pr = items[choose_pr(source_branch, candidates)]
            conflict = merge_conflict_message(pr) if check_merge else None
            if conflict:
                sys.exit(conflict)
            return pr

    print(f"No PR found from '{source_branch}'" + (f" → '{target_branch}'" if target_branch else ""))
    sys.exit(1)


def get_active_prs(
    session: requests.Session, remote: AdoRemote, source_branch: str, target_branch: str | None
) -> list[dict]:
    """Every active PR from `source_branch` (into `target_branch` if given); `[]` if there is none.

    Unlike `get_pr` nothing is asked about and merge conflicts aren't an error: the caller wants the whole list.
    """
    r = session.get(
        f"{_base_url(remote)}/_apis/git/repositories/{remote.repo}/pullrequests",
        params={
            "searchCriteria.sourceRefName": f"refs/heads/{source_branch}",
            **({"searchCriteria.targetRefName": f"refs/heads/{target_branch}"} if target_branch else {}),
            "searchCriteria.status": "active",
            "api-version": "7.1",
        },
        timeout=HTTP_TIMEOUT_SECS,
    )
    r.raise_for_status()
    return r.json().get("value", [])


def get_pr_by_id(session: requests.Session, remote: AdoRemote, pr_id: int, check_merge: bool = True) -> dict:
    """Fetch a PR directly by its ID -- for `--pr-id` overrides, where the caller wants to act
    on a specific PR without needing its source branch checked out locally (unlike `get_pr`,
    which finds "the" PR by searching for a source/target branch pair). A PR the server reports as conflicting
    (or whose merge failed) ends the program with that message, unless `check_merge` is off: `bdt pr show` reads such PRs too.
    """
    r = session.get(
        f"{_base_url(remote)}/_apis/git/repositories/{quote(remote.repo, safe='')}/pullrequests/{pr_id}",
        params={"api-version": "7.1"},
        timeout=HTTP_TIMEOUT_SECS,
    )
    r.raise_for_status()
    pr = r.json()
    conflict = merge_conflict_message(pr) if check_merge else None
    if conflict:
        sys.exit(conflict)
    return pr


def upload_attachment(
    session: requests.Session, remote: AdoRemote, pr_id: int, attachment_name: str, file_path: str
) -> str:
    """Upload `file_path` as a pull request attachment named `attachment_name`; returns its download URL.

    Embedding that URL in the PR description works because the browser
    request for the image is same-origin (dev.azure.com) and carries the
    viewer's own auth session/cookies — no separate hosting needed.
    """
    r = session.post(
        f"{_base_url(remote)}/_apis/git/repositories/{quote(remote.repo, safe='')}"
        f"/pullRequests/{pr_id}/attachments/{quote(attachment_name, safe='')}",
        params={"api-version": "7.1"},
        data=Path(file_path).read_bytes(),
        headers={"Content-Type": "application/octet-stream"},
        timeout=HTTP_UPLOAD_TIMEOUT_SECS,
    )
    r.raise_for_status()
    return r.json()["url"]


def _upload_attachments(
    session: requests.Session, remote: AdoRemote, pr_id: int, paths: list[str]
) -> list[tuple[str, str]]:
    """Upload each path as a PR attachment (screenshot or arbitrary file); returns (display name, url) pairs.

    Attachment names are index-prefixed so two paths sharing a basename (e.g. two 'before.png'
    from different folders) don't overwrite each other.
    """
    return [
        (Path(path).name, upload_attachment(session, remote, pr_id, f"{i:02d}-{Path(path).name}", path))
        for i, path in enumerate(paths)
    ]


# Azure DevOps allows at most this many characters in a PR description.
ADO_PR_DESCRIPTION_MAX = 4000


def _patch_pr(session: requests.Session, remote: AdoRemote, pr_id: int, fields: dict) -> dict:
    """PATCH the PR and return its JSON. A title/description that Azure DevOps stored shorter than
    what was sent is reported on stderr instead of being lost silently."""
    description = fields.get("description")
    if isinstance(description, str) and len(description) > ADO_PR_DESCRIPTION_MAX:
        sys.exit(
            f"PR description is {len(description)} characters; Azure DevOps allows at most {ADO_PR_DESCRIPTION_MAX}. "
            "Shorten it, or move the detail into an attached file (`bdt pr update --file <path>`)."
        )
    r = session.patch(
        f"{_base_url(remote)}/_apis/git/repositories/{quote(remote.repo, safe='')}/pullRequests/{pr_id}",
        params={"api-version": "7.1"},
        json=fields,
        timeout=HTTP_TIMEOUT_SECS,
    )
    r.raise_for_status()
    try:
        stored = r.json()
    except ValueError:
        return {}
    if not isinstance(stored, dict):
        return {}
    for name in ("title", "description"):
        sent, got = fields.get(name), stored.get(name)
        if isinstance(sent, str) and isinstance(got, str) and len(got) < len(sent):
            print(
                f"Warning: Azure DevOps stored the PR {name} cut short ({len(got)} of {len(sent)} characters).",
                file=sys.stderr,
            )
    return stored


_GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")


def parse_work_item_ids(values: list[str]) -> list[int]:
    ids: list[int] = []
    for value in values:
        try:
            ids.append(int(value.strip().lstrip("#")))
        except ValueError:
            raise ValueError(f"--work-items expects work item IDs, got {value!r}") from None
    return list(dict.fromkeys(ids))


def resolve_identity(session: requests.Session, remote: AdoRemote, query: str) -> str:
    """The identity ID of a user or group given as GUID, e-mail or display name (Identities API); exits when it
    matches nothing or is ambiguous."""
    query = query.strip()
    if _GUID_RE.match(query):
        return query
    try:
        r = session.get(
            f"https://vssps.dev.azure.com/{quote(remote.org, safe='')}/_apis/identities",
            params={"searchFilter": "General", "filterValue": query, "queryMembership": "None", "api-version": "7.1"},
            timeout=HTTP_TIMEOUT_SECS,
        )
        r.raise_for_status()
        found = r.json().get("value", [])
    except (requests.RequestException, ValueError) as e:
        sys.exit(f"Could not look up reviewer {query!r}: {e}")
    if len(found) > 1:
        wanted = query.casefold()

        def names(identity: dict) -> set[str]:
            mail = (identity.get("properties") or {}).get("Mail", {})
            mail = mail.get("$value") if isinstance(mail, dict) else mail
            return {
                str(v).casefold()
                for v in (identity.get("providerDisplayName"), identity.get("customDisplayName"), mail)
                if v
            }

        exact = [i for i in found if wanted in names(i)]
        if len(exact) == 1:
            found = exact
    if not found:
        sys.exit(f"No Azure DevOps user or group matches {query!r}.")
    if len(found) > 1:
        options = ", ".join(f"{i.get('providerDisplayName', '?')} ({i.get('id')})" for i in found[:5])
        sys.exit(f"{query!r} is ambiguous in Azure DevOps ({len(found)} matches: {options}); pass an e-mail or GUID.")
    return found[0]["id"]


def current_user_id(session: requests.Session, remote: AdoRemote) -> str:
    """The Azure DevOps identity ID of whoever the credentials belong to (needed to set auto-complete)."""
    try:
        r = session.get(
            f"https://dev.azure.com/{quote(remote.org, safe='')}/_apis/connectionData",
            params={"api-version": "7.1-preview.1"},
            timeout=HTTP_TIMEOUT_SECS,
        )
        r.raise_for_status()
        return r.json()["authenticatedUser"]["id"]
    except (requests.RequestException, ValueError, KeyError) as e:
        sys.exit(f"Could not determine the current Azure DevOps user (needed for --auto-complete): {e}")


def build_create_body(
    session: requests.Session,
    remote: AdoRemote,
    source_branch: str,
    target_branch: str,
    *,
    draft: bool = False,
    labels: list[str] | None = None,
    title: str | None = None,
    description: str | None = None,
    options: PrCreateOptions | None = None,
    work_item_ids: list[int] | None = None,
) -> dict:
    """The `POST .../pullrequests` body: refs, title (the HEAD commit's subject without `title`, like
    `az repos pr create`), draft flag, labels, reviewers (resolved to identity IDs) and work item links
    (`options.work_items` plus `work_item_ids`, de-duplicated)."""
    options = options or PrCreateOptions()
    if description is not None and len(description) > ADO_PR_DESCRIPTION_MAX:
        sys.exit(
            f"PR description is {len(description)} characters; Azure DevOps allows at most {ADO_PR_DESCRIPTION_MAX}."
        )
    body: dict = {
        "sourceRefName": f"refs/heads/{source_branch}",
        "targetRefName": f"refs/heads/{target_branch}",
        "title": title if title is not None else (head_commit_subject() or source_branch),
        "isDraft": draft,
    }
    if description is not None:
        body["description"] = description
    if labels:
        body["labels"] = [{"name": label} for label in labels]
    reviewers: dict[str, dict] = {}
    for query, required in [(q, False) for q in options.reviewers] + [(q, True) for q in options.required_reviewers]:
        identity_id = resolve_identity(session, remote, query)
        is_required = required or reviewers.get(identity_id, {}).get("isRequired", False)
        reviewers[identity_id] = {"id": identity_id, **({"isRequired": True} if is_required else {})}
    if reviewers:
        body["reviewers"] = list(reviewers.values())
    work_items = list(dict.fromkeys([*parse_work_item_ids(options.work_items), *(work_item_ids or [])]))
    if work_items:
        body["workItemRefs"] = [{"id": str(i)} for i in work_items]
    return body


def create_pr(
    session: requests.Session,
    remote: AdoRemote,
    source_branch: str,
    target_branch: str,
    *,
    draft: bool = False,
    labels: list[str] | None = None,
    title: str | None = None,
    description: str | None = None,
    options: PrCreateOptions | None = None,
    work_item_ids: list[int] | None = None,
) -> dict:
    """Create the PR `source_branch` -> `target_branch` over REST and return its JSON.

    Auto-complete is only set when `options.auto_complete` is true; the merge completion options are applied in a
    follow-up update, as `az` does. Labels are created on the fly by Azure DevOps.
    """
    options = options or PrCreateOptions()
    body = build_create_body(
        session,
        remote,
        source_branch,
        target_branch,
        draft=draft,
        labels=labels,
        title=title,
        description=description,
        options=options,
        work_item_ids=work_item_ids,
    )
    try:
        r = session.post(
            f"{_base_url(remote)}/_apis/git/repositories/{quote(remote.repo, safe='')}/pullrequests",
            params={"api-version": "7.1"},
            json=body,
            timeout=HTTP_TIMEOUT_SECS,
        )
    except requests.RequestException as e:
        sys.exit(
            f"Azure DevOps request failed or timed out: {e}; the PR may have been created -- check with `bdt pr info` before retrying"
        )
    if r.status_code in (401, 403):
        r.raise_for_status()  # an AdoAuthError saying which PAT scope / login is missing
    if r.status_code >= 400:
        try:
            message = r.json().get("message")
        except ValueError:
            message = None
        sys.exit(
            f"Azure DevOps could not create the PR (HTTP {r.status_code}): {message or r.text.strip() or r.reason}"
        )
    try:
        pr = r.json()
    except ValueError:
        # Azure DevOps answers 200/203 with an HTML sign-in page when the credentials are rejected.
        sys.exit(
            "Azure DevOps did not return JSON (credentials rejected? pass --pat / set AZURE_DEVOPS_EXT_PAT, or `az login`)"
        )

    try:
        # Inside the handler: the identity lookup of --auto-complete can fail too, with the PR already created.
        update = completion_update(session, remote, options)
        if update:
            pr = {**pr, **_patch_pr(session, remote, pr["pullRequestId"], update)}
    except (requests.RequestException, SystemExit, KeyError) as e:
        print(f"Warning: PR created, but setting auto-complete / completion options failed: {e}", file=sys.stderr)
    return pr


def completion_update(session: requests.Session, remote: AdoRemote, options: PrCreateOptions) -> dict:
    """The PATCH fields for the auto-complete / merge completion flags (empty when none was given)."""
    update: dict = {}
    if any(
        v is not None
        for v in (
            options.squash,
            options.delete_source_branch,
            options.bypass_policy,
            options.transition_work_items,
            options.merge_commit_message,
            options.bypass_policy_reason,
        )
    ):
        completion = {
            key: value
            for key, value in (
                ("squashMerge", options.squash),
                ("deleteSourceBranch", options.delete_source_branch),
                ("bypassPolicy", options.bypass_policy),
                ("transitionWorkItems", options.transition_work_items),
                ("mergeCommitMessage", options.merge_commit_message),
                ("bypassReason", options.bypass_policy_reason),
            )
            if value is not None
        }
        update["completionOptions"] = completion
    if options.auto_complete:
        update["autoCompleteSetBy"] = {"id": current_user_id(session, remote)}
    return update


def set_description(session: requests.Session, remote: AdoRemote, pr: dict, description: str) -> dict:
    """Replace the PR's description (full text, over REST) and return `pr` updated to match."""
    description = ensure_agent_session_note(description, also_check=pr.get("title")) or ""
    _patch_pr(session, remote, pr["pullRequestId"], {"description": description})
    return {**pr, "description": description}


def add_attachments(
    session: requests.Session,
    remote: AdoRemote,
    pr: dict,
    screenshot_paths: list[str] | None = None,
    file_paths: list[str] | None = None,
) -> dict:
    """Upload screenshots/files as PR attachments and append them to the PR description in a single
    patch -- whether one or both kinds are given. Returns `pr` with its description updated to match,
    so a caller chaining another description-touching step (e.g. `ensure_session_note`) right after
    doesn't need to re-fetch the PR just to see this change.
    """
    screenshot_paths = screenshot_paths or []
    file_paths = file_paths or []
    pr_id = pr["pullRequestId"]
    new_description = pr.get("description")
    if screenshot_paths:
        new_description = build_screenshots_section(
            new_description, _upload_attachments(session, remote, pr_id, screenshot_paths)
        )
    if file_paths:
        new_description = build_attachments_section(
            new_description, _upload_attachments(session, remote, pr_id, file_paths)
        )
    _patch_pr(session, remote, pr_id, {"description": new_description})
    print(f"Attached {len(screenshot_paths)} screenshot(s), {len(file_paths)} file(s) to PR #{pr_id}")
    return {**pr, "description": new_description}


def ensure_session_note(session: requests.Session, remote: AdoRemote, pr: dict) -> None:
    """Make sure the PR description records the running agent's session, if any (see
    `ensure_agent_session_note`) -- e.g. right after `az repos pr create`, whose
    description usually comes from the source commit rather than a value this module
    builds itself, so there's nothing to pass the note through beforehand.

    Best-effort: swallows failures (auth, permissions, a stale `pr`, ...) rather than
    turning a successful PR creation into a failure over a step that's purely
    nice-to-have. A no-op when no agent is detected, which is the common case
    running outside one -- callers should still avoid fetching `pr` at all in that
    case (see `detect_agent_session`) rather than relying on this to skip the patch.
    """
    if detect_agent_session() is None:
        return
    try:
        pr_id = pr["pullRequestId"]
        body = pr.get("description") or ""
        noted = ensure_agent_session_note(body, also_check=pr.get("title"))
        if noted != body:
            _patch_pr(session, remote, pr_id, {"description": noted})
    except requests.RequestException, SystemExit, KeyError:
        pass


def add_screenshots(session: requests.Session, remote: AdoRemote, pr: dict, screenshot_paths: list[str]) -> None:
    """Upload each screenshot as a PR attachment and append them to the PR description."""
    add_attachments(session, remote, pr, screenshot_paths=screenshot_paths)


def add_files(session: requests.Session, remote: AdoRemote, pr: dict, file_paths: list[str]) -> None:
    """Upload each file as a PR attachment and append them as linked attachments to the PR description."""
    add_attachments(session, remote, pr, file_paths=file_paths)


def update(
    session: requests.Session,
    remote: AdoRemote,
    pr: dict,
    title: str | None = None,
    description: str | None = None,
    screenshot_paths: list[str] | None = None,
    file_paths: list[str] | None = None,
) -> None:
    """Update a PR's title and/or description, optionally appending screenshots/files to the description."""
    pr_id = pr["pullRequestId"]
    fields: dict = {}
    if title:
        fields["title"] = title
    if description is not None or screenshot_paths or file_paths:
        new_description = description if description is not None else pr.get("description")
        if screenshot_paths:
            new_description = build_screenshots_section(
                new_description, _upload_attachments(session, remote, pr_id, screenshot_paths)
            )
        if file_paths:
            new_description = build_attachments_section(
                new_description, _upload_attachments(session, remote, pr_id, file_paths)
            )
        fields["description"] = ensure_agent_session_note(new_description, also_check=title or pr.get("title"))
    if not fields:
        return
    _patch_pr(session, remote, pr_id, fields)
    print(f"Updated PR #{pr_id}")


def link_work_item(session: requests.Session, remote: AdoRemote, pr_id: int, work_item_id: int) -> None:
    """Link work item `work_item_id` to PR `pr_id`, so it shows up in the PR's "Work Items" tab
    (and the work item's own "Development" links) -- the Azure DevOps equivalent of GitHub's
    closing-keyword PR<->issue link.

    There is no REST resource that links "PR -> work item" directly; what `az repos pr work-item add`
    does (and so do we) is add an `ArtifactLink` relation to the *work item*, pointing at the PR's
    `vstfs:///Git/PullRequestId/{projectId}%2F{repoId}%2F{prId}` artifact URI. Idempotent -- an
    already-linked work item is left alone (adding the relation twice would be rejected).
    """
    r = session.get(
        f"{_base_url(remote)}/_apis/git/repositories/{quote(remote.repo, safe='')}/pullrequests/{pr_id}",
        params={"api-version": "7.1"},
        timeout=HTTP_TIMEOUT_SECS,
    )
    r.raise_for_status()
    repository = r.json()["repository"]
    artifact_url = f"vstfs:///Git/PullRequestId/{repository['project']['id']}%2F{repository['id']}%2F{pr_id}"

    work_item_url = f"{_base_url(remote)}/_apis/wit/workitems/{work_item_id}"
    r = session.get(work_item_url, params={"$expand": "relations", "api-version": "7.1"}, timeout=HTTP_TIMEOUT_SECS)
    r.raise_for_status()
    existing = r.json().get("relations") or []
    if any(
        rel.get("rel") == "ArtifactLink" and str(rel.get("url", "")).lower() == artifact_url.lower() for rel in existing
    ):
        return

    r = session.patch(
        work_item_url,
        params={"api-version": "7.1"},
        json=[
            {
                "op": "add",
                "path": "/relations/-",
                "value": {"rel": "ArtifactLink", "url": artifact_url, "attributes": {"name": "Pull Request"}},
            }
        ],
        headers={"Content-Type": "application/json-patch+json"},
        timeout=HTTP_TIMEOUT_SECS,
    )
    r.raise_for_status()


def publish(session: requests.Session, remote: AdoRemote, pr: dict) -> None:
    """Mark a draft PR as ready for review (clears isDraft)."""
    pr_id = pr["pullRequestId"]
    _patch_pr(session, remote, pr_id, {"isDraft": False})
    print(f"Marked PR #{pr_id} as ready for review")
    print("\nRun `bdt pr status --wait` to watch the PR's CI.")


def set_draft(session: requests.Session, remote: AdoRemote, pr: dict) -> bool:
    """Convert a ready PR back to a draft (sets isDraft).

    Returns True if it was just converted, False if it was already a draft --
    a caller announcing "converted to draft" shouldn't do so for a PR that
    already was one.
    """
    if pr.get("isDraft"):
        return False
    _patch_pr(session, remote, pr["pullRequestId"], {"isDraft": True})
    return True


def add_comment(session: requests.Session, remote: AdoRemote, pr_id: int, content: str) -> None:
    """Post a new top-level comment thread on the PR."""
    r = session.post(
        f"{_base_url(remote)}/_apis/git/repositories/{quote(remote.repo, safe='')}/pullRequests/{pr_id}/threads",
        params={"api-version": "7.1"},
        json={"comments": [{"parentCommentId": 0, "content": content, "commentType": 1}], "status": 1},
        timeout=HTTP_TIMEOUT_SECS,
    )
    r.raise_for_status()


def list_comment_texts(session: requests.Session, remote: AdoRemote, pr_id: int) -> list[str]:
    """The text of every user comment on the PR (system messages such as vote changes left out), oldest first."""
    r = session.get(
        f"{_base_url(remote)}/_apis/git/repositories/{quote(remote.repo, safe='')}/pullRequests/{pr_id}/threads",
        params={"api-version": "7.1"},
        timeout=HTTP_TIMEOUT_SECS,
    )
    r.raise_for_status()
    comments = [
        c
        for thread in r.json().get("value", [])
        for c in thread.get("comments", [])
        if c.get("commentType") != "system" and not c.get("isDeleted")
    ]
    comments.sort(key=lambda c: c.get("publishedDate") or "")
    return [c.get("content") or "" for c in comments]


def cancellation(session: requests.Session, remote: AdoRemote, pr_id: int, builds: list) -> pr_cancel.Reason | None:
    """Why (and by which agent session) the cancelled build(s) among `builds` were cancelled, from the PR's newest
    `CANCELLED BUILD:` comment about them; None if there is none (cancelled in the web UI, say) or the comments can't be read."""
    cancelled = {b["id"] for b in builds if b.get("result") == "canceled"}
    if not cancelled:
        return None
    try:
        return pr_cancel.latest(list_comment_texts(session, remote, pr_id), cancelled)
    except AdoAuthError:
        raise
    except requests.RequestException:
        return None  # the reason is a nicety on top of the build state


def abandonment(session: requests.Session, remote: AdoRemote, pr_id: int) -> pr_cancel.Reason | None:
    """Why (and by which agent session) the PR was abandoned, from its newest `ABANDONED PR:` comment; None if there is
    none (abandoned in the web UI, say) or the comments can't be read."""
    try:
        return pr_cancel.latest_abandonment(list_comment_texts(session, remote, pr_id))
    except AdoAuthError:
        raise
    except requests.RequestException:
        return None  # the reason is a nicety on top of the PR state


def abandon(
    remote: AdoRemote,
    pat: str | None,
    target_branch: str | None,
    reason: str,
    pr_id: int | None = None,
    session_id: str | None = None,
) -> None:
    """Abandon the PR opened from the current branch (or `pr_id`), then leave `reason` (and the agent session,
    `session_id` or else the detected one) on it as an `ABANDONED PR:` comment, which `pr info` / `pr status` show."""
    if not reason.strip():
        sys.exit("A reason is required: say why the PR is abandoned (--reason).")
    agent_session = pr_cancel.resolve_session(session_id)
    session = ado_session(pat)
    pr = (
        get_pr_by_id(session, remote, pr_id)
        if pr_id is not None
        else get_pr(session, remote, current_branch(), target_branch)
    )
    pr_number = pr["pullRequestId"]
    if pr.get("status") != "active":
        sys.exit(f"PR #{pr_number} is already {pr.get('status', 'closed')} -- nothing to abandon.")

    _patch_pr(session, remote, pr_number, {"status": "abandoned"})
    print(f"Abandoned PR #{pr_number}")
    body = pr_cancel.abandon_body(reason, agent_session)
    try:
        add_comment(session, remote, pr_number, ensure_agent_session_note(body) or body)
    except AdoAuthError:
        raise
    except requests.RequestException as e:
        sys.exit(
            f"The PR is abandoned, but the '{pr_cancel.ABANDON_PREFIX}' comment could not be posted: {e} -- post it yourself "
            f'(`bdt pr comment --message "{pr_cancel.ABANDON_PREFIX} <reason>"`), or `pr info`/`pr status` won\'t show why'
        )
    print(f"Added an '{pr_cancel.ABANDON_PREFIX}' comment to PR #{pr_number}")


def comment_with_screenshots(
    session: requests.Session,
    remote: AdoRemote,
    pr_id: int,
    message: str | None,
    screenshot_paths: list[str],
    file_paths: list[str] | None = None,
) -> None:
    """Post a comment, with a message and/or screenshots/files, on the PR."""
    file_paths = file_paths or []
    images = _upload_attachments(session, remote, pr_id, screenshot_paths) if screenshot_paths else []
    files = _upload_attachments(session, remote, pr_id, file_paths) if file_paths else []
    content = ensure_agent_session_note(build_comment_content(message, images, files)) or ""
    add_comment(session, remote, pr_id, content)
    print(f"Added comment ({len(screenshot_paths)} screenshot(s), {len(file_paths)} file(s)) to PR #{pr_id}")


def get_builds_for_pr(session: requests.Session, remote: AdoRemote, source_branch: str, pr_id: int) -> list:
    builds = []
    for ref in [f"refs/pull/{pr_id}/merge", f"refs/heads/{source_branch}"]:
        url = f"{_base_url(remote)}/_apis/build/builds"
        r = session.get(url, params={"branchName": ref, "$top": 5, "api-version": "7.1"}, timeout=HTTP_TIMEOUT_SECS)
        r.raise_for_status()
        builds.extend(r.json().get("value", []))

    if builds:
        builds.sort(key=lambda b: b["id"], reverse=True)
    return builds


def get_builds_for_branch(session: requests.Session, remote: AdoRemote, branch: str, top: int = 5) -> list:
    """Builds triggered directly on `branch` -- e.g. a post-merge/deployment pipeline that
    only runs on the target branch once a PR merges into it -- as opposed to
    `get_builds_for_pr`, which looks at the PR's own merge/source refs. Same shape of call,
    just a different `branchName` ref.
    """
    url = f"{_base_url(remote)}/_apis/build/builds"
    # queue order, not ADO's default: a just-queued run has no finish time yet and must not fall outside `$top`
    params = {
        "branchName": f"refs/heads/{branch}",
        "$top": top,
        "queryOrder": "queueTimeDescending",
        "api-version": "7.1",
    }
    r = session.get(url, params=params, timeout=HTTP_TIMEOUT_SECS)
    r.raise_for_status()
    builds = r.json().get("value", [])
    builds.sort(key=lambda b: b["id"], reverse=True)
    return builds


def average_build_secs(session: requests.Session, remote: AdoRemote, definition_id: int) -> tuple[float, int] | None:
    """(average run time in seconds, number of builds) of the pipeline's succeeded PR builds of the last
    `AVG_BUILD_DAYS` days (at most the newest `AVG_BUILD_MAX_BUILDS`), or None when there are none. Raises on request failure."""
    min_time = (datetime.now(UTC) - timedelta(days=AVG_BUILD_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    r = session.get(
        f"{_base_url(remote)}/_apis/build/builds",
        params={
            "definitions": definition_id,
            "reasonFilter": "pullRequest",
            "statusFilter": "completed",
            "resultFilter": "succeeded",
            "minTime": min_time,
            "$top": AVG_BUILD_MAX_BUILDS,
            "api-version": "7.1",
        },
        timeout=HTTP_TIMEOUT_SECS,
    )
    r.raise_for_status()
    durations = [
        (datetime.fromisoformat(b["finishTime"]) - datetime.fromisoformat(b["startTime"])).total_seconds()
        for b in r.json().get("value", [])
        if b.get("startTime") and b.get("finishTime")
    ]
    return (sum(durations) / len(durations), len(durations)) if durations else None


def avg_build_time_hint(session: requests.Session, remote: AdoRemote, builds: list) -> str | None:
    """Best-effort hint for a timed-out `--wait`: the average run time of each still-pending pipeline over the last
    `AVG_BUILD_DAYS` days, so the caller can pick a sensible `--timeout`. None when nothing is pending or nothing is known."""
    lines = []
    for b in builds:
        if b.get("status") == "completed":
            continue
        definition = b.get("definition", {})
        if definition.get("id") is None:
            continue
        try:
            average = average_build_secs(session, remote, definition["id"])
        except requests.RequestException, ValueError:
            continue
        if average:
            lines.append(avg_build_line(definition.get("name", "?"), *average))
    return avg_build_hint_text(lines)


def deploy_build_hint(session: requests.Session, remote: AdoRemote, target_branch: str | None) -> str | None:
    """Best-effort: None unless a build has already been triggered directly on `target_branch`
    (as opposed to this PR's own merge/source refs) -- e.g. a post-merge pipeline that deploys.
    When one exists, a hint suggesting `bdt pr watch-deploy` to watch it.

    Only used to decide whether to print this hint after `bdt pr status` reports success --
    failures here (auth, permissions, network) fail open (return None) rather than blocking
    or crashing `pr status` over a step that's purely nice-to-have, same as `has_build_policy`.
    """
    if not target_branch:
        return None
    try:
        builds = get_builds_for_branch(session, remote, target_branch, top=1)
    except requests.RequestException:
        return None
    if not builds:
        return None
    build = builds[0]
    name = build.get("definition", {}).get("name", "?")
    return (
        f"\nA build has already been triggered on '{target_branch}' ({name} #{build['id']}) -- "
        f"probably a post-merge deployment. Run `bdt pr watch-deploy --target-branch {target_branch}` to watch it."
    )


AUTO_COMPLETE_GRACE_SECS = 15  # how long Azure DevOps gets to merge a PR whose auto-complete just became satisfiable


def merge_outcome(
    session: requests.Session, remote: AdoRemote, pr: dict, deadline: WaitDeadline | None = None
) -> str | None:
    """Best-effort one-line answer to "did it merge?" once the PR's builds are done, None when there is nothing to add.

    A completed PR is reported as merged. An active one with auto-complete set is merged by Azure DevOps a moment after
    its last policy passes, not at the same instant: give it `AUTO_COMPLETE_GRACE_SECS`, look again, and say whether
    it did. A request failure looking again fails open (the build report stands on its own), like `deploy_build_hint`; a merge
    conflict that appeared meanwhile is not swallowed (`get_pr_by_id` exits with it).
    """
    target = (pr.get("targetRefName") or "").removeprefix("refs/heads/")
    into = f" into '{target}'" if target else ""
    if pr.get("status") == "completed":
        return f"\nPR #{pr['pullRequestId']} is merged{into}."
    if pr.get("status") != "active" or not pr.get("autoCompleteSetBy"):
        return None
    by = (pr["autoCompleteSetBy"].get("displayName") or "").strip()
    auto = f"auto-complete is set{f' by {by}' if by else ''}"
    if deadline is not None:
        deadline.sleep(AUTO_COMPLETE_GRACE_SECS)
    else:
        time.sleep(AUTO_COMPLETE_GRACE_SECS)
    try:
        fresh = get_pr_by_id(session, remote, pr["pullRequestId"])
    except requests.RequestException:
        return f"\nPR #{pr['pullRequestId']} is not merged yet ({auto}); could not look again."
    if fresh.get("status") == "completed":
        return f"\nPR #{pr['pullRequestId']} was merged{into} by auto-complete."
    return f"\nPR #{pr['pullRequestId']} is not merged yet ({auto}); it merges once the remaining policies pass."


def latest_per_pipeline(builds: list) -> list:
    """Reduce a build list to the single latest build per pipeline (definition)."""
    latest: dict = {}
    for b in builds:
        def_id = b.get("definition", {}).get("id")
        if def_id not in latest or b["id"] > latest[def_id]["id"]:
            latest[def_id] = b
    return sorted(latest.values(), key=lambda b: b["id"], reverse=True)


def build_web_url(remote: AdoRemote, build_id: int) -> str:
    """The browsable web page for a build, where a pending approval can actually be acted on."""
    return f"{_base_url(remote)}/_build/results?buildId={build_id}&view=results"


def get_timeline_records(session: requests.Session, remote: AdoRemote, build_id: int) -> list:
    r = session.get(
        f"{_base_url(remote)}/_apis/build/builds/{build_id}/timeline",
        params={"api-version": "7.1"},
        timeout=HTTP_TIMEOUT_SECS,
    )
    r.raise_for_status()
    return r.json().get("records") or []


def pending_approval_records(records: list) -> list:
    """Timeline records for still-open manual gates: stage approvals and first-time resource authorizations."""
    gates = (CHECKPOINT_APPROVAL_NAME, CHECKPOINT_AUTHORIZATION_NAME)
    return [rec for rec in records if rec.get("state") == "inProgress" and rec.get("name") in gates]


def approval_stage_name(records: list, approval_record: dict) -> str:
    """Human-readable stage name for an approval record.

    Resolved by walking the timeline's parent chain: Checkpoint.Approval -> Checkpoint -> Stage.
    Falls back to the approval record's own name if that chain is missing (unexpected shape).
    """
    by_id = {rec.get("id"): rec for rec in records}
    checkpoint = by_id.get(approval_record.get("parentId"))
    stage = by_id.get(checkpoint.get("parentId")) if checkpoint else None
    return (stage or {}).get("name") or approval_record.get("name") or "?"


def gate_wait_text(records: list, rec: dict) -> str:
    """What a pending gate waits for: a stage approval, or a first-time permit for the pipeline to use a resource."""
    stage = approval_stage_name(records, rec)
    if rec.get("name") == CHECKPOINT_AUTHORIZATION_NAME:
        return f"stage '{stage}' waits for a resource authorization (permit the pipeline to use a secret / service connection)"
    return f"stage '{stage}' needs approval"


def find_pending_approvals(session: requests.Session, remote: AdoRemote, builds: list) -> list:
    """(build, timeline records, pending approval records) for each build that's actually
    blocked on a stage approval, not just still running.

    Only builds with status "inProgress" have a timeline at all — one that's "notStarted"
    (queued, waiting on agent capacity) or "postponed" gets a 404 from the timeline endpoint,
    and a Checkpoint.Approval gate can only exist mid-run anyway. A build can also briefly
    report "inProgress" before its timeline document exists yet -- that 404 (like any other
    request failure here) fails open rather than crashing the --wait loop over it; the next
    poll, 30s later, tries again.
    """
    result = []
    for build in builds:
        if build.get("status") != "inProgress":
            continue
        try:
            records = get_timeline_records(session, remote, build["id"])
        except requests.RequestException:
            continue
        approvals = pending_approval_records(records)
        if approvals:
            result.append((build, records, approvals))
    return result


def get_failed_step_logs(session: requests.Session, build_id: int, records: list, *, quiet: bool = False) -> None:
    """Print the log of every failed step; `quiet` says nothing when there is none (a cancelled build usually has no failed step)."""
    failed = [rec for rec in records if rec.get("result") == "failed" and rec.get("type") == "Task" and rec.get("log")]

    if not failed:
        if not quiet:
            print("  (no failed steps with logs)")
        return

    print(f"\n--- Failed steps (build {build_id}) ---")
    for rec in failed:
        name = rec.get("name", "?")
        log_url = rec["log"]["url"]
        print(f"\n  [FAILED] {name}")
        r2 = session.get(log_url, params={"api-version": "7.1"}, timeout=HTTP_TIMEOUT_SECS)
        r2.raise_for_status()
        for line in r2.text.splitlines():
            print(f"    {TIMESTAMP_RE.sub('', line)}")


def warning_count_or_none(session: requests.Session, remote: AdoRemote, build: dict) -> int | None:
    """Best-effort: a build that has not started has no timeline, and the count is not worth failing a status over."""
    if build.get("status") in ("notStarted", "postponed"):
        return None
    try:
        return build_warnings.ado_warning_count(get_timeline_records(session, remote, build["id"]))
    except requests.RequestException:
        return None


def retry_failed_build(session: requests.Session, remote: AdoRemote, build_id: int) -> None:
    """Retry only the failed stage(s)/job(s) of a completed build, in place -- distinct
    from queuing a brand new build via `Builds - Queue`.

    Uses the `retry=true` query parameter documented on Azure DevOps' "Builds - Update
    Build" REST API (PATCH .../_apis/build/builds/{buildId}?retry=true&api-version=7.1
    -- https://learn.microsoft.com/rest/api/azure/devops/build/builds/update-build).
    Azure DevOps reschedules whichever stages/jobs failed on the previous attempt (plus
    anything depending on them); stages that already succeeded are left alone. Needs a
    PAT (or `az` login) with build_execute scope, same as everything else in this module.
    """
    r = session.patch(
        f"{_base_url(remote)}/_apis/build/builds/{build_id}",
        params={"retry": "true", "api-version": "7.1"},
        json={},
        timeout=HTTP_TIMEOUT_SECS,
    )
    r.raise_for_status()


def _resolve_pr_and_branch(
    session: requests.Session,
    remote: AdoRemote,
    target_branch: str | None,
    source_branch: str | None,
    pr_id: int | None,
) -> tuple[dict, str]:
    """(pr, source_branch) -- shared by `retry()` and `run()`: resolves the PR by `pr_id`
    directly if given, deriving `source_branch` from the PR's own `sourceRefName` (since
    there may be no matching branch checked out locally at all when acting by id), else by
    searching `source_branch`/`target_branch` as before, falling back to `current_branch()`
    if `source_branch` wasn't given either.
    """
    if pr_id is not None:
        pr = get_pr_by_id(session, remote, pr_id)
        return pr, pr["sourceRefName"].removeprefix("refs/heads/")
    source_branch = source_branch or current_branch()
    return get_pr(session, remote, source_branch, target_branch), source_branch


def retry(
    remote: AdoRemote,
    pat: str | None,
    target_branch: str | None,
    source_branch: str | None = None,
    pr_id: int | None = None,
) -> None:
    """Retry the failed stage(s)/job(s) of the most recent build(s) for the PR opened
    from the current branch, or for `pr_id` directly if given -- one retry call per
    pipeline that failed, without queuing any brand new builds.
    """
    session = ado_session(pat)

    pr, source_branch = _resolve_pr_and_branch(session, remote, target_branch, source_branch, pr_id)
    builds = get_builds_for_pr(session, remote, source_branch, pr["pullRequestId"])
    if not builds:
        sys.exit(no_builds_message(session, remote, pr, "retry"))

    failed = [b for b in latest_per_pipeline(builds) if b.get("status") == "completed" and b.get("result") == "failed"]
    if not failed:
        sys.exit(f"No failed builds to retry for PR #{pr['pullRequestId']}.")

    # Keep going through every failed pipeline even if one retry call fails -- a
    # transient error retrying one build shouldn't abandon retrying the others, and
    # the failure summary at the end still surfaces it.
    errors: list[str] = []
    for b in failed:
        name = pr_cancel.one_line(b.get("definition", {}).get("name", "?"))
        try:
            retry_failed_build(session, remote, b["id"])
        except AdoAuthError:
            raise
        except requests.RequestException as e:
            errors.append(f"build #{b['id']} ({name}): {e}")
            continue
        print(f"Retrying failed stage(s)/job(s) of build #{b['id']} ({name})")

    if errors:
        sys.exit("Failed to retry: " + "; ".join(errors))

    print("\nRun `bdt pr status --wait` to watch the retry.")


BUILD_RUNNING_STATUSES = ("inProgress", "notStarted", "postponed")


def cancel_running_build(session: requests.Session, remote: AdoRemote, build_id: int) -> None:
    """Ask Azure DevOps to cancel a build (`status: cancelling` -- https://learn.microsoft.com/rest/api/azure/devops/build/builds/update-build);
    it stops what is running at its next opportunity. Needs the Build (Read & execute) PAT scope."""
    r = session.patch(
        f"{_base_url(remote)}/_apis/build/builds/{build_id}",
        params={"api-version": "7.1"},
        json={"status": "cancelling"},
        timeout=HTTP_TIMEOUT_SECS,
    )
    r.raise_for_status()


def cancel(
    remote: AdoRemote,
    pat: str | None,
    target_branch: str | None,
    reason: str,
    source_branch: str | None = None,
    pr_id: int | None = None,
    session_id: str | None = None,
) -> None:
    """Cancel the running build(s) of the PR opened from the current branch (or `pr_id`) -- one per pipeline, only
    the latest -- then leave `reason` (and the agent session, `session_id` or else the detected one) on the PR as a
    `CANCELLED BUILD:` comment, which `pr info` / `pr status` show."""
    if not reason.strip():
        sys.exit("A reason is required: say why the build is cancelled (--reason).")
    agent_session = pr_cancel.resolve_session(session_id)
    session = ado_session(pat)
    pr, source_branch = _resolve_pr_and_branch(session, remote, target_branch, source_branch, pr_id)
    pr_number = pr["pullRequestId"]
    builds = get_builds_for_pr(session, remote, source_branch, pr_number)
    running = [b for b in latest_per_pipeline(builds) if b.get("status") in BUILD_RUNNING_STATUSES]
    if not builds:
        sys.exit(no_builds_message(session, remote, pr, "cancel"))
    if not running:
        sys.exit(f"No running build to cancel for PR #{pr_number}.")

    cancelled: list[dict] = []
    errors: list[str] = []
    for b in running:
        name = pr_cancel.one_line(b.get("definition", {}).get("name", "?"))
        try:
            cancel_running_build(session, remote, b["id"])
        except AdoAuthError:
            raise
        except requests.RequestException as e:
            errors.append(f"build #{b['id']} ({name}): {e}")
            continue
        cancelled.append(b)
        print(f"Cancelling build #{b['id']} ({name})")

    if cancelled:
        body = pr_cancel.comment_body(
            reason,
            (
                (pr_cancel.one_line(b.get("definition", {}).get("name", "?")), b["id"], build_web_url(remote, b["id"]))
                for b in cancelled
            ),
            agent_session,
        )
        try:
            add_comment(session, remote, pr_number, ensure_agent_session_note(body) or body)
        except AdoAuthError:
            raise
        except requests.RequestException as e:
            errors.append(f"the builds are cancelled, but the '{pr_cancel.PREFIX}' comment could not be posted: {e}")
        else:
            print(f"Added a '{pr_cancel.PREFIX}' comment to PR #{pr_number}")
    if errors:
        sys.exit("Failed to cancel: " + "; ".join(errors))

    print("\nRun `bdt pr requeue-build` to run it again.")


def queue_build(session: requests.Session, remote: AdoRemote, build: dict) -> dict:
    """Queue a new build of `build`'s pipeline on the same ref and with the same parameters (`Builds - Queue`).
    A PR's `refs/pull/<id>/merge` ref makes it the PR's own build again, on the PR's current merge commit."""
    body: dict = {"definition": {"id": build["definition"]["id"]}, "sourceBranch": build["sourceBranch"]}
    for key in ("parameters", "templateParameters"):
        if build.get(key):
            body[key] = build[key]
    r = session.post(
        f"{_base_url(remote)}/_apis/build/builds", params={"api-version": "7.1"}, json=body, timeout=HTTP_TIMEOUT_SECS
    )
    r.raise_for_status()
    return r.json()


def requeue(
    remote: AdoRemote,
    pat: str | None,
    target_branch: str | None,
    include_succeeded: bool = False,
    source_branch: str | None = None,
    pr_id: int | None = None,
) -> None:
    """Queue a whole new build for each pipeline of the PR whose latest build was cancelled or failed (or any
    finished one with `include_succeeded`) -- as opposed to `retry`, which re-runs only the failed stage(s) of a
    failed build in place and cannot do anything with a cancelled one."""
    session = ado_session(pat)
    pr, source_branch = _resolve_pr_and_branch(session, remote, target_branch, source_branch, pr_id)
    pr_number = pr["pullRequestId"]
    builds = get_builds_for_pr(session, remote, source_branch, pr_number)
    if not builds:
        sys.exit(no_builds_message(session, remote, pr, "requeue"))

    latest = latest_per_pipeline(builds)
    todo = [
        b
        for b in latest
        if b.get("status") == "completed" and (include_succeeded or b.get("result") not in SUCCESS_RESULTS)
    ]
    if not todo:
        running = [b for b in latest if b.get("status") != "completed"]
        sys.exit(
            f"The build(s) of PR #{pr_number} are still running -- cancel them first (`bdt pr cancel-build --reason ...`)."
            if running
            else f"All builds of PR #{pr_number} succeeded -- nothing to requeue (--all queues them anyway)."
        )

    errors: list[str] = []
    for b in todo:
        name = pr_cancel.one_line(b.get("definition", {}).get("name", "?"))
        try:
            new = queue_build(session, remote, b)
        except AdoAuthError:
            raise
        except requests.RequestException as e:
            errors.append(f"{name}: {e}")
            continue
        print(f"Queued build #{new['id']} ({name}): {build_web_url(remote, new['id'])}")
    if errors:
        sys.exit("Failed to requeue: " + "; ".join(errors))

    print("\nRun `bdt pr status --wait` to watch it.")


def cancelled_for_current_push(build: dict, pr: dict) -> bool:
    """A cancelled build of the PR's current merge commit: the answer to `--wait`, not a stale leftover of an earlier push
    to wait past (nobody is about to replace it -- that takes `bdt pr requeue-build`). A cancelled build of an older
    merge commit still is stale: the build of the new push is about to appear."""
    if build.get("result") != "canceled":
        return False
    current = (pr.get("lastMergeCommit") or {}).get("commitId")
    return current is None or build.get("sourceVersion") == current


def build_is_current(build: dict, pr: dict, source_head: str | None) -> bool:
    """A build of what the PR is at right now, so the answer to `--wait` even when it finished before `--wait` started
    (one of an older push is a leftover to wait past). `source_head` is what the source branch points at now; None
    (unknown) means not current. A build of exactly that commit (a branch build) is current. A PR validation build is
    one of the PR's merge commit, and that only counts once Azure DevOps has seen the newest push, i.e. the PR's merge
    was computed from `source_head`: before that, `lastMergeCommit` still belongs to the previous push."""
    if not source_head:
        return False
    if build.get("sourceVersion") == source_head:
        return True
    merged_from = (pr.get("lastMergeSourceCommit") or {}).get("commitId")
    return merged_from == source_head and build.get("sourceVersion") == (pr.get("lastMergeCommit") or {}).get(
        "commitId"
    )


def print_build(session: requests.Session, remote: AdoRemote, build: dict) -> None:
    build_id = build["id"]
    status = build.get("status", "unknown")
    # ADO's build resource always includes a `result` key, explicitly `null` (-> None) until
    # the build completes — `.get(..., "—")`'s default only covers a missing key, not this.
    result = build.get("result") or "—"
    name = build.get("definition", {}).get("name", "?")
    number = build.get("buildNumber", "?")
    start = build.get("startTime", "?")
    finish = build.get("finishTime", "?")
    source_version = build.get("sourceVersion", "?")[:8]

    icon = {"succeeded": "✓", "partiallySucceeded": "✓", "failed": "✗", "canceled": "⊘"}.get(result, "…")

    print(f"\n{'-' * 60}")
    print(f"Build #{build_id}  [{icon} {result.upper()}]")
    print(f"  Commit   : {source_version}")
    print(f"  Pipeline : {name}")
    print(f"  Number   : {number}")
    print(f"  Status   : {status}")
    print(f"  Started  : {start}")
    print(f"  Finished : {finish}")

    failed = status == "completed" and result == "failed"
    # A cancelled build can hold steps that failed before it was cancelled: those are reported too, so nobody
    # requeues blind. Its timeline is best-effort, a failed build's is needed for its logs and is not swallowed.
    cancelled = status == "completed" and result == "canceled"
    records: list = []
    if failed:
        records = get_timeline_records(session, remote, build_id)
    elif cancelled:
        with contextlib.suppress(requests.RequestException):
            records = get_timeline_records(session, remote, build_id)
    has_timeline = failed or (cancelled and bool(records))
    warnings = (
        build_warnings.ado_warning_count(records) if has_timeline else warning_count_or_none(session, remote, build)
    )
    if warnings:
        print(f"  {build_warnings.count_text(warnings, build_id)}")
    if failed:
        get_failed_step_logs(session, build_id, records)
    elif cancelled:
        with contextlib.suppress(requests.RequestException):  # the status is worth more than a missing log
            get_failed_step_logs(session, build_id, records, quiet=True)


def exit_if_blocked_on_approval(
    session: requests.Session,
    remote: AdoRemote,
    msg: str,
    pipeline_builds: list,
    wait: bool,
    rerun_cmd: str,
    show_retry_hint: bool = False,
) -> None:
    """If any pipeline is blocked on a stage approval, print details and exit -- it never
    resolves on its own, so --wait must stop instead of polling forever. If another pipeline
    has already failed, that's the more urgent, more actionable fact: report it (exit 1, not
    the approval code) instead of just telling the user to go approve a stage while staying
    unaware CI already failed elsewhere -- with the same `retry_hint()` a plain failure report
    would get, when `show_retry_hint` says that applies here (it doesn't for `watch-deploy`,
    where `bdt pr retry` has nothing to act on -- there's no PR whose checks it retries).
    A no-op (returns normally) if nothing is blocked.
    """
    already_failed = any(b.get("result") == "failed" for b in pipeline_builds)
    pending_approvals = find_pending_approvals(session, remote, pipeline_builds) if wait else []
    if not pending_approvals:
        return
    print(msg)
    if already_failed:
        print("\nNote: another pipeline has already failed — see details below.")
    print("\nWaiting for approval:")
    for build, records, approvals in pending_approvals:
        pipeline_name = build.get("definition", {}).get("name", "?")
        for rec in approvals:
            print(
                f"  {pipeline_name} #{build['id']}: {gate_wait_text(records, rec)} — {build_web_url(remote, build['id'])}"
            )
    if already_failed:
        print("\nDetails:")
        for b in pipeline_builds:
            print_build(session, remote, b)
        if show_retry_hint:
            print(f"\n{retry_hint()}\n{pr_cancel.LOGS_HINT}")
        sys.exit(1)
    print(f"\nApprove (or authorize) at the link(s) above, then re-run `{rerun_cmd}`.")
    sys.exit(EXIT_NEEDS_APPROVAL)


def run(
    remote: AdoRemote,
    pat: str | None,
    target_branch: str | None,
    wait: bool,
    source_branch: str | None = None,
    pr_id: int | None = None,
    timeout: float = 0,
) -> None:
    """`timeout` (seconds, only with `wait`): stop polling after that long and exit `EXIT_WAIT_TIMEOUT`
    with the current state; 0 = wait until every pipeline is done. A SIGTERM while waiting does the same at once."""
    with WaitDeadline(timeout, stop_on_signal=wait) as deadline:
        _status(remote, pat, target_branch, wait, source_branch, pr_id, timeout, deadline)


def _status(
    remote: AdoRemote,
    pat: str | None,
    target_branch: str | None,
    wait: bool,
    source_branch: str | None,
    pr_id: int | None,
    timeout: float,
    deadline: WaitDeadline,
) -> None:
    session = ado_session(pat)

    def fetch_pr() -> dict:
        """The PR to watch, via `_resolve_pr_and_branch` -- also keeps `source_branch` in
        sync with the PR's actual source ref when resolving by id, since `get_builds_for_pr`
        below needs it and there may be no matching branch checked out locally at all.
        """
        nonlocal source_branch, target_branch
        pr, source_branch = _resolve_pr_and_branch(session, remote, target_branch, source_branch, pr_id)
        # unfiltered lookup: the deploy-build hint needs the PR's actual target -- and pinning it also
        # means later polls find that one PR without asking again which of several it is
        if target_branch is None:
            target_branch = pr.get("targetRefName", "").removeprefix("refs/heads/") or None
        return pr

    # When waiting, a pipeline's "latest" build may already be a *completed* run from before
    # this invocation (CI hasn't registered a new build for the current push yet). Only accept
    # a fresh build in that case, so --wait doesn't immediately report that stale old result. Unless it is a build of the
    # PR's current head (`build_is_current`, judged on every poll): nothing newer is coming, waiting would hang forever.
    # Only builds already completed at this snapshot go in here -- one that's inProgress here
    # (whether just-started or long-running) is genuinely the current build for the current
    # HEAD, not a stale leftover, and must be watched rather than waited past: recording it too
    # would make the loop below treat "still the same build, same id" as "stale" forever,
    # since a running build keeps the same id for its whole life -- reintroducing the hang
    # this function exists to avoid, for any --wait invoked after the build had already started.
    baseline_completed_ids: dict[int, int] = {}
    if wait:
        pr = _poll_or_exit(fetch_pr)
        assert source_branch is not None  # fetch_pr resolved it
        for b in _poll_or_exit(get_builds_for_pr, session, remote, source_branch, pr["pullRequestId"]):
            if b.get("status") != "completed":
                continue
            def_id = b.get("definition", {}).get("id")
            baseline_completed_ids[def_id] = max(baseline_completed_ids.get(def_id, 0), b["id"])

    draft_notice_shown = False
    drift_notice_shown: str | None = None
    policy_checked = False
    heartbeat = PollHeartbeat()

    def time_out(msg: str, builds: list, pr_number: int) -> NoReturn:
        exit_wait_timeout(
            msg,
            lambda: [print_build(session, remote, b) for b in builds],
            deadline,
            status_rerun_cmd(pr_number, timeout),
            lambda: avg_build_time_hint(session, remote, builds),
        )

    while True:
        pr = _poll_or_exit(fetch_pr)
        pipeline_builds: list = []
        if not draft_notice_shown:
            draft_msg = draft_notice(pr)
            if draft_msg:
                print(draft_msg)
            draft_notice_shown = True
        pr_number = pr["pullRequestId"]
        pr_title = pr.get("title", "?")
        pr_status = pr.get("status", "?")
        # every poll, so a target that moves mid-wait is noticed too; one cheap request, the merge itself only when something changed
        drift = target_drift_or_none(session, remote, pr)
        if drift and drift.conflicting:
            sys.exit(pr_drift.conflict_message(pr, drift))
        if drift and (drift_msg := pr_drift.notice(drift)) != drift_notice_shown:
            print(("\n" if wait else "") + drift_msg)
            drift_notice_shown = drift_msg
        if pr_status == "abandoned":
            # nothing will ever build for it: say so (and why) instead of polling on with --wait
            print(f"PR #{pr_number}: {pr_title} ({pr_status})")
            print(f"\n{pr_cancel.abandoned_notice(abandonment(session, remote, pr_number))}")
            sys.exit(1)

        msg = f"\rPR #{pr_number}: {pr_title} ({pr_status})"

        assert source_branch is not None  # fetch_pr resolved it
        builds = _poll_or_exit(get_builds_for_pr, session, remote, source_branch, pr_number)
        if builds:
            pipeline_builds = latest_per_pipeline(builds)
            # A merged PR (its source branch is usually deleted, so no build counts as "current") gets no new builds:
            # whatever ran last is the answer, waiting past it would hang until the timeout.
            if wait and pr_status != "completed":
                try:
                    source_head = target_tip(session, remote, source_branch)
                except requests.RequestException:
                    source_head = None  # unknown: a build from before `--wait` stays a leftover, as before
                stale = [
                    b
                    for b in pipeline_builds
                    if b["id"] <= baseline_completed_ids.get(b.get("definition", {}).get("id"), 0)
                    and not cancelled_for_current_push(b, pr)
                    and not build_is_current(b, pr, source_head)
                ]
                if stale:
                    msg += " | waiting for new build(s) to start: " + ", ".join(
                        b.get("definition", {}).get("name", "?") for b in stale
                    )
                    heartbeat.show(msg)
                    if deadline.expired():
                        time_out(msg, [b for b in pipeline_builds if b not in stale], pr_number)
                    deadline.sleep(30)
                    continue
            msg += " | " + ", ".join(
                f"{b.get('definition', {}).get('name', '?')} #{b['id']} {b.get('status')} ({b.get('result') or '—'})"
                for b in pipeline_builds
            )

            exit_if_blocked_on_approval(
                session, remote, msg, pipeline_builds, wait, "bdt pr status --wait", show_retry_hint=True
            )

            all_done = all(b.get("status") == "completed" for b in pipeline_builds)
            if all_done or not wait:
                print(msg)
                print("\nDetails:")
                for b in pipeline_builds:
                    print_build(session, remote, b)

                if not all_done and not wait:
                    print("\nTip: Use --wait to poll until all pipelines are completed.")

                cancelled = any(b.get("result") == "canceled" for b in pipeline_builds)
                if cancelled:
                    print(f"\n{pr_cancel.cancelled_notice(cancellation(session, remote, pr_number, pipeline_builds))}")
                if any(b.get("result") == "failed" for b in pipeline_builds):
                    print(f"\n{retry_hint()}\n{pr_cancel.LOGS_HINT}")
                    sys.exit(1)
                if cancelled:
                    print(f"\n{pr_cancel.REQUEUE_HINT}\n{pr_cancel.LOGS_HINT}")
                    sys.exit(1)
                # Only worth suggesting `pr watch-deploy` once this PR's own pipeline(s) have
                # actually finished (not just because the caller ran without --wait) --
                # otherwise it'd claim a merge/deploy is underway before the PR's own build
                # has even completed.
                if all_done:
                    outcome = merge_outcome(session, remote, pr, deadline)
                    if outcome:
                        print(outcome)
                    hint = deploy_build_hint(session, remote, target_branch)
                    if hint:
                        print(hint)
                return
        else:
            msg += " | No builds found."
            # No build policy on the target means CI will never be triggered for this PR, so
            # polling for a build would never end -- fail instead of hanging. With a policy the
            # build just hasn't been queued yet (e.g. right after a push), so keep waiting.
            # Checked once per run: the policy doesn't change between polls, and each lookup is two API calls.
            settled = not wait or pr_status == "completed"  # a merged PR gets no build later either
            if wait and not settled and target_branch and not policy_checked:
                policy_checked = True
                missing_policy = lacks_build_policy(session, remote, target_branch)
            else:
                missing_policy = False
            if missing_policy:
                sys.exit(
                    f"{msg}\n\nNo build policy is configured on target branch '{target_branch}', so no PR build "
                    "will ever run -- `--wait` would poll forever. Add a Build validation branch policy, or "
                    "drop --wait."
                )
            if settled:
                print(msg)
                if wait and (outcome := merge_outcome(session, remote, pr, deadline)):
                    print(outcome)
                # No PR-triggered builds at all is itself a settled state (e.g. this
                # project's only pipeline triggers on a push to the target branch, not
                # on the PR's own merge/source refs) -- exactly when a deploy-build hint
                # is most useful, so still check for one.
                hint = deploy_build_hint(session, remote, target_branch)
                if hint:
                    print(hint)
                return

        heartbeat.show(msg)

        if wait:
            if deadline.expired():
                time_out(msg, pipeline_builds, pr_number)
            deadline.sleep(30)


WATCH_DEPLOY_BUILDS = 100  # newest branch builds to scan for the merge's own (ADO cannot filter builds by commit)
DEPLOY_APPEAR_TIMEOUT_SECS = 600  # how long `watch-deploy --wait` waits for the merge's first run to be queued


def builds_of_commit(builds: list, commit: str) -> list:
    """The builds of `commit` -- on a target branch, the runs a merge triggered -- leaving out older runs of other
    pipelines that happen to still be the latest on that branch (e.g. one parked on an approval for days)."""
    return [b for b in builds if b.get("sourceVersion") == commit]


def note_other_pending_approvals(session: requests.Session, remote: AdoRemote, builds: list) -> None:
    """Mention runs of older commits that wait for an approval: worth knowing, but nothing this merge waits on."""
    for build, records, approvals in find_pending_approvals(session, remote, latest_per_pipeline(builds)):
        name = build.get("definition", {}).get("name", "?")
        for rec in approvals:
            print(
                f"Note: {name} #{build['id']} (commit {build.get('sourceVersion', '?')[:8]}, not this merge): "
                f"{gate_wait_text(records, rec)} — {build_web_url(remote, build['id'])}"
            )


def run_watch_deploy(remote: AdoRemote, pat: str | None, target_branch: str, wait: bool) -> None:
    """Watch the build(s) of the commit `target_branch` points at now -- normally the merge that just landed, whose
    post-merge pipeline(s) usually do the actual deployment -- until they complete.

    Mirrors `run()`'s polling/reporting shape (same `latest_per_pipeline`/`print_build` helpers), but looks at builds
    tied to the branch itself via `get_builds_for_branch`, keeping only those of that commit (`builds_of_commit`).
    With --wait, a merge whose run isn't queued yet is waited for, up to `DEPLOY_APPEAR_TIMEOUT_SECS`.
    """
    session = ado_session(pat)
    merge_commit = _poll_or_exit(target_tip, session, remote, target_branch)
    if merge_commit is None:
        sys.exit(f"No branch '{target_branch}' in {remote.repo}.")

    heartbeat = PollHeartbeat()
    appear_by = time.monotonic() + DEPLOY_APPEAR_TIMEOUT_SECS
    others_noted = False
    while True:
        builds = _poll_or_exit(get_builds_for_branch, session, remote, target_branch, top=WATCH_DEPLOY_BUILDS)
        own = builds_of_commit(builds, merge_commit)
        if not others_noted:
            note_other_pending_approvals(session, remote, [b for b in builds if b not in own])
            others_noted = True
        if not own:
            msg = f"\rBranch '{target_branch}' at {merge_commit[:8]} | no build of this commit yet"
            if not wait:
                print(
                    f"{msg}.\n\nTip: Use --wait to wait up to {DEPLOY_APPEAR_TIMEOUT_SECS // 60} min for one to start."
                )
                return
            if time.monotonic() > appear_by:
                print(msg)
                print(
                    f"\nNo build of {merge_commit[:8]} started on '{target_branch}' within "
                    f"{DEPLOY_APPEAR_TIMEOUT_SECS // 60} min: this branch may have no post-merge pipeline."
                )
                sys.exit(EXIT_WAIT_TIMEOUT)
            heartbeat.show(f"{msg}, waiting up to {DEPLOY_APPEAR_TIMEOUT_SECS // 60} min for one to start")
            time.sleep(30)
            continue

        pipeline_builds = latest_per_pipeline(own)
        msg = f"\rBranch '{target_branch}' at {merge_commit[:8]} | " + ", ".join(
            f"{b.get('definition', {}).get('name', '?')} #{b['id']} {b.get('status')} ({b.get('result') or '—'})"
            for b in pipeline_builds
        )

        exit_if_blocked_on_approval(session, remote, msg, pipeline_builds, wait, "bdt pr watch-deploy --wait")

        all_done = all(b.get("status") == "completed" for b in pipeline_builds)
        if all_done or not wait:
            print(msg)
            print("\nDetails:")
            for b in pipeline_builds:
                print_build(session, remote, b)

            if not all_done and not wait:
                print("\nTip: Use --wait to poll until all pipelines are completed.")

            if any(b.get("result") == "failed" for b in pipeline_builds):
                sys.exit(1)
            return

        heartbeat.show(msg)
        time.sleep(30)
