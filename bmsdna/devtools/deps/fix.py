"""`bdt deps fix`: bump what `bdt deps advisories` reports as `bump` WITHOUT leaving the current major version, re-scan,
and (`--pr`) propose the result as one auto-complete PR.

Lockfiles are only ever written by the package manager (`uv lock --upgrade-package`, `bun audit fix` / `bun update`,
`cargo update --precise`), never by hand. A bump that replaces the locked major of any package is undone. Everything
that is still affected afterwards (no fix, the fix is a major, the fix is still inside the cooldown, Gradle/NuGet, a
dependent's range holds it back, ...) is reported as `remaining`: the caller warns and exits non-zero.

The functions take the command runner and the scanner as parameters, so tests drive them without uv/bun/cargo/OSV.
"""

from __future__ import annotations

import base64
import contextlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections import defaultdict
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from pathlib import Path

from bmsdna.devtools.deps.advisories import Finding, ScanResult
from bmsdna.devtools.deps.lockfiles import SKIP_DIRS, loads_jsonc
from bmsdna.devtools.deps.versions import normalize_name

DEFAULT_BASE = "dev"
DEFAULT_BRANCH = "chore/vulnerability-bumps"
PR_LABEL = "test-full"  # a dependency change is shared code: always the broadest test label
MAX_BODY = 3900  # Azure DevOps allows 4000 characters in a PR description

Snapshot = dict[str, set[str]]  # package name -> locked versions
Runner = Callable[..., "subprocess.CompletedProcess[str]"]
Scanner = Callable[[Path], ScanResult]

HINTS = {
    "blocked": "fix is outside the range the project declares: widen it (probably a major, read the changelog)",
    "exempt-eligible": "high/critical, fix younger than the cooldown: per-invocation exception, see maintenance skill (audit.md)",
    "no-fix": "no fixed version: open an issue, consider an alternative package",
    "needs-triage": "advisory data incomplete or conflicting: a human decides",
    "malicious": "MALICIOUS package: treat as an incident, not a bump",
    "informational": "fix is still inside the cooldown: wait or exempt",
}


# ── data ─────────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class Fixed:
    lockfile: str
    name: str
    old: str
    new: str
    ids: list[str]
    severity: str


@dataclass(slots=True)
class Remaining:
    lockfile: str
    name: str
    version: str
    severity: str
    status: str
    ids: list[str]
    reason: str


@dataclass(slots=True)
class PullRequest:
    state: str  # dry-run | created | skipped | failed
    title: str = ""
    base: str = ""
    branch: str = ""
    url: str = ""
    detail: str = ""


@dataclass(slots=True)
class FixReport:
    root: str
    base: str | None = None
    fixed: list[Fixed] = field(default_factory=list)
    remaining: list[Remaining] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    incomplete: list[str] = field(default_factory=list)  # scan or publish problems: nothing may be called clean
    changed_files: list[str] = field(default_factory=list)
    pr: PullRequest | None = None

    @property
    def exit_code(self) -> int:
        return 3 if self.incomplete else 1 if self.remaining else 0


# ── helpers ──────────────────────────────────────────────────────────────────────────────────────────────────────


def run_cmd(
    args: list[str], cwd: Path, env: dict[str, str] | None = None, timeout: int = 900
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args,
            check=False,
            cwd=cwd,
            env={**os.environ, "NO_COLOR": "1", "GIT_TERMINAL_PROMPT": "0", **(env or {})},
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", f"timed out after {timeout}s")
    except FileNotFoundError:
        return subprocess.CompletedProcess(args, 127, "", f"{args[0]}: command not found")


def tail(text: str, lines: int = 4) -> str:
    return " | ".join(line.strip() for line in text.strip().splitlines()[-lines:] if line.strip()) or "(no output)"


def release(version: str) -> tuple[int, ...]:
    match = re.match(r"\d+(?:\.\d+)*", version.lstrip("vV"))
    return tuple(int(x) for x in match.group().split(".")) if match else ()


def upper_bound(version: str) -> str | None:
    """First version a caret range excludes: <2 for 1.x, <0.5 for 0.4.x (0.x minors count as breaking)."""
    rel = release(version)
    if not rel:
        return None
    return str(rel[0] + 1) if rel[0] > 0 else f"0.{(rel[1] if len(rel) > 1 else 0) + 1}"


def toml_snapshot(text: str, ecosystem: str) -> Snapshot:
    """uv.lock / Cargo.lock: `[[package]]` name + version."""
    out: Snapshot = defaultdict(set)
    for pkg in tomllib.loads(text).get("package", []):
        if "version" in pkg:
            out[normalize_name("PyPI", pkg["name"]) if ecosystem == "PyPI" else pkg["name"]].add(pkg["version"])
    return out


def bun_snapshot(text: str) -> Snapshot:
    data = loads_jsonc(text)
    out: Snapshot = defaultdict(set)
    packages = data.get("packages", {}) if isinstance(data, dict) else {}
    for entry in packages.values():
        name, _, version = str(entry[0]).rpartition("@")
        if name and ":" not in version:  # skip workspace:/git/file sources
            out[name].add(version)
    return out


def snapshot(lock: Path, text: str | None = None) -> Snapshot:
    text = lock.read_text("utf-8") if text is None else text
    if lock.name == "bun.lock":
        return bun_snapshot(text)
    return toml_snapshot(text, "PyPI" if lock.name == "uv.lock" else "crates.io")


def major_jumps(before: Snapshot, after: Snapshot) -> list[str]:
    """Packages where a locked version was replaced by one of another major (an extra major next to the old ones is not
    a jump, nor is a bump inside the same major)."""
    jumps = []
    for name, versions in after.items():
        removed, added = before.get(name, set()) - versions, versions - before.get(name, set())
        if removed and added and not {release(v)[:1] for v in added} & {release(v)[:1] for v in removed}:
            jumps.append(f"{name} {'/'.join(sorted(removed))} -> {'/'.join(sorted(added))}")
    return jumps


def uv_env(project: Path, stop: Path) -> dict[str, str]:
    """Credentials for private Azure DevOps uv indexes declared in a pyproject.toml / uv.toml (here or above)."""
    pat = os.environ.get("AZURE_DEVOPS_EXT_PAT")
    env: dict[str, str] = {}
    if not pat:
        return env
    for directory in (project, *project.parents):
        for name in ("pyproject.toml", "uv.toml"):
            try:
                data = tomllib.loads((directory / name).read_text("utf-8"))
            except OSError, tomllib.TOMLDecodeError:
                continue
            indexes = (
                data.get("tool", {}).get("uv", {}).get("index", [])
                if name == "pyproject.toml"
                else data.get("index", [])
            )
            for index in indexes if isinstance(indexes, list) else []:
                if isinstance(index, dict) and index.get("name") and "pkgs.dev.azure.com" in str(index.get("url", "")):
                    key = re.sub(r"[^A-Za-z0-9]", "_", index["name"]).upper()
                    for suffix, value in (("USERNAME", "pat"), ("PASSWORD", pat)):
                        if f"UV_INDEX_{key}_{suffix}" not in os.environ:
                            env[f"UV_INDEX_{key}_{suffix}"] = value
        if directory == stop:
            break
    return env


def package_jsons(project: Path) -> list[Path]:
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(project):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        found.extend(Path(dirpath) / n for n in filenames if n == "package.json")
    return found


class Backup:
    """Original text of every file a bump may rewrite, so an undo never depends on git or touches other changes."""

    def __init__(self) -> None:
        self._text: dict[Path, str] = {}

    def keep(self, *paths: Path) -> None:
        for path in paths:
            if path not in self._text and path.exists():
                self._text[path] = path.read_text("utf-8")

    def changed(self) -> set[Path]:
        return {p for p, text in self._text.items() if p.read_text("utf-8") != text}

    def restore(self, *paths: Path) -> None:
        for path in paths or tuple(self._text):
            if path in self._text:
                path.write_text(self._text[path], encoding="utf-8")


def key_of(root: Path, finding: Finding) -> tuple[str, str]:
    return str(finding.package.lockfile.relative_to(root)), finding.package.name


def ids_of(finding: Finding) -> set[str]:
    return {i for g in finding.groups for i in g.ids}


def severity_of(finding: Finding) -> str:
    rank = ["low", "moderate", "high", "critical"]
    found = [g.severity.lower() for g in finding.groups if g.severity.lower() in rank]
    return max(found, key=rank.index) if found else "unknown"


# ── bumps (one per package manager) ──────────────────────────────────────────────────────────────────────────────


def _bump_uv(lock: Path, findings: list[Finding], root: Path, why: dict, backup: Backup, run: Runner) -> bool:
    backup.keep(lock)
    env = uv_env(lock.parent, root)
    todo: list[tuple[Finding, str]] = []
    for f in findings:
        name, current, target = f.package.name, f.package.version, f.target or ""
        bound = upper_bound(current)
        if bound is None or not release(target) < release(bound):
            why[key_of(root, f)] = f"fix {target} needs a major bump from {current}"
        else:
            todo.append((f, f"{name}>={target},<{bound}"))

    def attempt(specs: list[str]) -> str | None:
        """One `uv lock`; kept only if no package changed its major. Returns the problem, if any."""
        saved = lock.read_text("utf-8")
        step = run(
            ["uv", "lock", "--no-progress", *[a for spec in specs for a in ("--upgrade-package", spec)]],
            lock.parent,
            env,
        )
        problem = tail(step.stderr) if step.returncode != 0 else None
        if problem is None and (jumps := major_jumps(snapshot(lock, saved), snapshot(lock))):
            problem = "would cross a major version: " + "; ".join(jumps[:3])
        if problem is not None:
            lock.write_text(saved, encoding="utf-8")
        return problem

    if todo and attempt([spec for _, spec in todo]) is not None:  # all together failed: find the ones that work
        for f, spec in todo:
            if (problem := attempt([spec])) is not None:
                why[key_of(root, f)] = f"uv lock {spec}: {problem}"
    return True


def _bump_bun(lock: Path, findings: list[Finding], root: Path, why: dict, backup: Backup, run: Runner) -> bool:
    files = [lock, *package_jsons(lock.parent)]
    backup.keep(*files)
    before = snapshot(lock)
    step = run(["bun", "audit", "fix", "--ignore-scripts"], lock.parent, timeout=1200)
    if not lock.exists():
        backup.restore(*files)
        why.update({key_of(root, f): f"bun audit fix removed the lockfile: {tail(step.stderr)}" for f in findings})
        return False
    for f in findings:  # a direct dependency still on the old version: bun update stays inside package.json's range
        if f.package.direct and f.package.version in snapshot(lock).get(f.package.name, set()):
            up = run(["bun", "update", f.package.name, "--ignore-scripts"], lock.parent, timeout=1200)
            if up.returncode != 0:
                why[key_of(root, f)] = f"bun update {f.package.name} failed: {tail(up.stderr)}"
    jumps = major_jumps(before, snapshot(lock))
    if jumps:
        backup.restore(*files)
        for f in findings:
            why[key_of(root, f)] = "bun audit fix would cross a major version: " + "; ".join(jumps[:3])
        return False
    return True


def _bump_cargo(lock: Path, findings: list[Finding], root: Path, why: dict, backup: Backup, run: Runner) -> bool:
    backup.keep(lock)
    for f in findings:
        name, current, target = f.package.name, f.package.version, f.target or ""
        bound = upper_bound(current)
        if bound is None or not release(target) < release(bound):
            why[key_of(root, f)] = f"fix {target} needs a major bump from {current}"
            continue
        saved = lock.read_text("utf-8")
        step = run(["cargo", "update", f"{name}@{current}", "--precise", target], lock.parent)
        problem = tail(step.stderr) if step.returncode != 0 else None
        if problem is None and (jumps := major_jumps(snapshot(lock, saved), snapshot(lock))):
            problem = "would cross a major version: " + "; ".join(jumps[:3])
        if problem is not None:
            lock.write_text(saved, encoding="utf-8")
            why[key_of(root, f)] = f"cargo update {name}@{current} --precise {target}: {problem}"
    return True


BUMPERS = {"uv.lock": ("PyPI", _bump_uv), "bun.lock": ("npm", _bump_bun), "Cargo.lock": ("crates.io", _bump_cargo)}


def still_bump_reason(f: Finding) -> str:
    current, target = f.package.version, f.target or "?"
    bound = upper_bound(current)
    if bound is None or not release(target) < release(bound):
        return f"fix {target} is a major bump from {current}: bump it by hand (changelog, tests)"
    return f"fix {target} is outside a dependent's range: bump the parent that holds it back"


# ── the fix itself ───────────────────────────────────────────────────────────────────────────────────────────────


def fix_tree(root: Path, scan: Scanner, run: Runner | None = None) -> FixReport:
    """Scan `root`, bump in range, re-scan. Edits lockfiles (and package.json) under `root` in place."""
    run = run or run_cmd
    root = root.resolve()
    report = FixReport(str(root))
    first = scan(root)
    report.incomplete.extend(f"scan incomplete: {reason}" for reason in first.incomplete)
    if first.unsupported:
        report.notes.append(f"{len(first.unsupported)} lock entries not scanned (workspace/alias/git/file sources)")
    if not first.findings:
        if not first.scanned:
            report.notes.append("no locked packages found")
        return report

    why: dict[tuple[str, str], str] = {}
    backup = Backup()
    by_lock: dict[Path, list[Finding]] = defaultdict(list)
    for f in first.findings:
        if f.status == "bump":
            by_lock[f.package.lockfile].append(f)
    attempted: set[Path] = set()
    for lock, fs in by_lock.items():
        entry = BUMPERS.get(lock.name)
        if entry and {f.package.ecosystem for f in fs} == {entry[0]}:
            attempted.add(lock)
            entry[1](lock, fs, root, why, backup, run)
        else:
            why.update(
                {key_of(root, f): f"{lock.name} is not bumped automatically (uv, bun and cargo only)" for f in fs}
            )
    changed = backup.changed()

    second = scan(root)
    if second.incomplete:  # nothing the bumps did can be verified: claim no fix, change nothing
        backup.restore()
        report.incomplete.extend(f"re-scan incomplete: {reason}" for reason in second.incomplete)
        report.remaining.extend(
            Remaining(
                *key_of(root, f),
                f.package.version,
                severity_of(f),
                f.status,
                sorted(ids_of(f)),
                "unverified: re-scan incomplete",
            )
            for f in first.findings
        )
        return report
    still = {(*key_of(root, f), i) for f in second.findings for i in ids_of(f)}
    for f in first.findings:
        lockrel, name = key_of(root, f)
        if any((lockrel, name, i) in still for i in ids_of(f)):
            continue
        after = snapshot(f.package.lockfile).get(name, set()) if f.package.lockfile in attempted else set()
        old = f.package.version
        new = max((v for v in after if release(v)[:1] == release(old)[:1]), key=release, default="removed")
        ids = sorted(i for i in ids_of(f) if i.startswith(("GHSA", "CVE"))) or sorted(ids_of(f))
        report.fixed.append(Fixed(lockrel, name, old, new, ids, severity_of(f)))
    for f in second.findings:
        lockrel, name = key_of(root, f)
        reason = why.get((lockrel, name)) or HINTS.get(f.status) or still_bump_reason(f)
        report.remaining.append(
            Remaining(lockrel, name, f.package.version, severity_of(f), f.status, sorted(ids_of(f)), reason)
        )
    if changed and not report.fixed:  # bumps that fix nothing are noise
        backup.restore()
        report.notes.append("bumps changed lockfiles without fixing anything, reverted")
        changed = set()
    report.changed_files = sorted(str(p.relative_to(root)) for p in changed)
    return report


# ── git / PR ─────────────────────────────────────────────────────────────────────────────────────────────────────


def _bdt_argv() -> list[str]:
    return [sys.executable, "-c", "from bmsdna.devtools.cli import app; app()"]


def _git(run: Runner, cwd: Path, *args: str, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return run(["git", *args], cwd, None, timeout)


def ado_git_env() -> dict[str, str]:
    """Let git authenticate against dev.azure.com with the PAT (headless boxes without a credential helper)."""
    pat = os.environ.get("AZURE_DEVOPS_EXT_PAT")
    if not pat or "GIT_CONFIG_COUNT" in os.environ:
        return {}
    token = base64.b64encode(f":{pat}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://dev.azure.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {token}",
    }


@contextlib.contextmanager
def scratch_worktree(root: Path, base: str, run: Runner) -> Generator[tuple[Path, Path]]:
    """A throwaway detached worktree of `origin/<base>`; yields (worktree, the scan directory inside it). The user's own
    checkout is never touched."""
    top = _git(run, root, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        raise RuntimeError(f"{root} is not inside a git repository")
    toplevel = Path(top.stdout.strip()).resolve()
    fetch = run(["git", "fetch", "--quiet", "origin", base], toplevel, ado_git_env(), 600)
    if fetch.returncode != 0:
        raise RuntimeError(f"cannot fetch origin/{base}: {tail(fetch.stderr)}")
    sha = _git(run, toplevel, "rev-parse", "FETCH_HEAD").stdout.strip()
    tmp = Path(tempfile.mkdtemp(prefix="bdt-deps-fix-"))
    worktree = tmp / "wt"
    try:
        add = _git(run, toplevel, "worktree", "add", "--quiet", "--detach", str(worktree), sha)
        if add.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {tail(add.stderr)}")
        scan_dir = worktree / root.resolve().relative_to(toplevel)
        if not scan_dir.is_dir():
            raise RuntimeError(f"{root.resolve().relative_to(toplevel)} does not exist on origin/{base}")
        yield worktree, scan_dir
    finally:
        _git(run, toplevel, "worktree", "remove", "--force", str(worktree))
        shutil.rmtree(tmp, ignore_errors=True)


def pr_title(report: FixReport) -> str:
    n = len(report.fixed)
    return f"chore(deps): fix {n} vulnerable dependenc{'y' if n == 1 else 'ies'}"


def pr_body(report: FixReport, issues: list[str]) -> str:
    head = [
        "In-range dependency bumps for known vulnerabilities (`bdt deps advisories`: OSV + CISA KEV), no major jumps.",
        "Lockfiles were written by `uv lock --upgrade-package` / `bun audit fix` / `cargo update --precise`, never by hand.",
    ]
    tail_lines = ["", *[f"AB#{i}" for i in issues], "_Created by `bdt deps fix --pr`._"]
    sections = [("Fixed", [_fixed_line(x) for x in report.fixed])]
    if report.remaining:
        sections.append(("Still open (need a human)", [_remaining_line(x) for x in report.remaining]))
    lines = [*head]
    budget = MAX_BODY - len("\n".join([*head, *tail_lines])) - 200
    for title, items in sections:
        lines += ["", f"## {title}"]
        for n, item in enumerate(items):
            if len(item) + 3 > budget:
                lines.append(f"- ... and {len(items) - n} more (the commit message lists every fix)")
                budget = 0
                break
            lines.append(f"- {item}")
            budget -= len(item) + 3
    return "\n".join([*lines, *tail_lines])


def pr_labels(worktree: Path) -> list[str]:
    """`test-full`, plus the broadest choice of every other label group the repo's `[tool.bdt.pr.required_labels]` demands."""
    labels = [PR_LABEL]
    try:
        from bmsdna.devtools.pr_labels import missing_label_groups, required_label_groups

        missing = missing_label_groups(required_label_groups(worktree), labels)
    except OSError, ValueError:
        return labels
    labels.extend(
        next((c for c in choices if "full" in c.lower()), choices[0]) for choices in missing.values() if choices
    )
    return labels


def _fixed_line(x: Fixed) -> str:
    more = f" +{len(x.ids) - 3} more" if len(x.ids) > 3 else ""
    return f"{x.lockfile}: {x.name} {x.old} -> {x.new} ({', '.join(x.ids[:3])}{more}; {x.severity})"


def _remaining_line(x: Remaining) -> str:
    return f"{x.lockfile}: {x.name} {x.version} {x.severity.upper()} [{x.status}] {', '.join(x.ids[:3])}: {x.reason}"


def publish(
    worktree: Path, report: FixReport, *, base: str, branch: str, issues: list[str], dry_run: bool, run: Runner
) -> PullRequest:
    """Branch, commit, push, `bdt pr create` with auto-complete. Appends to `report.incomplete` when it fails."""
    title = pr_title(report)
    if dry_run:
        return PullRequest("dry-run", title, base, branch, detail=f"would open '{title}' into {base}")
    env = ado_git_env()
    remote = run(["git", "ls-remote", "--heads", "origin", branch], worktree, env, 120)
    if remote.returncode == 0 and remote.stdout.strip():
        detail = f"branch {branch} already exists on origin (open or stale PR); delete it to propose again"
        report.notes.append(detail)
        return PullRequest("skipped", title, base, branch, detail=detail)
    message = f"{title}\n\n" + "\n".join(f"- {_fixed_line(x)}" for x in report.fixed)
    for step in (
        ["git", "checkout", "-q", "-B", branch],  # -B: a leftover local branch of an earlier run must not block it
        ["git", "add", "-u"],
        ["git", "commit", "-q", "-m", message],
        ["git", "push", "-q", "-u", "origin", f"HEAD:refs/heads/{branch}"],
    ):
        done = run(step, worktree, env, 300)
        if done.returncode != 0:
            detail = f"`{' '.join(step[:2])}` failed: {tail(done.stderr)}"
            report.incomplete.append(f"PR not created, {detail}")
            return PullRequest("failed", title, base, branch, detail=detail)
    cmd = [*_bdt_argv(), "pr", "create", "--target", base, "--no-draft"]
    for label in pr_labels(worktree):
        cmd += ["--label", label]
    cmd += ["--title", title, "--description", pr_body(report, issues)]
    for issue in issues:
        cmd += ["--issue", issue]
    done = run([*cmd, "--", "--auto-complete"], worktree, env, 300)
    if done.returncode != 0:
        detail = f"branch {branch} pushed, but `bdt pr create` failed: {tail(done.stderr or done.stdout)}"
        report.incomplete.append(detail)
        return PullRequest("failed", title, base, branch, detail=detail)
    url = re.search(r"https?://\S+", done.stdout)
    pr = PullRequest("created", title, base, branch, url.group().rstrip(".,)") if url else tail(done.stdout, 1))
    if re.search(
        r"auto-(complete|merge)", done.stderr, re.IGNORECASE
    ):  # bdt warns when the PR exists but auto-complete failed
        pr.detail = f"auto-complete may not be set: {tail(done.stderr)}"
        report.incomplete.append(f"PR created ({pr.url}) but {pr.detail}")
    return pr


def run_fix(
    root: Path,
    scan: Scanner,
    *,
    pr: bool,
    dry_run: bool,
    base: str = DEFAULT_BASE,
    branch: str = DEFAULT_BRANCH,
    issues: list[str] | None = None,
    run: Runner | None = None,
) -> FixReport:
    """Plain: fix `root` in place. With `--pr` / `--dry-run`: fix a scratch worktree of `origin/<base>`, leaving the
    checkout alone, and publish (or only report) the result."""
    run = run or run_cmd
    if not (pr or dry_run):
        return fix_tree(root, scan, run)
    with scratch_worktree(root, base, run) as (worktree, scan_dir):
        report = fix_tree(scan_dir, scan, run)
        report.base = base
        if report.fixed and report.changed_files:
            report.pr = publish(
                worktree, report, base=base, branch=branch, issues=issues or [], dry_run=dry_run or not pr, run=run
            )
        return report
