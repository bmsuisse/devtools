"""`bdt deps fix`: bumps stay in the major, undo on collateral jumps, scratch worktree + PR flow. No uv/bun/cargo/OSV:
a fake runner rewrites the lockfiles the way the tools would and a fake scanner reads them."""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from bmsdna.devtools.cli import app
from bmsdna.devtools.deps import cli as deps_cli
from bmsdna.devtools.deps import fix as fix_mod
from bmsdna.devtools.deps.advisories import Finding, GroupInfo, ScanResult, Status
from bmsdna.devtools.deps.lockfiles import LockedPackage, find_lockfiles
from bmsdna.devtools.deps.versions import Ecosystem

UV_LOCK = """\
version = 1

[[package]]
name = "app"
version = "0"
source = { virtual = "." }
dependencies = [{ name = "urllib3" }, { name = "certifi" }, { name = "other" }]

[[package]]
name = "certifi"
version = "2026.7.22"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "other"
version = "1.4.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "urllib3"
version = "2.7.0"
source = { registry = "https://pypi.org/simple" }
"""

CARGO_LOCK = """\
version = 4

[[package]]
name = "app"
version = "0.1.0"
dependencies = ["rand", "tokio"]

[[package]]
name = "rand"
version = "0.8.5"
source = "registry+https://github.com/rust-lang/crates.io-index"

[[package]]
name = "tokio"
version = "1.40.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
"""

BUN_LOCK = """\
{
  "lockfileVersion": 1,
  "workspaces": { "": { "name": "app", "dependencies": { "ws": "^8.0.0" } } },
  "packages": {
    "ws": ["ws@8.21.3", "", {}, "sha512-x"],
    "other": ["other@1.2.0", "", {}, "sha512-y"],
  },
}
"""

ECOSYSTEM: dict[str, Ecosystem] = {"uv.lock": "PyPI", "Cargo.lock": "crates.io", "bun.lock": "npm"}


def set_version(text: str, name: str, new: str) -> str:
    if '"packages"' in text:  # bun.lock
        return re.sub(rf'"{re.escape(name)}@[^"]+"', f'"{name}@{new}"', text)
    return re.sub(rf'(name = "{re.escape(name)}"\nversion = ")[^"]+(")', rf"\g<1>{new}\g<2>", text)


class Vuln:
    def __init__(self, name: str, bad: str, fixed: str, status: Status = "bump", lock: str = "uv.lock") -> None:
        self.name, self.bad, self.fixed, self.status, self.lock = name, bad, fixed, status, lock


def make_scanner(vulns: list[Vuln]) -> fix_mod.Scanner:
    def scan(root: Path) -> ScanResult:
        result = ScanResult()
        for lock in find_lockfiles([root]):
            locked = fix_mod.snapshot(lock)
            result.scanned += sum(len(v) for v in locked.values())
            for v in vulns:
                if lock.name == v.lock and v.bad in locked.get(v.name, set()):
                    pkg = LockedPackage(ECOSYSTEM[lock.name], v.name, v.bad, True, lock)
                    group = GroupInfo([f"GHSA-{v.name}"], [], "HIGH", False, v.fixed, "summary")
                    result.findings.append(Finding(pkg, v.status, "reason", [group], v.fixed))
        return result

    return scan


class FakeTools:
    """Plays uv / bun / cargo (and `bdt pr create`); real git for everything else."""

    def __init__(self, fail_specs: set[str] | None = None, collateral: tuple[str, str] | None = None) -> None:
        self.calls: list[tuple[list[str], Path]] = []
        self.fail_specs = fail_specs or set()
        self.collateral = collateral  # (package, new version) that the tool drags along

    def __call__(self, args, cwd, env=None, timeout=900):
        self.calls.append((list(args), Path(cwd)))
        tool = args[0]
        if tool == "uv":
            specs = [args[i + 1] for i, a in enumerate(args) if a == "--upgrade-package"]
            if self.fail_specs & set(specs):
                return subprocess.CompletedProcess(args, 1, "", "error: no solution")
            lock = Path(cwd) / "uv.lock"
            text = lock.read_text("utf-8")
            for spec in specs:
                match = re.match(r"([^>]+)>=([^,]+),", spec)
                assert match
                name, lower = match.groups()
                text = set_version(text, name, lower)
            if self.collateral:
                text = set_version(text, *self.collateral)
            lock.write_text(text, encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, "", "")
        if tool == "cargo":
            lock = Path(cwd) / "Cargo.lock"
            name = args[2].split("@")[0]
            lock.write_text(set_version(lock.read_text("utf-8"), name, args[4]), encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, "", "")
        if tool == "bun":
            lock = Path(cwd) / "bun.lock"
            if args[1:3] == ["audit", "fix"]:
                text = set_version(lock.read_text("utf-8"), "ws", "8.23.0")
                if self.collateral:
                    text = set_version(text, *self.collateral)
                lock.write_text(text, encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, "", "")
        if tool == sys.executable:  # bdt pr create
            return subprocess.CompletedProcess(args, 0, "https://dev.azure.com/o/p/_git/r/pullrequest/7\n", "")
        return fix_mod.run_cmd(args, cwd, env, timeout)


@pytest.fixture
def uv_project(tmp_path: Path) -> Path:
    (tmp_path / "uv.lock").write_text(UV_LOCK, encoding="utf-8")
    return tmp_path


def test_uv_bump_stays_in_the_major(uv_project: Path) -> None:
    tools = FakeTools()
    report = fix_mod.fix_tree(uv_project, make_scanner([Vuln("urllib3", "2.7.0", "2.8.0")]), tools)
    assert [(f.name, f.old, f.new) for f in report.fixed] == [("urllib3", "2.7.0", "2.8.0")]
    assert not report.remaining and report.exit_code == 0
    assert report.changed_files == ["uv.lock"]
    assert tools.calls[0][0] == ["uv", "lock", "--no-progress", "--upgrade-package", "urllib3>=2.8.0,<3"]
    assert 'version = "2.8.0"' in (uv_project / "uv.lock").read_text("utf-8")


def test_a_fix_in_another_major_is_left_for_a_human(uv_project: Path) -> None:
    tools = FakeTools()
    report = fix_mod.fix_tree(uv_project, make_scanner([Vuln("urllib3", "2.7.0", "3.0.0")]), tools)
    assert tools.calls == [] and not report.fixed and report.changed_files == []
    assert report.exit_code == 1 and "major bump" in report.remaining[0].reason
    assert (uv_project / "uv.lock").read_text("utf-8") == UV_LOCK


def test_collateral_major_jump_is_undone(uv_project: Path) -> None:
    tools = FakeTools(collateral=("other", "2.0.0"))
    report = fix_mod.fix_tree(uv_project, make_scanner([Vuln("urllib3", "2.7.0", "2.8.0")]), tools)
    assert (uv_project / "uv.lock").read_text("utf-8") == UV_LOCK
    assert not report.fixed and "other 1.4.0 -> 2.0.0" in report.remaining[0].reason


def test_uv_falls_back_to_one_package_at_a_time(uv_project: Path) -> None:
    tools = FakeTools(fail_specs={"certifi>=2026.11.20,<2027"})
    vulns = [Vuln("urllib3", "2.7.0", "2.8.0"), Vuln("certifi", "2026.7.22", "2026.11.20")]
    # the combined call carries both specs: simulate a tool that rejects it as a whole
    original = tools.__call__
    combined_seen = []

    def runner(args, cwd, env=None, timeout=900):
        if args[0] == "uv" and args.count("--upgrade-package") == 2:
            combined_seen.append(True)
            return subprocess.CompletedProcess(args, 1, "", "error: no solution")
        return original(args, cwd, env, timeout)

    report = fix_mod.fix_tree(uv_project, make_scanner(vulns), runner)
    assert combined_seen
    assert [f.name for f in report.fixed] == ["urllib3"]
    assert [r.name for r in report.remaining] == ["certifi"] and "no solution" in report.remaining[0].reason
    assert report.exit_code == 1


def test_statuses_that_need_a_human_get_a_hint(uv_project: Path) -> None:
    vulns = [
        Vuln("urllib3", "2.7.0", "2.8.0", status="no-fix"),
        Vuln("certifi", "2026.7.22", "2026.8.1", status="blocked"),
    ]
    tools = FakeTools()
    report = fix_mod.fix_tree(uv_project, make_scanner(vulns), tools)
    assert tools.calls == []
    assert {r.name: r.status for r in report.remaining} == {"urllib3": "no-fix", "certifi": "blocked"}
    assert "no fixed version" in next(r for r in report.remaining if r.name == "urllib3").reason


def test_bumps_that_fix_nothing_are_reverted(uv_project: Path) -> None:
    # `other` is bumped as collateral inside its major, but the vulnerable urllib3 stays: nothing was fixed
    tools = FakeTools(fail_specs={"urllib3>=2.8.0,<3"}, collateral=("other", "1.5.0"))
    scanner = make_scanner([Vuln("urllib3", "2.7.0", "2.8.0")])
    report = fix_mod.fix_tree(uv_project, scanner, tools)
    assert report.changed_files == [] and (uv_project / "uv.lock").read_text("utf-8") == UV_LOCK


def test_cargo_precise_bump_and_zero_x_bound(tmp_path: Path) -> None:
    (tmp_path / "Cargo.lock").write_text(CARGO_LOCK, encoding="utf-8")
    tools = FakeTools()
    vulns = [
        Vuln("rand", "0.8.5", "0.8.6", lock="Cargo.lock"),
        Vuln("tokio", "1.40.0", "2.0.0", lock="Cargo.lock"),
    ]
    report = fix_mod.fix_tree(tmp_path, make_scanner(vulns), tools)
    assert [c[0] for c in tools.calls] == [["cargo", "update", "rand@0.8.5", "--precise", "0.8.6"]]
    assert [f.name for f in report.fixed] == ["rand"]
    assert [r.name for r in report.remaining] == ["tokio"] and "major bump" in report.remaining[0].reason
    # a 0.x fix in the next minor is a breaking change too
    (tmp_path / "Cargo.lock").write_text(CARGO_LOCK, encoding="utf-8")
    tools = FakeTools()
    report = fix_mod.fix_tree(tmp_path, make_scanner([Vuln("rand", "0.8.5", "0.9.0", lock="Cargo.lock")]), tools)
    assert tools.calls == [] and "major bump" in report.remaining[0].reason


def test_bun_audit_fix_and_collateral_undo(tmp_path: Path) -> None:
    (tmp_path / "bun.lock").write_text(BUN_LOCK, encoding="utf-8")
    (tmp_path / "package.json").write_text('{"name":"app"}', encoding="utf-8")
    scanner = make_scanner([Vuln("ws", "8.21.3", "8.23.0", lock="bun.lock")])
    tools = FakeTools()
    report = fix_mod.fix_tree(tmp_path, scanner, tools)
    assert [(f.name, f.new) for f in report.fixed] == [("ws", "8.23.0")]
    assert tools.calls[0][0] == ["bun", "audit", "fix", "--ignore-scripts"]

    (tmp_path / "bun.lock").write_text(BUN_LOCK, encoding="utf-8")
    report = fix_mod.fix_tree(tmp_path, scanner, FakeTools(collateral=("other", "2.0.0")))
    assert (tmp_path / "bun.lock").read_text("utf-8") == BUN_LOCK and not report.fixed
    assert "other 1.2.0 -> 2.0.0" in report.remaining[0].reason


def test_gradle_is_reported_not_bumped(tmp_path: Path) -> None:
    lock = tmp_path / "gradle.lockfile"
    lock.write_text("g:a:1.0=compileClasspath\n", encoding="utf-8")

    def scan(root: Path) -> ScanResult:
        pkg = LockedPackage("Maven", "g:a", "1.0", True, lock)
        return ScanResult(
            [Finding(pkg, "bump", "old enough", [GroupInfo(["GHSA-x"], [], "HIGH", False, "1.1", "s")], "1.1")]
        )

    tools = FakeTools()
    report = fix_mod.fix_tree(tmp_path, scan, tools)
    assert tools.calls == [] and "not bumped automatically" in report.remaining[0].reason and report.exit_code == 1


# ── git: scratch worktree and PR ──────────────────────────────────────────────────────────────────────────────────


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, text=True, capture_output=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", str(origin), str(work))
    git(work, "config", "user.name", "t")
    git(work, "config", "user.email", "t@example.invalid")
    (work / "uv.lock").write_text(UV_LOCK, encoding="utf-8")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "init")
    git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    return origin, work


def test_dry_run_pushes_nothing_and_leaves_the_checkout_alone(repo: tuple[Path, Path]) -> None:
    origin, work = repo
    tools = FakeTools()
    report = fix_mod.run_fix(
        work, make_scanner([Vuln("urllib3", "2.7.0", "2.8.0")]), pr=False, dry_run=True, base="main", run=tools
    )
    assert report.pr is not None and report.pr.state == "dry-run" and len(report.fixed) == 1
    assert (work / "uv.lock").read_text("utf-8") == UV_LOCK  # the user's tree is untouched
    assert git(origin, "branch", "--format=%(refname:short)") == "main"
    assert len(git(work, "worktree", "list").splitlines()) == 1  # the scratch worktree is gone
    assert not any(c[0][0] == sys.executable for c in tools.calls)


def test_pr_pushes_one_branch_and_asks_for_auto_complete(repo: tuple[Path, Path]) -> None:
    origin, work = repo
    tools = FakeTools()
    report = fix_mod.run_fix(
        work,
        make_scanner([Vuln("urllib3", "2.7.0", "2.8.0")]),
        pr=True,
        dry_run=False,
        base="main",
        issues=["123"],
        run=tools,
    )
    assert report.pr is not None and report.pr.state == "created" and report.pr.url.endswith("/pullrequest/7")
    assert "chore/vulnerability-bumps" in git(origin, "branch", "--list")
    assert 'version = "2.8.0"' in git(origin, "show", "chore/vulnerability-bumps:uv.lock")
    create = next(c[0] for c in tools.calls if c[0][0] == sys.executable)
    assert create[create.index("--target") + 1] == "main"
    assert create[create.index("--label") + 1] == "test-full"
    assert "--no-draft" in create and create[-2:] == ["--", "--auto-complete"]
    assert create[create.index("--issue") + 1] == "123" and "AB#123" in create[create.index("--description") + 1]
    assert (work / "uv.lock").read_text("utf-8") == UV_LOCK

    again = fix_mod.run_fix(
        work, make_scanner([Vuln("urllib3", "2.7.0", "2.8.0")]), pr=True, dry_run=False, base="main", run=FakeTools()
    )
    assert again.pr is not None and again.pr.state == "skipped"  # the branch exists: no second PR


def test_not_a_git_repo_is_a_setup_error(uv_project: Path) -> None:
    with pytest.raises(RuntimeError):
        fix_mod.run_fix(uv_project, make_scanner([]), pr=True, dry_run=False, base="main", run=FakeTools())


# ── CLI ───────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_cli_json_exit_codes_and_warnings(uv_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fix_mod, "run_cmd", FakeTools())
    scanner = make_scanner(
        [Vuln("urllib3", "2.7.0", "2.8.0"), Vuln("certifi", "2026.7.22", "2026.8.1", status="no-fix")]
    )
    monkeypatch.setattr(deps_cli, "_fix_scanner", lambda days: scanner)
    result = CliRunner().invoke(app, ["deps", "fix", "--path", str(uv_project), "--json"])
    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert [f["name"] for f in data["fixed"]] == ["urllib3"] and [r["name"] for r in data["remaining"]] == ["certifi"]
    assert "WARNING uv.lock: certifi 2026.7.22" in result.stderr


def test_cli_clean_exits_zero(uv_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps_cli, "_fix_scanner", lambda days: make_scanner([]))
    result = CliRunner().invoke(app, ["deps", "fix", "--path", str(uv_project)])
    assert result.exit_code == 0 and "nothing to fix" in result.stdout


def test_replaced_major_is_a_jump_even_if_another_major_stays() -> None:
    before = {"foo": {"1.0.0", "2.0.0"}, "bar": {"1.0.0"}, "baz": {"1.0.0"}}
    after = {"foo": {"2.0.0", "3.0.0"}, "bar": {"1.0.0", "2.0.0"}, "baz": {"1.2.0"}}
    assert fix_mod.major_jumps(before, after) == ["foo 1.0.0 -> 3.0.0"]  # bar only gained a major, baz stayed in 1.x


def test_incomplete_rescan_claims_nothing_and_changes_nothing(uv_project: Path) -> None:
    base = make_scanner([Vuln("urllib3", "2.7.0", "2.8.0")])
    calls = []

    def scan(root: Path) -> ScanResult:
        result = base(root)
        calls.append(1)
        if len(calls) == 2:  # the re-scan: OSV fell over, no findings and no verdict
            return ScanResult(incomplete=["OSV record unreadable"])
        return result

    report = fix_mod.fix_tree(uv_project, scan, FakeTools())
    assert not report.fixed and report.exit_code == 3 and report.changed_files == []
    assert report.remaining[0].reason.startswith("unverified")
    assert (uv_project / "uv.lock").read_text("utf-8") == UV_LOCK


def test_path_missing_on_the_base_branch_is_a_setup_error(repo: tuple[Path, Path]) -> None:
    _, work = repo
    (work / "newdir").mkdir()
    with pytest.raises(RuntimeError, match="does not exist on origin/main"):
        fix_mod.run_fix(work / "newdir", make_scanner([]), pr=False, dry_run=True, base="main", run=FakeTools())


def test_a_leftover_local_branch_does_not_block_the_pr(repo: tuple[Path, Path]) -> None:
    _, work = repo
    git(work, "branch", "chore/vulnerability-bumps")  # e.g. from an earlier run that never pushed
    report = fix_mod.run_fix(
        work, make_scanner([Vuln("urllib3", "2.7.0", "2.8.0")]), pr=True, dry_run=False, base="main", run=FakeTools()
    )
    assert report.pr is not None and report.pr.state == "created" and not report.incomplete


def test_pr_body_stays_under_the_azure_devops_limit() -> None:
    fixed = [
        fix_mod.Fixed("uv.lock", f"package-{i}", "1.0.0", "1.0.1", [f"GHSA-{i}-aaaa-bbbb"] * 3, "high")
        for i in range(80)
    ]
    report = fix_mod.FixReport("/x", fixed=fixed)
    body = fix_mod.pr_body(report, ["7"])
    assert (
        len(body) < 4000
        and "more (the commit message lists every fix)" in body
        and "AB#7" in body
        and body.rstrip().endswith("`bdt deps fix --pr`._")
    )


def test_extra_required_label_groups_get_their_broadest_label(repo: tuple[Path, Path]) -> None:
    _, work = repo
    (work / "pyproject.toml").write_text(
        '[tool.bdt.pr.required_labels]\ne2e_area = ["e2e-orders", "e2e-full"]\n', encoding="utf-8"
    )
    assert fix_mod.pr_labels(work) == ["test-full", "e2e-full"]
    (work / "pyproject.toml").write_text(
        '[tool.bdt.pr.required_labels]\ntype = ["bug", "test-full"]\n', encoding="utf-8"
    )
    assert fix_mod.pr_labels(work) == ["test-full"]  # already satisfied
    (work / "pyproject.toml").unlink()
    assert fix_mod.pr_labels(work) == ["test-full"]
