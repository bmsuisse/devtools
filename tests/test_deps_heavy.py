import json
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from bmsdna.devtools.cli import app
from bmsdna.devtools.deps import heavy
from bmsdna.devtools.deps.heavy import MB, Limits, added_in_edit, check, hook_answer, private_scopes, run_hook
from bmsdna.devtools.deps.install_cmd import installs

runner = CliRunner()


class FakeRegistry:
    """PyPI: `py` maps requirement -> [(package, MB)]; npm: `npm` maps package -> registry metadata."""

    def __init__(
        self, py: dict[str, list[tuple[str, int]]] | None = None, npm: dict[str, dict[str, Any]] | None = None
    ):
        self.py = py or {}
        self.npm = npm or {}
        self.resolved: list[str] = []
        self.npm_calls: list[str] = []

    def pypi_resolve(self, spec: str, timeout: float) -> list[tuple[str, str]] | None:
        self.resolved.append(spec)
        tree = self.py.get(spec.split("==")[0])
        return None if tree is None else [(n, "1.0") for n, _ in tree]

    def pypi_artifact_size(self, name: str, version: str) -> int:
        return next(mb for tree in self.py.values() for n, mb in tree if n == name) * MB

    def npm_meta(self, name: str, version: str | None) -> dict[str, Any] | None:
        self.npm_calls.append(name)
        return self.npm.get(name)


def npm_pkg(deps: list[str], mb: int = 1) -> dict[str, Any]:
    return {"dist": {"unpackedSize": mb * MB}, "dependencies": dict.fromkeys(deps, "^1")}


def verdicts(command: str, registry: FakeRegistry, cwd: str = "/nonexistent") -> list[heavy.Verdict]:
    return check(installs(command), cwd, registry)


def test_small_python_tree_is_quiet() -> None:
    reg = FakeRegistry(py={"fastapi": [(f"p{i}", 2) for i in range(10)]})
    assert verdicts("uv add fastapi", reg) == []


def test_many_packages_is_heavy() -> None:
    reg = FakeRegistry(py={"chatty": [(f"p{i}", 1) for i in range(heavy.MAX_PACKAGES + 1)]})
    (v,) = verdicts("uv add chatty", reg)
    assert v.summary.startswith("chatty: about 31 packages")


def test_big_download_is_heavy_and_names_the_largest() -> None:
    reg = FakeRegistry(py={"fat": [("fat", 400), ("small", 1)]})
    (v,) = verdicts("pip install fat", reg)
    assert "400 MB" in v.summary and "largest: fat 400 MB" in v.summary


def test_unresolvable_package_is_not_known_to_be_heavy() -> None:
    assert verdicts("uv add nonsense", FakeRegistry()) == []


def test_pinned_version_is_resolved_as_typed() -> None:
    reg = FakeRegistry(py={"fat": [("fat", 1)]})
    verdicts("uv add 'fat==2.0'", reg)
    assert reg.resolved == ["fat==2.0"]


class NoNetwork(FakeRegistry):
    def pypi_resolve(self, spec: str, timeout: float) -> list[tuple[str, str]] | None:
        pytest.fail("no network for this package")

    def npm_meta(self, name: str, version: str | None) -> dict[str, Any] | None:
        pytest.fail("no network for this package")


@pytest.mark.parametrize("command", ["uv add torch", "uv pip install nvidia-cudnn-cu12", "bun add electron"])
def test_known_giants_need_no_network(command: str) -> None:
    assert len(verdicts(command, NoNetwork())) == 1


@pytest.mark.parametrize("command", ["uv add pandas", "pip install polars", "uv add Polars[pyarrow]>=1"])
def test_dataframe_libraries_point_to_duckdb(command: str) -> None:
    (v,) = verdicts(command, NoNetwork())
    assert "DuckDB" in v.summary


def test_pandas_on_npm_is_not_a_dataframe_library() -> None:
    reg = FakeRegistry(npm={"pandas": npm_pkg([])})
    assert verdicts("bun add pandas", reg) == []


def test_internal_packages_are_never_looked_up() -> None:
    assert verdicts("uv add bmsdna-devtools pgdevkit", NoNetwork()) == []
    assert verdicts("bun add @bmsuisse/ui", NoNetwork()) == []


def test_already_declared_dependency_is_not_asked_again(tmp_path: Path) -> None:
    reg = FakeRegistry(py={"fat": [("fat", 400)]})
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["fat>=1", "pandas"]\n')
    sub = tmp_path / "svc"
    sub.mkdir()
    assert verdicts("uv add fat pandas", reg, cwd=str(sub)) == []
    assert len(verdicts("uv add fat", reg, cwd="/nonexistent")) == 1


def test_npm_tree_counts_transitive_dependencies() -> None:
    children = [f"c{i}" for i in range(heavy.MAX_PACKAGES)]
    reg = FakeRegistry(npm={"app": npm_pkg(children), **{c: npm_pkg([]) for c in children}})
    (v,) = verdicts("bun add app", reg)
    assert "31" in v.summary and "(estimate)" in v.summary


def test_npm_walk_stops_once_over_the_limit() -> None:
    tree = {"app": npm_pkg(["l1a", "l1b"])}
    for i in range(1, 40):
        for suffix in "ab":
            tree[f"l{i}{suffix}"] = npm_pkg([f"l{i + 1}a", f"l{i + 1}b"])
    reg = FakeRegistry(npm=tree)
    assert verdicts("bun add app", reg)
    assert len(reg.npm_calls) < 120


def test_small_or_unknown_npm_packages_are_quiet() -> None:
    reg = FakeRegistry(npm={"app": npm_pkg(["a", "b"]), "a": npm_pkg([]), "b": npm_pkg([])})
    assert verdicts("bun add app", reg) == []
    assert verdicts("bun add nothing-here", reg) == []


def test_expired_deadline_gives_up_quietly() -> None:
    reg = FakeRegistry(npm={"app": npm_pkg([])})
    limits = Limits(deadline=time.monotonic() - 1)
    assert check(installs("bun add app"), "/nonexistent", reg, limits) == []


def test_pypi_sizes_after_the_deadline_count_as_zero() -> None:
    class Late(FakeRegistry):
        def pypi_artifact_size(self, name: str, version: str) -> int:
            pytest.fail("deadline passed")

    reg = Late(py={"a": [("a", 1)]})
    (install,) = installs("uv add a")
    tree = heavy._pypi_tree(reg, install, Limits(deadline=time.monotonic() - 1))
    assert tree == [("a", 0)]


def test_npm_scope_with_a_configured_registry_is_not_looked_up(tmp_path: Path) -> None:
    (tmp_path / ".npmrc").write_text("@acme:registry=https://npm.example.com/\n")
    assert verdicts("bun add @acme/secret", NoNetwork(), cwd=str(tmp_path)) == []
    (tmp_path / "bunfig.toml").write_text('[install.scopes]\n"@corp" = { url = "https://x" }\n')
    assert private_scopes(str(tmp_path)) == {"@acme", "@corp"}


def test_pypi_resolution_ignores_configured_indexes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UV_INDEX_PRIVATE_PASSWORD", "x")
    monkeypatch.setenv("UV_DEFAULT_INDEX", "https://private.example.com/simple")
    monkeypatch.setenv("PIP_EXTRA_INDEX_URL", "https://private.example.com/simple")
    monkeypatch.setenv("UV_CACHE_DIR", "/tmp/cache")
    env = heavy._public_index_env()
    assert env["UV_CACHE_DIR"] == "/tmp/cache"
    assert not [k for k in env if "INDEX" in k]


def test_manifest_edits_name_only_new_packages(tmp_path: Path) -> None:
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text('[project]\nname = "app"\nrequires-python = ">=3.11"\ndependencies = [\n  "old>=1",\n]\n')
    new = 'dependencies = [\n  "old>=1",\n  "fat>=2",\n  "bare",\n]'
    added = added_in_edit({"file_path": str(manifest), "new_string": new})
    assert [i.name for i in added] == ["fat", "bare"]
    assert added_in_edit({"file_path": str(tmp_path / "README.md"), "new_string": new}) == []


def test_package_json_edit_skips_version_and_engines(tmp_path: Path) -> None:
    text = (
        '{"version": "1.0.0", "engines": {"node": ">=18"}, '
        '"dependencies": {"left-pad": "^1.3.0", "@scope/x": "latest"}}'
    )
    added = added_in_edit({"file_path": str(tmp_path / "package.json"), "content": text})
    assert [i.name for i in added] == ["left-pad", "@scope/x"]


def test_requirements_edit_is_checked(tmp_path: Path) -> None:
    added = added_in_edit({"file_path": str(tmp_path / "requirements-dev.txt"), "content": "pandas>=2\n# note\n"})
    assert [i.name for i in added] == ["pandas"]


def test_hook_answers_ask_for_a_heavy_install() -> None:
    payload = {"tool_name": "Bash", "cwd": "/nonexistent", "tool_input": {"command": "uv add torch"}}
    out = hook_answer(payload, FakeRegistry)
    assert out is not None
    body = out["hookSpecificOutput"]
    assert body["hookEventName"] == "PreToolUse" and body["permissionDecision"] == "ask"
    assert "torch" in body["permissionDecisionReason"]


def test_hook_is_silent_for_other_commands_and_garbage() -> None:
    payload = {"tool_name": "Bash", "tool_input": {"command": "uv sync && git status"}}
    assert hook_answer(payload, FakeRegistry) is None
    assert run_hook("not json", FakeRegistry) == ""
    assert run_hook("[1, 2]", FakeRegistry) == ""


def test_cli_hook_prints_the_answer_and_exits_zero() -> None:
    payload = json.dumps({"tool_name": "Bash", "cwd": "/nonexistent", "tool_input": {"command": "uv add torch"}})
    result = runner.invoke(app, ["deps", "heavy", "--hook"], input=payload)
    assert result.exit_code == 0
    assert json.loads(result.output)["hookSpecificOutput"]["permissionDecision"] == "ask"
    assert runner.invoke(app, ["deps", "heavy", "--hook"], input="x").output == ""


def test_cli_exit_codes() -> None:
    assert runner.invoke(app, ["deps", "heavy", "torch"]).exit_code == 1
    assert runner.invoke(app, ["deps", "heavy", "bmsdna-foo"]).exit_code == 0
    assert runner.invoke(app, ["deps", "heavy"]).exit_code == 2
    assert runner.invoke(app, ["deps", "heavy", "--ecosystem", "cargo", "x"]).exit_code == 2
