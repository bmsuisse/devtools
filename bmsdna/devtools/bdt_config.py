"""Shared lookup for the `bdt` configuration tables of the consuming repo (walks up from a start
directory the same way `git` looks for `.git`, so it works from any subdirectory of the repo). The
walk stops at the repository root (the first directory holding a `.git` dir or file), so a submodule
or nested repo never picks up the config of the repo that contains it.

Where the tables live, per directory (the nearest directory with a `pyproject.toml`, a `bdt.toml` or a `Cargo.toml` carrying
`bdt` metadata is the project root; failing that, the nearest Cargo workspace / repo root):

- `pyproject.toml`: `[tool.bdt.<key>]`
- `bdt.toml`: `[<key>]` (the same tables without the `tool.bdt` prefix; for repos with no `pyproject.toml`)
- `Cargo.toml`: `[workspace.metadata.bdt.<key>]` or `[package.metadata.bdt.<key>]` (Rust). Only a workspace
  root, a manifest carrying `bdt` metadata, or the repository root counts: a member crate's own
  `Cargo.toml` never ends the walk, so `crates/foo/` still finds the workspace above it.

A directory with several of them is read in that order; the first one that defines the key wins.
"""

from __future__ import annotations

import tomllib
from pathlib import Path


def _load_toml(path: Path) -> dict:
    with path.open("rb") as f:
        return tomllib.load(f)


def _probe_toml(path: Path) -> dict:
    """For deciding whether a manifest is the project root: an unreadable one is simply not (the loader reports it)."""
    try:
        return _load_toml(path)
    except OSError, tomllib.TOMLDecodeError:
        return {}


def _cargo_bdt(data: dict) -> dict:
    """`[workspace.metadata.bdt]` wins over `[package.metadata.bdt]`; anything that isn't a table counts as absent."""
    for section in ("workspace", "package"):
        value = ((data.get(section) or {}).get("metadata") or {}).get("bdt")
        if isinstance(value, dict):
            return value
    return {}


def _is_cargo_project_root(directory: Path, data: dict) -> bool:
    return "workspace" in data or bool(_cargo_bdt(data)) or (directory / ".git").exists()


def find_pyproject(start: Path | None = None) -> Path | None:
    start = start or Path.cwd()
    for directory in (start, *start.parents):
        candidate = directory / "pyproject.toml"
        if candidate.is_file():
            return candidate
        if (directory / ".git").exists():
            return None
    return None


def find_cargo_manifest(start: Path | None = None) -> Path | None:
    """The `Cargo.toml` of the Rust project containing `start` (workspace root, else the repo's own), or None."""
    start = start or Path.cwd()
    for directory in (start, *start.parents):
        candidate = directory / "Cargo.toml"
        if candidate.is_file() and _is_cargo_project_root(directory, _probe_toml(candidate)):
            return candidate
        if (directory / ".git").exists():
            return None
    return None


def find_project_root(start: Path | None = None) -> Path | None:
    """The folder holding the nearest `pyproject.toml`, `bdt.toml` or `Cargo.toml` with `bdt` metadata; failing that
    the nearest Cargo project root (workspace or repo root). A bare Cargo workspace never hides the config of a
    Python project around it (a PyO3 `native/` folder), but is the root of a Rust-only repo."""
    start = start or Path.cwd()
    cargo_root: Path | None = None
    for directory in (start, *start.parents):
        if (directory / "pyproject.toml").is_file() or (directory / "bdt.toml").is_file():
            return directory
        cargo = directory / "Cargo.toml"
        if cargo.is_file():
            data = _probe_toml(cargo)
            if _cargo_bdt(data):
                return directory
            if cargo_root is None and _is_cargo_project_root(directory, data):
                cargo_root = directory
        if (directory / ".git").exists():
            break
    return cargo_root


def load_bdt_table(key: str, start: Path | None = None) -> dict:
    """Load the `bdt` table for `key` (e.g. `key="envs"` -> `[tool.bdt.envs]` in pyproject.toml, `[envs]` in bdt.toml,
    `[workspace.metadata.bdt.envs]` in Cargo.toml)."""
    root = find_project_root(start)
    if root is None:
        return {}
    sources = (
        ("pyproject.toml", lambda data: (data.get("tool") or {}).get("bdt") or {}),
        ("bdt.toml", lambda data: data),
        ("Cargo.toml", _cargo_bdt),
    )
    for name, pick in sources:
        path = root / name
        if not path.is_file():
            continue
        table = pick(_load_toml(path))
        value = table.get(key) if isinstance(table, dict) else None
        if isinstance(value, dict):
            return value
    return {}
