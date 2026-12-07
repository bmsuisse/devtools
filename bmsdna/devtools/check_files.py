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
    exclude = ["_migrate/**"]         # globs relative to the project folder, for legacy or vendored code

Paths are classified relative to the project folder (the one holding pyproject.toml / bdt.toml / the workspace
Cargo.toml), so a checkout under a folder that happens to be called `tests` or `generated` behaves like any other.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from bmsdna.devtools.bdt_config import find_project_root, load_bdt_table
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


_CFG_TEST = "#[cfg(test)]"
_CLOSERS = "}])"


def _item_end(lines: list[str], header: int, indent: str) -> int:
    """Index of the last line of the item whose first line is `lines[header]`: that line itself when it is complete
    (`use a::b;`, `mod tests;`, `fn helper() {}`), else the first later line whose first character after the attribute's
    indentation is a closing bracket (`}`, `};`, `)` or `];`), which is where rustfmt puts the end of a block, a
    multi-line `use a::{...};` or a multi-line signature."""
    first = lines[header].strip()
    if first.endswith(";") or (first.endswith("}") and "{" in first and first.count("{") == first.count("}")):
        return header
    for k in range(header + 1, len(lines)):
        line = lines[k]
        closes = line.startswith(indent) and len(line) > len(indent) and line[len(indent)] in _CLOSERS
        if closes and not line.rstrip().endswith("{"):  # `) -> T {` closes the parameters, `} else {` the first branch
            return k
    return len(lines) - 1


def rust_line_counts(path: Path, lines: list[str]) -> tuple[int, int]:
    """`(code, test)` line counts of a Rust file. `path` is relative to the project folder."""
    if "tests" in path.parts[:-1] or path.stem.endswith(("_test", "_tests")):
        return 0, len(lines)
    test = 0
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped.startswith(_CFG_TEST):
            i += 1
            continue
        indent = lines[i][: len(lines[i]) - len(lines[i].lstrip())]
        rest = stripped[len(_CFG_TEST) :].strip()
        header = i
        if not rest or rest.startswith("#["):
            header = i + 1
            while header < len(lines) and lines[header].lstrip().startswith("#["):
                header += 1  # further attributes of the same item
        if header >= len(lines):
            test += len(lines) - i
            break
        end = _item_end(lines, header, indent)
        test += end - i + 1
        i = end + 1
    return len(lines) - test, test


def _limit_for(rel: Path, limits: dict[str, int]) -> int | None:
    limit = limits.get(rel.suffix)
    if limit is None:
        return None
    if rel.name.upper() == "AGENTS.MD":
        return AGENTS_MD_LIMIT
    if rel.name.startswith("test_") and rel.suffix in (".py", ".ts"):
        return int(limit * TEST_FILE_FACTOR)
    return limit


def check_file(path: Path, *, limits: dict[str, int], rust_test_lines: int, rel: Path | None = None) -> CheckResult:
    """`path` is read; `rel` (default: `path`) is the project-relative path used to classify and report it."""
    rel = rel or path
    result = CheckResult()
    if not path.is_file() or is_skipped(rel):
        return result
    try:
        content = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return result  # binary file or unknown encoding

    lines = content.splitlines()
    if rel.suffix == ".sql":
        for match in FORBIDDEN_SQL_PATTERN.finditer(content):
            line_no = content.count("\n", 0, match.start()) + 1
            result.findings.append(
                Finding(rel, line_no, "forbidden-sql-pattern", f"Forbidden SQL pattern '{match.group(0)}'")
            )

    if rel.suffix == ".rs":
        code_limit = limits.get(".rs")
        if code_limit is not None:
            code, test = rust_line_counts(rel, lines)
            if code > code_limit or test > rust_test_lines:
                result.findings.append(
                    Finding(
                        rel,
                        0,
                        "file-too-long",
                        f"Too long ({code} code lines, limit {code_limit}; {test} test lines, limit {rust_test_lines})",
                    )
                )
        return result

    limit = _limit_for(rel, limits)
    if limit is None:
        return result
    if rel.suffix == ".py" and PY_WARN_LINES < len(lines) < limit:
        result.warnings.append(f"{rel} has {len(lines)} lines, which is above {PY_WARN_LINES}. Consider refactoring.")
    if len(lines) > limit:
        result.findings.append(
            Finding(rel, 0, "file-too-long", f"Too long ({len(lines)} lines, limit is {limit} for {rel.suffix})")
        )
    return result


def _int_table(raw: object, name: str) -> dict[str, int]:
    if not isinstance(raw, dict) or not all(isinstance(v, int) and not isinstance(v, bool) for v in raw.values()):
        raise ValueError(f"[tool.bdt.check_files] {name} must be a table of integers")
    return {str(k): v for k, v in raw.items()}


@dataclass(frozen=True, slots=True)
class Config:
    limits: dict[str, int]
    rust_test_lines: int
    exclude: tuple[str, ...]


def load_config(root: Path | None = None) -> Config:
    table = load_bdt_table("check_files", root)
    limits = {**DEFAULT_LINE_LIMITS, **_int_table(table.get("line_limits", {}), "line_limits")}
    rust_test_lines = table.get("rust_test_lines", DEFAULT_RUST_TEST_LINES)
    if not isinstance(rust_test_lines, int) or isinstance(rust_test_lines, bool):
        raise ValueError("[tool.bdt.check_files] rust_test_lines must be an integer")
    exclude = table.get("exclude", [])
    if not isinstance(exclude, list) or not all(isinstance(g, str) for g in exclude):
        raise ValueError("[tool.bdt.check_files] exclude must be a list of glob strings")
    return Config(limits, rust_test_lines, tuple(exclude))


def load_limits(root: Path | None = None) -> tuple[dict[str, int], int]:
    config = load_config(root)
    return config.limits, config.rust_test_lines


def tracked_files(root: Path) -> list[Path]:
    done = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"], capture_output=True, text=True, encoding="utf-8", check=False
    )
    if done.returncode != 0:
        raise RuntimeError(f"git ls-files failed: {done.stderr.strip()[:200]}")
    return [root / name for name in done.stdout.split("\0") if name]


def _relative(path: Path, base: Path) -> Path:
    """`path` relative to the project folder `base`; a file outside it keeps its own spelling."""
    try:
        return path.resolve().relative_to(base)
    except ValueError:
        return path


def _is_excluded(rel: Path, globs: tuple[str, ...]) -> bool:
    posix = PurePosixPath(rel.as_posix())
    return any(posix.full_match(g) for g in globs)


def run(files: list[str], *, root: Path | None = None) -> CheckResult:
    """Checks `files` (paths relative to `root`, the current directory by default); none given: every file git tracks
    below `root`. Each file is classified by its path relative to the project folder."""
    root = root or Path.cwd()
    config = load_config(root)
    base = (find_project_root(root) or root).resolve()
    paths = [Path(f) for f in files] if files else tracked_files(root)
    result = CheckResult()
    for path in paths:
        full = path if path.is_absolute() else root / path
        rel = _relative(full, base)
        if _is_excluded(rel, config.exclude):
            continue
        one = check_file(full, limits=config.limits, rust_test_lines=config.rust_test_lines, rel=rel)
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
