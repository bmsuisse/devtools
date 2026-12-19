"""`bdt deps affected` / `bdt deps advisories` are read-only, they never edit a file or lock; `bdt deps fix` bumps."""

from __future__ import annotations

import dataclasses
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from bmsdna.devtools.deps import fix as fix_mod
from bmsdna.devtools.deps import heavy as heavy_mod
from bmsdna.devtools.deps.advisories import DEFAULT_COOLDOWN_DAYS, ScanResult, scan
from bmsdna.devtools.deps.cooldown import CooldownResult, changed_packages, check
from bmsdna.devtools.deps.install_cmd import parse_spec
from bmsdna.devtools.deps.lockfiles import (
    LockedPackage,
    LockfileContent,
    LockfileError,
    Unsupported,
    find_lockfiles,
    read_lockfile,
)
from bmsdna.devtools.deps.osv import DataError, OsvClient
from bmsdna.devtools.deps.versions import ECOSYSTEMS, VersionError, normalize_name, spec_matches

deps_app = typer.Typer(
    name="deps",
    help="Which locked dependencies (uv.lock, bun.lock, Gradle, Cargo.lock, NuGet) a security advisory or supply chain incident touches",
)

PathOption = Annotated[
    list[Path] | None,
    typer.Option(
        "--path",
        help="Directory (or lockfile) to scan, repeatable; every uv.lock, bun.lock, gradle.lockfile, gradle/*.versions.toml, Cargo.lock and packages.lock.json below it. Default: the current directory.",
    ),
]
EXIT_FOUND, EXIT_SETUP, EXIT_INCOMPLETE = 1, 2, 3


def _read_all(paths: list[Path] | None) -> list[LockfileContent]:
    roots = list(paths or [Path.cwd()])
    missing = [str(p) for p in roots if not p.exists()]
    if missing:
        typer.echo(f"bdt deps: path not found: {', '.join(missing)}", err=True)
        raise typer.Exit(EXIT_SETUP)
    try:
        lockfiles = find_lockfiles(roots)
        if not lockfiles:
            typer.echo(
                "bdt deps: no uv.lock, bun.lock, gradle.lockfile, Gradle version catalog, Cargo.lock or packages.lock.json found",
                err=True,
            )
            raise typer.Exit(EXIT_SETUP)
        return [read_lockfile(p) for p in lockfiles]
    except LockfileError as exc:
        typer.echo(f"bdt deps: {exc}", err=True)
        raise typer.Exit(EXIT_SETUP) from exc


@deps_app.command("affected")
def affected(
    package: Annotated[
        str, typer.Argument(help="Package name (PyPI/crates.io/NuGet names are normalised, npm names are exact)")
    ],
    version_spec: Annotated[
        str | None,
        typer.Option(
            "--version-spec",
            help='Affected versions, comparators like "<4.17.21" or ">=1.0,<2" (comma = and). Default: any version.',
        ),
    ] = None,
    ecosystem: Annotated[
        str | None,
        typer.Option("--ecosystem", help="PyPI, npm, Maven (Gradle), crates.io (Cargo) or NuGet. Default: all."),
    ] = None,
    path: PathOption = None,
) -> None:
    """Locked versions of PACKAGE in every lockfile below --path. Exit 0 none matches, 1 a locked version matches,
    2 setup error, 3 the answer is incomplete (a git/path/alias source of that name could not be matched)."""
    if ecosystem and ecosystem not in ECOSYSTEMS:
        typer.echo(f"bdt deps: --ecosystem must be one of {', '.join(ECOSYSTEMS)}", err=True)
        raise typer.Exit(EXIT_SETUP)
    contents = _read_all(path)
    hits = 0
    incomplete = False
    for content in contents:
        if ecosystem and content.ecosystem != ecosystem:
            continue
        wanted = normalize_name(content.ecosystem, package)
        for pkg in content.packages:
            if pkg.name != wanted:
                continue
            try:
                matches = True if version_spec is None else spec_matches(pkg.ecosystem, version_spec, pkg.version)
            except VersionError as exc:
                typer.echo(f"bdt deps: {exc}", err=True)
                raise typer.Exit(EXIT_SETUP) from exc
            kind = "direct" if pkg.direct else "transitive"
            typer.echo(f"{'AFFECTED' if matches else 'ok      '} {content.lockfile}: {pkg.name} {pkg.version} ({kind})")
            hits += matches
        for item in content.unsupported:
            if wanted in (item.name, normalize_name(content.ecosystem, item.name)) or item.name.startswith(
                f"{wanted}@"
            ):
                typer.echo(f"UNKNOWN  {item.lockfile}: {item.name}: {item.reason}")
                incomplete = True
    if incomplete:
        raise typer.Exit(EXIT_INCOMPLETE)
    if not hits:
        typer.echo(f"bdt deps: no locked version of {package} matches" + (f" {version_spec}" if version_spec else ""))
    raise typer.Exit(EXIT_FOUND if hits else 0)


def _render(result: ScanResult) -> str:
    lines: list[str] = []
    for finding in result.findings:
        pkg = finding.package
        target = f" -> {finding.target}" if finding.target else ""
        age = f" (fix {finding.fix_age_days} days old)" if finding.fix_age_days is not None else ""
        lines.append(
            f"[{finding.status}] {pkg.name} {pkg.version} ({'direct' if pkg.direct else 'transitive'}){target}{age}  {pkg.lockfile}"
        )
        lines.append(f"    {finding.reason}")
        for group in finding.groups:
            flags = " ".join(filter(None, [group.severity, "KEV" if group.kev else ""]))
            lines.append(
                f"    - {' / '.join(group.ids + group.cves)} [{flags}] fixed in {group.fixed or 'n/a'}: {group.summary}"
            )
        lines.extend(f"    next: {command}" for command in finding.commands)
    lines.extend(f"[unsupported] {item.name}: {item.reason}  {item.lockfile}" for item in result.unsupported)
    lines.extend(f"[incomplete] {reason}" for reason in result.incomplete)
    return "\n".join(lines)


def _as_json(result: ScanResult) -> str:
    return json.dumps(dataclasses.asdict(result), indent=2, default=str)


@deps_app.command("advisories")
def advisories(
    path: PathOption = None,
    cooldown_days: Annotated[
        float, typer.Option("--cooldown-days", help="The project's dependency cooldown (see the maintenance skill).")
    ] = DEFAULT_COOLDOWN_DAYS,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False,
) -> None:
    """OSV advisories for every locked PyPI/npm/Maven/crates.io/NuGet version below --path, with a status each (malicious, needs-triage, no-fix,
    blocked, exempt-eligible, bump, informational; see the maintenance skill, audit.md). Fails closed: if OSV, the CISA KEV
    feed or a record can't be read the exit code is 3 and nothing is reported as clean. Exit 0 no affected locked version,
    1 affected, 2 setup error, 3 incomplete. Never edits anything; other lockfile sources are listed as unsupported."""
    contents = _read_all(path)
    try:
        result = scan(contents, OsvClient(), cooldown_days=cooldown_days, now=datetime.now(UTC))
    except DataError as exc:
        typer.echo(f"bdt deps: OSV could not be queried, no result: {exc}", err=True)
        raise typer.Exit(EXIT_INCOMPLETE) from exc
    typer.echo(
        _as_json(result)
        if as_json
        else _render(result) or f"bdt deps: no advisory affects the {result.scanned} locked packages"
    )
    if result.incomplete:
        raise typer.Exit(EXIT_INCOMPLETE)
    raise typer.Exit(EXIT_FOUND if result.findings else 0)


def _render_cooldown(result: CooldownResult, cooldown_days: float) -> str:
    lines = [
        f"INSIDE   {item.package.lockfile}: {item.package.name} {item.package.version} released {item.released:%Y-%m-%d %H:%M} UTC, {item.age_days} days old (cooldown {cooldown_days:g})"
        for item in result.young
    ]
    lines += [
        f"exempt   {item.package.lockfile}: {item.package.name} {item.package.version} is {item.age_days} days old"
        for item in result.exempt
    ]
    lines += [
        f"unknown  {pkg.lockfile}: {pkg.name} {pkg.version}: no public release time (private or unlisted)"
        for pkg in result.unknown
    ]
    lines += [f"[unsupported] {item.name}: {item.reason}  {item.lockfile}" for item in result.unsupported]
    lines += [f"[incomplete] {reason}" for reason in result.incomplete]
    return "\n".join(lines)


@deps_app.command("cooldown")
def cooldown(
    path: PathOption = None,
    cooldown_days: Annotated[
        float, typer.Option("--cooldown-days", help="The project's dependency cooldown (see the maintenance skill).")
    ] = DEFAULT_COOLDOWN_DAYS,
    exempt: Annotated[
        list[str] | None,
        typer.Option(
            "--exempt",
            help="Package (name as locked, `group:artifact` for Maven) allowed inside the cooldown. Repeatable.",
        ),
    ] = None,
    base: Annotated[
        str | None,
        typer.Option(
            "--base",
            help="Only check versions that are not in the same file at this git revision (CI: origin/<target branch>). Without it every locked version is looked up.",
        ),
    ] = None,
    ecosystem: Annotated[
        str | None,
        typer.Option("--ecosystem", help="PyPI, npm, Maven (Gradle), crates.io (Cargo) or NuGet. Default: all."),
    ] = None,
) -> None:
    """Locked versions younger than the dependency cooldown. uv and bun enforce it while resolving; Cargo >= 1.100 does too
    (`registry.global-min-publish-age`); Gradle and NuGet can't, so this is their check (`--ecosystem Maven --base origin/dev`). Exit 0 none inside the cooldown (or all exempt), 1 a version inside
    it, 2 setup error, 3 a release time could not be read. Versions without a public release time are listed, not failed."""
    if ecosystem and ecosystem not in ECOSYSTEMS:
        typer.echo(f"bdt deps: --ecosystem must be one of {', '.join(ECOSYSTEMS)}", err=True)
        raise typer.Exit(EXIT_SETUP)
    contents = [c for c in _read_all(path) if not ecosystem or c.ecosystem == ecosystem]
    packages: list[LockedPackage] = []
    unsupported: list[Unsupported] = []
    try:
        for content in contents:
            packages.extend(changed_packages(content, base) if base else content.packages)
            unsupported.extend(content.unsupported)
    except LockfileError as exc:
        typer.echo(f"bdt deps: {exc}", err=True)
        raise typer.Exit(EXIT_SETUP) from exc
    exempt_names = frozenset(exempt or ())
    result = check(
        packages, OsvClient().release_time, cooldown_days=cooldown_days, exempt=exempt_names, now=datetime.now(UTC)
    )
    result.unsupported = unsupported
    report = _render_cooldown(result, cooldown_days)
    if not result.young and not result.incomplete:
        summary = (
            f"bdt deps: none of the {result.checked} checked versions is inside the {cooldown_days:g}-day cooldown"
        )
        report = f"{report}\n{summary}" if report else summary
    typer.echo(report)
    if result.incomplete:
        raise typer.Exit(EXIT_INCOMPLETE)
    raise typer.Exit(EXIT_FOUND if result.young else 0)


@deps_app.command("heavy")
def heavy(
    packages: Annotated[
        list[str] | None, typer.Argument(help="Package specs to check, e.g. `torch` or `vite@6.0.0` (see --ecosystem).")
    ] = None,
    ecosystem: Annotated[
        str, typer.Option("--ecosystem", help="PyPI, npm or crates.io: where PACKAGES come from.")
    ] = "PyPI",
    max_packages: Annotated[
        int, typer.Option("--max-packages", help="Heavy above this many packages in the resolved tree.")
    ] = heavy_mod.MAX_PACKAGES,
    max_crates: Annotated[
        int, typer.Option("--max-crates", help="Heavy above this many crates (crates.io: no wheels, all is compiled).")
    ] = heavy_mod.MAX_CRATES,
    features: Annotated[
        list[str] | None,
        typer.Option("--features", "-F", help="crates.io: features to enable, repeatable or comma separated."),
    ] = None,
    no_default_features: Annotated[
        bool, typer.Option("--no-default-features", help="crates.io: turn the default features off.")
    ] = False,
    max_mb: Annotated[
        float, typer.Option("--max-mb", help="Heavy above this many MB of artifacts in the resolved tree.")
    ] = heavy_mod.MAX_MB,
    hook: Annotated[
        bool,
        typer.Option(
            "--hook",
            help="Claude Code PreToolUse hook: read the hook JSON from stdin, answer `ask` for a heavy install. Always exit 0.",
        ),
    ] = False,
) -> None:
    """Is a package a fat dependency (known giant, dataframe library DuckDB should replace, more than --max-packages
    packages or --max-mb MB)? Public registries only, internal packages are skipped, failures read as "not known to
    be heavy". Exit 0 none is heavy, 1 one is, 2 setup error. Meant for agents: an install of such a package is the
    user's decision (`bdt deps heavy --hook` is wired into the skills repo's coding plugin)."""
    if hook:
        try:
            payload = sys.stdin.read()
        except OSError, ValueError:  # a hook never fails its tool call
            return
        answer = heavy_mod.run_hook(payload)
        if answer:
            typer.echo(answer)
        return
    if ecosystem not in ("PyPI", "npm", "crates.io"):
        typer.echo("bdt deps: --ecosystem must be PyPI, npm or crates.io", err=True)
        raise typer.Exit(EXIT_SETUP)
    if not packages:
        typer.echo("bdt deps heavy: give at least one package (or --hook)", err=True)
        raise typer.Exit(EXIT_SETUP)
    eco: heavy_mod.Ecosystem = "npm" if ecosystem == "npm" else "crates.io" if ecosystem == "crates.io" else "PyPI"
    feature_names = tuple(f for item in features or [] for f in item.split(",") if f)
    registry = heavy_mod.PublicRegistry()
    limits = heavy_mod.Limits(max_packages=max_packages, max_mb=max_mb, max_crates=max_crates)
    any_heavy = False
    for spec in packages:
        install = parse_spec(eco, spec)
        if install is not None and eco == "crates.io":
            install = dataclasses.replace(install, features=feature_names, default_features=not no_default_features)
        if install is None:
            typer.echo(f"{spec}: not a registry package, skipped")
            continue
        verdict = heavy_mod.assess(install, registry, limits)
        if verdict is None:
            typer.echo(f"{install.name}: unknown (internal, not on the public registry, or offline)")
            continue
        any_heavy = any_heavy or verdict.heavy
        typer.echo(f"{'HEAVY ' if verdict.heavy else 'ok    '}{verdict.summary}")
    raise typer.Exit(EXIT_FOUND if any_heavy else 0)


def _fix_scanner(cooldown_days: float) -> fix_mod.Scanner:
    def scan_dir(root: Path) -> ScanResult:
        try:
            lockfiles = find_lockfiles([root])
            if not lockfiles:
                return ScanResult()
            return scan(
                [read_lockfile(p) for p in lockfiles], OsvClient(), cooldown_days=cooldown_days, now=datetime.now(UTC)
            )
        except LockfileError as exc:
            typer.echo(f"bdt deps: {exc}", err=True)
            raise typer.Exit(EXIT_SETUP) from exc
        except DataError as exc:
            typer.echo(f"bdt deps: OSV could not be queried, no result: {exc}", err=True)
            raise typer.Exit(EXIT_INCOMPLETE) from exc

    return scan_dir


@deps_app.command("fix")
def fix(
    path: Annotated[
        Path | None,
        typer.Option(
            "--path",
            help="Project directory (a git repo or a folder in one) to scan and fix. Default: the current directory.",
        ),
    ] = None,
    pr: Annotated[
        bool,
        typer.Option(
            "--pr",
            help="Fix a scratch worktree of origin/<--base> and open ONE PR (label test-full, auto-complete) from it. Your own checkout is not touched.",
        ),
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Do everything in the scratch worktree, but push nothing and open no PR.")
    ] = False,
    base: Annotated[
        str, typer.Option("--base", help="Branch the fixes are based on and the PR targets (with --pr / --dry-run).")
    ] = fix_mod.DEFAULT_BASE,
    branch: Annotated[str, typer.Option("--branch", help="Branch name for the PR.")] = fix_mod.DEFAULT_BRANCH,
    issue: Annotated[
        list[str] | None, typer.Option("--issue", help="Work item / issue to link in the PR (repeatable).")
    ] = None,
    cooldown_days: Annotated[
        float, typer.Option("--cooldown-days", help="The project's dependency cooldown (see the maintenance skill).")
    ] = DEFAULT_COOLDOWN_DAYS,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable report on stdout.")] = False,
) -> None:
    """Fix vulnerable locked dependencies (uv.lock, bun.lock, Cargo.lock) with bumps that stay in the same major version:
    `bdt deps advisories`, then `uv lock --upgrade-package` / `bun audit fix` / `cargo update --precise` for every `bump`
    finding, then a re-scan. A bump that moves another package to a new major is undone. Whatever is still affected is a
    warning on stderr; the report is JSON with --json. Without --pr / --dry-run the lockfiles are edited in place.
    Exit 0 nothing is left affected, 1 something is (listed), 2 setup error, 3 incomplete (OSV, scan or PR failed)."""
    root = (path or Path.cwd()).resolve()
    if not root.is_dir():
        typer.echo(f"bdt deps: not a directory: {root}", err=True)
        raise typer.Exit(EXIT_SETUP)
    try:
        report = fix_mod.run_fix(
            root, _fix_scanner(cooldown_days), pr=pr, dry_run=dry_run, base=base, branch=branch, issues=issue or []
        )
    except RuntimeError as exc:
        typer.echo(f"bdt deps: {exc}", err=True)
        raise typer.Exit(EXIT_SETUP) from exc
    if as_json:
        typer.echo(json.dumps(dataclasses.asdict(report), indent=2))
    else:
        for item in report.fixed:
            typer.echo(f"fixed: {fix_mod._fixed_line(item)}")
        for note in report.notes:
            typer.echo(f"note: {note}")
        if report.pr:
            typer.echo(f"PR: {report.pr.url or report.pr.detail or report.pr.state}")
        if not (report.fixed or report.remaining or report.incomplete):
            typer.echo("bdt deps: nothing to fix")
    for item in report.remaining:
        typer.echo(f"WARNING {fix_mod._remaining_line(item)}", err=True)
    for reason in report.incomplete:
        typer.echo(f"WARNING {reason}", err=True)
    raise typer.Exit(report.exit_code)
