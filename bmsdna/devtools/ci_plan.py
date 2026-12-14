"""Which tests does this CI run execute? Pure decision logic behind `bdt ci plan` (I/O lives in `ci_plan_env`).

Configured under `[tool.bdt.ci.plan]` in pyproject.toml (`[ci.plan]` in bdt.toml, `[workspace.metadata.bdt.ci.plan]` in
Cargo.toml for a Rust project; the table must exist, even if empty; everything is optional):

    [tool.bdt.ci.plan]
    on_missing = "infer"            # PR without a usable label: "infer" from the changed files (default) or "fail"
    non_code = ["docs/**", "*.md"]  # files no test reads or ships; explicit per repo (`*.md` = root only, `**/*.md` = all)
                                    # (the `bdt translate` file, translations.toml, is always one of them)
    release_branches = ["main", "master", "test", "uat", "stage"]  # runs of these (push or manual) plan no tests (default as shown)

    [tool.bdt.ci.plan.tiers.unit]   # default tiers: unit = tests/unit, e2e = tests/e2e
    dir = "tests/unit"              # areas = sub-folders with tests (snake_case folder <-> kebab-case label)

    [tool.bdt.ci.plan.tiers.e2e]
    dir = "tests/e2e"               # flat folder: an area table maps test files to areas instead
    areas = { chat = ["test_chat*.py"], review = ["test_review_*.py"] }  # unmatched files = area "shared"

    [tool.bdt.ci.plan.paths]        # non-test files an area owns: changing them infers that area, not everything
    infra = ["infra/**"]            # built-in default when the repo has an infra/ folder (areas may have no tests)

    [tool.bdt.ci.plan.graph]        # who depends on whom (modules, apps): a change also selects every dependent's area
    file = "LAYERS.toml"            # an existing declaration: its table `nodes` has one sub-table per node ...
    nodes = "units"
    edges = "declared"              # ... whose list `edges` names the nodes it depends on (or inline: [...graph.depends_on])
    owns = ["modules/{node}/**", "apps/{node}/**"]  # files of a node; node `route-planning` is the area `route_planning`
    self = "bms"                    # the node this plan belongs to: nodes it does not depend on are another project's code

Monorepo: run the command in the project's folder (the one with the pyproject.toml / bdt.toml / workspace Cargo.toml). Changed files are matched relative
to that folder, so a file outside it is a `../` path: own it with `paths` (`infra = ["../infra/**"]`) or ignore it with
`non_code` (`["../other-app/**"]`); any other file outside it (a shared folder) still selects everything.

Labels: `test-<area>`, `test-full` (everything), `test-none` (no tests; lint and build still run). The legacy
`e2e-<area>` labels count as `test-<area>`. Order of decision (the reason is always reported):

1. Not a PR: a run of a release branch itself (`release_branches`, default main, master, test, uat, stage), after a push or
   started manually, runs nothing (promoted code was tested on its way into `dev`); anything else (nightly, manual runs
   on other branches) and forks run everything.
2. Branch flow: promotions (dev -> test -> main -> dev) run nothing; `fix/*` and `hotfix/*` into `main` are tested and `cherry/*` (a subset of `test`, `uat` or `stage` ported to `main`) runs
   the full suite whatever its label; both must be cut from `main`; any other PR into `test`/`main` is an error.
   `uat` and `stage` are optional environment branches without a fixed place in that flow: any PR may target them.
   One from `dev`, `test`, `main` or the other environment branch is a promotion (nothing runs), `cherry/*` runs the
   full suite whatever its label, anything else is tested like a PR into `dev`. No base check: they may carry any code.
   Code reaches `main` once it ran on a real test server: `uat` / `stage` -> `main` is a promotion like `test` -> `main`,
   and a `cherry/*` port to `main` may pick its commits from `test`, `uat` or `stage`.
3. PR labels decide (with a `graph`, an area label also selects the areas of its dependents). Without a usable label the changed files decide (`on_missing = "infer"`): nothing changed or
   only `non_code` files -> none, only files an area owns (its tests, or `paths`) -> those areas, any other file ->
   everything. An area without tests (such as `infra`) selects nothing to run: `runTests` stays true, every tier is off.
4. Anything unreadable (label API, change list) selects everything.
"""

import glob
import shlex
import tomllib
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Literal

from bmsdna.devtools.bdt_config import find_project_root, load_bdt_table

Kind = Literal["full", "none", "areas", "error"]
OnMissing = Literal["infer", "fail"]

LABEL_PREFIX = "test-"
LEGACY_LABEL_PREFIX = "e2e-"
FULL_LABEL = "test-full"
NONE_LABEL = "test-none"
DEFAULT_TIER_DIRS = {"unit": "tests/unit", "e2e": "tests/e2e"}
DEFAULT_TEST_FILES = ("test_*.py", "*_test.py")
GLOB_MODE_TEST_FILE = "test_*.py"
IGNORED_DIRS = frozenset({"__pycache__", "node_modules"})  # never hold tests, even when a file there looks like one
UNMATCHED_AREA = "shared"
LONG_LIVED = frozenset({"dev", "test", "main"})
PROMOTIONS = frozenset({("dev", "test"), ("test", "main"), ("main", "dev")})
ENV_BRANCHES = frozenset(
    {"uat", "stage"}
)  # optional environments (UAT: stable acceptance test, stage: production + other UI)
FIX_PREFIXES = ("fix/", "hotfix/")
PORT_PREFIXES = ("cherry/",)  # a subset of test / uat / stage cherry-picked onto a branch cut from main
DEFAULT_RELEASE_BRANCHES = ("main", "master", "test", "uat", "stage")  # environment branches: code lands here after dev
# A merge landed on the branch, or a manual re-run of it: deploy only.
PUSH_REASONS = frozenset({"IndividualCI", "BatchedCI", "Manual"})
INFRA_AREA = "infra"  # owns `infra/**` by default when the repo has an infra/ folder; usually has no tests
RESERVED_AREAS = frozenset({"full", "none"})  # test-full / test-none are the control labels


class BranchFlowError(Exception):
    """A fix branch for `main` that was not cut from `main`."""


def _is_test_file(name: str, test_files: tuple[str, ...] = DEFAULT_TEST_FILES) -> bool:
    return any(PurePosixPath(name).match(g) for g in test_files)


def _has_tests(folder: Path, test_files: tuple[str, ...] = DEFAULT_TEST_FILES) -> bool:
    return any(
        p.is_file() and _is_test_file(p.name, test_files) and not IGNORED_DIRS.intersection(p.relative_to(folder).parts)
        for p in folder.rglob("*")
    )


@dataclass(frozen=True)
class Tier:
    """One test tier (unit, e2e, ...). Areas are the sub-folders of `dir` that contain tests (files matching
    `test_files`, by default `test_*.py` / `*_test.py`; output and helper folders are not areas), or, with a `globs`
    table, groups of the test files directly in `dir`."""

    name: str
    dir: str
    globs: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    test_files: tuple[str, ...] | None = None  # None: test_*.py / *_test.py (glob mode: test_*.py only, as before)

    @property
    def _tests(self) -> tuple[str, ...]:
        if self.test_files is not None:
            return self.test_files
        return (GLOB_MODE_TEST_FILE,) if self.globs else DEFAULT_TEST_FILES

    def _files(self, root: Path) -> list[str]:
        base = root / self.dir
        return sorted(
            p.relative_to(root).as_posix() for p in base.iterdir() if p.is_file() and _is_test_file(p.name, self._tests)
        )

    def _owners(self, path: str) -> frozenset[str]:
        name = PurePosixPath(path).name
        owned = {area for area, globs in self.globs.items() if any(PurePosixPath(name).full_match(g) for g in globs)}
        return frozenset(owned or {UNMATCHED_AREA})

    def areas(self, root: Path) -> list[str]:
        base = root / self.dir
        if not base.is_dir():
            return []
        if self.globs:
            return sorted({a for f in self._files(root) for a in self._owners(f)} | set(self.globs))
        return sorted(
            d.name
            for d in base.iterdir()
            if d.is_dir()
            and d.name not in IGNORED_DIRS
            and not d.name.startswith(("_", "."))
            and _has_tests(d, self._tests)
        )

    def area_of(self, root: Path, path: str, areas: Collection[str]) -> frozenset[str] | None:
        """Areas owning a file (a path relative to the pyproject.toml folder), or None when the file is not an area
        file of this tier (a helper folder, a file directly in the tier folder): changing it can affect any test, so the
        plan runs everything. In folder mode a file of an area folder counts, helpers like conftest.py included. A test
        file whose whole folder was removed still names its (now gone) area. `areas` is `self.areas(root)`, computed once
        per plan by the caller."""
        pure = PurePosixPath(path)
        if not pure.is_relative_to(self.dir):
            return None
        parts = pure.relative_to(self.dir).parts
        if self.globs:
            return self._owners(path) if len(parts) == 1 and _is_test_file(pure.name, self._tests) else None
        if len(parts) < 2 or parts[0].startswith(("_", ".")):
            return None
        removed = not (root / self.dir / parts[0]).exists() and _is_test_file(pure.name, self._tests)
        return frozenset({parts[0]}) if parts[0] in areas or removed else None

    def paths(self, root: Path, selected: Collection[str] | None) -> list[str]:
        """What the test runner gets: the selected areas' folders or files, or (None) the whole tier."""
        if not (root / self.dir).is_dir():
            return []
        if self.globs:
            return [f for f in self._files(root) if selected is None or self._owners(f) & set(selected)]
        if selected is None:
            return [self.dir]
        return [f"{self.dir}/{a}" for a in self.areas(root) if a in selected]


def area_name(node: str) -> str:
    """The area of a node: the same name with `_` for `-` (the folder of its tests; the label spells it with `-`)."""
    return node.replace("-", "_")


@dataclass(frozen=True)
class Graph:
    """Who depends on whom: modules and apps as nodes, `edges[node]` = the nodes it depends on directly. A node is the
    area of the same name (`area_name`), if the project has one. `owns` are glob templates of the files a node owns
    (`{node}` = its name, relative to the project folder like `paths`); `own_node` is the node the plan belongs to."""

    edges: Mapping[str, frozenset[str]]
    owns: tuple[str, ...] = ()
    own_node: str | None = None

    @property
    def nodes(self) -> frozenset[str]:
        return frozenset(self.edges).union(*self.edges.values())

    def dependents(self, node: str) -> frozenset[str]:
        """Every node that depends on `node`, directly or through others (not `node` itself unless it is in a cycle)."""
        found: set[str] = set()
        todo = [node]
        while todo:
            current = todo.pop()
            for candidate, needs in self.edges.items():
                if current in needs and candidate not in found:
                    found.add(candidate)
                    todo.append(candidate)
        return frozenset(found)

    def owners(self, path: str) -> frozenset[str]:
        """The nodes owning a file, except the plan's own node: its files are the project's own and go through the
        tiers (an app's tests are owned by their area, anything else of the app by nobody, which runs everything)."""
        pure = PurePosixPath(path)
        return frozenset(
            node
            for node in self.nodes
            if node != self.own_node
            and any(pure.full_match(template.replace("{node}", glob.escape(node))) for template in self.owns)
        )

    def concerns(self, node: str) -> bool:
        """Does the project depend on `node`? Without an own node everything counts."""
        return self.own_node is None or self.own_node in self.dependents(node)

    def with_dependents(self, areas: Iterable[str]) -> frozenset[str]:
        """The areas plus those of every node depending on one of them (as names; they may not exist in a tier)."""
        names = set(areas)
        wanted = set(names)
        for node in self.nodes:
            if area_name(node) in names:
                wanted.update(area_name(d) for d in self.dependents(node))
        return frozenset(wanted)


@dataclass(frozen=True)
class PlanConfig:
    root: Path
    tiers: tuple[Tier, ...]
    on_missing: OnMissing = "infer"
    non_code: tuple[str, ...] = ()
    paths: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    release_branches: tuple[str, ...] = DEFAULT_RELEASE_BRANCHES
    graph: Graph | None = None

    def all_areas(self) -> set[str]:
        """Areas with tests in a tier, plus areas that only own paths (such as `infra`, which may have no tests)."""
        return {a for tier in self.tiers for a in tier.areas(self.root)} | set(self.paths)

    def path_owners(self, path: str) -> frozenset[str]:
        return frozenset(
            area for area, globs in self.paths.items() if any(PurePosixPath(path).full_match(g) for g in globs)
        )

    def is_non_code(self, path: str) -> bool:
        return any(PurePosixPath(path).full_match(g) for g in self.non_code)


def _strings(value: object, where: str) -> tuple[str, ...]:
    items = tuple(v for v in value if isinstance(v, str)) if isinstance(value, list) else ()
    if not isinstance(value, list) or len(items) != len(value):
        raise ValueError(f"[tool.bdt.ci.plan] {where} must be a list of strings")
    return items


def _test_files(name: str, value: object) -> tuple[str, ...]:
    patterns = _strings(value, f"tiers.{name}.test_files")
    if not patterns or any("/" in g for g in patterns):
        raise ValueError(
            f"[tool.bdt.ci.plan.tiers.{name}] test_files must be a non-empty list of file name globs (no folders)"
        )
    return patterns


def _tier(name: str, raw: object) -> Tier:
    table = raw if isinstance(raw, dict) else {}
    directory = table.get("dir", DEFAULT_TIER_DIRS.get(name))
    areas = table.get("areas", {})
    if not isinstance(directory, str):
        raise ValueError(f"[tool.bdt.ci.plan.tiers.{name}] needs a string `dir`")
    if not isinstance(areas, dict):
        raise ValueError(f"[tool.bdt.ci.plan.tiers.{name}] areas must be a table of glob lists")
    globs = {str(area): _strings(g, f"tiers.{name}.areas.{area}") for area, g in areas.items()}
    test_files = _test_files(name, table["test_files"]) if "test_files" in table else None
    return Tier(name, directory.strip("/"), globs, test_files)


def _translations_file(start: Path | None) -> str | None:
    """The `bdt translate` source file relative to the project folder: text that tests do not read (they get the
    generated JSON, and `bdt translate --check` guards the keys), so an edit alone needs no tests."""
    file = load_bdt_table("translate", start).get("file", "translations.toml")
    if not isinstance(file, str):
        return None
    return PurePosixPath(file).as_posix()


def _graph(raw: object, root: Path) -> Graph | None:
    """`[tool.bdt.ci.plan.graph]`: the edges from `depends_on` (a table node -> list of nodes) and/or from the table
    `nodes` of the TOML `file` (each sub-table's list `edges`, default `depends_on`)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("[tool.bdt.ci.plan.graph] must be a table")
    edges: dict[str, set[str]] = {}
    inline = raw.get("depends_on", {})
    if not isinstance(inline, dict):
        raise ValueError("[tool.bdt.ci.plan.graph] depends_on must be a table of node lists")
    for node, needs in inline.items():
        edges.setdefault(str(node), set()).update(_strings(needs, f"graph.depends_on.{node}"))
    if "file" in raw:
        edges_key = raw.get("edges", "depends_on")
        file, nodes_key = raw["file"], raw.get("nodes")
        if not (isinstance(file, str) and isinstance(nodes_key, str) and isinstance(edges_key, str)):
            raise ValueError("[tool.bdt.ci.plan.graph] file, nodes and edges must be strings (`nodes` is required)")
        try:
            declaration = tomllib.loads((root / file).read_text("utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise ValueError(f"[tool.bdt.ci.plan.graph] file {file} cannot be read: {error}") from error
        table: object = declaration
        for part in nodes_key.split("."):
            table = table.get(part) if isinstance(table, dict) else None
        if not isinstance(table, dict):
            raise ValueError(f"[tool.bdt.ci.plan.graph] {file} has no table `{nodes_key}`")
        for node, body in table.items():
            needs = body.get(edges_key, []) if isinstance(body, dict) else None
            edges.setdefault(str(node), set()).update(_strings(needs, f"{file} {nodes_key}.{node}.{edges_key}"))
    owns = _strings(raw.get("owns", []), "graph.owns")
    if any("{node}" not in template for template in owns):
        raise ValueError("[tool.bdt.ci.plan.graph] every `owns` template needs the placeholder {node}")
    own_node = raw.get("self")
    if own_node is not None and not isinstance(own_node, str):
        raise ValueError("[tool.bdt.ci.plan.graph] self must be a node name")
    graph = Graph({node: frozenset(needs) for node, needs in edges.items()}, owns, own_node)
    if own_node is not None and own_node not in graph.nodes:
        raise ValueError(f"[tool.bdt.ci.plan.graph] self = {own_node!r} is not a node of the graph")
    return graph


def load_plan_config(start: Path | None = None) -> PlanConfig | None:
    """`[tool.bdt.ci.plan]` (`[ci.plan]` in bdt.toml, `[workspace.metadata.bdt.ci.plan]` in Cargo.toml), or None when the table is absent (the feature is opt-in per repo)."""
    raw = load_bdt_table("ci", start).get("plan")
    project_root = find_project_root(start)
    if not isinstance(raw, dict) or project_root is None:
        return None
    on_missing = raw.get("on_missing", "infer")
    if on_missing not in ("infer", "fail"):
        raise ValueError('[tool.bdt.ci.plan] on_missing must be "infer" or "fail"')
    tiers_raw = raw.get("tiers", {name: {} for name in DEFAULT_TIER_DIRS})
    if not isinstance(tiers_raw, dict):
        raise ValueError("[tool.bdt.ci.plan.tiers] must be a table")
    paths_raw = raw.get("paths", {})
    if not isinstance(paths_raw, dict):
        raise ValueError("[tool.bdt.ci.plan.paths] must be a table of glob lists")
    paths = {str(area): _strings(globs, f"paths.{area}") for area, globs in paths_raw.items()}
    if (project_root / "infra").is_dir():
        paths.setdefault(INFRA_AREA, ("infra/**",))
    non_code = _strings(raw.get("non_code", []), "non_code")
    release_branches = _strings(raw.get("release_branches", list(DEFAULT_RELEASE_BRANCHES)), "release_branches")
    graph = _graph(raw.get("graph"), project_root)
    if translations := _translations_file(start):
        non_code += (glob.escape(translations),)
    config = PlanConfig(
        root=project_root,
        tiers=tuple(_tier(name, t) for name, t in tiers_raw.items()),
        on_missing=on_missing,
        non_code=non_code,
        paths=paths,
        release_branches=release_branches,
        graph=graph,
    )
    if clash := sorted(config.all_areas() & RESERVED_AREAS):
        raise ValueError(
            f"[tool.bdt.ci.plan] the area name(s) {', '.join(clash)} collide with the test-full / test-none labels; rename them"
        )
    return config


def area_label(area: str) -> str:
    return LABEL_PREFIX + area.replace("_", "-")


def required_label_choices(config: PlanConfig) -> list[str]:
    """Every label `bdt pr create` accepts as the PR's test decision (legacy `e2e-*` spellings included)."""
    labels = [
        *(area_label(a) for a in sorted(config.all_areas())),
        FULL_LABEL,
        NONE_LABEL,
    ]
    return [
        *labels,
        *(LEGACY_LABEL_PREFIX + label.removeprefix(LABEL_PREFIX) for label in labels),
    ]


def normalize_labels(labels: Iterable[str]) -> set[str]:
    """Lowercase (`bdt pr create` matches case-insensitively) and map legacy `e2e-*` to `test-*`."""
    lowered = {label.lower() for label in labels}
    return {
        LABEL_PREFIX + x.removeprefix(LEGACY_LABEL_PREFIX) if x.startswith(LEGACY_LABEL_PREFIX) else x for x in lowered
    }


@dataclass(frozen=True)
class Context:
    """What is being built: a PR (`pr_id` set) or a plain branch build."""

    branch: str = ""
    reason: str = ""  # Azure's Build.Reason for branch builds (IndividualCI, BatchedCI, Schedule, Manual, ...)
    pr_id: int | None = None
    source: str = ""
    target: str = ""
    is_fork: bool = False


@dataclass(frozen=True)
class Plan:
    kind: Kind
    reason: str
    areas: frozenset[str] = frozenset()
    warnings: tuple[str, ...] = ()


def classify_pr(source: str, target: str) -> tuple[Literal["promotion", "tested", "ported", "rejected"], str]:
    """How a PR from `source` into `target` (branch names, no `refs/heads/`) is treated."""
    if target in ENV_BRANCHES:
        if source != target and source in LONG_LIVED | ENV_BRANCHES:
            return "promotion", f"{source} -> {target}"
        if source.startswith(PORT_PREFIXES):
            return "ported", f"port branch {source} -> {target}"
        return "tested", f"{source} -> {target}"
    if target == "main" and source in ENV_BRANCHES:
        return "promotion", f"{source} -> {target}"
    if source in LONG_LIVED and target in LONG_LIVED:
        if (source, target) in PROMOTIONS:
            return "promotion", f"{source} -> {target}"
        return (
            "rejected",
            f"{source} -> {target} is not a promotion (order is dev -> test -> main, then main -> dev)",
        )
    if target == "test":
        return (
            "rejected",
            f"only the dev -> test promotion may target test, not {source}",
        )
    if target == "main":
        if source.startswith(FIX_PREFIXES):
            return "tested", f"fix branch {source} -> main"
        if source.startswith(PORT_PREFIXES):
            return "ported", f"port branch {source} -> main"
        return (
            "rejected",
            f"only fix/*, hotfix/*, cherry/* branches and the test / uat / stage -> main promotions may target main, not {source}",
        )
    return "tested", f"{source} -> {target}"


def _full(config: PlanConfig, reason: str, warnings: Iterable[str] = ()) -> Plan:
    return Plan("full", reason, frozenset(config.all_areas()), tuple(warnings))


def _from_labels(labels: Iterable[str], config: PlanConfig, warnings: list[str]) -> Plan | None:
    normalized = normalize_labels(labels)
    known = config.all_areas()
    if FULL_LABEL in normalized:
        return _full(config, f"PR has the {FULL_LABEL} label", warnings)
    areas = frozenset(a for a in known if area_label(a) in normalized)
    unknown = sorted(
        x for x in normalized if x.startswith(LABEL_PREFIX) and x not in {NONE_LABEL} | {area_label(a) for a in known}
    )
    if unknown:
        warnings.append(f"unknown test label(s) ignored: {', '.join(unknown)}")
    if NONE_LABEL in normalized and areas:
        warnings.append(f"{NONE_LABEL} is ignored because area labels are present")
    if areas:
        reason = "PR labels select " + ", ".join(sorted(areas))
        if config.graph and (dependents := (config.graph.with_dependents(areas) & known) - areas):
            reason += f" and their dependents {', '.join(sorted(dependents))}"
            areas |= dependents
        return Plan("areas", reason, areas, tuple(warnings))
    if NONE_LABEL in normalized:
        return Plan("none", f"PR has the {NONE_LABEL} label", warnings=tuple(warnings))
    return None


def _from_files(files: list[str], config: PlanConfig, warnings: list[str]) -> Plan:
    if not files:
        return Plan("none", "no changed files (a sync merge)", warnings=tuple(warnings))
    known = {tier.name: frozenset(tier.areas(config.root)) for tier in config.tiers}
    existing = frozenset().union(*known.values(), config.paths)
    graph = config.graph
    areas: set[str] = set()
    other_projects: set[str] = set()
    for path in files:
        if config.is_non_code(path):
            continue
        owners = [owned for tier in config.tiers if (owned := tier.area_of(config.root, path, known[tier.name]))]
        sources = set(config.path_owners(path))
        if graph and (nodes := graph.owners(path)):
            mine = {node for node in nodes if graph.concerns(node)}
            if not mine and not owners and not sources:
                other_projects.update(nodes)  # a module or app this project does not depend on: not its code
                continue
            if mine and not (owners or sources or graph.with_dependents(area_name(n) for n in mine) & existing):
                return _full(
                    config,
                    f"{path} belongs to {', '.join(sorted(mine))}, which has no test area here (shared code, config or an unmapped test)",
                    warnings,
                )
            sources.update(area_name(node) for node in mine)
        if graph:
            sources = set(graph.with_dependents(sources))  # a changed source also selects its dependents' areas
        if sources:
            owners.append(frozenset(sources))
        if not owners:
            return _full(
                config,
                f"{path} is not owned by an area (shared code, config or an unmapped test)",
                warnings,
            )
        areas.update(a for owned in owners for a in owned)
    if not areas:
        what = "non-code"
        if other_projects:
            what += f" or code of other projects ({', '.join(sorted(other_projects))})"
        return Plan("none", f"all {len(files)} changed file(s) are {what}", warnings=tuple(warnings))
    areas &= existing  # a removed area has nothing left to run
    if not areas:
        return Plan(
            "none",
            "the changed area tests no longer exist (removed)",
            warnings=tuple(warnings),
        )
    return Plan(
        "areas",
        f"changed area tests: {', '.join(sorted(areas))}",
        frozenset(areas),
        tuple(warnings),
    )


def make_plan(
    ctx: Context,
    config: PlanConfig,
    *,
    labels: Callable[[], list[str]],
    changed_files: Callable[[], list[str]],
    verify_fix_base: Callable[[], None],
) -> Plan:
    """The decision. The three callables are the only I/O: PR labels, changed files, and the fix-branch base check
    (raises BranchFlowError on a violation). Unreadable inputs (OSError, ValueError, RuntimeError) select everything."""
    if ctx.pr_id is None:
        if ctx.branch in config.release_branches and ctx.reason in PUSH_REASONS:
            return Plan(
                "none",
                f"{ctx.reason or 'run'} of {ctx.branch}: that code was tested on its way into dev, deploy only",
            )
        return _full(config, "not a PR build")
    if ctx.is_fork:
        return _full(config, "PR from a fork")
    kind, why = classify_pr(ctx.source, ctx.target)
    if kind == "rejected":
        return Plan("error", f"branch flow violated: {why}")
    if kind == "promotion":
        return Plan("none", f"promotion {why}: already tested, no tests run")
    warnings: list[str] = []
    if ctx.target == "main":
        try:
            verify_fix_base()
        except BranchFlowError as error:
            return Plan("error", f"branch flow violated: {error}")
        except (OSError, ValueError, RuntimeError) as error:
            warnings.append(f"fix-branch base not verified: {error}")
    if kind == "ported":
        return _full(
            config, f"{why}: a port is a combination test never ran, so the full suite runs (labels ignored)", warnings
        )
    try:
        found = _from_labels(labels(), config, warnings)
    except (OSError, ValueError, RuntimeError) as error:
        return _full(
            config,
            f"PR labels could not be read ({error}), running everything",
            warnings,
        )
    if found:
        return found
    if config.on_missing == "fail":
        known = ", ".join(area_label(a) for a in sorted(config.all_areas()))
        return Plan(
            "error",
            f"PR has no test label: add one of {known}, {FULL_LABEL} or {NONE_LABEL}",
        )
    try:
        files = changed_files()
    except (OSError, ValueError, RuntimeError) as error:
        return _full(
            config,
            f"no test label and the changed files could not be listed ({error})",
            warnings,
        )
    warnings.append(f"PR has no test label: areas inferred from the changed files (add a {LABEL_PREFIX}<area> label)")
    return _from_files(files, config, warnings)


def outputs(plan: Plan, config: PlanConfig) -> dict[str, str]:
    """Pipeline variables: `runTests`, then per tier `<tier>Run`, `<tier>Areas` and `<tier>Paths` (a shell-quoted
    argument list for the test runner)."""
    run = plan.kind in {"full", "areas"}
    selected = None if plan.kind == "full" else plan.areas
    result = {"runTests": str(run).lower()}
    for tier in config.tiers:
        paths = tier.paths(config.root, selected) if run else []
        areas = [a for a in tier.areas(config.root) if selected is None or a in selected] if run else []
        result[f"{tier.name}Run"] = str(bool(paths)).lower()
        result[f"{tier.name}Areas"] = " ".join(areas)
        result[f"{tier.name}Paths"] = shlex.join(paths)
    return result
