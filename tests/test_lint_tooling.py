from pathlib import Path

from bmsdna.devtools import lint_tooling
from bmsdna.devtools.lint_tooling import check_tooling


def _write_pyproject(tmp_path: Path, body: str) -> None:
    (tmp_path / "pyproject.toml").write_text(body)


_FULLY_CONFIGURED = """
[project]
name = "x"
dependencies = ["pgdevkit[db]>=0.7.1"]

[dependency-groups]
dev = ["ty>=0.0.59", "ruff>=0.14.0"]
test = ["pytest>=9.1.0"]

[tool.pytest.ini_options]
pythonpath = ["."]
"""


def test_no_pyproject_is_flagged(tmp_path: Path, monkeypatch) -> None:
    # find_pyproject() walks up parent directories (like git's own search) -- stub it out so
    # this test is deterministic regardless of whether some ancestor of tmp_path (e.g. a stray
    # file under /tmp) happens to have a pyproject.toml of its own.
    monkeypatch.setattr(lint_tooling, "find_pyproject", lambda root: None)
    monkeypatch.setattr(lint_tooling, "find_cargo_manifest", lambda root: None)
    findings = check_tooling(tmp_path)
    assert [f.rule for f in findings] == ["tooling-missing-pyproject"]


def test_missing_dependencies_are_each_flagged(tmp_path: Path) -> None:
    _write_pyproject(tmp_path, "[project]\nname = 'x'\n")
    rules = {f.rule for f in check_tooling(tmp_path)}
    assert rules == {"tooling-missing-ty", "tooling-missing-ruff", "tooling-missing-pytest", "tooling-missing-prek"}


def test_pytest_declared_but_not_configured_is_flagged(tmp_path: Path) -> None:
    _write_pyproject(
        tmp_path,
        """
[project]
name = "x"

[dependency-groups]
dev = ["ty", "ruff"]
test = ["pytest"]
""",
    )
    rules = {f.rule for f in check_tooling(tmp_path)}
    assert "tooling-missing-pytest-config" in rules
    assert "tooling-missing-pytest" not in rules


def test_prek_toml_missing_is_flagged(tmp_path: Path) -> None:
    _write_pyproject(tmp_path, _FULLY_CONFIGURED)
    rules = {f.rule for f in check_tooling(tmp_path)}
    assert rules == {"tooling-missing-prek"}


def test_fully_configured_repo_is_clean(tmp_path: Path) -> None:
    _write_pyproject(tmp_path, _FULLY_CONFIGURED)
    (tmp_path / "prek.toml").write_text("")
    assert check_tooling(tmp_path) == []


def test_pytest_ini_file_satisfies_pytest_config(tmp_path: Path) -> None:
    _write_pyproject(
        tmp_path,
        """
[project]
name = "x"

[dependency-groups]
dev = ["ty", "ruff"]
test = ["pytest"]
""",
    )
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "prek.toml").write_text("")
    assert check_tooling(tmp_path) == []


_CARGO_FMT_HOOK = (
    '[[repos]]\nrepo = "local"\n\n[[repos.hooks]]\nid = "cargo-fmt"\nentry = "cargo fmt --all -- --check"\n'
)

_RUST_CARGO = """
[workspace]
members = ["crates/*"]

[workspace.lints.clippy]
all = "warn"
"""


def _rust_repo(tmp_path: Path, *, cargo: str = _RUST_CARGO, toolchain: bool = True, prek: str | None = None) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "Cargo.toml").write_text(cargo)
    if toolchain:
        (tmp_path / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "stable"\n')
    if prek is not None:
        (tmp_path / "prek.toml").write_text(prek)


def test_fully_configured_rust_repo_is_clean(tmp_path: Path) -> None:
    _rust_repo(tmp_path, prek=_CARGO_FMT_HOOK)
    assert check_tooling(tmp_path) == []


def test_rust_repo_is_not_asked_for_python_tooling(tmp_path: Path) -> None:
    _rust_repo(tmp_path)
    rules = {f.rule for f in check_tooling(tmp_path)}
    assert rules == {"tooling-missing-prek"}


def test_rust_repo_missing_everything_is_flagged(tmp_path: Path) -> None:
    _rust_repo(tmp_path, cargo='[package]\nname = "x"\n', toolchain=False)
    rules = {f.rule for f in check_tooling(tmp_path)}
    assert rules == {"tooling-missing-rust-toolchain", "tooling-missing-clippy-config", "tooling-missing-prek"}


def test_clippy_toml_counts_as_clippy_config(tmp_path: Path) -> None:
    _rust_repo(tmp_path, cargo='[package]\nname = "x"\n', prek=_CARGO_FMT_HOOK)
    (tmp_path / "clippy.toml").write_text("msrv = '1.80'\n")
    assert check_tooling(tmp_path) == []


def test_package_lints_table_counts_as_clippy_config(tmp_path: Path) -> None:
    _rust_repo(tmp_path, cargo='[package]\nname = "x"\n\n[lints.clippy]\nall = "warn"\n', prek=_CARGO_FMT_HOOK)
    assert check_tooling(tmp_path) == []


def test_prek_without_cargo_fmt_hook_is_flagged(tmp_path: Path) -> None:
    _rust_repo(tmp_path, prek='[[repos]]\nrepo = "local"\n')
    findings = check_tooling(tmp_path)
    assert [f.rule for f in findings] == ["tooling-missing-prek-cargo-fmt"]


def test_unparseable_cargo_toml_is_reported_not_raised(tmp_path: Path) -> None:
    _rust_repo(tmp_path, cargo="[package\nname =")
    rules = {f.rule for f in check_tooling(tmp_path)}  # the repo root's manifest counts even when unreadable
    assert "tooling-invalid-cargo-toml" in rules


def test_python_and_rust_repo_gets_both_checks(tmp_path: Path) -> None:
    _rust_repo(tmp_path, toolchain=False)
    _write_pyproject(tmp_path, _FULLY_CONFIGURED)
    (tmp_path / "prek.toml").write_text(_CARGO_FMT_HOOK)
    rules = {f.rule for f in check_tooling(tmp_path)}
    assert rules == {"tooling-missing-rust-toolchain"}


def test_comment_mentioning_cargo_fmt_is_not_a_hook(tmp_path: Path) -> None:
    _rust_repo(tmp_path, prek="# cargo fmt\n")
    assert [f.rule for f in check_tooling(tmp_path)] == ["tooling-missing-prek-cargo-fmt"]


def test_rustc_only_lints_do_not_count_as_clippy_config(tmp_path: Path) -> None:
    _rust_repo(tmp_path, cargo='[workspace]\n\n[workspace.lints.rust]\nunsafe_code = "forbid"\n', prek=_CARGO_FMT_HOOK)
    assert [f.rule for f in check_tooling(tmp_path)] == ["tooling-missing-clippy-config"]


def test_nested_rust_workspace_needs_its_own_prek_toml(tmp_path: Path) -> None:
    _write_pyproject(tmp_path, _FULLY_CONFIGURED)
    (tmp_path / "prek.toml").write_text("")
    (tmp_path / ".git").mkdir()
    rust = tmp_path / "native"
    rust.mkdir()
    (rust / "Cargo.toml").write_text(_RUST_CARGO)
    (rust / "rust-toolchain.toml").write_text("[toolchain]\nchannel = 'stable'\n")
    findings = check_tooling(rust)
    assert [(f.rule, f.path) for f in findings] == [("tooling-missing-prek", rust)]
