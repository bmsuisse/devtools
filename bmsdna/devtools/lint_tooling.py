"""`bdt lint`'s tooling-config check (bmsuisse/skills#52): a Python repo must
declare `ty`, `ruff` and `pytest` and have `pytest` + `prek` (see the `prek` skill)
actually configured; a Rust repo (a `Cargo.toml` project root) must pin its toolchain
(`rust-toolchain.toml`), configure clippy (`[lints]` / `[workspace.lints]` or a `clippy.toml`)
and run `cargo fmt` from `prek.toml`. A repo with both (PyO3/maturin) gets both checks.
Never a hard block on its own -- see lint.py for how a CLI flag or
`[tool.bdt.lint] skip_tooling_check` bypasses it.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from bmsdna.devtools.bdt_config import find_cargo_manifest, find_pyproject
from bmsdna.devtools.lint_findings import Finding

_REQUIRED_DEPENDENCIES = ("ty", "ruff", "pytest")
_DEP_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")


def _dep_name(spec: str) -> str:
    """`"pgdevkit[db]>=0.7.1"` -> `"pgdevkit"`, `"ty>=0.0.59"` -> `"ty"`."""
    match = _DEP_NAME_RE.match(spec.strip())
    return (match.group(0) if match else spec).lower()


def _declared_dependencies(data: dict) -> set[str]:
    names: set[str] = set()
    project = data.get("project", {}) or {}
    for dep in project.get("dependencies", []) or []:
        names.add(_dep_name(dep))
    for group in (project.get("optional-dependencies") or {}).values():
        for dep in group or []:
            names.add(_dep_name(dep))
    for group in (data.get("dependency-groups") or {}).values():
        for dep in group or []:
            if isinstance(dep, str):
                names.add(_dep_name(dep))
    return names


def _prek_finding(project_dir: Path) -> list[Finding]:
    if (project_dir / "prek.toml").is_file():
        return []
    return [
        Finding(
            project_dir,
            0,
            "tooling-missing-prek",
            "No prek.toml found -- set up prek for formatting/pre-commit hooks (see the `prek` skill).",
        )
    ]


def _check_python(pyproject_path: Path) -> list[Finding]:
    with pyproject_path.open("rb") as f:
        data = tomllib.load(f)

    declared = _declared_dependencies(data)
    findings: list[Finding] = []

    findings.extend(
        Finding(
            pyproject_path,
            0,
            f"tooling-missing-{tool}",
            f"'{tool}' isn't declared as a dependency in pyproject.toml.",
        )
        for tool in _REQUIRED_DEPENDENCIES
        if tool not in declared
    )

    if "pytest" in declared:
        repo_root = pyproject_path.parent
        pytest_configured = (
            data.get("tool", {}).get("pytest", {}).get("ini_options") is not None
            or (repo_root / "pytest.ini").is_file()
            or (repo_root / "setup.cfg").is_file()
        )
        if not pytest_configured:
            findings.append(
                Finding(
                    pyproject_path,
                    0,
                    "tooling-missing-pytest-config",
                    "pytest is declared but not configured -- add a [tool.pytest.ini_options] table to pyproject.toml "
                    "(or a pytest.ini/setup.cfg).",
                )
            )
    return findings


def _runs_cargo_fmt(prek_toml: Path) -> bool:
    """A hook entry (not a comment) running `cargo fmt` / `rustfmt`; an unparseable file counts as not running it."""
    try:
        with prek_toml.open("rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError:
        return False
    entries = (
        str(hook.get("entry", ""))
        for repo in data.get("repos") or []
        for hook in repo.get("hooks") or []
        if isinstance(hook, dict)
    )
    return any("cargo fmt" in entry or "rustfmt" in entry for entry in entries)


def _check_rust(cargo_path: Path) -> list[Finding]:
    project_dir = cargo_path.parent
    try:
        with cargo_path.open("rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as error:
        return [Finding(cargo_path, 0, "tooling-invalid-cargo-toml", f"Cargo.toml can't be parsed: {error}")]

    findings: list[Finding] = []
    if not any((project_dir / name).is_file() for name in ("rust-toolchain.toml", "rust-toolchain")):
        findings.append(
            Finding(
                project_dir,
                0,
                "tooling-missing-rust-toolchain",
                "No rust-toolchain.toml found -- pin the toolchain (channel plus the rustfmt and clippy components) so "
                "local runs and CI use the same compiler.",
            )
        )

    clippy_configured = (
        "clippy" in (data.get("lints") or {})
        or "clippy" in ((data.get("workspace") or {}).get("lints") or {})
        or any((project_dir / name).is_file() for name in ("clippy.toml", ".clippy.toml"))
    )
    if not clippy_configured:
        findings.append(
            Finding(
                cargo_path,
                0,
                "tooling-missing-clippy-config",
                "clippy isn't configured -- add a [workspace.lints] (or [lints]) table to Cargo.toml, or a clippy.toml.",
            )
        )

    prek_toml = project_dir / "prek.toml"
    if prek_toml.is_file() and not _runs_cargo_fmt(prek_toml):
        findings.append(
            Finding(
                prek_toml,
                0,
                "tooling-missing-prek-cargo-fmt",
                "prek.toml has no `cargo fmt` hook -- add a local hook running `cargo fmt --all -- --check`.",
            )
        )
    return findings


def check_tooling(root: Path) -> list[Finding]:
    pyproject_path = find_pyproject(root)
    cargo_path = find_cargo_manifest(root)
    if pyproject_path is None and cargo_path is None:
        return [
            Finding(
                root,
                0,
                "tooling-missing-pyproject",
                "No pyproject.toml or Cargo.toml found -- can't verify the project's tooling (Python: ty/ruff/pytest; "
                "Rust: rust-toolchain/clippy/cargo fmt) is declared/configured.",
            )
        ]

    findings: list[Finding] = []
    if pyproject_path is not None:
        findings.extend(_check_python(pyproject_path))
    if cargo_path is not None:
        findings.extend(_check_rust(cargo_path))
    # each project is checked against its own prek.toml: a Rust workspace nested in a Python repo is not
    # covered by the parent's
    project_dirs = dict.fromkeys(m.parent for m in (pyproject_path, cargo_path) if m is not None)
    for project_dir in project_dirs:
        findings.extend(_prek_finding(project_dir))
    return findings
