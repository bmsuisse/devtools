import json
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from bmsdna.devtools.cli import app
from bmsdna.devtools.deps import heavy
from bmsdna.devtools.deps.heavy import MB, Limits, added_in_edit, check, hook_answer, private_scopes, run_hook
from bmsdna.devtools.deps.install_cmd import Install, installs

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
        self.cargo_calls: list[Install] = []
        self.crates: dict[str, list[str]] = {}

    def pypi_resolve(self, spec: str, timeout: float) -> list[tuple[str, str]] | None:
        self.resolved.append(spec)
        tree = self.py.get(spec.split("==")[0])
        return None if tree is None else [(n, "1.0") for n, _ in tree]

    def pypi_artifact_size(self, name: str, version: str) -> int:
        return next(mb for tree in self.py.values() for n, mb in tree if n == name) * MB

    def npm_meta(self, name: str, version: str | None) -> dict[str, Any] | None:
        self.npm_calls.append(name)
        return self.npm.get(name)

    def cargo_tree(self, install: Install, timeout: float) -> list[str] | None:
        self.cargo_calls.append(install)
        return self.crates.get(install.name)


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
    old = 'dependencies = [\n  "old>=1",\n]'
    added = added_in_edit({"file_path": str(manifest), "old_string": old, "new_string": new})
    assert [i.name for i in added] == ["fat", "bare"]
    assert added_in_edit({"file_path": str(tmp_path / "README.md"), "new_string": new}) == []


def test_pyproject_edit_ignores_non_dependency_lists(tmp_path: Path) -> None:
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text(
        '[project]\nname = "app"\ndependencies = [\n  "old>=1",\n]\n[tool.setuptools]\npackages = [\n  "backend",\n]\n'
    )
    other = {"file_path": str(manifest), "old_string": '"backend",', "new_string": '"backend",\n  "torch",'}
    assert added_in_edit(other) == []
    version = {"file_path": str(manifest), "old_string": '"old>=1"', "new_string": '"old>=2"'}
    assert added_in_edit(version) == []
    new_dep = {"file_path": str(manifest), "old_string": '"old>=1",', "new_string": '"old>=1",\n  "torch>=2",'}
    assert [i.name for i in added_in_edit(new_dep)] == ["torch"]
    group = {
        "file_path": str(manifest),
        "old_string": "[tool.setuptools]",
        "new_string": '[dependency-groups]\ndev = ["pytest>=9"]\n[tool.setuptools]',
    }
    assert [i.name for i in added_in_edit(group)] == ["pytest"]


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


@pytest.mark.parametrize(
    "payload",
    [
        {"tool_name": "Write", "tool_input": []},
        {"tool_name": "Write", "tool_input": {"file_path": 5, "content": None, "edits": 3}},
        {"tool_name": "Bash", "tool_input": {"command": ["uv", "add", "x"]}},
        {"tool_name": "Bash"},
        {"tool_input": {"command": "uv add torch"}, "cwd": 3},
    ],
)
def test_hook_never_raises_on_odd_payloads(payload: Any) -> None:
    run_hook(json.dumps(payload), FakeRegistry)  # must not raise


def test_known_giant_names_are_per_ecosystem() -> None:
    assert verdicts("bun add tensorflow", FakeRegistry(npm={"tensorflow": npm_pkg([])})) == []
    assert len(verdicts("uv add tensorflow", NoNetwork())) == 1


def test_user_level_npmrc_scope_is_private(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".npmrc").write_text("@corp:registry=https://npm.example.com/\n")
    assert verdicts("bun add @corp/secret", NoNetwork(), cwd="/nonexistent") == []


def test_slow_registry_does_not_hold_the_check_past_the_deadline() -> None:
    class Slow(FakeRegistry):
        def npm_meta(self, name: str, version: str | None) -> dict[str, Any] | None:
            time.sleep(5)
            return npm_pkg([])

    started = time.monotonic()
    assert check(installs("bun add app"), "/nonexistent", Slow(), Limits(deadline=time.monotonic() + 0.3)) == []
    assert time.monotonic() - started < 3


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


def crates(n: int) -> list[str]:
    return [f"c{i}" for i in range(n)]


def test_rust_tree_is_judged_by_crate_count_alone() -> None:
    reg = FakeRegistry()
    reg.crates = {"small": crates(heavy.MAX_CRATES), "big": crates(heavy.MAX_CRATES + 1)}
    assert verdicts("cargo add small", reg) == []
    (v,) = verdicts("cargo add big", reg)
    assert "151 crates" in v.summary and "compiled from source" in v.summary


def test_rust_features_reach_the_resolver_and_the_summary() -> None:
    reg = FakeRegistry()
    reg.crates = {"fat": crates(heavy.MAX_CRATES + 1)}
    (v,) = verdicts("cargo add fat@1.2 --no-default-features -F a,b", reg)
    (call,) = reg.cargo_calls
    assert (call.version, call.features, call.default_features) == ("1.2", ("a", "b"), False)
    assert "features a,b; no default features" in v.summary


def test_rust_unresolvable_crate_is_not_known_to_be_heavy() -> None:
    assert verdicts("cargo add nope", FakeRegistry()) == []


def test_rust_giants_and_polars_need_no_cargo() -> None:
    assert len(verdicts("cargo add bevy", NoNetwork())) == 1
    (v,) = verdicts("cargo add polars", NoNetwork())
    assert "DuckDB" in v.summary


def test_approved_internal_and_known_light_are_never_looked_up(monkeypatch: pytest.MonkeyPatch) -> None:
    assert verdicts("uv add fastapi pytest bmsdna-foo", NoNetwork()) == []
    assert verdicts("bun add react @tanstack/react-query @bmsuisse/ui", NoNetwork()) == []
    assert verdicts("cargo add tokio serde_json axum", NoNetwork()) == []
    assert verdicts("uv add requests httpx duckdb", NoNetwork()) == []
    assert verdicts("bun add date-fns", NoNetwork()) == []
    monkeypatch.setitem(heavy.KNOWN_LIGHT, "PyPI", frozenset({"extra-pkg"}))
    assert verdicts("uv add extra-pkg", NoNetwork()) == []
    reg = FakeRegistry(py={"extra-pkg": [(c, 1) for c in crates(heavy.MAX_PACKAGES + 1)]})
    assert len(verdicts("uv add 'extra-pkg[more]'", reg)) == 1  # extras: looked up, not waved through


def test_the_stack_init_app_stack_installs_is_approved() -> None:
    (v,) = (heavy.assess(i, NoNetwork()) for i in installs("uv add fastapi"))
    assert v is not None and not v.heavy and "approved" in v.summary


def test_crate_names_with_underscores_count_as_declared(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text('[dependencies]\nserde_json = "1"\n')
    reg = FakeRegistry()
    reg.crates = {"serde-json": crates(500)}
    assert verdicts("cargo add serde-json", reg, cwd=str(tmp_path)) == []


CARGO = """\
[package]
name = "app"
version = "0.1.0"
edition = "2024"

[dependencies]
serde = { version = "1", features = ["derive"] }
local = { path = "../local" }
shared.workspace = true

[dev-dependencies]
renamed = { package = "real-name", version = "2", default-features = false }

[profile.release]
opt-level = "3"
"""


def test_cargo_toml_write_names_only_new_registry_crates(tmp_path: Path) -> None:
    manifest = tmp_path / "Cargo.toml"
    manifest.write_text(CARGO)
    new = CARGO + '\n[build-dependencies]\ncc = "1"\n'
    new = new.replace(
        'serde = { version = "1", features = ["derive"] }',
        'serde = { version = "1", features = ["derive"] }\ntokio = { version = "1", features = ["full"], default-features = false }',
    )
    added = added_in_edit({"file_path": str(manifest), "content": new})
    assert [(i.name, i.features, i.default_features) for i in added] == [
        ("tokio", ("full",), False),
        ("cc", (), True),
    ]


def test_cargo_toml_edit_applies_the_replacement_before_looking(tmp_path: Path) -> None:
    manifest = tmp_path / "Cargo.toml"
    manifest.write_text(CARGO)
    edit = {"file_path": str(manifest), "old_string": "shared.workspace = true", "new_string": 'reqwest = "0.12"'}
    assert [i.name for i in added_in_edit(edit)] == ["reqwest"]
    assert [i.name for i in added_in_edit({**edit, "new_string": "shared.workspace = true # same"})] == []


def test_cargo_toml_renamed_dependency_uses_the_real_crate_name() -> None:
    from bmsdna.devtools.deps.heavy import _cargo_deps

    deps = _cargo_deps(CARGO)
    assert "real-name" in deps and "local" not in deps and "shared" not in deps and "app" not in deps


def test_public_registry_refuses_odd_crate_names_and_features() -> None:
    reg = heavy.PublicRegistry()
    assert reg.cargo_tree(Install("crates.io", "x", None, 'x"; evil = "1'), 1.0) is None
    assert reg.cargo_tree(Install("crates.io", "ok", None, "ok", ('a"]\n[x',)), 1.0) is None


def test_cargo_gets_the_crate_name_as_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        seen.append((Path(kwargs["cwd"]) / "Cargo.toml").read_text())
        raise OSError

    monkeypatch.setattr(heavy.shutil, "which", lambda *a, **k: "/bin/cargo")
    monkeypatch.setattr(heavy.subprocess, "run", fake_run)
    (install,) = installs("cargo add mime_guess@2 -F x")
    assert heavy.PublicRegistry().cargo_tree(install, 5.0) is None
    assert '"mime_guess" = { version = "2", features = ["x"], default-features = true }' in seen[0]


def test_check_stops_starting_work_at_the_deadline() -> None:
    reg = FakeRegistry()
    reg.crates = {"a": crates(500), "b": crates(500)}
    limits = Limits(deadline=time.monotonic() - 1)
    assert check(installs("cargo add a b"), "/nonexistent", reg, limits) == []
    assert reg.cargo_calls == []


def test_registry_does_nothing_after_its_hard_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    reg = heavy.PublicRegistry()
    monkeypatch.setattr(reg, "_hard_deadline", time.monotonic() - 1)
    monkeypatch.setattr(reg._session, "get", lambda *a, **k: pytest.fail("no request after the deadline"))
    monkeypatch.setattr(heavy.subprocess, "run", lambda *a, **k: pytest.fail("no subprocess after the deadline"))
    (crate,) = installs("cargo add serde")
    assert reg.npm_meta("react", None) is None
    assert reg.pypi_resolve("requests", 30.0) is None
    assert reg.cargo_tree(crate, 30.0) is None


def test_cargo_is_not_asked_when_crates_io_is_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CARGO_HOME", str(tmp_path))
    monkeypatch.delenv("CARGO_SOURCE_CRATES_IO_REPLACE_WITH", raising=False)
    assert heavy._cargo_source_replaced() is False
    (tmp_path / "config.toml").write_text('[source.crates-io]\nreplace-with = "mirror"\n')
    assert heavy._cargo_source_replaced() is True
    (tmp_path / "config.toml").write_text("[net]\nretry = 3\n")
    assert heavy._cargo_source_replaced() is False
    monkeypatch.setenv("CARGO_REGISTRIES_PRIVATE_INDEX", "sparse+https://example.com/")
    assert heavy._cargo_source_replaced() is True


def test_cli_hook_survives_an_unreadable_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken:
        def read(self) -> str:
            raise OSError("closed")

    monkeypatch.setattr("bmsdna.devtools.deps.cli.sys.stdin", Broken())
    result = runner.invoke(app, ["deps", "heavy", "--hook"])
    assert result.exit_code == 0


@pytest.mark.parametrize(
    ("command", "word"),
    [
        ("uv add nicegui", "init-app-stack"),
        ("uv add langchain", "pydantic-ai"),
        ("uv add langgraph-checkpoint-sqlite langchain_openai", "pydantic-ai"),
        ("uv add docling", "torch"),
        ("bun add pdfjs-dist", "Typst"),
        ("bun add react-pdf", "Typst"),
        ("cargo add docling", "crates"),
        ("cargo add v8", "V8"),
        ("cargo add duckdb -F bundled", "10+ minutes"),
        ("cargo add openssl --features vendored", "OpenSSL"),
    ],
)
def test_always_ask_with_the_owners_reason(command: str, word: str) -> None:
    found = verdicts(command, NoNetwork())
    assert found and all(v.heavy and word in v.summary for v in found)


@pytest.mark.parametrize("command", ["uv add pydantic-ai fastmcp azure-monitor-opentelemetry", "bun add react-native"])
def test_owner_approved_packages_are_never_asked(command: str) -> None:
    assert verdicts(command, NoNetwork()) == []


def test_native_build_features_only_count_when_the_feature_is_on() -> None:
    reg = FakeRegistry()
    reg.crates = {"duckdb": crates(100), "openssl": crates(10)}
    assert verdicts("cargo add duckdb", reg) == []
    assert verdicts("cargo add openssl -F vendored-extra", reg) == []


def test_hook_denies_the_wrong_biome_but_not_the_right_one() -> None:
    def answer(command: str) -> dict | None:
        return hook_answer(
            {"tool_name": "Bash", "cwd": "/nonexistent", "tool_input": {"command": command}}, FakeRegistry
        )

    wrong = answer("bun add -d biome")
    assert wrong is not None
    body = wrong["hookSpecificOutput"]
    assert body["permissionDecision"] == "deny" and "@biomejs/biome" in body["permissionDecisionReason"]
    assert answer("bun add -d @biomejs/biome") is None


def test_pyproject_edit_sees_legacy_uv_dev_dependencies_and_replace_all(tmp_path: Path) -> None:
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text('# old>=1\n[project]\nname = "app"\ndependencies = ["old>=1"]\n')
    legacy = {
        "file_path": str(manifest),
        "old_string": 'name = "app"',
        "new_string": 'name = "app"\n[tool.uv]\ndev-dependencies = ["torch>=2"]',
    }
    assert [i.name for i in added_in_edit(legacy)] == ["torch"]
    everywhere = {"file_path": str(manifest), "old_string": "old>=1", "new_string": "torch>=2", "replace_all": True}
    assert [i.name for i in added_in_edit(everywhere)] == ["torch"]
