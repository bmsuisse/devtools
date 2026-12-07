from bmsdna.devtools.bdt_config import find_cargo_manifest, find_project_root, find_pyproject, load_bdt_table


def write_pyproject(tmp_path, body: str):
    (tmp_path / "pyproject.toml").write_text(body)
    return tmp_path


def test_find_pyproject_none_when_absent(tmp_path) -> None:
    assert find_pyproject(tmp_path) is None


def test_find_pyproject_searches_parent_directories(tmp_path) -> None:
    write_pyproject(tmp_path, "[project]\nname = 'x'\n")
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    assert find_pyproject(nested) == tmp_path / "pyproject.toml"


def test_load_bdt_table_returns_empty_when_no_pyproject(tmp_path) -> None:
    assert load_bdt_table("ado", tmp_path) == {}


def test_load_bdt_table_returns_empty_when_key_absent(tmp_path) -> None:
    write_pyproject(tmp_path, "[tool.bdt.envs.prod]\nwebapp = 'x'\nresource_group = 'y'\n")
    assert load_bdt_table("ado", tmp_path) == {}


def test_load_bdt_table_reads_configured_table(tmp_path) -> None:
    write_pyproject(tmp_path, "[tool.bdt.ado]\nboard = 'My Team'\n")
    assert load_bdt_table("ado", tmp_path) == {"board": "My Team"}


def test_find_pyproject_stops_at_the_repo_root(tmp_path) -> None:
    """A submodule (its `.git` is a file) is another repository: the parent repo's config must not apply."""
    write_pyproject(tmp_path, "[tool.bdt.pr.required_labels]\ne2e_area = ['e2e-full']\n")
    (tmp_path / ".git").mkdir()
    sub = tmp_path / "database"
    (sub / "src").mkdir(parents=True)
    (sub / ".git").write_text("gitdir: ../.git/modules/database\n")

    assert find_pyproject(sub / "src") is None
    assert load_bdt_table("pr", sub / "src") == {}


def test_find_pyproject_prefers_the_repo_roots_own_pyproject(tmp_path) -> None:
    write_pyproject(tmp_path, "[project]\nname = 'x'\n")
    (tmp_path / ".git").mkdir()
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)

    assert find_pyproject(nested) == tmp_path / "pyproject.toml"


def test_bdt_toml_holds_the_tables_without_the_tool_prefix(tmp_path) -> None:
    (tmp_path / "bdt.toml").write_text("[ado]\nboard = 'Rust Team'\n")
    assert find_pyproject(tmp_path) is None
    assert find_project_root(tmp_path) == tmp_path
    assert load_bdt_table("ado", tmp_path) == {"board": "Rust Team"}


def test_cargo_workspace_metadata_is_read(tmp_path) -> None:
    (tmp_path / "Cargo.toml").write_text(
        "[workspace]\nmembers = ['crates/*']\n\n[workspace.metadata.bdt.ado]\nboard = 'Rust Team'\n"
    )
    assert load_bdt_table("ado", tmp_path) == {"board": "Rust Team"}
    assert find_cargo_manifest(tmp_path) == tmp_path / "Cargo.toml"


def test_cargo_package_metadata_is_read(tmp_path) -> None:
    (tmp_path / "Cargo.toml").write_text(
        "[package]\nname = 'x'\n\n[package.metadata.bdt.pr]\nlong_lived_branches = ['dev']\n"
    )
    assert load_bdt_table("pr", tmp_path) == {"long_lived_branches": ["dev"]}


def test_member_crate_walks_up_to_the_workspace_root(tmp_path) -> None:
    (tmp_path / "Cargo.toml").write_text(
        "[workspace]\nmembers = ['crates/*']\n\n[workspace.metadata.bdt.ado]\nboard = 'T'\n"
    )
    member = tmp_path / "crates" / "core" / "src"
    member.mkdir(parents=True)
    (member.parent / "Cargo.toml").write_text("[package]\nname = 'core'\n")
    assert find_project_root(member) == tmp_path
    assert find_cargo_manifest(member) == tmp_path / "Cargo.toml"
    assert load_bdt_table("ado", member) == {"board": "T"}


def test_single_crate_repo_root_counts_without_metadata(tmp_path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "Cargo.toml").write_text("[package]\nname = 'x'\n")
    sub = tmp_path / "src"
    sub.mkdir()
    assert find_project_root(sub) == tmp_path
    assert load_bdt_table("ado", sub) == {}


def test_cargo_manifest_without_a_git_root_or_workspace_is_not_a_project_root(tmp_path) -> None:
    (tmp_path / "Cargo.toml").write_text("[package]\nname = 'lonely'\n")
    assert find_project_root(tmp_path) is None


def test_pyproject_wins_over_bdt_toml_and_cargo_for_the_same_key(tmp_path) -> None:
    write_pyproject(tmp_path, "[tool.bdt.ado]\nboard = 'py'\n")
    (tmp_path / "bdt.toml").write_text("[ado]\nboard = 'bdt'\n[pr]\nlong_lived_branches = ['x']\n")
    (tmp_path / "Cargo.toml").write_text(
        "[workspace.metadata.bdt.ado]\nboard = 'cargo'\n[workspace.metadata.bdt.github]\nboard = 'gh'\n"
    )
    assert load_bdt_table("ado", tmp_path) == {"board": "py"}
    assert load_bdt_table("pr", tmp_path) == {"long_lived_branches": ["x"]}
    assert load_bdt_table("github", tmp_path) == {"board": "gh"}


def test_bare_cargo_workspace_does_not_hide_the_python_projects_config(tmp_path) -> None:
    (tmp_path / ".git").mkdir()
    write_pyproject(tmp_path, "[tool.bdt.ci.plan]\n")
    native = tmp_path / "native"
    native.mkdir()
    (native / "Cargo.toml").write_text("[workspace]\nmembers = ['crates/*']\n")
    assert find_project_root(native) == tmp_path
    assert load_bdt_table("ci", native) == {"plan": {}}


def test_cargo_bdt_metadata_in_a_nested_workspace_wins_over_the_outer_pyproject(tmp_path) -> None:
    (tmp_path / ".git").mkdir()
    write_pyproject(tmp_path, "[tool.bdt.ado]\nboard = 'py'\n")
    native = tmp_path / "native"
    native.mkdir()
    (native / "Cargo.toml").write_text("[workspace.metadata.bdt.ado]\nboard = 'rust'\n")
    assert load_bdt_table("ado", native) == {"board": "rust"}
