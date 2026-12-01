import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from bmsdna.devtools import cleanup_scan
from bmsdna.devtools.cli import app

runner = CliRunner()


def _git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


def _fill(directory: Path, mb: int = 2) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "blob").write_bytes(b"0" * mb * 2**20)


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    # don't ask the real uv/brew/podman where their caches are
    monkeypatch.setattr(cleanup_scan, "_dir_of", lambda tool, *args, fallback: fallback)
    monkeypatch.setattr(cleanup_scan, "_podman_content", lambda: "podman not reachable")
    return h


def test_scan_caches_lists_rust_and_dotnet_caches_biggest_first(home) -> None:
    _fill(home / ".nuget/packages", 3)
    _fill(home / ".cargo/registry", 2)
    _fill(home / ".rustup/toolchains/stable", 1)

    rows = cleanup_scan.scan_caches(home, min_mb=1)

    assert [r.id for r in rows] == ["nuget", "cargo", "rustup"]
    assert rows[0].clean == "dotnet nuget locals all --clear"
    assert rows[2].risk.startswith("medium")


def test_scan_caches_hides_rows_below_min_mb(home) -> None:
    _fill(home / ".nuget/packages", 1)
    assert cleanup_scan.scan_caches(home, min_mb=50) == []


def test_scan_caches_sccache_clean_command_names_the_real_path(home) -> None:
    _fill(home / ".cache/sccache", 2)

    (row,) = cleanup_scan.scan_caches(home, min_mb=1)

    assert row.id == "sccache"
    assert row.clean == f"sccache --stop-server; rm -rf {shlex.quote(str(home / '.cache/sccache'))}"


def test_scan_caches_lists_each_app_cache_as_its_own_row(home) -> None:
    _fill(home / "Library/Caches/SomeApp", 2)
    _fill(home / "Library/Caches/pip", 2)

    rows = cleanup_scan.scan_caches(home, min_mb=1)

    assert {r.id for r in rows} == {"appcache:SomeApp", "pip"}


def test_stale_envs_only_counts_target_and_bin_obj_next_to_their_manifest(tmp_path) -> None:
    _fill(tmp_path / "rust/target")
    (tmp_path / "rust/Cargo.toml").touch()
    _fill(tmp_path / "dotnet/bin")
    _fill(tmp_path / "dotnet/obj")
    (tmp_path / "dotnet/App.csproj").touch()
    _fill(tmp_path / "plain/target")
    _fill(tmp_path / "plain/bin")
    _fill(tmp_path / "web/node_modules")

    found = cleanup_scan.find_stale_envs(tmp_path, days=0, min_mb=1)

    assert {e.path.relative_to(tmp_path).as_posix() for e in found} == {
        "rust/target",
        "dotnet/bin",
        "dotnet/obj",
        "web/node_modules",
    }


def test_stale_envs_ignores_recently_touched_dirs(tmp_path) -> None:
    _fill(tmp_path / "web/node_modules")
    assert cleanup_scan.find_stale_envs(tmp_path, days=30, min_mb=1) == []


@pytest.fixture
def repo_with_worktrees(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(cleanup_scan, "active_cwds", list)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q", "-b", "main"], repo)
    _git(["config", "user.email", "t@example.com"], repo)
    _git(["config", "user.name", "Test"], repo)
    (repo / "README.md").write_text("init")
    _git(["add", "."], repo)
    _git(["commit", "-q", "-m", "init"], repo)
    return repo


def _add_worktree(repo: Path, name: str) -> Path:
    path = repo / ".worktrees" / name
    _git(["worktree", "add", "-q", str(path), "-b", name, "main"], repo)
    return path


def test_inspect_worktrees_flags_dirty_unpushed_and_recent(repo_with_worktrees) -> None:
    wt = _add_worktree(repo_with_worktrees, "feature")
    (wt / "new.txt").write_text("wip")

    (row,) = cleanup_scan.inspect_worktrees(repo_with_worktrees, idle_hours=24)

    assert row.branch == "feature"
    assert row.dirty
    assert row.unpushed == 1  # no remote at all: the init commit is on no remote branch
    assert row.verdict.startswith("review: dirty, 1 unpushed")


def test_inspect_worktrees_is_safe_when_clean_pushed_and_idle(repo_with_worktrees, tmp_path) -> None:
    origin = tmp_path / "origin.git"
    _git(["init", "-q", "--bare", str(origin)], tmp_path)
    _git(["remote", "add", "origin", str(origin)], repo_with_worktrees)
    _git(["push", "-q", "origin", "main"], repo_with_worktrees)
    _add_worktree(repo_with_worktrees, "feature")

    (row,) = cleanup_scan.inspect_worktrees(repo_with_worktrees, idle_hours=0)

    assert row.verdict == "safe"


def test_inspect_worktrees_flags_a_process_inside(repo_with_worktrees, monkeypatch) -> None:
    wt = _add_worktree(repo_with_worktrees, "feature")
    monkeypatch.setattr(cleanup_scan, "active_cwds", lambda: [str(wt / "sub")])

    (row,) = cleanup_scan.inspect_worktrees(repo_with_worktrees, idle_hours=0)

    assert row.active
    assert "active process" in row.verdict


def test_inspect_worktrees_reports_a_missing_dir_as_prunable(repo_with_worktrees) -> None:
    wt = _add_worktree(repo_with_worktrees, "feature")
    shutil.rmtree(wt)

    (row,) = cleanup_scan.inspect_worktrees(repo_with_worktrees, idle_hours=0)

    assert row.verdict.startswith("prunable")


def test_cli_stale_envs_json(tmp_path) -> None:
    _fill(tmp_path / "web/node_modules")

    result = runner.invoke(app, ["cleanup", "stale-envs", str(tmp_path), "--days", "0", "--min-mb", "1", "--json"])

    assert result.exit_code == 0, result.output
    (entry,) = json.loads(result.output)
    assert entry["path"].endswith("web/node_modules")


def test_cli_caches_json_has_free_space_and_rows(home, monkeypatch) -> None:
    _fill(home / ".nuget/packages", 2)
    monkeypatch.setattr(Path, "home", lambda: home)

    result = runner.invoke(app, ["cleanup", "caches", "--min-mb", "1", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert [r["id"] for r in payload["rows"]] == ["nuget"]
    assert payload["free_gb"] > 0


def test_cli_inspect_prints_one_line_per_worktree(repo_with_worktrees) -> None:
    _add_worktree(repo_with_worktrees, "feature")

    result = runner.invoke(app, ["cleanup", "inspect", str(repo_with_worktrees)])

    assert result.exit_code == 0, result.output
    assert "1 worktrees under" in result.output
    assert "repo:feature" in result.output


def test_stale_envs_counts_a_touched_top_level_entry_as_recent_use(tmp_path) -> None:
    _fill(tmp_path / "web/node_modules/pkg")
    old = time.time() - 90 * 86400
    env = tmp_path / "web/node_modules"
    os.utime(env, (old, old))  # the dir itself looks old ...
    assert cleanup_scan.find_stale_envs(tmp_path, days=30, min_mb=1) == []  # ... but pkg/ was just written
    os.utime(env / "pkg", (old, old))
    assert [e.path for e in cleanup_scan.find_stale_envs(tmp_path, days=30, min_mb=1)] == [env]


def test_cache_clean_commands_quote_paths_with_shell_metacharacters(home) -> None:
    evil = home / "Library/Caches/x'; touch pwned; #"
    _fill(evil, 2)

    (row,) = cleanup_scan.scan_caches(home, min_mb=1)

    assert row.clean == f"rm -rf {shlex.quote(str(evil))}"
    assert shlex.split(row.clean) == ["rm", "-rf", str(evil)]


def test_inspect_worktrees_needs_review_when_a_git_probe_fails(repo_with_worktrees, monkeypatch) -> None:
    _add_worktree(repo_with_worktrees, "feature")
    real = cleanup_scan._git_out
    monkeypatch.setattr(cleanup_scan, "_git_out", lambda path, *args: None if args[0] == "log" else real(path, *args))

    (row,) = cleanup_scan.inspect_worktrees(repo_with_worktrees, idle_hours=0)

    assert row.verdict.startswith("review: git check failed")


def test_inspect_worktrees_never_reads_unknown_processes_as_safe(repo_with_worktrees, monkeypatch) -> None:
    _add_worktree(repo_with_worktrees, "feature")
    monkeypatch.setattr(cleanup_scan, "active_cwds", lambda: None)

    (row,) = cleanup_scan.inspect_worktrees(repo_with_worktrees, idle_hours=0)

    assert not row.active
    assert "cannot tell if a process is inside" in row.verdict


def test_active_cwds_is_unknown_when_lsof_lists_nothing(monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/lsof")
    monkeypatch.setattr(cleanup_scan, "_run_out", lambda cmd, timeout=30: "")
    monkeypatch.setattr(Path, "is_dir", lambda self: False)  # no /proc fallback either

    assert cleanup_scan.active_cwds() is None


# --- bdt cleanup caches --clean ------------------------------------------------


def _age(path: Path, days: float) -> None:
    old = time.time() - days * 86400
    os.utime(path, (old, old))


def _rows(home: Path) -> list[cleanup_scan.CacheRow]:
    return cleanup_scan.scan_caches(home, min_mb=1)


def test_clean_defaults_to_low_risk_rows_and_skips_what_needs_a_human(home) -> None:
    _fill(home / ".cargo/registry/cache", 2)
    _fill(home / ".rustup/toolchains/stable", 2)

    plans = {p.row.id: p for p in cleanup_scan.plan_clean(_rows(home), only=None, older_than_days=None)}

    assert set(plans) == {"cargo"}  # rustup is medium: not picked without --only
    assert plans["cargo"].steps == [
        cleanup_scan.Remove(home / ".cargo/registry/cache"),
        cleanup_scan.Remove(home / ".cargo/git/checkouts"),
    ]
    (rustup,) = cleanup_scan.plan_clean(_rows(home), only=["rustup"], older_than_days=None)
    assert rustup.steps == []
    assert "rustup toolchain uninstall" in rustup.skipped


def test_clean_dry_run_deletes_nothing(home) -> None:
    _fill(home / ".gradle/caches", 2)
    (plan,) = cleanup_scan.plan_clean(_rows(home), only=None, older_than_days=None)

    result = cleanup_scan.run_clean(plan, home, execute=False)

    assert result.status == "dry-run"
    assert (home / ".gradle/caches/blob").exists()


def test_clean_removes_the_cache_and_reports_the_size_after(home) -> None:
    _fill(home / ".gradle/caches", 2)
    (plan,) = cleanup_scan.plan_clean(_rows(home), only=None, older_than_days=None)

    result = cleanup_scan.run_clean(plan, home, execute=True)

    assert result.status == "cleaned"
    assert not (home / ".gradle/caches").exists()
    assert result.size_mb_before >= 1 and result.size_mb_after == 0


def test_clean_never_deletes_outside_home(home, tmp_path) -> None:
    outside = tmp_path / "outside"
    _fill(outside)
    row = cleanup_scan.CacheRow("gradle", "x", outside, "", "low")

    result = cleanup_scan.run_clean(cleanup_scan.CleanPlan(row, [cleanup_scan.Remove(outside)]), home, execute=True)

    assert result.status == "failed"
    assert (outside / "blob").exists()


def test_clean_without_the_cli_deletes_the_files_directly(home, monkeypatch) -> None:
    _fill(home / ".npm/_cacache", 2)
    _fill(home / ".bun/install/cache/ms@2.1.3@@@1", 2)
    monkeypatch.setenv("PATH", "")  # neither npm nor bun is installed

    results = {
        r.id: r
        for r in (
            cleanup_scan.run_clean(p, home, execute=True) for p in cleanup_scan.plan_clean(_rows(home), None, None)
        )
    }

    assert {r.status for r in results.values()} == {"cleaned"}
    assert "npm not installed" in results["npm"].detail
    assert not (home / ".npm/_cacache").exists()
    assert not (home / ".bun/install/cache").exists()


def test_clean_skips_a_missing_cli_that_has_no_file_fallback(home, monkeypatch) -> None:
    _fill(home / ".local/share/pnpm/store", 2)
    monkeypatch.setenv("PATH", "")

    (plan,) = cleanup_scan.plan_clean(_rows(home), only=None, older_than_days=None)
    result = cleanup_scan.run_clean(plan, home, execute=True)

    assert result.status == "skipped"
    assert "pnpm not installed" in result.detail
    assert (home / ".local/share/pnpm/store/blob").exists()


def test_older_than_skips_caches_that_cannot_be_cut_by_age(home) -> None:
    _fill(home / ".npm", 2)
    _fill(home / ".nuget/packages", 2)

    plans = cleanup_scan.plan_clean(_rows(home), only=None, older_than_days=30)

    assert {p.row.id for p in plans} == {"npm", "nuget"}
    assert all(p.steps == [] and "no safe age-based clean" in p.skipped for p in plans)


def _age_tree(path: Path, days: float) -> None:
    """Age a file or directory tree, like an entry that was extracted long ago."""
    for dp, dirs, files in os.walk(path, topdown=False):
        for name in files + dirs:
            _age(Path(dp, name), days)
    _age(path, days)


def test_bun_age_prunes_old_packages_manifests_and_their_dangling_links(home, monkeypatch) -> None:
    monkeypatch.setenv("PATH", "")  # file dates only: works without bun installed
    cache = home / ".bun/install/cache"
    for pkg in ["old@1.0.0@@@1", "new@1.0.0@@@1", "@sc/old@2.0.0@@@1", "@sc/new@2.0.0@@@1"]:
        _fill(cache / pkg, 1)
    for link, target in [("old/1.0.0@@@1", "old@1.0.0@@@1"), ("new/1.0.0@@@1", "new@1.0.0@@@1")]:
        (cache / link).parent.mkdir(parents=True, exist_ok=True)
        (cache / link).symlink_to(cache / target)
    (cache / "aaaa.npm").write_text("{}")
    (cache / "bbbb.npm").write_text("{}")
    _age(cache / "aaaa.npm", 40)
    _age_tree(cache / "old@1.0.0@@@1", 40)
    _age_tree(cache / "@sc/old@2.0.0@@@1", 40)
    (plan,) = cleanup_scan.plan_clean(_rows(home), only=None, older_than_days=30)

    result = cleanup_scan.run_clean(plan, home, execute=True)

    assert result.status == "cleaned"
    assert not (cache / "old@1.0.0@@@1").exists() and not (cache / "@sc/old@2.0.0@@@1").exists()
    assert not (cache / "old").exists()  # its only symlink dangled
    assert not (cache / "aaaa.npm").exists()
    assert (cache / "new@1.0.0@@@1/blob").exists() and (cache / "@sc/new@2.0.0@@@1/blob").exists()
    assert (cache / "new/1.0.0@@@1").resolve() == (cache / "new@1.0.0@@@1").resolve()
    assert (cache / "bbbb.npm").exists()


def test_uv_age_prunes_old_archives_and_index_files_but_leaves_other_buckets(home, monkeypatch) -> None:
    monkeypatch.setenv("PATH", "")  # file dates only: works without uv installed
    cache = home / ".cache/uv"
    _fill(cache / "archive-v0/old", 1)
    _fill(cache / "archive-v0/new", 1)
    _age_tree(cache / "archive-v0/old", 40)
    _fill(cache / "simple-v27/pypi", 1)
    _age(cache / "simple-v27/pypi/blob", 40)
    _fill(cache / "wheels-v7/pypi/pkg", 1)
    _age_tree(cache / "wheels-v7", 90)
    _fill(cache / "sdists-v10/pypi/pkg", 1)
    _age_tree(cache / "sdists-v10", 90)
    (plan,) = cleanup_scan.plan_clean(_rows(home), only=None, older_than_days=30)

    result = cleanup_scan.run_clean(plan, home, execute=True)

    assert result.status == "cleaned" and "uv not installed" in result.detail
    assert not (cache / "archive-v0/old").exists()
    assert (cache / "archive-v0/new/blob").exists()
    assert not (cache / "simple-v27/pypi/blob").exists()
    assert (cache / "wheels-v7/pypi/pkg/blob").exists()  # lock files / source trees are never cut by date
    assert (cache / "sdists-v10/pypi/pkg/blob").exists()


def test_older_than_uses_the_tools_own_age_option(home) -> None:
    _fill(home / "Library/Caches/Homebrew", 2)
    _fill(home / "Library/Containers/com.docker.docker", 2)

    plans = {
        p.row.id: p.steps for p in cleanup_scan.plan_clean(_rows(home), only=["homebrew", "docker"], older_than_days=7)
    }

    assert plans["homebrew"] == [cleanup_scan.Run(("brew", "cleanup", "--prune=7"))]
    assert plans["docker"] == [cleanup_scan.Run(("docker", "system", "prune", "-a", "-f", "--filter", "until=168h"))]


def test_older_than_prunes_by_file_date_and_leaves_recent_files(home) -> None:
    cache = home / ".cache/pip"
    _fill(cache / "old", 1)
    _fill(cache / "new", 1)
    _fill(cache / "mixed/old", 1)
    _fill(cache / "mixed/new", 1)
    for p in [cache / "old/blob", cache / "mixed/old/blob"]:
        _age(p, 40)
    (plan,) = cleanup_scan.plan_clean(_rows(home), only=None, older_than_days=30)

    result = cleanup_scan.run_clean(plan, home, execute=True)

    assert result.status == "cleaned"
    assert not (cache / "old").exists()  # emptied directories go too
    assert not (cache / "mixed/old").exists()
    assert (cache / "new/blob").exists() and (cache / "mixed/new/blob").exists()


def test_older_than_removes_whole_derived_data_entries_by_their_newest_file(home) -> None:
    derived = home / "Library/Developer/Xcode/DerivedData"
    _fill(derived / "OldApp-abc/Build", 1)
    _fill(derived / "BusyApp-def/Build", 1)
    _fill(derived / "BusyApp-def/Index", 1)
    for p in [
        derived / "OldApp-abc/Build/blob",
        derived / "OldApp-abc/Build",
        derived / "OldApp-abc",
        derived / "BusyApp-def/Build/blob",
        derived / "BusyApp-def/Build",
    ]:
        _age(p, 40)
    (plan,) = cleanup_scan.plan_clean(_rows(home), only=None, older_than_days=30)

    cleanup_scan.run_clean(plan, home, execute=True)

    assert not (derived / "OldApp-abc").exists()
    assert (derived / "BusyApp-def/Build/blob").exists()  # a sibling file is recent, so the entry stays whole


def test_cli_caches_clean_is_a_dry_run_without_yes(home, monkeypatch) -> None:
    _fill(home / ".gradle/caches", 2)
    monkeypatch.setattr(Path, "home", lambda: home)

    result = runner.invoke(app, ["cleanup", "caches", "--min-mb", "1", "--clean", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["dry_run"] is True
    assert [(r["id"], r["status"]) for r in payload["results"]] == [("gradle", "dry-run")]
    assert (home / ".gradle/caches/blob").exists()


def test_cli_caches_clean_yes_with_fewer_days_alias(home, monkeypatch) -> None:
    _fill(home / ".cache/pip", 2)
    _age(home / ".cache/pip/blob", 40)
    monkeypatch.setattr(Path, "home", lambda: home)

    result = runner.invoke(app, ["cleanup", "caches", "--min-mb", "1", "--clean", "--fewer-days", "30", "--yes"])

    assert result.exit_code == 0, result.output
    assert "cleaned" in result.output
    assert not (home / ".cache/pip/blob").exists()


def test_cli_caches_age_and_selection_options_need_clean(home, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: home)

    for args in (["--older-than-days", "7"], ["--only", "uv"], ["--yes"]):
        result = runner.invoke(app, ["cleanup", "caches", *args])
        assert result.exit_code != 0, args


def test_cli_caches_clean_rejects_an_unknown_only_id(home, monkeypatch) -> None:
    _fill(home / ".gradle/caches", 2)
    monkeypatch.setattr(Path, "home", lambda: home)

    result = runner.invoke(app, ["cleanup", "caches", "--min-mb", "1", "--clean", "--only", "nope"])

    assert result.exit_code != 0


def test_uv_and_bun_cleaners_are_pinned_to_the_listed_cache_dir(home) -> None:
    _fill(home / ".cache/uv", 2)
    _fill(home / ".bun/install/cache", 2)

    steps = {p.row.id: p.steps for p in cleanup_scan.plan_clean(_rows(home), None, None)}

    (uv_step,) = steps["uv"]
    assert isinstance(uv_step, cleanup_scan.Run)
    assert uv_step.argv == ("uv", "--cache-dir", str(home / ".cache/uv"), "cache", "clean")
    (bun_step,) = steps["bun"]
    assert isinstance(bun_step, cleanup_scan.Run)
    assert bun_step.env == (("BUN_INSTALL_CACHE_DIR", str(home / ".bun/install/cache")),)


def test_a_busy_uv_cache_is_skipped_not_failed_and_the_file_part_still_runs(home, monkeypatch) -> None:
    cache = home / ".cache/uv"
    _fill(cache / "archive-v0/old", 1)
    _age_tree(cache / "archive-v0/old", 40)
    monkeypatch.setattr(cleanup_scan.shutil, "which", lambda tool: f"/usr/bin/{tool}")

    def locked(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(cleanup_scan.subprocess, "run", locked)
    (plan,) = cleanup_scan.plan_clean(_rows(home), only=None, older_than_days=30)

    result = cleanup_scan.run_clean(plan, home, execute=True)

    assert result.status == "cleaned"
    assert "in use by another uv process" in result.detail
    assert not (cache / "archive-v0/old").exists()


def test_a_busy_uv_cache_on_a_full_clean_is_skipped(home, monkeypatch) -> None:
    _fill(home / ".cache/uv", 2)
    monkeypatch.setattr(cleanup_scan.shutil, "which", lambda tool: f"/usr/bin/{tool}")

    def locked(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(cleanup_scan.subprocess, "run", locked)
    (plan,) = cleanup_scan.plan_clean(_rows(home), only=None, older_than_days=None)

    result = cleanup_scan.run_clean(plan, home, execute=True)

    assert result.status == "skipped"
    assert (home / ".cache/uv/blob").exists()
