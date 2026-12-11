"""`bdt deps heavy`: is a package a fat dependency (known giant, many packages, big download)?

Meant for agents: an install of such a package is a decision for the user (`--hook` is a Claude Code `PreToolUse`
hook that answers `ask`). "Heavy" is one of

- the package is on `STATIC_HEAVY` (known giants, no network needed),
- the package is on `PREFER_DUCKDB` (dataframe libraries: DuckDB is usually the better fit, so the user decides),
- its resolved tree has more than `max_packages` packages,
- the tree's artifacts add up to more than `max_mb` MB.

Python trees come from `uv pip compile` (metadata only) on public PyPI with every configured index ignored, so a
private package fails to resolve instead of its name going to pypi.org. npm trees are walked through
registry.npmjs.org with every range read as "latest" (an estimate); scopes mapped to a registry in `.npmrc` /
`bunfig.toml` and our own packages are never looked up. Everything that goes wrong (offline, timeout, unknown
package) means "not known to be heavy": the check never blocks on its own failure.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Protocol
from urllib.parse import quote

import requests

from bmsdna.devtools.deps.install_cmd import Install, installs, parse_spec
from bmsdna.devtools.deps.osv import NPM_URL, PYPI_URL
from bmsdna.devtools.deps.versions import Ecosystem, normalize_name

MAX_PACKAGES = 30
MAX_MB = 150
DEADLINE_SECS = 18.0  # whole check; a hook gets 30 s, one slow request can still overrun it by HTTP_TIMEOUT_SECS
HTTP_TIMEOUT_SECS = 8.0
MB = 1024 * 1024

STATIC_HEAVY: dict[str, str] = {
    # PyPI
    "torch": "PyTorch (~1 GB with CUDA)",
    "torchvision": "PyTorch vision (pulls torch)",
    "torchaudio": "PyTorch audio (pulls torch)",
    "tensorflow": "TensorFlow (~600 MB)",
    "tensorflow-cpu": "TensorFlow (~250 MB)",
    "jax": "JAX (pulls jaxlib)",
    "jaxlib": "JAX binaries",
    "pyspark": "Spark (~300 MB)",
    "opencv-python": "OpenCV (~60 MB)",
    "opencv-contrib-python": "OpenCV (~70 MB)",
    "onnxruntime-gpu": "ONNX Runtime GPU (~300 MB)",
    # npm
    "electron": "Electron downloads a full Chromium (~200 MB)",
    "cypress": "Cypress downloads a ~500 MB binary",
    "puppeteer": "Puppeteer downloads Chromium (~170 MB)",
    "@tensorflow/tfjs-node": "TensorFlow native binaries",
    "onnxruntime-node": "ONNX Runtime native binaries",
}
PREFER_DUCKDB_REASON = "DuckDB is usually the better fit (SQL over files and dataframes, see the duckdb skill)"
PREFER_DUCKDB = {"pandas", "polars", "polars-lts-cpu", "polars-u64-idx", "modin"}
STATIC_HEAVY_PREFIXES = ("nvidia-",)  # CUDA wheels, hundreds of MB each
INTERNAL_PREFIXES = ("bmsdna-", "@bmsuisse/")
INTERNAL_NAMES = {"pgdevkit", "arrowbricks", "onetrade-mock", "tree-sitter-cal", "playwright-bun-unofficial"}
MANIFESTS = ("pyproject.toml", "package.json")
NOT_PACKAGES = {"version", "node", "npm", "bun", "yarn", "pnpm"}

_NPM_DEP = re.compile(r'"(@?[\w./-]+)"\s*:\s*"(?:[\^~<>=]*\d[^"]*|latest|\*)"')
_PY_DEP_SPEC = re.compile(r"""["']([A-Za-z][\w.-]*)(?:\[[^\]]*\])?\s*(?:==|>=|<=|~=|!=|<|>)[^"']*["']""")
_PY_DEP_BARE = re.compile(r"""^\s*["']([A-Za-z][\w.-]*)(?:\[[^\]]*\])?["'],?\s*$""", re.MULTILINE)
_REQ_LINE = re.compile(r"^([A-Za-z][\w.-]*)(?:\[[^\]]*\])?\s*(?:[<>=~!;].*)?$", re.MULTILINE)


class Registry(Protocol):
    """What the check needs from the outside; `PublicRegistry` is the real one, tests pass a fake."""

    def pypi_resolve(self, spec: str, timeout: float) -> list[tuple[str, str]] | None: ...
    def pypi_artifact_size(self, name: str, version: str) -> int: ...
    def npm_meta(self, name: str, version: str | None) -> dict[str, Any] | None: ...


def _public_index_env() -> dict[str, str]:
    """Our environment minus every uv/pip index setting."""
    return {k: v for k, v in os.environ.items() if not re.match(r"(UV|PIP)_.*(INDEX|FIND_LINKS)", k)}


class PublicRegistry:
    def __init__(self) -> None:
        self._session = requests.Session()
        self._session.headers["User-Agent"] = "bdt (bmsuisse devtools; https://github.com/bmsuisse/devtools)"

    def _get(self, url: str) -> dict[str, Any] | None:
        try:
            response = self._session.get(url, timeout=HTTP_TIMEOUT_SECS)
            return response.json() if response.ok else None
        except requests.RequestException, ValueError:
            return None

    def pypi_resolve(self, spec: str, timeout: float) -> list[tuple[str, str]] | None:
        """Pinned (name, version) pairs `uv pip compile` resolves on public PyPI, or None if it can't."""
        uv = shutil.which("uv")
        if uv is None:
            return None
        command = [uv, "pip", "compile", "-", "-q", "--no-header", "--no-annotate", "--no-build", "--no-config"]
        command += ["--default-index", "https://pypi.org/simple"]
        with tempfile.TemporaryDirectory() as tmp:
            try:
                result = subprocess.run(
                    command,
                    check=False,
                    input=spec + "\n",
                    capture_output=True,
                    text=True,
                    timeout=max(timeout, 1.0),
                    cwd=tmp,
                    env=_public_index_env(),
                )
            except OSError, subprocess.SubprocessError:
                return None
        if result.returncode != 0:
            return None
        pairs = [
            (m.group(1), m.group(2))
            for line in result.stdout.splitlines()
            if (m := re.match(r"^([\w.-]+)==(\S+)$", line))
        ]
        return pairs or None

    def pypi_artifact_size(self, name: str, version: str) -> int:
        data = self._get(f"{PYPI_URL}/{quote(name)}/{quote(version)}/json") or {}
        files: list[dict[str, Any]] = data.get("urls") or []
        wheels = [f.get("size") or 0 for f in files if f.get("packagetype") == "bdist_wheel"]
        return max(wheels or [f.get("size") or 0 for f in files] or [0])

    def npm_meta(self, name: str, version: str | None) -> dict[str, Any] | None:
        return self._get(f"{NPM_URL}/{quote(name, safe='@')}/{version or 'latest'}")


@dataclass(frozen=True)
class Verdict:
    name: str
    heavy: bool
    summary: str  # one line for the user
    packages: int = 0
    megabytes: float = 0.0


@dataclass
class Limits:
    max_packages: int = MAX_PACKAGES
    max_mb: float = MAX_MB
    deadline: float = field(default_factory=lambda: time.monotonic() + DEADLINE_SECS)


def is_internal(name: str) -> bool:
    return name in INTERNAL_NAMES or name.startswith(INTERNAL_PREFIXES)


def static_reason(install: Install) -> str | None:
    if reason := STATIC_HEAVY.get(install.name):
        return reason
    if install.name.startswith(STATIC_HEAVY_PREFIXES):
        return "NVIDIA CUDA wheel (hundreds of MB)"
    if install.ecosystem == "PyPI" and install.name in PREFER_DUCKDB:
        return PREFER_DUCKDB_REASON
    return None


def _pypi_tree(registry: Registry, install: Install, limits: Limits) -> list[tuple[str, int]] | None:
    """[(package, bytes)] of the resolved tree; sizes not fetched before the deadline count as 0."""
    resolved = registry.pypi_resolve(
        install.spec if install.version else install.name, limits.deadline - time.monotonic()
    )
    if not resolved:
        return None

    def size(nv: tuple[str, str]) -> int:
        return registry.pypi_artifact_size(*nv) if time.monotonic() < limits.deadline else 0

    with ThreadPoolExecutor(max_workers=16) as pool:
        sizes = list(pool.map(size, resolved))
    return [(name, s) for (name, _), s in zip(resolved, sizes, strict=True)]


def _npm_tree(registry: Registry, install: Install, limits: Limits) -> list[tuple[str, int]] | None:
    """Walk `dependencies` level by level; stops once over the package limit (already heavy) or at the deadline."""
    seen: dict[str, int] = {}
    level: list[tuple[str, str | None]] = [(install.name, install.version)]
    with ThreadPoolExecutor(max_workers=16) as pool:
        while level and len(seen) <= limits.max_packages and time.monotonic() < limits.deadline:
            metas = list(pool.map(lambda nv: registry.npm_meta(*nv), level))
            nxt: list[tuple[str, str | None]] = []
            for (name, _), meta in zip(level, metas, strict=True):
                if meta is None:
                    if name == install.name:
                        return None
                    continue
                seen[name] = (meta.get("dist") or {}).get("unpackedSize") or 0
                nxt += [(dep, None) for dep in (meta.get("dependencies") or {}) if dep not in seen]
            level = list(dict.fromkeys(nxt))
    return list(seen.items())


def assess(install: Install, registry: Registry, limits: Limits | None = None) -> Verdict | None:
    """The verdict for one package, or None when it can't be told (internal, unknown, offline)."""
    limits = limits or Limits()
    if reason := static_reason(install):
        return Verdict(install.name, True, f"{install.name}: {reason}")
    if is_internal(install.name):
        return None
    tree = (
        _pypi_tree(registry, install, limits) if install.ecosystem == "PyPI" else _npm_tree(registry, install, limits)
    )
    if not tree:
        return None
    total = sum(size for _, size in tree)
    heavy = len(tree) > limits.max_packages or total > limits.max_mb * MB
    npm = install.ecosystem == "npm"
    count = f"{len(tree)}+" if npm and len(tree) > limits.max_packages else str(len(tree))
    summary = f"{install.name}: about {count} packages, {total / MB:.0f} MB" + (" (estimate)" if npm else "")
    largest = ", ".join(f"{n} {s / MB:.0f} MB" for n, s in sorted(tree, key=lambda p: -p[1])[:3] if s >= MB)
    return Verdict(install.name, heavy, summary + (f"; largest: {largest}" if largest else ""), len(tree), total / MB)


# --- what to check ----------------------------------------------------------------------------------------------


def _folders(cwd: str) -> list[Path]:
    folder = Path(cwd or ".").resolve()
    return [folder, *folder.parents][:4]  # cwd and up to 3 levels above


def private_scopes(cwd: str) -> set[str]:
    """npm scopes mapped to a registry in .npmrc / bunfig.toml: not public."""
    scopes: set[str] = set()
    for folder in _folders(cwd):
        for fname in (".npmrc", "bunfig.toml"):
            try:
                text = (folder / fname).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            scopes |= {m.lower() for m in re.findall(r"""(@[\w.-]+)["']?\s*[:=]""", text)}
    return scopes


def _mentions(text: str, name: str) -> bool:
    return re.search(rf"(?<![\w@/.-]){re.escape(name)}(?![\w.-])", text, re.IGNORECASE) is not None


def declared(name: str, cwd: str) -> bool:
    """Is `name` already named in a pyproject.toml / package.json at cwd or up to 3 levels above?"""
    for folder in _folders(cwd):
        for manifest in MANIFESTS:
            try:
                if _mentions((folder / manifest).read_text(encoding="utf-8", errors="replace"), name):
                    return True
            except OSError:
                continue
    return False


def added_in_edit(tool_input: dict[str, Any]) -> list[Install]:
    """Packages an Edit/Write puts into a manifest that its file did not name before."""
    path = str(tool_input.get("file_path", ""))
    fname = PurePosixPath(path.replace("\\", "/")).name
    ecosystem: Ecosystem
    if fname == "package.json":
        ecosystem, patterns = "npm", [_NPM_DEP]
    elif fname == "pyproject.toml":
        ecosystem, patterns = "PyPI", [_PY_DEP_SPEC, _PY_DEP_BARE]
    elif re.fullmatch(r"requirements.*\.txt", fname):
        ecosystem, patterns = "PyPI", [_REQ_LINE]
    else:
        return []
    texts = [str(tool_input.get("content", "")), str(tool_input.get("new_string", ""))]
    texts += [str(e.get("new_string", "")) for e in tool_input.get("edits") or [] if isinstance(e, dict)]
    try:
        existing = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        existing = ""
    out: dict[str, Install] = {}
    for text in texts:
        for pattern in patterns:
            for m in pattern.finditer(text):
                name = normalize_name(ecosystem, m.group(1))
                if name in NOT_PACKAGES or name in out or _mentions(existing, m.group(1)):
                    continue
                if install := parse_spec(ecosystem, m.group(1)):
                    out[name] = install
    return list(out.values())


def check(candidates: list[Install], cwd: str, registry: Registry, limits: Limits | None = None) -> list[Verdict]:
    """Verdicts of the heavy candidates; skips declared packages and private npm scopes."""
    limits = limits or Limits()
    private = private_scopes(cwd)
    todo = [
        i for i in dict.fromkeys(candidates) if not declared(i.name, cwd) and i.name.split("/", 1)[0] not in private
    ]
    verdicts = (assess(i, registry, limits) for i in todo)
    return [v for v in verdicts if v and v.heavy]


def hook_answer(
    data: dict[str, Any], registry_factory: Callable[[], Registry] = PublicRegistry, limits: Limits | None = None
) -> dict[str, Any] | None:
    """The `PreToolUse` hook output for a Claude Code hook payload: `ask` for a heavy install, else None."""
    tool_input = data.get("tool_input") or {}
    if data.get("tool_name") == "Bash":
        candidates = installs(str(tool_input.get("command", "")))
    else:
        candidates = added_in_edit(tool_input)
    if not candidates:
        return None
    heavy = check(candidates, str(data.get("cwd") or ""), registry_factory(), limits)
    if not heavy:
        return None
    reason = (
        "Heavy dependency, please confirm: " + "; ".join(v.summary for v in heavy) + ". "
        "Approve only if this is really needed; a smaller alternative or an existing dependency is usually enough."
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "ask",
            "permissionDecisionReason": reason,
        }
    }


def run_hook(stdin_text: str, registry_factory: Callable[[], Registry] = PublicRegistry) -> str:
    """Hook entry: JSON in, JSON out ("" for no opinion). Never raises on bad input."""
    try:
        data = json.loads(stdin_text)
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    answer = hook_answer(data, registry_factory)
    return json.dumps(answer) if answer else ""
