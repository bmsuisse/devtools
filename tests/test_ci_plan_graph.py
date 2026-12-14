"""`[tool.bdt.ci.plan.graph]`: reverse dependencies, node-owned files and the plan's own node (monorepo of modules and apps)."""

import time

import pytest

from bmsdna.devtools import ci_plan
from bmsdna.devtools.ci_plan import Context, Graph, Plan, PlanConfig, load_plan_config, make_plan

LAYERS = """
roots = ["modules", "apps"]

[units.core]
kind = "core"

[units.customers]
declared = []

[units.route-planning]
declared = []

[units.databricks]
declared = []

[units.offers]
declared = ["customers"]

[units.visits]
declared = ["offers", "route-planning"]

[units.bms]
declared = ["customers", "offers", "visits", "route-planning", "databricks"]

[units.template]
declared = ["customers", "offers", "visits", "route-planning"]
"""

# customers <- offers <- visits <- bms/template; route-planning <- visits; databricks <- bms only
GRAPH = """
[tool.bdt.ci.plan]
non_code = ["docs/**", "*.md"]

[tool.bdt.ci.plan.graph]
file = "LAYERS.toml"
nodes = "units"
edges = "declared"
owns = ["modules/{node}/**", "apps/{node}/**"]
self = "bms"

[tool.bdt.ci.plan.tiers.unit]
dir = "apps/bms/tests/unit"
"""


def touch(root, *paths: str) -> None:
    for path in paths:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("")


def make_repo(tmp_path, body: str = GRAPH, layers: str = LAYERS) -> PlanConfig:
    touch(
        tmp_path,
        "apps/bms/tests/unit/customers/test_a.py",
        "apps/bms/tests/unit/offers/test_b.py",
        "apps/bms/tests/unit/visits/test_c.py",
        "apps/bms/tests/unit/route_planning/test_d.py",
        "apps/bms/tests/unit/databricks/test_e.py",
    )
    (tmp_path / "LAYERS.toml").write_text(layers)
    (tmp_path / "pyproject.toml").write_text(body)
    config = load_plan_config(tmp_path)
    assert config is not None
    return config


def plan(config: PlanConfig, *, files=(), labels=()) -> Plan:
    return make_plan(
        Context(pr_id=1, source="feat/x", target="dev"),
        config,
        labels=lambda: list(labels),
        changed_files=lambda: list(files),
        verify_fix_base=lambda: None,
    )


# --- the graph ----------------------------------------------------------------------------------------------


def test_dependents_are_transitive_and_survive_cycles() -> None:
    graph = Graph({"a": frozenset(), "b": frozenset({"a"}), "c": frozenset({"b"}), "d": frozenset({"c", "x"})})
    assert graph.dependents("a") == {"b", "c", "d"}
    assert graph.dependents("x") == {"d"}
    assert graph.dependents("d") == frozenset()
    cyclic = Graph({"a": frozenset({"b"}), "b": frozenset({"a"})})
    assert cyclic.dependents("a") == {"a", "b"}


def test_edges_come_from_the_declaration_file(tmp_path) -> None:
    graph = make_repo(tmp_path).graph
    assert graph is not None and graph.own_node == "bms"
    assert graph.edges["visits"] == {"offers", "route-planning"}
    assert graph.dependents("customers") == {"offers", "visits", "bms", "template"}
    assert graph.nodes >= {"core", "route-planning"}


def test_inline_edges_and_default_edges_key(tmp_path) -> None:
    body = (
        '[tool.bdt.ci.plan.graph.depends_on]\noffers = ["customers"]\n'
        '[tool.bdt.ci.plan.graph]\nfile = "nodes.toml"\nnodes = "n"\n'
    )
    (tmp_path / "nodes.toml").write_text('[n.visits]\ndepends_on = ["offers"]\n')
    (tmp_path / "pyproject.toml").write_text(f"[tool.bdt.ci.plan]\n{body}")
    config = load_plan_config(tmp_path)
    assert config is not None and config.graph is not None
    assert config.graph.dependents("customers") == {"offers", "visits"}


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("graph = 3", "graph"),
        ('[tool.bdt.ci.plan.graph]\nfile = "missing.toml"\nnodes = "units"\n', "cannot be read"),
        ('[tool.bdt.ci.plan.graph]\nfile = "LAYERS.toml"\n', "nodes"),
        ('[tool.bdt.ci.plan.graph]\nfile = "LAYERS.toml"\nnodes = "nope"\n', "no table"),
        (
            '[tool.bdt.ci.plan.graph]\nfile = "LAYERS.toml"\nnodes = "units"\nedges = "declared"\nowns = ["modules/**"]\n',
            "{node}",
        ),
        (
            '[tool.bdt.ci.plan.graph]\nfile = "LAYERS.toml"\nnodes = "units"\nedges = "declared"\nself = "nobody"\n',
            "not a node",
        ),
        ('[tool.bdt.ci.plan.graph]\nfile = "LAYERS.toml"\nnodes = "units"\nedges = "kind"\n', "list of strings"),
        ("[tool.bdt.ci.plan.graph]\ndepends_on = 3\n", "depends_on"),
    ],
)
def test_invalid_graph_config_is_rejected(tmp_path, body, message) -> None:
    (tmp_path / "LAYERS.toml").write_text(LAYERS)
    (tmp_path / "pyproject.toml").write_text(f"[tool.bdt.ci.plan]\n{body}")
    with pytest.raises(ValueError, match=message):
        load_plan_config(tmp_path)


# --- the plan -----------------------------------------------------------------------------------------------


def test_a_module_change_selects_its_area_and_every_dependent(tmp_path) -> None:
    result = plan(make_repo(tmp_path), files=["modules/customers/backend/onesales_customers/x.py"])
    assert (result.kind, result.areas) == ("areas", {"customers", "offers", "visits"})


def test_dependents_are_transitive_but_not_the_other_way(tmp_path) -> None:
    config = make_repo(tmp_path)
    assert plan(config, files=["modules/offers/x.py"]).areas == {"offers", "visits"}
    assert plan(config, files=["modules/route-planning/x.py"]).areas == {"route_planning", "visits"}
    assert plan(config, files=["modules/visits/x.py"]).areas == {"visits"}


def test_kebab_case_nodes_are_the_snake_case_areas(tmp_path) -> None:
    assert "route_planning" in plan(make_repo(tmp_path), files=["modules/route-planning/a/b.py"]).areas


def test_test_files_of_an_area_do_not_expand(tmp_path) -> None:
    config = make_repo(tmp_path)
    assert plan(config, files=["apps/bms/tests/unit/customers/test_a.py"]).areas == {"customers"}


def test_labels_expand_to_dependents(tmp_path) -> None:
    result = plan(make_repo(tmp_path), labels=["test-customers"])
    assert result.areas == {"customers", "offers", "visits"}
    assert result.reason == "PR labels select customers and their dependents offers, visits"
    assert plan(make_repo(tmp_path), labels=["test-visits"]).reason == "PR labels select visits"


def test_labels_do_not_expand_without_a_graph(tmp_path) -> None:
    config = make_repo(tmp_path, '[tool.bdt.ci.plan]\n[tool.bdt.ci.plan.tiers.unit]\ndir = "apps/bms/tests/unit"\n')
    assert plan(config, labels=["test-customers"]).areas == {"customers"}


def test_the_own_node_is_a_project_file_not_a_node_file(tmp_path) -> None:
    config = make_repo(tmp_path)
    assert plan(config, files=["apps/bms/backend/main.py"]).kind == "full"  # unowned: everything, as without a graph
    assert plan(config, files=["apps/bms/tests/unit/offers/test_b.py"]).areas == {"offers"}


def test_code_of_a_node_the_project_does_not_depend_on_is_ignored(tmp_path) -> None:
    result = plan(make_repo(tmp_path), files=["apps/template/backend/x.py", "docs/a.md"])
    assert result.kind == "none"
    assert "other projects (template)" in result.reason
    with_module = plan(make_repo(tmp_path), files=["apps/template/x.py", "modules/offers/x.py"])
    assert with_module.areas == {"offers", "visits"}


def test_a_dependency_without_an_area_runs_everything_unless_a_dependent_has_one(tmp_path) -> None:
    layers = LAYERS.replace("[units.databricks]", "[units.ghost]\ndeclared = []\n\n[units.databricks]").replace(
        "[units.bms]\ndeclared = [", '[units.bms]\ndeclared = ["ghost", '
    )
    config = make_repo(tmp_path, layers=layers)
    result = plan(config, files=["modules/ghost/x.py"])
    assert result.kind == "full" and "belongs to ghost, which has no test area here" in result.reason
    layers = layers.replace(
        '[units.offers]\ndeclared = ["customers"', '[units.offers]\ndeclared = ["ghost", "customers"'
    )
    assert plan(make_repo(tmp_path / "b", layers=layers), files=["modules/ghost/x.py"]).areas == {"offers", "visits"}


def test_a_project_whose_tests_are_not_split_runs_everything_for_a_dependency(tmp_path) -> None:
    touch(tmp_path, "tests/unit/test_flat.py")
    (tmp_path / "LAYERS.toml").write_text(LAYERS)
    (tmp_path / "pyproject.toml").write_text(
        GRAPH.replace('self = "bms"', 'self = "template"').replace('"apps/bms/tests/unit"', '"tests/unit"')
    )
    config = load_plan_config(tmp_path)
    assert config is not None
    assert plan(config, files=["modules/customers/x.py"]).kind == "full"
    assert plan(config, files=["modules/databricks/x.py"]).kind == "none"  # template does not depend on it
    assert plan(config, files=["apps/bms/x.py"]).kind == "none"


def test_without_an_own_node_every_node_counts(tmp_path) -> None:
    config = make_repo(tmp_path, GRAPH.replace('self = "bms"\n', ""))
    assert plan(config, files=["modules/databricks/x.py"]).areas == {"databricks"}


def test_explicit_paths_areas_expand_too(tmp_path) -> None:
    body = GRAPH.replace('owns = ["modules/{node}/**", "apps/{node}/**"]\n', "") + (
        '[tool.bdt.ci.plan.paths]\ncustomers = ["customer-src/**"]\n'
    )
    config = make_repo(tmp_path, body)
    assert plan(config, files=["customer-src/a.py"]).areas == {"customers", "offers", "visits"}


def test_unowned_files_still_run_everything(tmp_path) -> None:
    config = make_repo(tmp_path)
    assert plan(config, files=["database/x.sql"]).kind == "full"
    assert plan(config, files=["modules/unknown/x.py"]).kind == "full"


def test_a_node_file_next_to_a_shared_file_runs_everything(tmp_path) -> None:
    assert plan(make_repo(tmp_path), files=["modules/customers/x.py", "justfile"]).kind == "full"


def test_outputs_select_the_expanded_areas(tmp_path) -> None:
    config = make_repo(tmp_path)
    out = ci_plan.outputs(plan(config, files=["modules/customers/x.py"]), config)
    assert out["unitAreas"] == "customers offers visits"
    assert out["unitPaths"] == "apps/bms/tests/unit/customers apps/bms/tests/unit/offers apps/bms/tests/unit/visits"


def test_matching_thousands_of_files_is_fast(tmp_path) -> None:
    config = make_repo(tmp_path)
    files = [f"modules/offers/backend/pkg{i // 50}/mod{i}.py" for i in range(5000)]
    started = time.monotonic()
    assert plan(config, files=files).areas == {"offers", "visits"}
    assert time.monotonic() - started < 5
