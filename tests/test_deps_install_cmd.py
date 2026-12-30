from pathlib import Path

import pytest

from bmsdna.devtools.deps.install_cmd import Install, installs


def names(command: str) -> list[tuple[str, str]]:
    return [(i.ecosystem, i.name) for i in installs(command)]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("uv add Foo_Bar[extra]>=1 baz", [("PyPI", "foo-bar"), ("PyPI", "baz")]),
        ("uv add --dev pytest", [("PyPI", "pytest")]),
        ("uv pip install requests", [("PyPI", "requests")]),
        ("pip install requests", [("PyPI", "requests")]),
        ("python3 -m pip install requests", [("PyPI", "requests")]),
        ("uv run --with rich python x.py", [("PyPI", "rich")]),
        ("uvx --with=rich ruff", [("PyPI", "rich")]),
        ("bun add -d vite @scope/pkg@1.2.3", [("npm", "vite"), ("npm", "@scope/pkg")]),
        ("npm install --save left-pad", [("npm", "left-pad")]),
        ("pnpm add react", [("npm", "react")]),
        ("bunx puppeteer browsers install chrome", [("npm", "puppeteer")]),
        ("npx -y cowsay hi", [("npm", "cowsay")]),
        ("cd app && FOO=1 bun install zod && bun run build", [("npm", "zod")]),
        ("if true; then uv add x; fi", [("PyPI", "x")]),
        ("timeout 30 pip install requests", [("PyPI", "requests")]),
        ("bun add zod 2>&1 | tail -3", [("npm", "zod")]),
        ("bun add > log.txt 2>&1 zod && uv add x", [("npm", "zod"), ("PyPI", "x")]),
        ("uv add 'torch>=2' 2>/dev/null", [("PyPI", "torch")]),
    ],
)
def test_finds_installed_packages(command: str, expected: list[tuple[str, str]]) -> None:
    assert names(command) == expected


@pytest.mark.parametrize(
    "command",
    [
        "uv sync",
        "bun install",
        "cd app && bun install --frozen-lockfile 2>&1 | tail -3",
        "bun install >> log.txt 2> err.txt",
        "pip install -r requirements.txt",
        "uv pip install -r requirements.txt -c constraints.txt",
        "uv add -r requirements.txt --index-url https://x.example/simple",
        "pip install ./local-pkg",
        "uv add git+https://github.com/x/y",
        "bun add github:user/repo",
        "bun add ./pkg.tgz",
        "pipx install jsdom",
        "echo 'bun add puppeteer'",
        "git commit -m 'uv add torch'",
        "uv remove torch",
    ],
)
def test_ignores_everything_else(command: str) -> None:
    assert installs(command) == []


def test_exact_pins_are_kept() -> None:
    assert installs("uv add 'foo==1.2.3'") == [Install("PyPI", "foo", "1.2.3", "foo==1.2.3")]
    assert installs("bun add foo@2.0.0")[0].version == "2.0.0"
    assert installs("bun add foo@^2.0.0")[0].version is None
    assert installs("uv add 'foo>=1'")[0].version is None


def test_bunx_of_a_tool_in_node_modules_installs_nothing(tmp_path):
    (tmp_path / "node_modules" / ".bin").mkdir(parents=True)
    (tmp_path / "node_modules" / ".bin" / "biome.exe").touch()
    (tmp_path / "app").mkdir()
    assert installs("cd app && bunx biome check . | tail -4", str(tmp_path)) == []
    assert installs("bun x biome check", str(tmp_path / "app")) == []
    assert [i.name for i in installs("bunx cowsay hi", str(tmp_path))] == ["cowsay"]
    assert installs("npx -p cowsay biome", str(tmp_path)) != []
    assert installs("bunx biome -p tsconfig.json", str(tmp_path)) == []
    (tmp_path / "app" / "node_modules" / ".bin").mkdir(parents=True)
    (tmp_path / "app" / "node_modules" / ".bin" / "tsc").touch()
    assert installs("cd .. && bunx tsc", str(tmp_path / "app")) != []
    assert installs("cd $DIR && bunx tsc", str(tmp_path / "app")) != []


def test_npx_package_flag_names_what_is_fetched(tmp_path: Path) -> None:
    assert [i.name for i in installs("npx --package=@biomejs/biome biome check .", str(tmp_path))] == ["@biomejs/biome"]
    assert [i.name for i in installs("npx -p @biomejs/biome biome check .", str(tmp_path))] == ["@biomejs/biome"]
    assert [i.name for i in installs("npx -p biome other", str(tmp_path))] == ["biome"]
