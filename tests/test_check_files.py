from pathlib import Path

import pytest
from typer.testing import CliRunner

from bmsdna.devtools.check_files import check_file, load_limits, run, rust_line_counts
from bmsdna.devtools.cli import app

LIMITS, RUST_TESTS = load_limits(Path("/nonexistent-so-defaults"))


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _check(path: Path):
    return check_file(path, limits=LIMITS, rust_test_lines=RUST_TESTS)


def test_python_file_over_the_limit_fails(tmp_path: Path) -> None:
    result = _check(_write(tmp_path / "a.py", "x = 1\n" * 1201))
    assert [f.rule for f in result.findings] == ["file-too-long"]


def test_python_file_at_the_limit_passes_and_warns_above_600_lines(tmp_path: Path) -> None:
    result = _check(_write(tmp_path / "a.py", "x = 1\n" * 700))
    assert result.ok
    assert len(result.warnings) == 1


def test_test_files_get_fifty_percent_more(tmp_path: Path) -> None:
    assert _check(_write(tmp_path / "test_a.py", "x = 1\n" * 1700)).ok
    assert not _check(_write(tmp_path / "test_b.py", "x = 1\n" * 1801)).ok
    assert not _check(_write(tmp_path / "b.py", "x = 1\n" * 1300)).ok


def test_agents_md_is_limited_to_1000_lines(tmp_path: Path) -> None:
    assert not _check(_write(tmp_path / "AGENTS.md", "x\n" * 1001)).ok
    assert _check(_write(tmp_path / "other" / "AGENTS.md", "x\n" * 1000)).ok


def test_unknown_extensions_have_no_limit(tmp_path: Path) -> None:
    assert _check(_write(tmp_path / "data.csv", "1\n" * 100_000)).ok


@pytest.mark.parametrize("name", ["uv.lock", "x.lock.json", "api.generated.ts", "api.gen.ts", "generated/api.ts"])
def test_lock_and_generated_files_are_skipped(tmp_path: Path, name: str) -> None:
    assert _check(_write(tmp_path / name, "x\n" * 5000)).ok


def test_binary_file_is_skipped(tmp_path: Path) -> None:
    path = tmp_path / "a.py"
    path.write_bytes(b"\xff\xfe\x00" * 10)
    assert _check(path).ok


@pytest.mark.parametrize(
    "sql",
    [
        "select 1 right join b",
        "select 1 RIGHT OUTER JOIN b",
        "x join lateral (y)",
        "lateral outer join",
        "cross apply f",
    ],
)
def test_forbidden_sql_patterns_are_reported_with_their_line(tmp_path: Path, sql: str) -> None:
    result = _check(_write(tmp_path / "q.sql", f"select 1;\n{sql}\n"))
    assert [(f.rule, f.line) for f in result.findings] == [("forbidden-sql-pattern", 2)]


def test_plain_joins_are_fine(tmp_path: Path) -> None:
    assert _check(_write(tmp_path / "q.sql", "select * from a left join b using (id) inner join c using (id)\n")).ok


def test_forbidden_patterns_only_apply_to_sql_files(tmp_path: Path) -> None:
    assert _check(_write(tmp_path / "a.py", "# right join\n")).ok


# --- Rust ---------------------------------------------------------------------------------------------------------


def _rust(code: int, tests: int) -> str:
    body = "fn a() {}\n" * code
    if tests:
        body += (
            "#[cfg(test)]\nmod tests {\n    use super::*;\n"
            + "    #[test]\n    fn t() {}\n" * ((tests - 4) // 2)
            + "}\n"
        )
    return body


def test_rust_counts_cfg_test_items_as_test_lines() -> None:
    lines = _rust(10, 24).splitlines()
    assert rust_line_counts(Path("src/lib.rs"), lines) == (10, 24)


def test_rust_files_under_tests_or_named_test_are_all_test_lines() -> None:
    assert rust_line_counts(Path("tests/api.rs"), ["x"] * 7) == (0, 7)
    assert rust_line_counts(Path("src/parser_tests.rs"), ["x"] * 7) == (0, 7)
    assert rust_line_counts(Path("src/latest.rs"), ["x"] * 7) == (7, 0)


def test_rust_external_test_module_counts_its_two_lines() -> None:
    lines = ["fn a() {}", "#[cfg(test)]", "mod tests;", "fn b() {}"]
    assert rust_line_counts(Path("src/lib.rs"), lines) == (2, 2)


def test_rust_nested_cfg_test_ends_at_its_own_indentation() -> None:
    lines = [
        "mod outer {",
        "    #[cfg(test)]",
        "    mod tests {",
        "        fn t() {}",
        "    }",
        "    fn code() {}",
        "}",
    ]
    assert rust_line_counts(Path("src/lib.rs"), lines) == (3, 4)


def test_rust_stacked_attributes_belong_to_the_test_item() -> None:
    lines = ["#[cfg(test)]", "#[allow(dead_code)]", "mod tests {", "}", "fn a() {}"]
    assert rust_line_counts(Path("src/lib.rs"), lines) == (1, 4)


def test_rust_900_code_plus_1500_test_lines_pass(tmp_path: Path) -> None:
    assert _check(_write(tmp_path / "src" / "lib.rs", _rust(900, 1500))).ok


def test_rust_too_many_code_lines_fail(tmp_path: Path) -> None:
    result = _check(_write(tmp_path / "src" / "lib.rs", _rust(1001, 100)))
    assert [f.rule for f in result.findings] == ["file-too-long"]
    assert "1001 code lines" in result.findings[0].message


def test_rust_too_many_test_lines_fail(tmp_path: Path) -> None:
    result = _check(_write(tmp_path / "src" / "lib.rs", _rust(100, 2100)))
    assert [f.rule for f in result.findings] == ["file-too-long"]
    assert "test lines, limit 2000" in result.findings[0].message


def test_rust_integration_test_file_may_have_2000_lines(tmp_path: Path) -> None:
    assert _check(_write(tmp_path / "tests" / "api.rs", "#[test]\nfn t() {}\n" * 1000)).ok
    assert not _check(_write(tmp_path / "tests" / "big.rs", "x\n" * 2001)).ok


# --- configuration and CLI -------------------------------------------------------------------------------------------


def test_config_overrides_limits_and_rust_test_lines(tmp_path: Path) -> None:
    (tmp_path / "bdt.toml").write_text('[check_files]\nline_limits = { ".py" = 10 }\nrust_test_lines = 5\n')
    limits, rust_tests = load_limits(tmp_path)
    assert limits[".py"] == 10
    assert limits[".ts"] == 600  # untouched defaults stay
    assert rust_tests == 5


def test_invalid_config_is_a_value_error(tmp_path: Path) -> None:
    (tmp_path / "bdt.toml").write_text('[check_files]\nline_limits = { ".py" = "many" }\n')
    with pytest.raises(ValueError, match="line_limits"):
        load_limits(tmp_path)


def test_run_without_files_checks_the_files_git_tracks(tmp_path: Path) -> None:
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _write(tmp_path / "tracked.py", "x = 1\n" * 1300)
    _write(tmp_path / "untracked.py", "x = 1\n" * 1300)
    subprocess.run(["git", "-C", str(tmp_path), "add", "tracked.py"], check=True)
    result = run([], root=tmp_path)
    assert [f.path.name for f in result.findings] == ["tracked.py"]


def test_cli_exit_codes_and_output(tmp_path: Path) -> None:
    good = _write(tmp_path / "ok.py", "x = 1\n")
    bad = _write(tmp_path / "bad.py", "x = 1\n" * 1300)
    runner = CliRunner()
    assert runner.invoke(app, ["check-files", str(good)]).exit_code == 0
    failed = runner.invoke(app, ["check-files", str(good), str(bad)])
    assert failed.exit_code == 1
    assert "bad.py" in failed.output
    assert "Refactor these files" in failed.output


def test_rust_single_line_cfg_test_item_does_not_swallow_the_production_code_after_it() -> None:
    lines = ["#[cfg(test)]", "fn helper() {}", *["fn prod() {}"] * 1001]
    assert rust_line_counts(Path("src/lib.rs"), lines) == (1001, 2)


def test_rust_multiline_cfg_test_use_ends_at_its_closing_line() -> None:
    lines = ["#[cfg(test)]", "use a::{", "    b,", "    c,", "};", *["fn prod() {}"] * 5]
    assert rust_line_counts(Path("src/lib.rs"), lines) == (5, 5)


def test_rust_multiline_cfg_test_signature_and_const() -> None:
    lines = [
        "#[cfg(test)]",
        "fn helper(",
        "    a: u8,",
        ") -> u8 {",
        "    a",
        "}",
        "#[cfg(test)]",
        "const X: &[u8] = &[",
        "    1,",
        "];",
        "fn prod() {}",
    ]
    assert rust_line_counts(Path("src/lib.rs"), lines) == (1, 10)


def test_rust_cfg_test_with_the_item_on_the_same_line() -> None:
    lines = ["#[cfg(test)] fn helper() {}", "fn prod() {}"]
    assert rust_line_counts(Path("src/lib.rs"), lines) == (1, 1)


def test_rust_unterminated_cfg_test_runs_to_the_end_of_the_file() -> None:
    assert rust_line_counts(Path("src/lib.rs"), ["fn a() {}", "#[cfg(test)]", "mod tests {", "    fn t() {}"]) == (1, 3)


@pytest.mark.parametrize("folder", ["tests", "generated"])
def test_the_checkouts_own_location_does_not_change_the_result(tmp_path: Path, folder: str) -> None:
    project = tmp_path / folder / "project"
    _write(project / "bdt.toml", "")
    _write(project / "src" / "lib.rs", _rust(1001, 0))
    _write(project / "src" / "big.py", "x = 1\n" * 1300)
    relative = run(["src/lib.rs", "src/big.py"], root=project)
    tracked = run([], root=project) if (project / ".git").exists() else None
    assert sorted(f.path.as_posix() for f in relative.findings) == ["src/big.py", "src/lib.rs"]
    assert tracked is None


def test_exclude_globs_are_relative_to_the_project_folder(tmp_path: Path) -> None:
    _write(tmp_path / "bdt.toml", '[check_files]\nexclude = ["_migrate/**", "**/legacy.py"]\n')
    _write(tmp_path / "_migrate" / "old.sql", "x\n" * 5000)
    _write(tmp_path / "src" / "legacy.py", "x = 1\n" * 5000)
    _write(tmp_path / "src" / "new.py", "x = 1\n" * 5000)
    result = run(["_migrate/old.sql", "src/legacy.py", "src/new.py"], root=tmp_path)
    assert [f.path.as_posix() for f in result.findings] == ["src/new.py"]


def test_invalid_exclude_is_a_value_error(tmp_path: Path) -> None:
    (tmp_path / "bdt.toml").write_text("[check_files]\nexclude = 'x'\n")
    with pytest.raises(ValueError, match="exclude"):
        load_limits(tmp_path)
