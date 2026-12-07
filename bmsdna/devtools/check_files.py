"""`bdt check-files`: the file-size and forbidden-SQL guard that used to be copy-pasted into every repo as
`scripts/check_files.py` (the `prek` skill).

- Line limits per extension. Rust counts test lines separately: `.rs` allows `line_limits[".rs"]` code lines plus
  `rust_test_lines` test lines. Test lines are every `#[cfg(test)]` item (up to the closing brace at the attribute's own
  indentation, i.e. rustfmt layout, or the `;` of `#[cfg(test)] mod tests;`) and a whole file under `tests/` or named
  `*_test.rs` / `*_tests.rs`.
- No `RIGHT JOIN`, `JOIN LATERAL` / `LATERAL JOIN` or `CROSS APPLY` in `.sql` files.

Lock files and generated code (`*.lock`, `*.lock.json`, `*.generated.*`, `*.gen.*`, a `generated/` folder) are skipped.
Configuration: `[tool.bdt.check_files]` (`[check_files]` in bdt.toml, `[workspace.metadata.bdt.check_files]` in Cargo.toml):

    [tool.bdt.check_files]
    line_limits = { ".py" = 1500 }    # merged over the defaults below
    rust_test_lines = 2000            # test lines allowed per .rs file, in addition to line_limits[".rs"]
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from bmsdna.devtools.bdt_config import load_bdt_table
from bmsdna.devtools.lint_findings import Finding

FORBIDDEN_SQL_PATTERN = re.compile(
    r"(?i)(RIGHT\s+(OUTER\s+)?JOIN|JOIN\s+LATERAL|LATERAL\s+(OUTER\s+)?JOIN|CROSS\s+APPLY)"
)

DEFAULT_LINE_LIMITS = {
    ".py": 1200,
    ".ts": 600,
    ".tsx": 900,
    ".vue": 900,
    ".sql": 1200,
    ".rs": 1000,  # code lines only: tests are counted separately (DEFAULT_RUST_TEST_LINES)
    ".sh": 100,
    ".md": 1000,
}
DEFAULT_RUST_TEST_LINES = 2000
AGENTS_MD_LIMIT = 1000
TEST_FILE_FACTOR = 1.5  # `test_*.py` / `test_*.ts` may be 50% longer
PY_WARN_LINES = 600  # a `.py` file above this (and still below its limit) gets a warning, it doesn't fail


@dataclass(slots=True)
class CheckResult:
    findings: list[Finding] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.findings


def is_skipped(path: Path) -> bool:
    """Lock files and generated code (e.g. openapi-ts output under `lib/generated/`)."""
    return (
        path.suffix == ".lock"
        or path.name.endswith(".lock.json")
        or ".generated." in path.name
        or ".gen." in path.name
        or "generated" in path.parts
    )


def rust_line_counts(path: Path, lines: list[str]) -> tuple[int, int]:
    """`(code, test)` line counts of a Rust file."""
    if "tests" in path.parts[:-1] or path.stem.endswith(("_test", "_tests")):
        return 0, len(lines)
    test = 0
    i = 0
    while i < len(lines):
        if not lines[i].strip().startswith("#[cfg(test)]"):
            i += 1
            continue
        indent = " " * (len(lines[i]) - len(lines[i].lstrip()))
        j = i + 1
        while j < len(lines) and lines[j].lstrip().startswith("#["):
            j += 1  # further attributes of the same item
        if j < len(lines) and lines[j].rstrip().endswith(";"):
            end = j
        else:
            while j < len(lines) and lines[j].rstrip() != indent + "}":
                j += 1
            end = min(j, len(lines) - 1)
        test += end - i + 1
        i = end + 1
    return len(lines) - test, test


def _limit_for(path: Path, limits: dict[str, int]) -> int | None:
    limit = limits.get(path.suffix)
    if limit is None:
        return None
    if path.name.upper() == "AGENTS.MD":
        return AGENTS_MD_LIMIT
    if path.name.startswith("test_") and path.suffix in (".py", ".ts"):
        return int(limit * TEST_FILE_FACTOR)
    return limit


def check_file(path: Path, *, limits: dict[str, int], rust_test_lines: int) -> CheckResult:
    result = CheckResult()
    if not path.is_file() or is_skipped(path):
        return result
    try:
        content = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return result  # binary file or unknown encoding

    lines = content.splitlines()
    if path.suffix == ".sql":
        for match in FORBIDDEN_SQL_PATTERN.finditer(content):
            line_no = content.count("\n", 0, match.start()) + 1
            result.findings.append(
                Finding(path, line_no, "forbidden-sql-pattern", f"Forbidden SQL pattern '{match.group(0)}'")
            )

    if path.suffix == ".rs":
        code_limit = limits.get(".rs")
        if code_limit is not None:
            code, test = rust_line_counts(path, lines)
            if code > code_limit or test > rust_test_lines:
                result.findings.append(
                    Finding(
                        path,
                        0,
                        "file-too-long",
                        f"Too long ({code} code lines, limit {code_limit}; {test} test lines, limit {rust_test_lines})",
                    )
                )
        return result

    limit = _limit_for(path, limits)
    if limit is None:
        return result
    if path.suffix == ".py" and PY_WARN_LINES < len(lines) < limit:
        result.warnings.append(f"{path} has {len(lines)} lines, which is above {PY_WARN_LINES}. Consider refactoring.")
    if len(lines) > limit:
        result.findings.append(
            Finding(path, 0, "file-too-long", f"Too long ({len(lines)} lines, limit is {limit} for {path.suffix})")
        )
    return result


def _int_table(raw: object, name: str) -> dict[str, int]:
    if not isinstance(raw, dict) or not all(isinstance(v, int) and not isinstance(v, bool) for v in raw.values()):
        raise ValueError(f"[tool.bdt.check_files] {name} must be a table of integers")
    return {str(k): v for k, v in raw.items()}


def load_limits(root: Path | None = None) -> tuple[dict[str, int], int]:
    config = load_bdt_table("check_files", root)
    limits = {**DEFAULT_LINE_LIMITS, **_int_table(config.get("line_limits", {}), "line_limits")}
    rust_test_lines = config.get("rust_test_lines", DEFAULT_RUST_TEST_LINES)
    if not isinstance(rust_test_lines, int) or isinstance(rust_test_lines, bool):
        raise ValueError("[tool.bdt.check_files] rust_test_lines must be an integer")
    return limits, rust_test_lines


def tracked_files(root: Path) -> list[Path]:
    done = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"], capture_output=True, text=True, encoding="utf-8", check=False
    )
    if done.returncode != 0:
        raise RuntimeError(f"git ls-files failed: {done.stderr.strip()[:200]}")
    return [root / name for name in done.stdout.split("\0") if name]


def run(files: list[str], *, root: Path | None = None) -> CheckResult:
    """Checks `files`; none given: every file git tracks below `root`."""
    root = root or Path.cwd()
    limits, rust_test_lines = load_limits(root)
    paths = [Path(f) for f in files] if files else tracked_files(root)
    result = CheckResult()
    for path in paths:
        one = check_file(path, limits=limits, rust_test_lines=rust_test_lines)
        result.findings.extend(one.findings)
        result.warnings.extend(one.warnings)
    return result


def print_report(result: CheckResult) -> int:
    """Prints `result` and returns the process exit code (0 clean, 1 findings)."""
    for warning in result.warnings:
        print(f"Warning: {warning}")
    if result.ok:
        return 0
    for finding in sorted(result.findings, key=lambda f: (f.path, f.line, f.rule)):
        print(f"Error: {finding.render()}")
    print("Refactor these files into smaller, nicely structured code, even if error was preexisting.")
    return 1
