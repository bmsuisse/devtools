"""`bdt pr show`: one PR in full -- description, branches, labels, commits and every comment.

The read counterpart of `bdt pr comment` / `bdt pr update`: what an agent (or a human) needs to pick up a draft PR
without the session that wrote it -- the plan comment, the review comments, what is already committed. Like
`bdt issue show`, it only prints what the backends return (`github_details` / `ado_details`), as text or one JSON document.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from urllib.parse import quote

import requests

from bmsdna.devtools import pr_build
from bmsdna.devtools.cli_tools import HTTP_TIMEOUT_SECS
from bmsdna.devtools.github_api import GitHubClient
from bmsdna.devtools.gitrepo import AdoRemote
from bmsdna.devtools.issue_show import escape_control_chars
from bmsdna.devtools.issue_watch import strip_hidden
from bmsdna.devtools.pr_info import clean_text

_ADO_STATE = {"active": "open", "completed": "merged", "abandoned": "closed"}
# Commit subjects listed at most; a long-lived PR has more than anyone reads, `commit_count` still says how many.
MAX_COMMITS = 50


@dataclass(frozen=True)
class PrComment:
    id: int
    author: str
    created_at: str
    url: str
    body: str
    path: str | None = None  # the file a review comment is attached to
    # Azure DevOps thread state (active, fixed, closed, wontFix, byDesign, pending); None on GitHub and for a plain, unresolved comment
    thread_status: str | None = None


@dataclass(frozen=True)
class PrDetails:
    number: int
    title: str
    url: str
    state: str  # "open" | "merged" | "closed"
    draft: bool
    source: str  # the branch the PR comes from
    target: str  # the branch it merges into
    author: str
    body: str
    labels: list[str] = field(default_factory=list)
    commit_count: int = 0
    commits: list[str] = field(default_factory=list)  # "<sha7> <subject>", oldest first, at most `MAX_COMMITS`
    comments: list[PrComment] = field(default_factory=list)  # oldest first, system messages left out


def _subject(message: str | None) -> str:
    return clean_text((message or "").splitlines()[0] if message else "")


def _commit_line(sha: str, message: str | None) -> str:
    return f"{sha[:7]} {_subject(message)}".rstrip()


def github_details(gh: GitHubClient, number: int) -> PrDetails:
    """PR `number` of `gh`'s repo: the description, the commits, the conversation and the inline review comments."""
    path = f"{gh.repo_path}/pulls/{number}"
    pr = gh.get(path)
    commits = gh.paginate(f"{path}/commits")
    conversation = gh.paginate(f"{gh.repo_path}/issues/{number}/comments")
    review = gh.paginate(f"{path}/comments")
    comments = [
        PrComment(
            c["id"],
            (c.get("user") or {}).get("login") or "unknown",
            c.get("created_at") or "",
            c.get("html_url") or "",
            strip_hidden(c.get("body") or ""),
            path=c.get("path"),
        )
        for c in [*conversation, *review]
    ]
    comments.sort(key=lambda c: c.created_at)
    return PrDetails(
        number=pr["number"],
        title=clean_text(pr.get("title") or ""),
        url=pr["html_url"],
        state="merged" if pr.get("merged_at") else str(pr.get("state", "open")).lower(),
        draft=bool(pr.get("draft")),
        source=(pr.get("head") or {}).get("ref") or "",
        target=(pr.get("base") or {}).get("ref") or "",
        author=(pr.get("user") or {}).get("login") or "unknown",
        body=strip_hidden(pr.get("body") or ""),
        labels=[clean_text(label["name"]) for label in pr.get("labels") or []],
        commit_count=len(commits),
        commits=[_commit_line(c["sha"], (c.get("commit") or {}).get("message")) for c in commits[:MAX_COMMITS]],
        comments=comments,
    )


def _ado_comments(session: requests.Session, remote: AdoRemote, pr_id: int) -> list[PrComment]:
    r = session.get(
        f"{pr_build._base_url(remote)}/_apis/git/repositories/{quote(remote.repo, safe='')}/pullRequests/{pr_id}/threads",
        params={"api-version": "7.1"},
        timeout=HTTP_TIMEOUT_SECS,
    )
    r.raise_for_status()
    url = pr_build.pr_web_url(remote, pr_id)
    comments: list[PrComment] = []
    for thread in r.json().get("value", []):
        if thread.get("isDeleted"):
            continue
        file_path = ((thread.get("threadContext") or {}).get("filePath")) or None
        # "active" says something on a review thread (unresolved); on a plain comment it is just how it was posted
        status = thread.get("status")
        if not file_path and status == "active":
            status = None
        for c in thread.get("comments", []):
            if c.get("commentType") == "system" or c.get("isDeleted"):
                continue
            comments.append(
                PrComment(
                    c["id"],
                    (c.get("author") or {}).get("displayName") or "unknown",
                    c.get("publishedDate") or "",
                    f"{url}?discussionId={thread['id']}",
                    strip_hidden(c.get("content") or ""),
                    path=file_path,
                    thread_status=status,
                )
            )
    comments.sort(key=lambda c: c.created_at)
    return comments


def _ado_commits(session: requests.Session, remote: AdoRemote, pr_id: int) -> list[dict]:
    r = session.get(
        f"{pr_build._base_url(remote)}/_apis/git/repositories/{quote(remote.repo, safe='')}/pullRequests/{pr_id}/commits",
        params={"api-version": "7.1", "$top": 1000},
        timeout=HTTP_TIMEOUT_SECS,
    )
    r.raise_for_status()
    # newest first on the server; the list reads like `git log --reverse`
    return list(reversed(r.json().get("value", [])))


def ado_details(session: requests.Session, pr: dict, remote: AdoRemote) -> PrDetails:
    """`pr` is an Azure DevOps pull request REST object (see `pr_build.get_pr_by_id`)."""
    pr_id = pr["pullRequestId"]
    commits = _ado_commits(session, remote, pr_id)
    return PrDetails(
        number=pr_id,
        title=clean_text(pr.get("title") or ""),
        url=pr_build.pr_web_url(remote, pr_id),
        state=_ADO_STATE.get(str(pr.get("status", "active")).lower(), "open"),
        draft=bool(pr.get("isDraft")),
        source=(pr.get("sourceRefName") or "").removeprefix("refs/heads/"),
        target=(pr.get("targetRefName") or "").removeprefix("refs/heads/"),
        author=(pr.get("createdBy") or {}).get("displayName") or "unknown",
        body=strip_hidden(pr.get("description") or ""),
        # a label removed in the UI stays in the list with `active: false`
        labels=[clean_text(label["name"]) for label in pr.get("labels") or [] if label.get("active", True)],
        commit_count=len(commits),
        commits=[_commit_line(c["commitId"], c.get("comment")) for c in commits[:MAX_COMMITS]],
        comments=_ado_comments(session, remote, pr_id),
    )


def format_details(details: PrDetails, *, as_json: bool = False) -> str:
    """The PR as one JSON document (`as_json`, values unchanged) or as readable text (control characters shown escaped)."""
    if as_json:
        return json.dumps(asdict(details), ensure_ascii=False, indent=2)
    state = f"{details.state}, draft" if details.draft else details.state
    lines = [f"#{details.number} [{state}] {details.title}", details.url]
    lines.append(f"Branch: {details.source} -> {details.target}")
    lines.append(f"Author: {details.author}")
    if details.labels:
        lines.append(f"Labels: {', '.join(details.labels)}")
    lines += ["", details.body.strip() or "(no description)"]
    if details.commits:
        more = details.commit_count - len(details.commits)
        lines += ["", f"Commits ({details.commit_count}):", *(f"  {c}" for c in details.commits)]
        if more > 0:
            lines.append(f"  ... {more} more")
    if details.comments:
        lines += ["", f"Comments ({len(details.comments)}):"]
        for c in details.comments:
            where = f" on {c.path}" if c.path else ""
            status = f" [{c.thread_status}]" if c.thread_status else ""
            lines += ["", f"Comment #{c.id} by {c.author} at {c.created_at}{where}{status}", c.url, "", c.body]
    return escape_control_chars("\n".join(lines))
