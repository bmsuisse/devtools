"""Create a git worktree for a new branch, mirroring the `just worktree`
recipes -- and, separately, `bdt cleanup worktrees` / `bdt cleanup
orphaned-dbs` / `bdt cleanup db` / `bdt cleanup worktree`: pruning worktrees
already merged into main/test/dev (and their pgdevkit-managed Postgres test
DB(s), see testdb.py), sweeping for test DBs whose worktree is already gone
some other way, dropping a single still-live worktree's own test DB(s) on
demand, and tearing down one specific still-live worktree (regardless of
merge status) plus its DB(s) in one go.

Every path here that drops a database also runs it past
`testdb.confirm_remote_host()` first -- an unconditional, un-overridable
interactive check for any non-local `--pg-host` (see that function's
docstring).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from bmsdna.devtools import pull as pull_mod
from bmsdna.devtools import testdb

# Heavy/vendor/build directories that are never themselves a separate repo
# worth discovering when scanning for repos under a root. Dotdirs (.venv,
# .git, .cache, .tox, .idea, ...) are skipped separately, so this only needs
# non-dot names.
_SKIP_DIRS = {
    "node_modules",
    "venv",
    "dist",
    "build",
    "out",
    "target",
    "vendor",
    "bower_components",
    "coverage",
    "bin",
    "obj",
}

# A worktree on one of these branches is never offered for removal, merged
# or not -- they're the long-lived branches everything else merges into.
PROTECTED_BRANCHES = {"main", "test", "dev"}


def _run(cmd: list[str], cwd: Path) -> None:
    try:
        subprocess.run(cmd, cwd=cwd, check=True)
    except FileNotFoundError:
        sys.exit(f"'{cmd[0]}' is required for this command but wasn't found on PATH.")


def _run_capture(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)


def _git_ok(args: list[str], cwd: Path, timeout: float = 5.0) -> bool:
    try:
        return (
            subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=False, timeout=timeout).returncode == 0
        )
    except FileNotFoundError, subprocess.TimeoutExpired:
        return False


def _start_point(root: Path, base: str) -> tuple[str, bool]:
    """Where a new worktree branch should start, and whether that is a remote-tracking ref.

    `base` is usually a long-lived local branch (`dev`) that nobody keeps up to date, so a worktree
    branched from it starts behind -- the PR then shows merge conflicts and the plan gets written
    against stale code. Fetch `origin/<base>` first and start from it when the local branch is
    strictly behind. A local branch that is ahead of / diverged from the remote is left alone (its
    unpushed work is on purpose), as is everything when there is no `origin` or it can't be reached.
    """
    local = f"refs/heads/{base}"
    remote = f"refs/remotes/origin/{base}"
    has_local = _git_ok(["rev-parse", "--verify", "--quiet", local], root)
    if not _git_ok(["remote", "get-url", "origin"], root):
        return base, False
    if not _git_ok(
        ["fetch", "--quiet", "origin", f"+refs/heads/{base}:{remote}"], root, timeout=pull_mod.CLI_TIMEOUT_SECS
    ):
        if has_local:
            print(
                f"warning: could not fetch origin/{base}; branching from the local {base}, which may be behind",
                file=sys.stderr,
            )
        return base, False
    if not has_local:
        return f"origin/{base}", True
    if _git_ok(["merge-base", "--is-ancestor", remote, local], root):
        return base, False  # up to date or ahead of the remote
    if _git_ok(["merge-base", "--is-ancestor", local, remote], root):
        behind = _run_capture(["git", "rev-list", "--count", f"{local}..{remote}"], cwd=root).stdout.strip()
        print(f"{base} is {behind} commit(s) behind origin/{base}; branching from origin/{base}")
        return f"origin/{base}", True
    print(f"warning: local {base} and origin/{base} have diverged; branching from the local {base}", file=sys.stderr)
    return base, False


def _ensure_worktree_gitignore(root: Path) -> None:
    missing = [
        entry for entry in (".worktrees/", ".claude/worktrees/") if not _git_ok(["check-ignore", "-q", entry], root)
    ]
    if not missing:
        return
    gitignore = root / ".gitignore"
    if gitignore.is_symlink():
        print(
            f"warning: {gitignore} is a symlink; not touching it. Add {' and '.join(missing)} to your ignore rules yourself.",
            file=sys.stderr,
        )
        return
    content = gitignore.read_text() if gitignore.exists() else ""
    with gitignore.open("a") as f:
        if content and not content.endswith("\n"):
            f.write("\n")
        f.write("\n".join(missing) + "\n")
    print(f"Updated {gitignore} to ignore worktree directories; please commit it.")


def create(
    name: str,
    base: str = "dev",
    env_file: str | None = None,
    submodules: bool = True,
    install_cmd: list[str] | None = None,
    root: Path | None = None,
) -> Path:
    root = root or Path.cwd()
    path = root / ".worktrees" / name
    if path.exists():
        sys.exit(f"error: {path} already exists")

    # Run from a sub-folder of a monorepo, the worktree still holds the whole repository: the env file and the install
    # command belong in the same sub-folder of it (`<worktree>/app`), the project, not in the worktree's top level.
    # Asked before the worktree exists, so a failure leaves nothing behind.
    found = _run_capture(["git", "rev-parse", "--show-prefix"], cwd=root)
    if found.returncode != 0:
        sys.exit(f"error: {root} is not inside a git work tree: {found.stderr.strip()}")
    prefix = found.stdout.removesuffix("\n")

    start, remote_start = _start_point(root, base)
    # --no-track: the new branch must not push to / compare against origin/<base>
    _run(["git", "worktree", "add", *(["--no-track"] if remote_start else []), str(path), "-b", name, start], cwd=root)
    _ensure_worktree_gitignore(root)

    project = path / prefix if prefix else path
    if not project.is_dir():
        print(
            f"warning: {base} has no {prefix}; the env file and the install command use the worktree root",
            file=sys.stderr,
        )
        project = path

    if submodules and (path / ".gitmodules").exists():
        _run(["git", "submodule", "update", "--init"], cwd=path)

    if env_file is None:
        for candidate in (".local_env", ".env"):
            if (root / candidate).exists():
                env_file = candidate
                break

    if env_file and (root / env_file).exists():
        shutil.copy(root / env_file, project / ".env")

    if install_cmd:
        _run(install_cmd, cwd=project)

    print(f"worktree ready at {project}")
    # A worktree based on the remote's actual DEFAULT branch makes `bdt pull`'s
    # separate default-branch step redundant. base in ("main", "master") is
    # only a *guess* at that (wrong on a repo whose configured default is e.g.
    # `develop`) -- worth confirming against the real thing (via `git
    # ls-remote`, same as `pull.default_branch`) precisely because it's the
    # only case where that guess could be wrong; any other base name is
    # already correctly "not the default" without asking the remote, so the
    # otherwise purely-local, instant common path (`base="dev"` etc.) doesn't
    # pay for a network round trip it doesn't need. Falls back to the guess
    # if the remote can't be reached -- a short timeout, since this is just a
    # hint, not the point of the command.
    if base in ("main", "master"):
        remote_default = pull_mod.default_branch("origin", cwd=path, timeout=5.0)
        originated_from_default = base == remote_default if remote_default is not None else True
    else:
        originated_from_default = False
    if originated_from_default:
        print(
            f"Hint: run `bdt pull --no-default` in it to pull the latest {base} (it's also the default branch, so pulling that again would be redundant)."
        )
    else:
        print("Hint: run `bdt pull` in it to pull the latest main/master and default branch.")
    return project


# --- Discovery: repos and their worktrees -------------------------------


def find_repos(root: Path) -> list[Path]:
    """Recursively find repo roots (dirs with a `.git` directory) under root.

    Stops descending as soon as it hits a `.git` (whether a real repo or a
    linked worktree/submodule's `.git` file) and skips node_modules-style
    build/vendor dirs and all dotdirs, so it never wastes time walking into
    the huge trees those tend to contain.
    """
    repos: list[Path] = []
    stack = [str(root)]
    while stack:
        current = stack.pop()
        git_path = Path(current) / ".git"
        if git_path.is_dir():
            repos.append(Path(current))
            continue
        if git_path.exists():
            # A `.git` file means this is a linked worktree or submodule
            # checkout; its worktrees are already reachable from the repo
            # it belongs to, so there's nothing new to find by descending.
            continue
        try:
            with os.scandir(current) as it:
                subdirs = [
                    entry.path
                    for entry in it
                    if entry.is_dir(follow_symlinks=False)
                    and not entry.name.startswith(".")
                    and entry.name not in _SKIP_DIRS
                ]
        except PermissionError, NotADirectoryError, FileNotFoundError:
            continue
        stack.extend(subdirs)
    return repos


def _main_repo_root(worktree_path: Path) -> Path | None:
    """Resolve the main checkout that owns the (possibly linked) worktree at
    `worktree_path` -- its parent directory of `--git-common-dir`, which
    always points at the main repo's `.git`, regardless of which worktree
    it's queried from. `git worktree remove`/`list` need to run with a cwd
    inside *some* still-existing worktree of the repo; using the main
    checkout rather than `worktree_path` itself keeps that true even after
    `worktree_path` is deleted mid-call."""
    result = _run_capture(["git", "-C", str(worktree_path), "rev-parse", "--path-format=absolute", "--git-common-dir"])
    if result.returncode != 0:
        return None
    return Path(result.stdout.strip()).parent


def _parse_worktree_list(repo: Path) -> list[dict]:
    result = _run_capture(["git", "-C", str(repo), "worktree", "list", "--porcelain"])
    if result.returncode != 0:
        return []
    entries: list[dict] = []
    current: dict = {}
    for line in result.stdout.splitlines():
        if not line.strip():
            if current:
                entries.append(current)
                current = {}
            continue
        if line.startswith("worktree "):
            if current:
                entries.append(current)
            current = {"path": line[len("worktree ") :].strip()}
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            ref = line[len("branch ") :].strip()
            current["branch"] = ref.removeprefix("refs/heads/")
        elif line == "bare":
            current["bare"] = True
        elif line.startswith("locked"):
            current["locked"] = True
    if current:
        entries.append(current)
    return entries


def _ref_exists(repo: Path, ref: str) -> bool:
    result = _run_capture(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", ref])
    return result.returncode == 0


def _is_ancestor(repo: Path, commit: str, ref: str) -> bool:
    result = _run_capture(["git", "-C", str(repo), "merge-base", "--is-ancestor", commit, ref])
    return result.returncode == 0


def _is_dirty(worktree_path: Path) -> bool:
    # No --ignore-submodules here: a bare `--ignore-submodules` flag means
    # `--ignore-submodules=all` to git, which would hide real uncommitted
    # changes inside a submodule and let a genuinely dirty worktree look
    # clean. The default (equivalent to --ignore-submodules=none for our
    # purposes) reports those correctly.
    result = _run_capture(["git", "-C", str(worktree_path), "status", "--porcelain"])
    return bool(result.stdout.strip())


_SQUASH_ENV = {
    # `git commit-tree` insists on an identity even though the commit is thrown away right after
    "GIT_AUTHOR_NAME": "bdt",
    "GIT_AUTHOR_EMAIL": "bdt@localhost",
    "GIT_COMMITTER_NAME": "bdt",
    "GIT_COMMITTER_EMAIL": "bdt@localhost",
}


def _git_stdout(repo: Path, args: list[str], env: dict[str, str] | None = None) -> tuple[int, str]:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, **env} if env else None,
    )
    return result.returncode, result.stdout.strip()


def _is_squash_merged(repo: Path, head: str, ref: str) -> bool:
    """Whether `head`'s changes already live in `ref` although `head` is not an ancestor of it -- what a squash
    (or rebase) merge of a PR leaves behind: the branch's commits are never reachable from the target.

    Two checks:
    1. Merging `head` into `ref` cleanly yields exactly `ref`'s own tree, i.e. the branch adds nothing.
       Survives later commits on `ref` that touch the same files.
    2. The branch's whole diff, squashed into one commit, has the same patch-id as some commit on `ref`
       (`git cherry`). Survives later commits on `ref` that touch the same *lines*, where 1. conflicts -- but
       only when the merge conflicts: a merge that goes through cleanly yet changes `ref`'s tree means the
       branch's changes are NOT (any longer) in `ref`, e.g. the squash merge was reverted, so a patch-id
       match is then just history.
    """
    code, base = _git_stdout(repo, ["merge-base", ref, head])
    if code != 0 or not base:
        return False
    # --write-tree needs git >= 2.38; on older git it fails with a usage error and we fall through to 2.
    code, out = _git_stdout(repo, ["merge-tree", "--write-tree", ref, head])
    if code == 0 and out:
        _, ref_tree = _git_stdout(repo, ["rev-parse", f"{ref}^{{tree}}"])
        return out.splitlines()[0] == ref_tree
    code, squashed = _git_stdout(
        repo, ["commit-tree", f"{head}^{{tree}}", "-p", base, "-m", "squashed"], env=_SQUASH_ENV
    )
    if code != 0 or not squashed:
        return False
    code, cherry = _git_stdout(repo, ["cherry", ref, squashed])
    # A patch-id match is history: also (the merge conflicts, or git is too old for --write-tree) every file the
    # branch added / changed / deleted must still look that way in `ref`, so a squash that was reverted and
    # then followed by conflicting edits is not taken for merged.
    return code == 0 and cherry.startswith("-") and _branch_changes_still_in(repo, base, head, ref)


def _changed_paths(repo: Path, a: str, b: str) -> dict[str, str] | None:
    code, out = _git_stdout(repo, ["diff", "--name-status", "--no-renames", "-z", a, b])
    if code != 0:
        return None
    fields = out.split("\0")
    return {path: status[:1] for status, path in zip(fields[::2], fields[1::2], strict=False) if status}


def _branch_changes_still_in(repo: Path, base: str, head: str, ref: str) -> bool:
    mine, theirs = _changed_paths(repo, base, head), _changed_paths(repo, base, ref)
    if mine is None or theirs is None:
        return False
    return all(theirs.get(path) == status for path, status in mine.items())


def _is_fully_pushed(repo: Path, head: str, remote: str) -> bool:
    """Every commit reachable from `head` is on some `<remote>` branch. A failed probe reads as "not pushed"."""
    if not head:
        return False
    code, out = _git_stdout(repo, ["rev-list", "--count", head, "--not", f"--remotes={remote}"])
    return code == 0 and out == "0"


def _path_time(target: Path, worktree_path: Path) -> float | None:
    """When a path listed by `git status` was last touched: its mtime; a dirty submodule's own last edit (editing a
    file inside it leaves the directory's mtime alone); for a path that is gone, the mtime of its nearest existing
    parent directory (which moved when the path went). None when that cannot be told."""
    try:
        mtime = target.lstat().st_mtime
    except OSError:
        parent = target.parent
        while parent != worktree_path and not parent.exists():
            parent = parent.parent
        try:
            return parent.stat().st_mtime
        except OSError:
            return None
    if target.is_dir() and not target.is_symlink() and (target / ".git").exists():
        return _last_edit(target, "HEAD")
    return mtime


def _last_edit(worktree_path: Path, head: str) -> float | None:
    """Unix time of the newest sign of work in a dirty worktree: the latest mtime among its modified / untracked
    files, or its HEAD commit if that is newer. A deleted file is dated by the mtime of its nearest existing
    parent directory (which moved when the file went); a dirty submodule by its own last edit, since editing a
    file inside it leaves the directory's mtime alone. None when something could not be dated -- callers must
    then treat the worktree as "just edited"."""
    result = _run_capture(["git", "-C", str(worktree_path), "status", "--porcelain", "-z", "--untracked-files=all"])
    if result.returncode != 0:
        return None
    times: list[float] = []
    entries = result.stdout.split("\0")
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        targets = [worktree_path / entry[3:]]
        if entry[0] in "RC" or entry[1] in "RC":
            # a rename / copy is followed by its original path as a separate field; a moved file keeps its old
            # mtime, so the directory it left counts as activity too
            targets.append(worktree_path / entries[i])
            i += 1
        for target in targets:
            mtime = _path_time(target, worktree_path)
            if mtime is None:
                return None
            times.append(mtime)
    if head:
        code, out = _git_stdout(worktree_path, ["log", "-1", "--format=%ct", head])
        if code == 0 and out.isdigit():
            times.append(float(out))
    return max(times) if times else None


@dataclass
class Worktree:
    repo: Path
    path: Path
    head: str
    branch: str | None
    is_main: bool
    locked: bool
    dirty: bool = False
    merged_into: list[str] = field(default_factory=list)
    # merged by squash / rebase: not an ancestor of the ref, but its changes are in it (see _is_squash_merged)
    squash_merged_into: list[str] = field(default_factory=list)
    fully_pushed: bool = False
    last_edit: float | None = None  # only looked up for a dirty worktree
    db_names: frozenset[str] = frozenset()

    @property
    def is_merged(self) -> bool:
        return bool(self.merged_into or self.squash_merged_into)

    def assess(
        self, *, pushed: bool = False, dirty_older_than_days: float | None = None, now: float | None = None
    ) -> tuple[list[str], list[str]]:
        """(why this worktree may be removed, why it must stay). It is removable when the first list is non-empty
        and the second empty.

        A worktree needs a *reason* -- merged, or (with `pushed`) fully pushed -- and no *blocker*. A dirty
        worktree is only not-a-blocker with `dirty_older_than_days`, and then only when its last edit is that old;
        removing it throws the uncommitted changes away.
        """
        reasons: list[str] = []
        blockers: list[str] = []
        if self.is_main or self.branch in PROTECTED_BRANCHES:
            return reasons, ["main checkout or protected branch"]
        if self.locked:
            blockers.append("locked")
        if self.merged_into:
            reasons.append(f"merged into {', '.join(self.merged_into)}")
        elif self.squash_merged_into:
            reasons.append(f"squash-merged into {self.squash_merged_into[0]}")
        if pushed and self.fully_pushed:
            reasons.append("fully pushed")
        if not reasons:
            blockers.append("not merged into main/test/dev" + (", not fully pushed" if pushed else ""))
        if self.dirty:
            if dirty_older_than_days is None:
                blockers.append("dirty")
            else:
                age_days = ((now if now is not None else time.time()) - (self.last_edit or time.time())) / 86400
                if age_days >= dirty_older_than_days:
                    reasons.append(f"dirty, last edit {age_days:.0f} days ago")
                else:
                    blockers.append(f"dirty, last edit {age_days:.1f} days ago (< {dirty_older_than_days:g})")
        return reasons, blockers

    @property
    def removable(self) -> bool:
        reasons, blockers = self.assess()
        return bool(reasons) and not blockers


def collect_worktrees(repo: Path, remote: str) -> list[Worktree]:
    return list(iter_worktrees(repo, remote))


def iter_worktrees(repo: Path, remote: str) -> Iterator[Worktree]:
    """Yield every worktree of `repo` one at a time (each one's checks run when it is asked for, so a caller can
    act on a worktree while the rest are still unexamined), each annotated with which of
    `<remote>/main`, `<remote>/test`, `<remote>/dev` (falling back to local
    `main`/`test`/`dev` if no such remote refs exist) its HEAD is merged into -- by ancestry, or failing that
    by squash/rebase (`squash_merged_into`) -- whether all its commits are pushed to `remote`, when a dirty
    worktree was last edited, and which pgdevkit test DB name(s) it's expected to own."""
    entries = _parse_worktree_list(repo)
    if not entries:
        return

    candidate_refs = [f"{remote}/main", f"{remote}/test", f"{remote}/dev", "main", "test", "dev"]
    existing_refs = [r for r in candidate_refs if _ref_exists(repo, r)]

    for i, e in enumerate(entries):
        if e.get("bare"):
            continue
        path = Path(e["path"])
        head = e.get("head", "")
        branch = e.get("branch")
        # testdb.workspace_db_names() resolves the project name and current
        # branch itself from `path`'s own pyproject.toml/git checkout, so
        # this needs `path` to still exist -- fine here since a worktree
        # only gets removed (and its DB(s) dropped) later in this same
        # collect-then-remove flow, well after this runs.
        db_names = testdb.workspace_db_names(path) if path.exists() else frozenset()
        wt = Worktree(
            repo=repo,
            path=path,
            head=head,
            branch=branch,
            is_main=(i == 0),
            locked=bool(e.get("locked")),
            db_names=db_names,
        )
        if not wt.is_main and path.exists():
            wt.dirty = _is_dirty(path)
            if wt.dirty:
                wt.last_edit = _last_edit(path, head)
        if head:
            for ref in existing_refs:
                if _is_ancestor(repo, head, ref):
                    wt.merged_into.append(ref)
            skip_protected = wt.is_main or branch in PROTECTED_BRANCHES
            if not wt.merged_into and not skip_protected:
                wt.squash_merged_into = [r for r in existing_refs if _is_squash_merged(repo, head, r)][:1]
            if not skip_protected:
                wt.fully_pushed = _is_fully_pushed(repo, head, remote)
        yield wt


# --- `bdt cleanup worktrees` ---------------------------------------------


def remove_worktree(
    wt: Worktree, *, drop_dbs: bool, pg_host: str, pg_port: int, pg_user: str, force: bool = False
) -> tuple[subprocess.CompletedProcess, list[tuple[str, bool]]]:
    """Remove a worktree, retrying with --force if git blocks it solely
    because the worktree contains submodules. `force` removes it with --force right away, discarding
    uncommitted changes: only for a dirty worktree the caller was explicitly told to throw away.

    Git unconditionally refuses `worktree remove` on any worktree that has
    submodules ("fatal: working trees containing submodules cannot be moved
    or removed"), even when it's perfectly clean. Since callers only reach
    here for a worktree that's already been verified as clean (submodules
    included, see _is_dirty) and merged, forcing past that specific refusal
    is safe.

    Returns the git result plus a (db_name, dropped_ok) list for any
    associated Postgres test DBs dropped along with it.
    """
    result = _run_capture(
        ["git", "-C", str(wt.repo), "worktree", "remove", *(["--force"] if force else []), str(wt.path)]
    )
    if result.returncode != 0 and "submodules cannot be moved or removed" in result.stderr:
        result = _run_capture(["git", "-C", str(wt.repo), "worktree", "remove", "--force", str(wt.path)])
    db_results: list[tuple[str, bool]] = []
    if drop_dbs and result.returncode == 0:
        for db in sorted(wt.db_names):
            dr = testdb.drop_database(db, pg_host, pg_port, pg_user)
            db_results.append((db, dr.returncode == 0))
    return result, db_results


AGGRESSIVE_DIRTY_DAYS = 14.0


def clean_worktrees(
    root: Path,
    *,
    remote: str,
    keep_dbs: bool,
    yes: bool,
    pg_host: str,
    pg_port: int,
    pg_user: str,
    pushed: bool = False,
    dirty_older_than: float | None = None,
    aggressive: bool = False,
) -> None:
    """Find every worktree merged into `<remote>/main`/`<remote>/test`/`<remote>/dev`
    (or local main/test/dev) -- by ancestry or by squash/rebase -- across every repo found under `root`, and
    remove them (and, unless `keep_dbs`, their pgdevkit test DB(s)) -- but only when
    `yes` is set. Without it, this just prints what would be removed, same
    as `bdt issue delete` requiring an explicit `--yes` rather than an
    interactive prompt (bdt is also invoked by AI-agent callers).

    `pushed` also offers worktrees whose commits are all pushed to `remote`, merged or not.
    `dirty_older_than` (days) lifts the dirty blocker for a worktree whose last edit is that old: its
    uncommitted changes are discarded. `aggressive` = `pushed` plus a `dirty_older_than` of
    AGGRESSIVE_DIRTY_DAYS unless one is given. A worktree always needs a reason (merged, or pushed
    with `pushed`) -- a dirty, unmerged, unpushed one is never removed. Locked worktrees, the main checkout
    and protected branches are never removed."""
    if aggressive:
        pushed = True
        if dirty_older_than is None:
            dirty_older_than = AGGRESSIVE_DIRTY_DAYS
    root = root.resolve()
    repos = find_repos(root)
    if not repos:
        print(f"No git repositories found under {root}.")
        return

    scope = f"merged into {remote}/main, {remote}/test or {remote}/dev" + (", or fully pushed" if pushed else "")
    candidates: list[tuple[Worktree, list[str]]] = []
    skipped_notes: list[str] = []
    removed = 0
    db_host_ok: bool | None = None  # asked at most once, and only when a removal would actually drop a DB
    if yes:
        print(f"Removing worktrees ({scope}) as they are found:")

    for repo in sorted(repos):
        removed_in_repo = False
        for wt in iter_worktrees(repo, remote):
            if wt.is_main or wt.branch in PROTECTED_BRANCHES:
                continue
            reasons, blockers = wt.assess(pushed=pushed, dirty_older_than_days=dirty_older_than)
            if blockers or not reasons:
                if blockers:
                    skipped_notes.append(f"  skip {wt.path} ({', '.join(blockers)})")
                continue
            drops_dbs = not keep_dbs and bool(wt.db_names)
            note = f"(repo: {wt.repo}, branch: {wt.branch}; {'; '.join(reasons)}" + (
                f", dbs: {', '.join(sorted(wt.db_names))})" if drops_dbs else ")"
            )
            if not yes:
                candidates.append((wt, reasons))
                continue
            if drops_dbs:
                if db_host_ok is None:
                    db_host_ok = testdb.confirm_remote_host(pg_host, pg_port)
                if not db_host_ok:
                    print("Aborted: database host not confirmed.")
                    _prune_worktrees(repo if removed_in_repo else None)
                    return
            if wt.dirty:
                # a dirty worktree is removed with --force: look again right before, since it may have been
                # edited or switched to another branch since it was assessed (the DB-host prompt above can
                # wait indefinitely)
                now_entry = next((e for e in _parse_worktree_list(repo) if Path(e["path"]) == wt.path), None)
                if now_entry is None or now_entry.get("branch") != wt.branch or now_entry.get("head") != wt.head:
                    skipped_notes.append(f"  skip {wt.path} (changed meanwhile)")
                    continue
                wt.dirty = _is_dirty(wt.path)
                wt.last_edit = _last_edit(wt.path, wt.head) if wt.dirty else None
                reasons, blockers = wt.assess(pushed=pushed, dirty_older_than_days=dirty_older_than)
                if blockers or not reasons:
                    skipped_notes.append(f"  skip {wt.path} ({', '.join(blockers) or 'changed meanwhile'})")
                    continue
            result, db_results = remove_worktree(
                wt, drop_dbs=not keep_dbs, pg_host=pg_host, pg_port=pg_port, pg_user=pg_user, force=wt.dirty
            )
            if result.returncode == 0:
                removed += 1
                removed_in_repo = True
                print(f"removed {wt.path}  {note}", flush=True)
            else:
                print(f"FAILED to remove {wt.path}: {result.stderr.strip()}", flush=True)
            for db, ok in db_results:
                print(f"  {'dropped' if ok else 'FAILED to drop'} db {db}", flush=True)
        if removed_in_repo:
            _prune_worktrees(repo)

    if skipped_notes:
        print("\nNot offered for removal:" if yes else "Not offered for removal:")
        print("\n".join(skipped_notes))
        print()

    if yes:
        print(f"Removed {removed} worktree(s)." if removed else f"No worktrees are {scope}. Nothing to do.")
        return

    if not candidates:
        print(f"No worktrees are {scope}. Nothing to do.")
        return

    print(f"Removable worktrees ({scope}):")
    for wt, reasons in candidates:
        db_note = f", dbs: {', '.join(sorted(wt.db_names))}" if wt.db_names and not keep_dbs else ""
        print(f"  {wt.path}  (repo: {wt.repo}, branch: {wt.branch}; {'; '.join(reasons)}{db_note})")
    if any(wt.dirty for wt, _ in candidates):
        print("\nWARNING: some of these are dirty; removing them discards their uncommitted changes.")
    print("\nPass --yes to remove the above (each one is removed as soon as it is found).")


def _prune_worktrees(repo: Path | None) -> None:
    if repo is not None:
        _run_capture(["git", "-C", str(repo), "worktree", "prune"])


# --- `bdt cleanup orphaned-dbs` ------------------------------------------


@dataclass(frozen=True)
class OrphanedDb:
    name: str
    project: str
    caution: bool


def find_orphaned_dbs(root: Path) -> list[OrphanedDb]:
    """Sweep every pgdevkit-postgres repo found under `root` (and any
    `db_nested_projects` it configures) for databases with no matching live
    git worktree. The actual diffing is entirely pgdevkit's own
    `find_orphaned_dbs()` (one call per project root) -- this just fans it
    out across every repo under `root` and layers bdt's own caution-DB
    heuristic on top (see `testdb.py`'s module docstring)."""
    orphaned: list[OrphanedDb] = []
    for repo in sorted(find_repos(root)):
        orphaned.extend(OrphanedDb(name, project, caution) for name, project, caution in testdb.find_orphaned(repo))
    return orphaned


def clean_orphaned_dbs(
    root: Path, *, include_caution: bool, yes: bool, pg_host: str, pg_port: int, pg_user: str
) -> None:
    """Sweep for pgdevkit test DBs whose worktree no longer exists (e.g.
    removed by hand, or before this tool existed) across every repo found
    under `root`, and drop them -- but only when `yes` is set. DBs whose
    suffix looks like a bare branch name (main/test/dev/...) rather than a
    slugified feature branch are flagged as possibly-standing-reference and
    excluded unless `include_caution` is also set, since those might be
    intentional baseline DBs rather than orphaned leftovers.

    Unlike `clean_worktrees`, this has no notion of a `remote` to check
    "merged into" status against -- pgdevkit's orphan detection only cares
    whether a live git worktree exists for a branch at all, not whether
    that branch has been merged anywhere."""
    root = root.resolve()
    if not find_repos(root):
        print(f"No git repositories found under {root}.")
        return

    orphaned = find_orphaned_dbs(root)
    if not orphaned:
        print("No orphaned pgdevkit test DBs found.")
        return

    print("Orphaned pgdevkit test DBs (no matching live worktree):")
    for o in sorted(orphaned, key=lambda o: o.name):
        warn = (
            "  ⚠ possibly a standing reference DB, verify first (pass --include-caution to include it)"
            if o.caution
            else ""
        )
        print(f"  {o.name} ({o.project}){warn}")

    to_drop = [o for o in orphaned if include_caution or not o.caution]
    skipped = [o for o in orphaned if o not in to_drop]

    if not yes:
        hint = "\nPass --yes to drop the above"
        hint += "." if include_caution else " (excluding flagged ones; add --include-caution to include those too)."
        print(hint)
        return

    if to_drop and not testdb.confirm_remote_host(pg_host, pg_port):
        print("Aborted: database host not confirmed.")
        return

    for o in to_drop:
        result = testdb.drop_database(o.name, pg_host, pg_port, pg_user)
        print(f"{'dropped' if result.returncode == 0 else 'FAILED to drop'} db {o.name}")

    if skipped:
        print(
            f"\n{len(skipped)} flagged DB(s) not dropped (pass --include-caution to include them): {', '.join(o.name for o in skipped)}"
        )


# --- `bdt cleanup db` ------------------------------------------------------


def clean_current_db(repo: Path, *, confirm: bool, pg_host: str, pg_port: int, pg_user: str) -> None:
    """Drop the pgdevkit test DB(s) owned by `repo` -- meant to be run from
    inside a live worktree (default `repo` is `.`), unlike `clean_worktrees`
    this never touches the worktree itself, only its database(s).

    Requires an explicit human confirmation: either `confirm=True` (bdt's
    `--confirm` flag) or an interactive 'yes' typed at the prompt below. On
    top of that, dropping anything on a non-local `--pg-host` additionally
    requires `testdb.confirm_remote_host()`'s own interactive confirmation,
    which `confirm=True` does *not* bypass.
    """
    db_names = testdb.workspace_db_names(repo)
    if not db_names:
        print(f"No pgdevkit test DB(s) found for {repo}.")
        return

    print(f"Test DB(s) for {repo}:")
    for name in sorted(db_names):
        print(f"  {name}")

    if not confirm:
        try:
            answer = input("\nDrop the above database(s)? [y/N]: ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("Aborted.")
            return

    if not testdb.confirm_remote_host(pg_host, pg_port):
        print("Aborted: database host not confirmed.")
        return

    for name in sorted(db_names):
        result = testdb.drop_database(name, pg_host, pg_port, pg_user)
        print(f"{'dropped' if result.returncode == 0 else 'FAILED to drop'} db {name}")


# --- `bdt cleanup worktree` -------------------------------------------------


def clean_current_worktree(
    path: Path, *, confirm: bool, keep_db: bool, pg_host: str, pg_port: int, pg_user: str
) -> None:
    """Remove the single worktree at `path` (default: the current directory)
    plus, unless `keep_db`, its own pgdevkit test DB(s) -- meant to be run
    from inside that worktree, mirroring `clean_current_db`. Unlike
    `clean_worktrees`, this is an explicit, single-worktree teardown: it
    doesn't require "merged into main/test/dev" status, only that `path` isn't
    the main checkout, isn't on a protected branch, and is clean (submodules
    included -- see `_is_dirty`).

    Removal itself goes through `remove_worktree()`, so a worktree
    containing submodules is handled the same way as in `clean_worktrees`:
    git's blanket "working trees containing submodules cannot be moved or
    removed" refusal is retried once with `--force`, since this worktree
    has already been verified clean before that point.

    Requires an explicit human confirmation: either `confirm=True` (bdt's
    `--confirm` flag) or an interactive 'yes' typed at the prompt below. On
    top of that, dropping its DB(s) on a non-local `--pg-host` additionally
    requires `testdb.confirm_remote_host()`'s own interactive confirmation,
    which `confirm=True` does *not* bypass.
    """
    path = path.resolve()
    main_root = _main_repo_root(path)
    if main_root is None:
        sys.exit(f"{path} is not inside a git worktree.")

    entries = _parse_worktree_list(main_root)
    if not entries:
        sys.exit(f"Could not list worktrees for {main_root}.")
    if Path(entries[0]["path"]).resolve() == path:
        sys.exit(f"Refusing to remove the main checkout at {path}.")

    entry = next((e for e in entries if Path(e["path"]).resolve() == path), None)
    if entry is None:
        sys.exit(f"{path} is not a registered worktree of {main_root}.")

    branch = entry.get("branch")
    if branch in PROTECTED_BRANCHES:
        sys.exit(f"Refusing to remove {path}: branch '{branch}' is protected.")
    if entry.get("locked"):
        sys.exit(f"Refusing to remove {path}: it is locked.")
    if _is_dirty(path):
        sys.exit(f"Refusing to remove {path}: it has uncommitted changes (submodules included).")

    db_names = frozenset() if keep_db else testdb.workspace_db_names(path)
    wt = Worktree(
        repo=main_root,
        path=path,
        head=entry.get("head", ""),
        branch=branch,
        is_main=False,
        locked=False,
        db_names=db_names,
    )

    print(f"Worktree: {wt.path} (repo: {wt.repo}, branch: {wt.branch})")
    if db_names:
        print(f"Test DB(s): {', '.join(sorted(db_names))}")

    if not confirm:
        suffix = " and its database(s)" if db_names else ""
        try:
            answer = input(f"\nRemove the above worktree{suffix}? [y/N]: ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("Aborted.")
            return

    if db_names and not testdb.confirm_remote_host(pg_host, pg_port):
        print("Aborted: database host not confirmed.")
        return

    result, db_results = remove_worktree(wt, drop_dbs=bool(db_names), pg_host=pg_host, pg_port=pg_port, pg_user=pg_user)
    if result.returncode != 0:
        sys.exit(f"FAILED to remove {wt.path}: {result.stderr.strip()}")
    print(f"removed {wt.path}")
    for db, ok in db_results:
        print(f"  {'dropped' if ok else 'FAILED to drop'} db {db}")
    _run_capture(["git", "-C", str(main_root), "worktree", "prune"])
