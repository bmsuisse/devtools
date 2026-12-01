import subprocess

import pytest

from bmsdna.devtools.worktree import (
    OrphanedDb,
    clean_current_db,
    clean_current_worktree,
    clean_orphaned_dbs,
    clean_worktrees,
    collect_worktrees,
    create,
    find_orphaned_dbs,
    find_repos,
)


def _git(args, cwd, check=True):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=check)


def init_repo(path, pyproject: str | None = None):
    path.mkdir(parents=True, exist_ok=True)
    _git(["init", "-q", "-b", "main"], cwd=path)
    _git(["config", "user.email", "test@example.com"], cwd=path)
    _git(["config", "user.name", "Test"], cwd=path)
    if pyproject is not None:
        (path / "pyproject.toml").write_text(pyproject)
    (path / "README.md").write_text("init")
    _git(["add", "."], cwd=path)
    _git(["commit", "-q", "-m", "init"], cwd=path)
    return path


def add_worktree(repo, name, base="main"):
    path = repo / ".worktrees" / name
    _git(["worktree", "add", str(path), "-b", name, base], cwd=repo)
    return path


def add_submodule(repo, sub_repo, sub_path="vendor/sub"):
    """Add `sub_repo` as a submodule of `repo` at `sub_path`, committed on
    whatever branch is currently checked out in `repo`."""
    _git(["-c", "protocol.file.allow=always", "submodule", "add", str(sub_repo), sub_path], cwd=repo)
    _git(["commit", "-q", "-m", "add submodule"], cwd=repo)


# --- create (`bdt worktree`) -------------------------------------------------


def test_create_creates_gitignore_when_absent(tmp_path, capsys) -> None:
    repo = init_repo(tmp_path / "repo")

    create("my-feature", base="main", submodules=False, root=repo)

    assert (repo / ".gitignore").read_text() == ".worktrees/\n.claude/worktrees/\n"
    for entry in (".worktrees/", ".claude/worktrees/"):
        assert _git(["check-ignore", "-q", entry], cwd=repo, check=False).returncode == 0
    out = capsys.readouterr().out
    assert f"Updated {repo / '.gitignore'}" in out
    assert "please commit it" in out


@pytest.mark.parametrize(
    "existing, missing",
    [(".worktrees/", ".claude/worktrees/"), (".claude/worktrees/", ".worktrees/")],
)
@pytest.mark.parametrize("ending", ["", "\n"])
def test_create_appends_only_missing_gitignore_entry(tmp_path, existing, missing, ending) -> None:
    repo = init_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text(existing + ending)

    create("my-feature", base="main", submodules=False, root=repo)

    assert (repo / ".gitignore").read_text() == f"{existing}\n{missing}\n"


def test_create_gitignore_is_idempotent(tmp_path, capsys) -> None:
    repo = init_repo(tmp_path / "repo")
    create("first-feature", base="main", submodules=False, root=repo)
    gitignore = repo / ".gitignore"
    content = gitignore.read_bytes()
    modified = gitignore.stat().st_mtime_ns
    capsys.readouterr()

    create("second-feature", base="main", submodules=False, root=repo)

    assert gitignore.read_bytes() == content
    assert gitignore.stat().st_mtime_ns == modified
    assert "Updated" not in capsys.readouterr().out


@pytest.mark.parametrize("patterns", ["/.worktrees/\n/.claude/worktrees/\n", ".worktrees\n.claude/\n"])
def test_create_does_not_duplicate_equivalent_gitignore_patterns(tmp_path, capsys, patterns) -> None:
    repo = init_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text(patterns)

    create("my-feature", base="main", submodules=False, root=repo)

    assert (repo / ".gitignore").read_text() == patterns
    assert "Updated" not in capsys.readouterr().out


def test_create_hints_plain_bdt_pull_when_base_is_not_main_or_master(tmp_path, capsys) -> None:
    repo = init_repo(tmp_path / "repo")
    _git(["branch", "dev"], cwd=repo)

    create("my-feature", base="dev", submodules=False, root=repo)

    out = capsys.readouterr().out
    assert "Hint: run `bdt pull`" in out
    assert "--no-default" not in out


def test_create_hints_no_default_flag_when_base_is_main(tmp_path, capsys) -> None:
    repo = init_repo(tmp_path / "repo")

    create("my-feature", base="main", submodules=False, root=repo)

    out = capsys.readouterr().out
    assert "Hint: run `bdt pull --no-default`" in out


def test_create_hints_no_default_flag_when_base_is_master(tmp_path, capsys) -> None:
    repo = init_repo(tmp_path / "repo")
    _git(["branch", "-m", "main", "master"], cwd=repo)

    create("my-feature", base="master", submodules=False, root=repo)

    out = capsys.readouterr().out
    assert "Hint: run `bdt pull --no-default`" in out


def test_create_hints_no_default_flag_when_origin_confirms_base_is_the_real_default(tmp_path, capsys) -> None:
    """With an `origin` remote configured (as any real clone would have), the hint
    checks the remote's *actual* default branch rather than just assuming main/master
    IS it -- this exercises that live-checked path, not just the base-name fallback."""
    repo = init_repo(tmp_path / "repo")
    _git(["remote", "add", "origin", str(repo)], cwd=repo)

    create("my-feature", base="main", submodules=False, root=repo)

    out = capsys.readouterr().out
    assert "Hint: run `bdt pull --no-default`" in out


def test_create_does_not_hint_no_default_when_base_is_main_but_remotes_real_default_differs(tmp_path, capsys) -> None:
    """Regression test: a repo whose base branch is (still) literally called
    `main`/`master` but whose configured DEFAULT branch on the remote is something
    else (e.g. `develop`) must NOT get the --no-default hint -- that flag would skip
    pulling the actual default branch, which is exactly the one this worktree didn't
    already come from."""
    repo = init_repo(tmp_path / "repo")
    _git(["checkout", "-q", "-b", "develop"], cwd=repo)
    _git(["remote", "add", "origin", str(repo)], cwd=repo)

    create("my-feature", base="main", submodules=False, root=repo)

    out = capsys.readouterr().out
    assert "Hint: run `bdt pull`" in out
    assert "--no-default" not in out


# --- create: starts from a fetched origin/<base> -------------------------


def _clone_with_dev(tmp_path):
    """A clone whose `origin` has a `dev` branch; returns (origin, clone)."""
    origin = init_repo(tmp_path / "origin")
    _git(["branch", "dev"], cwd=origin)
    clone = tmp_path / "clone"
    _git(["clone", "-q", str(origin), str(clone)], cwd=tmp_path)
    _git(["config", "user.email", "test@example.com"], cwd=clone)
    _git(["config", "user.name", "Test"], cwd=clone)
    _git(["branch", "dev", "origin/dev"], cwd=clone)
    return origin, clone


def _commit(repo, branch, filename):
    _git(["checkout", "-q", branch], cwd=repo)
    (repo / filename).write_text(filename)
    _git(["add", "."], cwd=repo)
    _git(["commit", "-q", "-m", filename], cwd=repo)
    _git(["checkout", "-q", "main"], cwd=repo)


def test_create_branches_from_fetched_origin_when_local_base_is_behind(tmp_path, capsys) -> None:
    origin, clone = _clone_with_dev(tmp_path)
    _commit(origin, "dev", "new-on-origin.txt")

    path = create("my-feature", base="dev", submodules=False, root=clone)

    assert (path / "new-on-origin.txt").exists()
    assert "1 commit(s) behind origin/dev" in capsys.readouterr().out
    # not tracking origin/dev: a plain `git push` must not target the base branch
    assert _git(["config", "--get", "branch.my-feature.remote"], cwd=clone, check=False).stdout.strip() == ""


def test_create_keeps_local_base_when_it_is_ahead_of_origin(tmp_path) -> None:
    _, clone = _clone_with_dev(tmp_path)
    _commit(clone, "dev", "local-only.txt")

    path = create("my-feature", base="dev", submodules=False, root=clone)

    assert (path / "local-only.txt").exists()


def test_create_warns_and_keeps_local_base_when_diverged(tmp_path, capsys) -> None:
    origin, clone = _clone_with_dev(tmp_path)
    _commit(origin, "dev", "on-origin.txt")
    _commit(clone, "dev", "local-only.txt")

    path = create("my-feature", base="dev", submodules=False, root=clone)

    assert (path / "local-only.txt").exists()
    assert not (path / "on-origin.txt").exists()
    assert "diverged" in capsys.readouterr().err


def test_create_uses_local_base_without_an_origin_remote(tmp_path, capsys) -> None:
    repo = init_repo(tmp_path / "repo")
    _git(["branch", "dev"], cwd=repo)

    path = create("my-feature", base="dev", submodules=False, root=repo)

    assert path.exists()
    assert "warning" not in capsys.readouterr().err


# --- find_repos -----------------------------------------------------------


def test_find_repos_discovers_nested_repos_but_not_their_worktrees(tmp_path) -> None:
    repo_a = init_repo(tmp_path / "a")
    repo_b = init_repo(tmp_path / "nested" / "b")
    add_worktree(repo_a, "feature-x")

    repos = find_repos(tmp_path)

    assert set(repos) == {repo_a, repo_b}


def test_find_repos_skips_vendor_and_dot_directories(tmp_path) -> None:
    init_repo(tmp_path / "a")
    (tmp_path / "node_modules" / "some-pkg").mkdir(parents=True)
    init_repo(tmp_path / "node_modules" / "some-pkg" / "vendored-repo")
    (tmp_path / ".cache" / "whatever").mkdir(parents=True)
    init_repo(tmp_path / ".cache" / "whatever" / "another-repo")

    repos = find_repos(tmp_path)

    assert repos == [tmp_path / "a"]


# --- collect_worktrees / removability --------------------------------------


def test_collect_worktrees_flags_unmodified_worktree_as_merged_and_removable(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    add_worktree(repo, "merged-feature")

    worktrees = collect_worktrees(repo, remote="origin")
    feature = next(w for w in worktrees if w.branch == "merged-feature")

    assert feature.merged_into == ["main"]
    assert feature.removable is True


def test_collect_worktrees_flags_worktree_with_unmerged_commit_as_not_removable(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "wip-feature")
    (path / "new.txt").write_text("wip")
    _git(["add", "."], cwd=path)
    _git(["commit", "-q", "-m", "wip"], cwd=path)

    worktrees = collect_worktrees(repo, remote="origin")
    feature = next(w for w in worktrees if w.branch == "wip-feature")

    assert feature.merged_into == []
    assert feature.removable is False


def test_collect_worktrees_flags_dirty_worktree_as_not_removable(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "dirty-feature")
    (path / "uncommitted.txt").write_text("oops")

    worktrees = collect_worktrees(repo, remote="origin")
    feature = next(w for w in worktrees if w.branch == "dirty-feature")

    assert feature.dirty is True
    assert feature.removable is False


def test_collect_worktrees_never_offers_main_worktree_or_protected_branches(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    add_worktree(repo, "test", base="main")

    worktrees = collect_worktrees(repo, remote="origin")

    assert not any(w.removable for w in worktrees if w.is_main or w.branch == "test")


def test_collect_worktrees_flags_branch_merged_into_dev_but_not_main_as_removable(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    _git(["branch", "dev"], cwd=repo)
    path = add_worktree(repo, "landed-in-dev", base="dev")
    (path / "feature.txt").write_text("feature")
    _git(["add", "."], cwd=path)
    _git(["commit", "-q", "-m", "feature"], cwd=path)
    # "PR merged into dev": fast-forward dev to the feature commit, main stays behind.
    _git(["branch", "-f", "dev", "landed-in-dev"], cwd=repo)

    worktrees = collect_worktrees(repo, remote="origin")
    feature = next(w for w in worktrees if w.branch == "landed-in-dev")

    assert feature.merged_into == ["dev"]
    assert feature.removable is True


def test_collect_worktrees_keeps_branch_not_yet_in_dev_even_if_dev_exists(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    _git(["branch", "dev"], cwd=repo)
    path = add_worktree(repo, "wip-feature", base="dev")
    (path / "wip.txt").write_text("wip")
    _git(["add", "."], cwd=path)
    _git(["commit", "-q", "-m", "wip"], cwd=path)

    worktrees = collect_worktrees(repo, remote="origin")
    feature = next(w for w in worktrees if w.branch == "wip-feature")

    assert feature.merged_into == []
    assert feature.removable is False


def test_collect_worktrees_never_offers_dev_branch_worktree(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    _git(["branch", "dev"], cwd=repo)
    path = repo / ".worktrees" / "dev"
    _git(["worktree", "add", str(path), "dev"], cwd=repo)

    worktrees = collect_worktrees(repo, remote="origin")

    assert not any(w.removable for w in worktrees if w.branch == "dev")


def test_collect_worktrees_computes_db_names_when_pgdevkit_configured(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")
    add_worktree(repo, "my-feature")

    worktrees = collect_worktrees(repo, remote="origin")
    feature = next(w for w in worktrees if w.branch == "my-feature")

    assert feature.db_names == frozenset({"ccmt_my_feature"})


def test_collect_worktrees_no_db_names_when_no_pgdevkit_config(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    add_worktree(repo, "my-feature")

    worktrees = collect_worktrees(repo, remote="origin")
    feature = next(w for w in worktrees if w.branch == "my-feature")

    assert feature.db_names == frozenset()


# --- clean_worktrees --------------------------------------------------------


def test_clean_worktrees_without_yes_only_previews(tmp_path, capsys) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "merged-feature")

    clean_worktrees(
        tmp_path, remote="origin", keep_dbs=False, yes=False, pg_host="localhost", pg_port=54322, pg_user="tester"
    )

    out = capsys.readouterr().out
    assert str(path) in out
    assert "Pass --yes to remove" in out
    assert path.exists()


def test_clean_worktrees_with_yes_removes_merged_worktree_and_drops_its_db(tmp_path, monkeypatch, capsys) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")
    path = add_worktree(repo, "merged-feature")

    dropped: list[str] = []
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database",
        lambda name, pg_host, pg_port, pg_user: (dropped.append(name), subprocess.CompletedProcess([], 0))[1],
    )

    clean_worktrees(
        tmp_path, remote="origin", keep_dbs=False, yes=True, pg_host="localhost", pg_port=54322, pg_user="tester"
    )

    out = capsys.readouterr().out
    assert not path.exists()
    assert dropped == ["ccmt_merged_feature"]
    assert "dropped db ccmt_merged_feature" in out


def test_clean_worktrees_keep_dbs_skips_db_drop(tmp_path, monkeypatch) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")
    add_worktree(repo, "merged-feature")

    dropped: list[str] = []
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database",
        lambda name, pg_host, pg_port, pg_user: (dropped.append(name), subprocess.CompletedProcess([], 0))[1],
    )

    clean_worktrees(
        tmp_path, remote="origin", keep_dbs=True, yes=True, pg_host="localhost", pg_port=54322, pg_user="tester"
    )

    assert dropped == []


def test_clean_worktrees_leaves_unmerged_worktree_alone(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "wip-feature")
    (path / "new.txt").write_text("wip")
    _git(["add", "."], cwd=path)
    _git(["commit", "-q", "-m", "wip"], cwd=path)

    clean_worktrees(
        tmp_path, remote="origin", keep_dbs=False, yes=True, pg_host="localhost", pg_port=54322, pg_user="tester"
    )

    assert path.exists()


# --- squash merges, --pushed, --dirty-older-than, --aggressive ---------------


def _commit_in(path, name, content="x", message="wip"):
    (path / name).write_text(content)
    _git(["add", "."], cwd=path)
    _git(["commit", "-q", "-m", message], cwd=path)


def _squash_merge(repo, branch):
    _git(["merge", "--squash", branch], cwd=repo)
    _git(["commit", "-q", "-m", f"squash {branch}"], cwd=repo)


def _age(path, days):
    import os
    import time

    old = time.time() - days * 86400
    for f in path.rglob("*"):
        if ".git" not in f.relative_to(path).parts:
            os.utime(f, (old, old))
    return old


def _clean(tmp_path, **kw):
    clean_worktrees(
        tmp_path,
        remote="origin",
        keep_dbs=True,
        yes=kw.pop("yes", True),
        pg_host="localhost",
        pg_port=54322,
        pg_user="tester",
        **kw,
    )


def test_collect_worktrees_detects_a_squash_merged_branch(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "squashed")
    _commit_in(path, "a.txt", "1", "first")
    _commit_in(path, "b.txt", "2", "second")
    _squash_merge(repo, "squashed")

    feature = next(w for w in collect_worktrees(repo, remote="origin") if w.branch == "squashed")

    assert feature.merged_into == []  # not an ancestor
    assert feature.squash_merged_into == ["main"]
    assert feature.removable is True


def test_collect_worktrees_detects_squash_merge_after_main_touched_the_same_file(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "squashed")
    _commit_in(path, "README.md", "init\nfeature line\n", "feature")
    _squash_merge(repo, "squashed")
    _commit_in(repo, "README.md", "init\nfeature line\nlater\n", "later change on main")

    feature = next(w for w in collect_worktrees(repo, remote="origin") if w.branch == "squashed")

    assert feature.squash_merged_into == ["main"]


def test_collect_worktrees_detects_squash_merge_when_later_commits_conflict_with_it(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "squashed")
    _commit_in(path, "README.md", "feature", "feature")
    _squash_merge(repo, "squashed")
    _commit_in(repo, "README.md", "rewritten later", "later change on main")  # merge-tree now conflicts

    feature = next(w for w in collect_worktrees(repo, remote="origin") if w.branch == "squashed")

    assert feature.squash_merged_into == ["main"]


def test_collect_worktrees_does_not_call_a_partly_squashed_branch_merged(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "partial")
    _commit_in(path, "a.txt", "1", "first")
    _squash_merge(repo, "partial")
    _commit_in(path, "b.txt", "2", "after the squash")  # not in main

    feature = next(w for w in collect_worktrees(repo, remote="origin") if w.branch == "partial")

    assert feature.squash_merged_into == []
    assert feature.removable is False


def test_clean_worktrees_removes_squash_merged_worktree(tmp_path, capsys) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "squashed")
    _commit_in(path, "a.txt")
    _squash_merge(repo, "squashed")

    _clean(tmp_path)

    assert not path.exists()
    assert "squash-merged into main" in capsys.readouterr().out


def _repo_with_origin(tmp_path):
    repo = init_repo(tmp_path / "work" / "repo")
    bare = tmp_path / "origin.git"
    _git(["init", "-q", "--bare", str(bare)], cwd=tmp_path)
    _git(["remote", "add", "origin", str(bare)], cwd=repo)
    _git(["push", "-q", "origin", "main"], cwd=repo)
    return repo


def test_pushed_worktree_is_kept_by_default_and_removed_with_pushed(tmp_path) -> None:
    repo = _repo_with_origin(tmp_path)
    path = add_worktree(repo, "pushed-feature")
    _commit_in(path, "a.txt")
    _git(["push", "-q", "origin", "pushed-feature"], cwd=path)

    _clean(tmp_path / "work")
    assert path.exists()

    _clean(tmp_path / "work", pushed=True)
    assert not path.exists()


def test_pushed_keeps_worktree_with_an_unpushed_commit(tmp_path) -> None:
    repo = _repo_with_origin(tmp_path)
    path = add_worktree(repo, "ahead")
    _commit_in(path, "a.txt")
    _git(["push", "-q", "origin", "ahead"], cwd=path)
    _commit_in(path, "b.txt", "2", "unpushed")

    _clean(tmp_path / "work", pushed=True)

    assert path.exists()


def test_pushed_without_any_remote_removes_nothing_unmerged(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "local-only")
    _commit_in(path, "a.txt")

    _clean(tmp_path, pushed=True)

    assert path.exists()


def test_dirty_worktree_is_kept_without_dirty_older_than(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "merged-dirty")
    (path / "scratch.txt").write_text("x")
    _age(path, 100)

    _clean(tmp_path)

    assert path.exists()


def test_dirty_older_than_removes_a_stale_dirty_merged_worktree_but_not_a_fresh_one(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2000-01-01T00:00:00")  # an old HEAD commit is not recent activity
    repo = init_repo(tmp_path / "repo")
    stale = add_worktree(repo, "stale")
    (stale / "scratch.txt").write_text("x")
    (stale / "README.md").write_text("edited")
    fresh = add_worktree(repo, "fresh")
    (fresh / "scratch.txt").write_text("x")
    _age(stale, 30)
    _age(fresh, 1)

    _clean(tmp_path, dirty_older_than=7)

    assert not stale.exists()
    assert fresh.exists()


def test_dirty_older_than_never_removes_a_dirty_worktree_with_unmerged_unpushed_commits(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "wip")
    _commit_in(path, "a.txt")
    (path / "scratch.txt").write_text("x")
    _age(path, 100)

    _clean(tmp_path, dirty_older_than=1, pushed=True)

    assert path.exists()


def test_dirty_older_than_does_not_remove_a_locked_worktree(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "locked-dirty")
    (path / "scratch.txt").write_text("x")
    _age(path, 100)
    _git(["worktree", "lock", str(path)], cwd=repo)

    _clean(tmp_path, dirty_older_than=1)

    assert path.exists()


def test_aggressive_means_pushed_plus_a_default_dirty_age(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2000-01-01T00:00:00")
    repo = _repo_with_origin(tmp_path)
    path = add_worktree(repo, "pushed-and-dirty")
    _commit_in(path, "a.txt")
    _git(["push", "-q", "origin", "pushed-and-dirty"], cwd=path)
    (path / "scratch.txt").write_text("x")
    _age(path, 3)

    _clean(tmp_path / "work", aggressive=True)
    assert path.exists()  # edited 3 days ago, aggressive waits 14

    _age(path, 20)
    _clean(tmp_path / "work", aggressive=True)
    assert not path.exists()


def test_clean_worktrees_without_yes_warns_about_dirty_removals(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2000-01-01T00:00:00")
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "merged-dirty")
    (path / "scratch.txt").write_text("x")
    _age(path, 100)

    _clean(tmp_path, yes=False, dirty_older_than=7)

    out = capsys.readouterr().out
    assert "discards their uncommitted changes" in out
    assert path.exists()


def test_a_recently_deleted_file_makes_a_dirty_worktree_fresh(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2000-01-01T00:00:00")
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "deleted-today")
    _age(path, 100)
    (path / "README.md").unlink()  # nothing left to date, but the directory's mtime moved just now

    _clean(tmp_path, dirty_older_than=7)

    assert path.exists()


def test_an_edit_inside_a_dirty_submodule_makes_the_worktree_fresh(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2000-01-01T00:00:00")
    sub_repo = init_repo(tmp_path / "sub")
    repo = init_repo(tmp_path / "repo")
    add_submodule(repo, sub_repo)
    path = add_worktree(repo, "with-sub")
    _git(["-c", "protocol.file.allow=always", "submodule", "update", "--init"], cwd=path)
    _age(path, 100)
    (path / "vendor" / "sub" / "README.md").write_text("edited today")  # the submodule dir's own mtime stays old
    import os
    import time

    old = time.time() - 100 * 86400
    os.utime(path / "vendor" / "sub", (old, old))

    _clean(tmp_path, dirty_older_than=7)

    assert path.exists()


def test_a_reverted_squash_merge_is_not_called_merged(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "reverted")
    _commit_in(path, "a.txt")
    _squash_merge(repo, "reverted")
    _git(["revert", "--no-edit", "HEAD"], cwd=repo)

    feature = next(w for w in collect_worktrees(repo, remote="origin") if w.branch == "reverted")

    assert feature.squash_merged_into == []


def test_a_reverted_squash_followed_by_conflicting_edits_is_not_called_merged(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "reverted")
    (path / "a.txt").write_text("a")
    (path / "README.md").write_text("feature")
    _git(["add", "."], cwd=path)
    _git(["commit", "-q", "-m", "feature"], cwd=path)
    _squash_merge(repo, "reverted")
    _git(["revert", "--no-edit", "HEAD"], cwd=repo)
    _commit_in(repo, "README.md", "rewritten differently", "conflicting edit")  # a.txt is gone from main

    feature = next(w for w in collect_worktrees(repo, remote="origin") if w.branch == "reverted")

    assert feature.squash_merged_into == []


def test_a_recent_rename_makes_a_dirty_worktree_fresh(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2000-01-01T00:00:00")
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "renamed-today")
    _age(path, 100)
    _git(["mv", "README.md", "RENAMED.md"], cwd=path)  # keeps the old mtime
    import os
    import time

    old = time.time() - 100 * 86400
    os.utime(path / "RENAMED.md", (old, old))  # the file itself looks old; the directory it left does not

    _clean(tmp_path, dirty_older_than=7)

    assert path.exists()


def test_a_worktree_switched_to_another_branch_during_the_db_prompt_is_kept(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2000-01-01T00:00:00")
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")
    path = add_worktree(repo, "switched")
    (path / "scratch.txt").write_text("x")
    _age(path, 100)

    def confirm_after_switching(host, port):
        _git(["checkout", "-q", "-b", "other"], cwd=path)
        return True

    monkeypatch.setattr("bmsdna.devtools.worktree.testdb.confirm_remote_host", confirm_after_switching)
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database", lambda *a, **k: subprocess.CompletedProcess([], 0)
    )

    clean_worktrees(
        tmp_path,
        remote="origin",
        keep_dbs=False,
        yes=True,
        pg_host="localhost",
        pg_port=54322,
        pg_user="tester",
        dirty_older_than=7,
    )

    assert path.exists()


def test_a_dirty_worktree_edited_while_the_db_prompt_waited_is_kept(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2000-01-01T00:00:00")
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")
    path = add_worktree(repo, "edited-meanwhile")
    (path / "scratch.txt").write_text("x")
    _age(path, 100)

    def confirm_after_editing(host, port):
        (path / "scratch.txt").write_text("edited while the prompt was open")
        return True

    monkeypatch.setattr("bmsdna.devtools.worktree.testdb.confirm_remote_host", confirm_after_editing)
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database",
        lambda *a, **k: subprocess.CompletedProcess([], 0),
    )

    clean_worktrees(
        tmp_path,
        remote="origin",
        keep_dbs=False,
        yes=True,
        pg_host="localhost",
        pg_port=54322,
        pg_user="tester",
        dirty_older_than=7,
    )

    assert path.exists()
    assert (path / "scratch.txt").read_text() == "edited while the prompt was open"


def test_clean_worktrees_with_yes_removes_each_worktree_before_examining_the_next(tmp_path, monkeypatch) -> None:
    from bmsdna.devtools import worktree as wt_mod

    repo = init_repo(tmp_path / "repo")
    add_worktree(repo, "one")
    add_worktree(repo, "two")
    events: list[str] = []
    real_iter, real_remove = wt_mod.iter_worktrees, wt_mod.remove_worktree

    def spying_iter(*args, **kwargs):
        for wt in real_iter(*args, **kwargs):
            events.append(f"examined {wt.branch}")
            yield wt

    def spying_remove(wt, **kwargs):
        events.append(f"removed {wt.branch}")
        return real_remove(wt, **kwargs)

    monkeypatch.setattr(wt_mod, "iter_worktrees", spying_iter)
    monkeypatch.setattr(wt_mod, "remove_worktree", spying_remove)

    _clean(tmp_path)

    assert events == ["examined main", "examined one", "removed one", "examined two", "removed two"]


def test_clean_worktrees_reports_nothing_to_do_when_no_repos(tmp_path, capsys) -> None:
    clean_worktrees(
        tmp_path, remote="origin", keep_dbs=False, yes=True, pg_host="localhost", pg_port=54322, pg_user="tester"
    )

    assert "No git repositories found" in capsys.readouterr().out


# --- find_orphaned_dbs / clean_orphaned_dbs --------------------------------
#
# testdb.find_orphaned() (which these delegate to) is exercised directly and
# more thoroughly in test_testdb.py, including the pgdevkit-per-project-root
# fan-out; these tests only cover find_repos-driven discovery across
# multiple repos and the preview/drop/--include-caution CLI-flow behavior on
# top of it, via a monkeypatched testdb.find_orphaned.


def _fake_find_orphaned(by_repo: dict) -> object:
    """Monkeypatch bmsdna.devtools.worktree.testdb.find_orphaned to return
    `by_repo[repo]` (a list of (name, project, caution) tuples) for each
    repo, [] for any repo not in by_repo."""
    return lambda repo: by_repo.get(repo, [])


def test_find_orphaned_dbs_fans_out_across_every_discovered_repo(tmp_path, monkeypatch) -> None:
    repo_a = init_repo(tmp_path / "a", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")
    repo_b = init_repo(tmp_path / "b", pyproject="[tool.pgdevkit]\nname = 'mdm'\n")

    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.find_orphaned",
        _fake_find_orphaned(
            {
                repo_a: [("ccmt_old_removed_feature", "ccmt", False)],
                repo_b: [("mdm_dev", "mdm", True)],
            }
        ),
    )

    orphaned = find_orphaned_dbs(tmp_path)

    assert sorted(orphaned, key=lambda o: o.name) == [
        OrphanedDb("ccmt_old_removed_feature", "ccmt", False),
        OrphanedDb("mdm_dev", "mdm", True),
    ]


def test_clean_orphaned_dbs_without_yes_only_previews_and_excludes_caution_by_default(
    tmp_path, monkeypatch, capsys
) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")

    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.find_orphaned",
        _fake_find_orphaned({repo: [("ccmt_old_removed_feature", "ccmt", False), ("ccmt_dev", "ccmt", True)]}),
    )
    dropped: list[str] = []
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database",
        lambda name, pg_host, pg_port, pg_user: (dropped.append(name), subprocess.CompletedProcess([], 0))[1],
    )

    clean_orphaned_dbs(tmp_path, include_caution=False, yes=False, pg_host="localhost", pg_port=54322, pg_user="tester")

    out = capsys.readouterr().out
    assert "ccmt_old_removed_feature" in out
    assert "ccmt_dev" in out
    assert "possibly a standing reference DB" in out
    assert "Pass --yes to drop" in out
    assert dropped == []


def test_clean_orphaned_dbs_with_yes_drops_only_non_caution_by_default(tmp_path, monkeypatch) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")

    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.find_orphaned",
        _fake_find_orphaned({repo: [("ccmt_old_removed_feature", "ccmt", False), ("ccmt_dev", "ccmt", True)]}),
    )
    dropped: list[str] = []
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database",
        lambda name, pg_host, pg_port, pg_user: (dropped.append(name), subprocess.CompletedProcess([], 0))[1],
    )

    clean_orphaned_dbs(tmp_path, include_caution=False, yes=True, pg_host="localhost", pg_port=54322, pg_user="tester")

    assert dropped == ["ccmt_old_removed_feature"]


def test_clean_orphaned_dbs_with_yes_and_include_caution_drops_everything(tmp_path, monkeypatch) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")

    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.find_orphaned",
        _fake_find_orphaned({repo: [("ccmt_old_removed_feature", "ccmt", False), ("ccmt_dev", "ccmt", True)]}),
    )
    dropped: list[str] = []
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database",
        lambda name, pg_host, pg_port, pg_user: (dropped.append(name), subprocess.CompletedProcess([], 0))[1],
    )

    clean_orphaned_dbs(tmp_path, include_caution=True, yes=True, pg_host="localhost", pg_port=54322, pg_user="tester")

    assert sorted(dropped) == ["ccmt_dev", "ccmt_old_removed_feature"]


def test_clean_orphaned_dbs_reports_none_found(tmp_path, monkeypatch, capsys) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")
    monkeypatch.setattr("bmsdna.devtools.worktree.testdb.find_orphaned", _fake_find_orphaned({repo: []}))

    clean_orphaned_dbs(tmp_path, include_caution=False, yes=True, pg_host="localhost", pg_port=54322, pg_user="tester")

    assert "No orphaned pgdevkit test DBs found" in capsys.readouterr().out


def test_clean_orphaned_dbs_reports_no_repos_found_distinctly_from_no_orphans(tmp_path, capsys) -> None:
    """A typo'd/empty root (no repos at all) must be reported distinctly from
    a scan that ran but found nothing -- otherwise a mistaken --root value
    silently looks identical to a clean sweep."""
    clean_orphaned_dbs(tmp_path, include_caution=False, yes=True, pg_host="localhost", pg_port=54322, pg_user="tester")

    out = capsys.readouterr().out
    assert "No git repositories found" in out
    assert "No orphaned pgdevkit test DBs found" not in out


# --- non-local --pg-host safety net -----------------------------------------
#
# --yes alone must never be enough to drop anything on a non-local Postgres
# host -- testdb.confirm_remote_host() (exercised directly in
# test_testdb.py) additionally requires an interactive 'yes', which these
# tests simulate/deny via a monkeypatched builtins.input.


def test_clean_worktrees_with_yes_still_requires_interactive_confirmation_for_remote_host(
    tmp_path, monkeypatch
) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")
    path = add_worktree(repo, "merged-feature")

    monkeypatch.setattr("builtins.input", lambda *_: "no")
    dropped: list[str] = []
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database",
        lambda name, pg_host, pg_port, pg_user: (dropped.append(name), subprocess.CompletedProcess([], 0))[1],
    )

    clean_worktrees(
        tmp_path, remote="origin", keep_dbs=False, yes=True, pg_host="db.example.com", pg_port=5432, pg_user="tester"
    )

    assert dropped == []
    assert path.exists()  # the worktree removal itself is gated behind the same abort


def test_clean_worktrees_with_yes_proceeds_for_remote_host_once_confirmed(tmp_path, monkeypatch) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")
    add_worktree(repo, "merged-feature")

    monkeypatch.setattr("builtins.input", lambda *_: "yes")
    dropped: list[str] = []
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database",
        lambda name, pg_host, pg_port, pg_user: (dropped.append(name), subprocess.CompletedProcess([], 0))[1],
    )

    clean_worktrees(
        tmp_path, remote="origin", keep_dbs=False, yes=True, pg_host="db.example.com", pg_port=5432, pg_user="tester"
    )

    assert dropped == ["ccmt_merged_feature"]


def test_clean_orphaned_dbs_with_yes_still_requires_interactive_confirmation_for_remote_host(
    tmp_path, monkeypatch
) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")

    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.find_orphaned",
        _fake_find_orphaned({repo: [("ccmt_old_removed_feature", "ccmt", False)]}),
    )
    monkeypatch.setattr("builtins.input", lambda *_: "no")
    dropped: list[str] = []
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database",
        lambda name, pg_host, pg_port, pg_user: (dropped.append(name), subprocess.CompletedProcess([], 0))[1],
    )

    clean_orphaned_dbs(
        tmp_path, include_caution=False, yes=True, pg_host="db.example.com", pg_port=5432, pg_user="tester"
    )

    assert dropped == []


# --- clean_current_db (`bdt cleanup db`) ------------------------------------


def test_clean_current_db_previews_and_requires_interactive_yes_when_no_confirm_flag(
    tmp_path, monkeypatch, capsys
) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")

    monkeypatch.setattr("builtins.input", lambda *_: "no")
    dropped: list[str] = []
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database",
        lambda name, pg_host, pg_port, pg_user: (dropped.append(name), subprocess.CompletedProcess([], 0))[1],
    )

    clean_current_db(repo, confirm=False, pg_host="localhost", pg_port=54322, pg_user="tester")

    out = capsys.readouterr().out
    assert "ccmt_main" in out
    assert dropped == []


def test_clean_current_db_drops_when_interactively_confirmed(tmp_path, monkeypatch) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")

    monkeypatch.setattr("builtins.input", lambda *_: "yes")
    dropped: list[str] = []
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database",
        lambda name, pg_host, pg_port, pg_user: (dropped.append(name), subprocess.CompletedProcess([], 0))[1],
    )

    clean_current_db(repo, confirm=False, pg_host="localhost", pg_port=54322, pg_user="tester")

    assert dropped == ["ccmt_main"]


def test_clean_current_db_with_confirm_flag_skips_interactive_prompt(tmp_path, monkeypatch) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")

    monkeypatch.setattr(
        "builtins.input", lambda *_: (_ for _ in ()).throw(AssertionError("should not prompt with --confirm"))
    )
    dropped: list[str] = []
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database",
        lambda name, pg_host, pg_port, pg_user: (dropped.append(name), subprocess.CompletedProcess([], 0))[1],
    )

    clean_current_db(repo, confirm=True, pg_host="localhost", pg_port=54322, pg_user="tester")

    assert dropped == ["ccmt_main"]


def test_clean_current_db_confirm_flag_does_not_bypass_remote_host_check(tmp_path, monkeypatch) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")

    monkeypatch.setattr("builtins.input", lambda *_: "no")
    dropped: list[str] = []
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database",
        lambda name, pg_host, pg_port, pg_user: (dropped.append(name), subprocess.CompletedProcess([], 0))[1],
    )

    clean_current_db(repo, confirm=True, pg_host="db.example.com", pg_port=5432, pg_user="tester")

    assert dropped == []


def test_clean_current_db_reports_nothing_to_do_when_no_pgdevkit_config(tmp_path, capsys) -> None:
    repo = init_repo(tmp_path / "repo")

    clean_current_db(repo, confirm=True, pg_host="localhost", pg_port=54322, pg_user="tester")

    assert "No pgdevkit test DB(s) found" in capsys.readouterr().out


# --- clean_current_worktree (`bdt cleanup worktree`) ------------------------


def test_clean_current_worktree_previews_and_requires_interactive_yes(tmp_path, monkeypatch, capsys) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")
    path = add_worktree(repo, "my-feature")

    monkeypatch.setattr("builtins.input", lambda *_: "no")

    clean_current_worktree(path, confirm=False, keep_db=False, pg_host="localhost", pg_port=54322, pg_user="tester")

    out = capsys.readouterr().out
    assert str(path) in out
    assert "ccmt_my_feature" in out
    assert path.exists()


def test_clean_current_worktree_removes_worktree_and_drops_db_when_confirmed(tmp_path, monkeypatch) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")
    path = add_worktree(repo, "my-feature")

    monkeypatch.setattr("builtins.input", lambda *_: "yes")
    dropped: list[str] = []
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database",
        lambda name, pg_host, pg_port, pg_user: (dropped.append(name), subprocess.CompletedProcess([], 0))[1],
    )

    clean_current_worktree(path, confirm=False, keep_db=False, pg_host="localhost", pg_port=54322, pg_user="tester")

    assert not path.exists()
    assert dropped == ["ccmt_my_feature"]


def test_clean_current_worktree_with_confirm_flag_skips_interactive_prompt(tmp_path, monkeypatch) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")
    path = add_worktree(repo, "my-feature")

    monkeypatch.setattr(
        "builtins.input", lambda *_: (_ for _ in ()).throw(AssertionError("should not prompt with --confirm"))
    )
    dropped: list[str] = []
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database",
        lambda name, pg_host, pg_port, pg_user: (dropped.append(name), subprocess.CompletedProcess([], 0))[1],
    )

    clean_current_worktree(path, confirm=True, keep_db=False, pg_host="localhost", pg_port=54322, pg_user="tester")

    assert not path.exists()
    assert dropped == ["ccmt_my_feature"]


def test_clean_current_worktree_keep_db_skips_db_drop(tmp_path, monkeypatch) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")
    path = add_worktree(repo, "my-feature")

    dropped: list[str] = []
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database",
        lambda name, pg_host, pg_port, pg_user: (dropped.append(name), subprocess.CompletedProcess([], 0))[1],
    )

    clean_current_worktree(path, confirm=True, keep_db=True, pg_host="localhost", pg_port=54322, pg_user="tester")

    assert not path.exists()
    assert dropped == []


def test_clean_current_worktree_confirm_flag_does_not_bypass_remote_host_check(tmp_path, monkeypatch) -> None:
    repo = init_repo(tmp_path / "repo", pyproject="[tool.pgdevkit]\nname = 'ccmt'\n")
    path = add_worktree(repo, "my-feature")

    monkeypatch.setattr("builtins.input", lambda *_: "no")
    dropped: list[str] = []
    monkeypatch.setattr(
        "bmsdna.devtools.worktree.testdb.drop_database",
        lambda name, pg_host, pg_port, pg_user: (dropped.append(name), subprocess.CompletedProcess([], 0))[1],
    )

    clean_current_worktree(path, confirm=True, keep_db=False, pg_host="db.example.com", pg_port=5432, pg_user="tester")

    assert dropped == []
    assert path.exists()  # aborted before the worktree removal itself, same as clean_worktrees


def test_clean_current_worktree_refuses_the_main_checkout(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")

    with pytest.raises(SystemExit, match="main checkout"):
        clean_current_worktree(repo, confirm=True, keep_db=True, pg_host="localhost", pg_port=54322, pg_user="tester")

    assert repo.exists()


def test_clean_current_worktree_refuses_a_protected_branch(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "test", base="main")

    with pytest.raises(SystemExit, match="protected"):
        clean_current_worktree(path, confirm=True, keep_db=True, pg_host="localhost", pg_port=54322, pg_user="tester")

    assert path.exists()


def test_clean_current_worktree_refuses_a_dirty_worktree(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "my-feature")
    (path / "uncommitted.txt").write_text("oops")

    with pytest.raises(SystemExit, match="uncommitted changes"):
        clean_current_worktree(path, confirm=True, keep_db=True, pg_host="localhost", pg_port=54322, pg_user="tester")

    assert path.exists()


def test_clean_current_worktree_refuses_a_locked_worktree(tmp_path) -> None:
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "my-feature")
    _git(["worktree", "lock", str(path)], cwd=repo)

    with pytest.raises(SystemExit, match="locked"):
        clean_current_worktree(path, confirm=True, keep_db=True, pg_host="localhost", pg_port=54322, pg_user="tester")

    assert path.exists()


def test_clean_current_worktree_works_from_any_of_its_own_worktrees_as_cwd_equivalent(tmp_path) -> None:
    """`clean_current_worktree` resolves the main repo via --git-common-dir
    rather than assuming `path` itself doubles as a place to run git
    commands from -- this exercises that resolution directly against a
    linked worktree path (not the main checkout)."""
    repo = init_repo(tmp_path / "repo")
    path = add_worktree(repo, "my-feature")

    clean_current_worktree(path, confirm=True, keep_db=True, pg_host="localhost", pg_port=54322, pg_user="tester")

    assert not path.exists()
    # git's own bookkeeping (main repo) must still be intact and usable
    result = _git(["worktree", "list"], cwd=repo)
    assert str(path) not in result.stdout


def test_clean_current_worktree_removes_a_worktree_containing_a_submodule(tmp_path, monkeypatch) -> None:
    """Git unconditionally refuses `worktree remove` on any worktree with
    submodules ("fatal: working trees containing submodules cannot be moved
    or removed"), clean or not -- this exercises the same --force retry
    `clean_worktrees` relies on (both go through `remove_worktree`)."""
    sub_repo = init_repo(tmp_path / "sub")
    repo = init_repo(tmp_path / "repo")
    add_submodule(repo, sub_repo)
    path = add_worktree(repo, "feature-with-submodule")
    _git(["-c", "protocol.file.allow=always", "submodule", "update", "--init"], cwd=path)

    clean_current_worktree(path, confirm=True, keep_db=True, pg_host="localhost", pg_port=54322, pg_user="tester")

    assert not path.exists()


def test_create_does_not_follow_gitignore_symlink(tmp_path, capsys) -> None:
    repo = init_repo(tmp_path / "repo")
    target = tmp_path / "shared-ignore"
    target.write_text("*.log\n")
    (repo / ".gitignore").symlink_to(target)

    create("my-feature", base="main", submodules=False, root=repo)

    assert target.read_text() == "*.log\n"
    assert "symlink" in capsys.readouterr().err
