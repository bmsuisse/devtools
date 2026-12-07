"""The I/O around `ci_plan.make_plan`: the Azure Pipelines environment, PR labels, git, and pipeline variable output."""

import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

import requests

from bmsdna.devtools import ci_plan
from bmsdna.devtools.ci_plan import BranchFlowError, Context

PR_MERGE_REF = re.compile(r"refs/pull/(\d+)/merge")
HTTP_TIMEOUT_SECS = 20
GIT_TIMEOUT_SECS = 120


def _branch(ref: str) -> str:
    return ref.removeprefix("refs/heads/")


def _api_url(env: Mapping[str, str], path: str) -> str:
    try:
        return (
            f"{env['SYSTEM_COLLECTIONURI']}{env['SYSTEM_TEAMPROJECTID']}/_apis/git/repositories/"
            f"{env['BUILD_REPOSITORY_ID']}/{path}api-version=7.1"
        )
    except KeyError as missing:
        raise ValueError(f"{missing.args[0]} is not set") from missing


def _get_json(url: str, env: Mapping[str, str]) -> object:
    token = env.get("SYSTEM_ACCESSTOKEN")
    if not token:
        raise ValueError("SYSTEM_ACCESSTOKEN is not set (map $(System.AccessToken) into the step's env)")
    response = requests.get(url, auth=("", token), timeout=HTTP_TIMEOUT_SECS)
    response.raise_for_status()
    return response.json()


def parse_labels(payload: object) -> list[str]:
    """Names of the active labels in an Azure DevOps `pullrequests/<id>/labels` response."""
    items = payload.get("value") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise ValueError("unexpected response from the PR labels API")
    names: list[str] = []
    for item in items:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(item, dict) or not isinstance(name, str):
            raise ValueError("unexpected label in the PR labels API response")
        if item.get("active", True) is True:
            names.append(name)
    return names


def fetch_labels(env: Mapping[str, str], pr_id: int) -> list[str]:
    return parse_labels(_get_json(_api_url(env, f"pullrequests/{pr_id}/labels?"), env))


def context_from_env(env: Mapping[str, str]) -> Context:
    """PR validation builds, and manual runs of a `refs/pull/<id>/merge` ref (planned like that PR); else a branch build."""
    reason = env.get("BUILD_REASON", "")
    ref = env.get("BUILD_SOURCEBRANCH", "")
    pr_id = env.get("SYSTEM_PULLREQUEST_PULLREQUESTID", "")
    if reason == "PullRequest" and pr_id.isdecimal():
        return Context(
            branch=_branch(ref),
            pr_id=int(pr_id),
            source=_branch(env.get("SYSTEM_PULLREQUEST_SOURCEBRANCH", "")),
            target=_branch(env.get("SYSTEM_PULLREQUEST_TARGETBRANCH", "")),
            is_fork=env.get("SYSTEM_PULLREQUEST_ISFORK", "").lower() == "true",
        )
    merge_ref = PR_MERGE_REF.fullmatch(ref)
    if reason == "Manual" and merge_ref:
        number = int(merge_ref[1])
        pr = _get_json(_api_url(env, f"pullrequests/{number}?"), env)
        if not isinstance(pr, dict):
            raise ValueError("unexpected response from the pull request API")
        source, target = pr.get("sourceRefName"), pr.get("targetRefName")
        if not isinstance(source, str) or not isinstance(target, str):
            raise ValueError("unexpected response from the pull request API")
        return Context(
            branch=ref,
            pr_id=number,
            source=_branch(source),
            target=_branch(target),
            is_fork=bool(pr.get("forkSource")),
        )
    return Context(branch=_branch(ref), reason=reason)


def _git(
    *args: str,
    extra_env: Mapping[str, str] | None = None,
    ok_codes: tuple[int, ...] = (0,),
) -> subprocess.CompletedProcess[str]:
    try:
        done = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECS,
            env={**os.environ, **(extra_env or {})},
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"git {args[0]} timed out") from error
    if done.returncode not in ok_codes:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {done.stderr.strip()[:200]}")
    return done


def relative_to_root(files: list[str], root: Path) -> list[str]:
    """Git lists paths relative to the repository root, the plan config (`dir`, `paths`, `non_code`) and the paths it
    outputs are relative to the project folder (the one with the pyproject.toml, bdt.toml or workspace Cargo.toml). They are the same thing unless the project lives in a
    sub-folder of a monorepo: then a file of the project is listed relative to it (`backend/app.py`) and one outside it
    keeps its place as a `../` path (`../infra/main.bicep`), which the config can match like any other path.
    The project's own prefix comes from git (`--show-prefix`) and is cut from git's own spelling of each path: no
    file-system lookups, so symlinks, case-insensitive file systems and unusual folder names cannot skew it."""
    prefix = _git("-C", str(root), "rev-parse", "--show-prefix").stdout.removesuffix("\n")
    base = prefix.rstrip("/").split("/") if prefix else []
    if not base:
        return files
    result = []
    for name in files:
        parts = name.split("/")
        common = 0
        while common < len(base) and common < len(parts) - 1 and parts[common] == base[common]:
            common += 1
        result.append("../" * (len(base) - common) + "/".join(parts[common:]))
    return result


def changed_files(target: str, *, merge_checkout: bool, root: Path | None = None) -> list[str]:
    """Files the PR changes: in CI HEAD is the synthetic PR merge commit, compared with its first parent (the target);
    for a local dry run the branch is compared with `origin/<target>` (it may contain ordinary merges).
    With `root` (the project folder, when it is not the repository root) the paths are relative to it, see
    `relative_to_root`.
    `--no-renames` lists a moved file under its old path too: rename detection would hide the old path, so code moved
    into a `non_code` folder (or a test moved between areas) would look like nothing happened to the old place.
    `-c diff.relative=false` keeps the paths relative to the repository root whatever the user configured (the plan
    normalises them itself, see `relative_to_root`; unlike `--no-relative` it works on any git version). `-z` keeps non-ASCII and other unusual names unquoted (git's default
    quoting would defeat every glob)."""
    diff = ("HEAD^1", "HEAD") if merge_checkout else (f"origin/{target}...HEAD",)
    # `-C root`: the same repository the prefix is taken from, whatever the process cwd is.
    where = ["-C", str(root)] if root is not None else []
    out = _git(*where, "-c", "diff.relative=false", "diff", "--name-only", "--no-renames", "-z", *diff).stdout
    files = [path for path in out.split("\0") if path]  # -z: git would quote names like test_\303\274ber.py
    return files if root is None else relative_to_root(files, root)


def verify_fix_base(env: Mapping[str, str]) -> None:
    """A fix or cherry-pick port for `main` must not contain unreleased `dev` commits (cut it from `main`, never from `dev`; being behind
    `main` is fine, the PR merge handles that).

    Needs the PR merge commit as HEAD and fetches `origin/dev` and `origin/main`; raises RuntimeError when that is not
    possible, which the plan reports as a warning instead of failing.
    """
    parents = _git("rev-list", "--parents", "-n", "1", "HEAD").stdout.split()
    if len(parents) != 3:
        raise RuntimeError("HEAD is not a PR merge commit")
    if _git("rev-parse", "--is-shallow-repository").stdout.strip() == "true":
        raise RuntimeError(
            "shallow checkout: set `fetchDepth: 0` on the checkout step to verify fix and cherry branches"
        )
    token = env.get("SYSTEM_ACCESSTOKEN")
    auth = (
        {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.extraheader",
            "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: bearer {token}",
        }
        if token
        else {}
    )
    _git(
        "fetch",
        "--no-tags",
        "origin",
        "+refs/heads/dev:refs/remotes/origin/dev",
        "+refs/heads/main:refs/remotes/origin/main",
        extra_env=auth,
    )
    _, main, fix = parents
    dev_only = set(_git("rev-list", "refs/remotes/origin/dev", "--not", main).stdout.split())
    fix_only = set(_git("rev-list", fix, "--not", main).stdout.split())
    if dev_only & fix_only:
        raise BranchFlowError(
            "the branch contains unreleased dev commits; cut it from main (and cherry-pick onto it, never merge dev or test)"
        )


def _vso(text: str) -> str:
    """Escape what could end or split a `##vso[...]` logging command (file names and git errors are untrusted)."""
    return text.replace("%", "%AZP25").replace("\r", "%0D").replace("\n", "%0A")


def emit(ado: bool, name: str, value: str) -> None:
    print(f"##vso[task.setvariable variable={name};isOutput=true]{_vso(value)}" if ado else f"{name}={value}")


def log(ado: bool, level: str, message: str) -> None:
    print(f"##vso[task.logissue type={level}]{_vso(message)}" if ado else f"{level}: {message}")


def run(
    source: str | None = None,
    target: str | None = None,
    labels: list[str] | None = None,
    *,
    start: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Plan the current CI run and print it. `source`/`target`/`labels` (the CLI's --pr-source/--pr-target/--label) simulate a PR for a local dry run."""
    env = os.environ if env is None else env
    ado = bool(env.get("TF_BUILD"))
    try:
        config = ci_plan.load_plan_config(start)
    except ValueError as error:
        log(ado, "error", str(error))
        return 2
    if config is None:
        log(
            ado,
            "error",
            "no [tool.bdt.ci.plan] table in pyproject.toml ([ci.plan] in bdt.toml, [workspace.metadata.bdt.ci.plan] in Cargo.toml; an empty table selects the defaults)",
        )
        return 2
    dry_run = bool(source and target)
    if dry_run:
        ctx = Context(pr_id=0, source=source or "", target=target or "")
        label_provider = lambda: list(labels or [])  # noqa: E731
    else:
        try:
            ctx = context_from_env(env)
        except (OSError, ValueError, KeyError) as error:
            log(
                ado,
                "warning",
                f"the build context could not be read ({error}), running everything",
            )
            ctx = Context()
        label_provider = lambda: fetch_labels(env, ctx.pr_id or 0)  # noqa: E731
    plan = ci_plan.make_plan(
        ctx,
        config,
        labels=label_provider,
        changed_files=lambda: changed_files(ctx.target, merge_checkout=not dry_run, root=config.root),
        verify_fix_base=lambda: verify_fix_base(env),
    )
    for warning in plan.warnings:
        log(ado, "warning", warning)
    if plan.kind == "error":
        log(ado, "error", plan.reason)
        return 1
    print(f"test plan: {plan.kind} ({plan.reason})")
    for name, value in ci_plan.outputs(plan, config).items():
        emit(ado, name, value)
    return 0
