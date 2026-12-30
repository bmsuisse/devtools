"""`bdt deps heavy`: is a package a fat dependency (known giant, many packages, big download)?

Meant for agents: an install of such a package is a decision for the user (`--hook` is a Claude Code `PreToolUse`
hook that answers `ask`). "Heavy" is one of

- the package is on `STATIC_HEAVY_PYPI` / `STATIC_HEAVY_NPM` (known giants, no network needed),
- the package is on `PREFER_DUCKDB` (dataframe libraries: DuckDB is usually the better fit, so the user decides), is
  langchain / langgraph (we prefer pydantic-ai), or is discouraged for another reason on the static lists,
- its resolved tree has more than `max_packages` packages,
- the tree's artifacts add up to more than `max_mb` MB.

Python trees come from `uv pip compile` (metadata only) on public PyPI with every configured index ignored. npm
trees are walked through registry.npmjs.org with every range read as "latest" (an estimate). Names reach only those
two public registries, which is what installing a public package does anyway; but a private package the check
cannot recognise as private (not one of our internal names, not in a scope mapped to a registry in the project's or
the user's `.npmrc` / `bunfig.toml`) has its name sent there too, where it simply does not exist. Everything that
goes wrong (offline, timeout, unknown package, bad hook input) means "not known to be heavy": the check never
blocks on its own failure.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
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
MAX_CRATES = 150  # no wheels: everything is compiled, so a Rust tree is judged by its crate count alone
DEADLINE_SECS = 18.0  # whole check; a hook gets 30 s, one slow request can still overrun it by HTTP_TIMEOUT_SECS
HTTP_TIMEOUT_SECS = 8.0
MB = 1024 * 1024

STATIC_HEAVY_PYPI: dict[str, str] = {
    "nicegui": "NiceGUI is no longer used: build a real React app with the init-app-stack skill",
    "docling": "document conversion, pulls torch and ML models",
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
}
STATIC_HEAVY_NPM: dict[str, str] = {
    "pdfjs-dist": "36 MB; usually better to render PDFs on the server with Typst (pdf-typst skill)",
    "react-pdf": "pulls pdfjs-dist; usually better to render PDFs on the server with Typst (pdf-typst skill)",
    "electron": "Electron downloads a full Chromium (~200 MB)",
    "cypress": "Cypress downloads a ~500 MB binary",
    "puppeteer": "Puppeteer downloads Chromium (~170 MB)",
    "@tensorflow/tfjs-node": "TensorFlow native binaries",
    "onnxruntime-node": "ONNX Runtime native binaries",
}
PREFER_DUCKDB_REASON = "DuckDB is usually the better fit (SQL over files and dataframes, see the duckdb skill)"
PREFER_DUCKDB = {"pandas", "polars", "polars-lts-cpu", "polars-u64-idx", "modin"}
STATIC_HEAVY_CRATES: dict[str, str] = {
    "docling": "document conversion, about 180 crates with minimal features, 320 by default",
    "v8": "downloads or compiles V8, minutes to build",
    "ort": "downloads ONNX Runtime binaries",
    "rdkafka": "compiles librdkafka (C), minutes to build",
    "whisper-rs": "compiles whisper.cpp (C++), minutes to build",
    "llama-cpp-2": "compiles llama.cpp (C++), minutes to build",
    "bevy": "game engine, hundreds of crates and minutes to compile",
    "tauri": "desktop app framework, hundreds of crates",
    "datafusion": "query engine, hundreds of crates",
    "burn": "deep learning framework, hundreds of crates",
    "tch": "libtorch bindings, downloads ~2 GB",
}
PREFER_DUCKDB_CRATES = {"polars"}
# Crates that are small to resolve but compile a lot of C/C++ when a feature is on: (crate, feature) -> reason.
NATIVE_BUILD_FEATURES: dict[tuple[str, str], str] = {
    ("duckdb", "bundled"): "feature bundled compiles DuckDB (C++), 10+ minutes",
    ("openssl", "vendored"): "feature vendored builds OpenSSL from source, minutes",
    ("openssl-sys", "vendored"): "feature vendored builds OpenSSL from source, minutes",
    ("libsqlite3-sys", "bundled-sqlcipher-vendored-openssl"): "builds SQLCipher and OpenSSL from source, minutes",
}
# Names that are never the package meant: blocked outright (`deny`) instead of asked about.
WRONG_PACKAGES: dict[tuple[Ecosystem, str], str] = {
    ("npm", "biome"): "`biome` on npm is an unrelated package; the linter is `@biomejs/biome`.",
}
# Approved, never asked about: what `init-app-stack` installs (templates/ and scripts/create.py of the skills repo) plus
# what the owner approved on 2026-12-11 (pydantic-ai, fastmcp, azure-monitor-opentelemetry, react-native).
# `bmsdna-*` and `@bmsuisse/*` are ours (INTERNAL_PREFIXES). Keep in sync when the templates change.
APPROVED: dict[Ecosystem, frozenset[str]] = {
    "PyPI": frozenset(
        [
            "fastapi",
            "granian",
            "pgdevkit",
            "pgqueuer",
            "pydantic-settings",
            "pytest",
            "pytest-asyncio",
            "pydantic-ai",
            "fastmcp",
            "azure-monitor-opentelemetry",
            "ruff",
            "ty",
            "typer",
            "uv-build",
            "setuptools",
        ]
    ),
    "npm": frozenset(
        [
            "@biomejs/biome",
            "@heroicons/react",
            "@hey-api/openapi-ts",
            "@tailwindcss/vite",
            "@tanstack/react-devtools",
            "@tanstack/react-form",
            "@tanstack/react-query",
            "@tanstack/react-query-devtools",
            "@tanstack/react-router",
            "@tanstack/react-router-devtools",
            "@tanstack/react-table",
            "@tanstack/react-virtual",
            "@tanstack/router-plugin",
            "@types/node",
            "@types/react",
            "@types/react-dom",
            "@vitejs/plugin-react",
            "class-variance-authority",
            "clsx",
            "lucide-react",
            "react",
            "react-dom",
            "react-native",
            "tailwind-merge",
            "tailwindcss",
            "tsrs",
            "tw-animate-css",
            "typescript",
            "vite",
            "zod",
            "zustand",
        ]
    ),
    "crates.io": frozenset(
        [
            "assert-cmd",
            "axum",
            "bb8",
            "bb8-postgres",
            "clap",
            "dotenvy",
            "http-body-util",
            "predicates",
            "rustls",
            "rustls-platform-verifier",
            "serde",
            "serde-json",
            "thiserror",
            "tokio",
            "tokio-postgres",
            "tokio-postgres-rustls",
            "tower",
            "tower-http",
            "tracing",
            "tracing-subscriber",
            "utoipa",
            "utoipa-axum",
        ]
    ),
}
# Common packages measured light (see `bdt deps heavy`): no lookup needed.
# Measured 2026-12 with this check over the direct dependencies of our projects (default extras, so a spec with extras
# like `uvicorn[standard]` is still looked up). Crates are not listed: their tree depends on the features, and
# `cargo tree` is fast anyway. Re-measure rather than add by hand: `bdt deps heavy PACKAGE`.
KNOWN_LIGHT: dict[Ecosystem, frozenset[str]] = {
    "PyPI": frozenset(
        [
            "adlfs",
            "aiofiles",
            "aiohttp",
            "argon2-cffi",
            "arro3-core",
            "async-lru",
            "asyncpg",
            "autoflake",
            "azure-identity",
            "azure-",
            "servicebus",
            "azure-storage-blob",
            "azure-storage-file-datalake",
            "cryptography",
            "databricks-sdk",
            "databricks-sql-",
            "connector",
            "defusedxml",
            "deltalake",
            "deltalake2db",
            "docker",
            "duckdb",
            "faker",
            "fastexcel",
            "httpx",
            "httpx-ntlm",
            "httpx2",
            "hypothesis",
            "import-linter",
            "isort",
            "itsdangerous",
            "jinja2",
            "jsonschema",
            "lark",
            "lxml",
            "lxml-stubs",
            "meilisearch",
            "msal",
            "mssql-python",
            "numexpr",
            "numpy",
            "openai",
            "openpyxl",
            "opentelemetry-instrumentation-aiohttp-client",
            "opentelemetry-",
            "instrumentation-fastapi",
            "orjson",
            "packaging",
            "pdf-oxide",
            "pem",
            "pgqueuer",
            "phonenumbers",
            "pillow",
            "pip-system-certs",
            "playwright",
            "plotly",
            "prek",
            "procrastinate",
            "psutil",
            "psycopg",
            "psycopg-pool",
            "pyarrow",
            "pyarrow-stubs",
            "pycln",
            "pydantic",
            "pydantic-ai-harness",
            "pydantic-ai-slim",
            "pydantic-monty",
            "pyjwt",
            "pyodbc",
            "pypdf",
            "pypdfium2",
            "pyright",
            "pytest-cov",
            "pytest-env",
            "pytest-playwright",
            "pytest-timeout",
            "python-docx",
            "python-dotenv",
            "python-multipart",
            "python-pptx",
            "pytz",
            "pyyaml",
            "redis",
            "reportlab",
            "requests",
            "requests-ntlm",
            "rich",
            "ruamel-yaml",
            "rustworkx",
            "segno",
            "shandy-sqlfmt",
            "skillup",
            "sqlglot",
            "starlette",
            "tenacity",
            "tomli-w",
            "tqdm",
            "tree-sitter",
            "truststore",
            "types-lxml",
            "typst",
            "tzdata",
            "unidecode",
            "uvicorn",
            "xlsxwriter",
            "xmltodict",
            "xxhash",
            "yamlfix",
            "zeep",
            "zensical",
            "zxing-cpp",
        ]
    ),
    "npm": frozenset(
        [
            "@atlaskit/pragmatic-drag-and-drop",
            "@base-ui/react",
            "@codemirror/autocomplete",
            "@codemirror/commands",
            "@codemirror/lang-json",
            "@codemirror/language",
            "@codemirror/lint",
            "@codemirror/state",
            "@codemirror/view",
            "@eslint/js",
            "@expo/metro-runtime",
            "@fontsource-variable/inter",
            "@fullcalendar/react",
            "@playwright/test",
            "@radix-",
            "ui/react-dialog",
            "@radix-ui/react-scroll-area",
            "@radix-ui/react-tooltip",
            "@resvg/resvg-js",
            "@shadcn/lint",
            "@tanstack/query-async-storage-persister",
            "@tanstack/react-hotkeys",
            "@tanstack/react-query-persist-client",
            "@testing-library/dom",
            "@testing-library/jest-dom",
            "@testing-library/react",
            "@testing-library/user-event",
            "@tiptap/react",
            "@types/bun",
            "@types/leaflet",
            "@uiw/react-codemirror",
            "@xyflow/react",
            "chart.js",
            "cmdk",
            "date-fns",
            "dompurify",
            "eslint-plugin-react-refresh",
            "expo-audio",
            "expo-keep-awake",
            "expo-network",
            "expo-secure-store",
            "expo-",
            "status-bar",
            "fflate",
            "globals",
            "idb-keyval",
            "jspdf",
            "jspdf-autotable",
            "leaflet",
            "oxlint",
            "playwright-core",
            "react-leaflet",
            "react-native-safe-area-context",
            "react-native-svg",
            "react-native-web",
            "",
            "sonner",
            "typescript-eslint",
            "vega-embed",
            "vega-lite",
            "vue",
            "vue-tsc",
            "xlsx",
        ]
    ),
    "crates.io": frozenset(),
}
PREFER_PYDANTIC_AI_REASON = "we prefer pydantic-ai for agents and LLM apps over langchain / langgraph"
PREFER_PYDANTIC_AI_PREFIXES = ("langchain", "langgraph")  # the whole family: langchain-openai, langgraph-checkpoint-...
STATIC_HEAVY_PREFIXES = ("nvidia-",)  # CUDA wheels, hundreds of MB each
INTERNAL_PREFIXES = ("bmsdna-", "@bmsuisse/")
INTERNAL_NAMES = {"pgdevkit", "arrowbricks", "onetrade-mock", "tree-sitter-cal", "playwright-bun-unofficial"}
MANIFESTS = ("pyproject.toml", "package.json", "Cargo.toml")
NOT_PACKAGES = {"version", "node", "npm", "bun", "yarn", "pnpm"}

_CRATE_NAME = re.compile(r"[A-Za-z0-9_-]+")
_CARGO_REQ = re.compile(r"[\w.^~=<>*, +-]+")
_FEATURE = re.compile(r"[A-Za-z0-9_.+-]+")
_NPM_DEP = re.compile(r'"(@?[\w./-]+)"\s*:\s*"(?:[\^~<>=]*\d[^"]*|latest|\*)"')
_REQ_LINE = re.compile(r"^([A-Za-z][\w.-]*)(?:\[[^\]]*\])?\s*(?:[<>=~!;].*)?$", re.MULTILINE)


class Registry(Protocol):
    """What the check needs from the outside; `PublicRegistry` is the real one, tests pass a fake."""

    def pypi_resolve(self, spec: str, timeout: float) -> list[tuple[str, str]] | None: ...
    def pypi_artifact_size(self, name: str, version: str) -> int: ...
    def npm_meta(self, name: str, version: str | None) -> dict[str, Any] | None: ...
    def cargo_tree(self, install: Install, timeout: float) -> list[str] | None: ...


def _public_index_env() -> dict[str, str]:
    """Our environment minus every uv/pip index setting."""
    return {k: v for k, v in os.environ.items() if not re.match(r"(UV|PIP)_.*(INDEX|FIND_LINKS)", k)}


def _cargo_source_replaced() -> bool:
    """Is cargo configured to take crates.io from somewhere else (source replacement, a private registry)?

    Then `cargo tree` would send our crate names there and not to public crates.io, so the lookup is skipped.
    """
    if any(key.startswith(("CARGO_SOURCE_", "CARGO_REGISTRIES_")) for key in os.environ):
        return True
    home = Path(os.environ.get("CARGO_HOME") or Path.home() / ".cargo")
    for name in ("config.toml", "config"):
        try:
            if re.search(
                r"^\s*\[(source|registries)\b",
                (home / name).read_text(encoding="utf-8", errors="replace"),
                re.MULTILINE,
            ):
                return True
        except OSError:
            continue
    return False


class PublicRegistry:
    def __init__(self) -> None:
        self._session = requests.Session()
        self._session.headers["User-Agent"] = "bdt (bmsuisse devtools; https://github.com/bmsuisse/devtools)"
        # Absolute end of all work: after it no request or subprocess starts, so threads left behind by
        # `_map_until` finish within a request timeout and the process can exit inside a hook's 30 s.
        self._hard_deadline = time.monotonic() + DEADLINE_SECS + 3.0

    def _remaining(self) -> float:
        return self._hard_deadline - time.monotonic()

    def _get(self, url: str) -> dict[str, Any] | None:
        """JSON of the URL, or None. One retry after a 429 (registry.npmjs.org throttles bursts)."""
        for attempt in range(2):
            if self._remaining() <= 0:
                return None
            try:
                response = self._session.get(url, timeout=min(HTTP_TIMEOUT_SECS, max(self._remaining(), 0.5)))
                if response.status_code == 429 and attempt == 0 and self._remaining() > 1.5:
                    time.sleep(1.0)
                    continue
                return response.json() if response.ok else None
            except requests.RequestException, ValueError:
                return None
        return None

    def pypi_resolve(self, spec: str, timeout: float) -> list[tuple[str, str]] | None:
        """Pinned (name, version) pairs `uv pip compile` resolves on public PyPI, or None if it can't."""
        uv = shutil.which("uv")
        timeout = min(timeout, self._remaining())
        if uv is None or timeout <= 0:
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
                    timeout=timeout,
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

    def cargo_tree(self, install: Install, timeout: float) -> list[str] | None:
        """Crates `cargo tree -e normal,build` builds for the host with the install's features, or None if it can't.

        A throwaway crate depending on the package, declared the way `cargo add` would (version, features, default
        features): features change what gets built, so they change the tree, unlike Cargo.lock which lists them all.
        """
        timeout = min(timeout, self._remaining())
        if timeout <= 0 or _cargo_source_replaced():
            return None
        search = os.pathsep.join([os.environ.get("PATH", ""), str(Path.home() / ".cargo" / "bin")])
        cargo = shutil.which("cargo", path=search)
        req = install.version if install.version and _CARGO_REQ.fullmatch(install.version) else "*"
        name = re.split(r"[@=<>~!\s]", install.spec, maxsplit=1)[
            0
        ]  # as typed: cargo wants `azure_core`, not `azure-core`
        if cargo is None or not _CRATE_NAME.fullmatch(name) or not all(_FEATURE.fullmatch(f) for f in install.features):
            return None
        features = ", ".join(f'"{f}"' for f in install.features)
        manifest = (
            '[package]\nname = "bdt-heavy-probe"\nversion = "0.0.0"\nedition = "2021"\n\n[lib]\npath = "lib.rs"\n\n'
            f'[dependencies]\n"{name}" = {{ version = "{req}", features = [{features}], '
            f"default-features = {str(install.default_features).lower()} }}\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "Cargo.toml").write_text(manifest, encoding="utf-8")
            (Path(tmp) / "lib.rs").write_text("", encoding="utf-8")
            try:
                result = subprocess.run(
                    [cargo, "tree", "-e", "normal,build", "--prefix", "none", "-f", "{p}", "-q"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    cwd=tmp,
                    env={**os.environ, "CARGO_TERM_COLOR": "never"},
                )
            except OSError, subprocess.SubprocessError:
                return None
        if result.returncode != 0:
            return None
        crates = {line.split()[0] for line in result.stdout.splitlines() if line.strip()} - {"bdt-heavy-probe"}
        return sorted(crates) or None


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
    max_crates: int = MAX_CRATES
    deadline: float = field(default_factory=lambda: time.monotonic() + DEADLINE_SECS)


def is_internal(name: str) -> bool:
    return name in INTERNAL_NAMES or name.startswith(INTERNAL_PREFIXES)


def static_reason(install: Install) -> str | None:
    if install.ecosystem == "npm":
        return STATIC_HEAVY_NPM.get(install.name)
    if install.ecosystem == "crates.io":
        if install.name in PREFER_DUCKDB_CRATES:
            return PREFER_DUCKDB_REASON
        native = (NATIVE_BUILD_FEATURES.get((install.name, f)) for f in install.features)
        return STATIC_HEAVY_CRATES.get(install.name) or next((r for r in native if r), None)
    if reason := STATIC_HEAVY_PYPI.get(install.name):
        return reason
    if install.name.startswith(PREFER_PYDANTIC_AI_PREFIXES):
        return PREFER_PYDANTIC_AI_REASON
    if install.name.startswith(STATIC_HEAVY_PREFIXES):
        return "NVIDIA CUDA wheel (hundreds of MB)"
    return PREFER_DUCKDB_REASON if install.name in PREFER_DUCKDB else None


def _map_until[T, R](fn: Callable[[T], R], items: list[T], deadline: float) -> list[R | None]:
    """`fn` over items in parallel; results not ready at the deadline are None and their threads are not awaited."""
    pool = ThreadPoolExecutor(max_workers=8)
    try:
        futures = [pool.submit(fn, item) for item in items]
        wait(futures, timeout=max(deadline - time.monotonic(), 0))
        return [f.result() if f.done() and f.exception() is None else None for f in futures]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _pypi_tree(registry: Registry, install: Install, limits: Limits) -> list[tuple[str, int]] | None:
    """[(package, bytes)] of the resolved tree; sizes not fetched before the deadline count as 0."""
    resolved = registry.pypi_resolve(
        install.spec if install.version else install.name, limits.deadline - time.monotonic()
    )
    if not resolved:
        return None

    sizes = _map_until(lambda nv: registry.pypi_artifact_size(*nv), resolved, limits.deadline)
    return [(name, s or 0) for (name, _), s in zip(resolved, sizes, strict=True)]


def _npm_tree(registry: Registry, install: Install, limits: Limits) -> list[tuple[str, int]] | None:
    """Walk `dependencies` level by level; stops once over the package limit (already heavy) or at the deadline."""
    seen: dict[str, int] = {}
    level: list[tuple[str, str | None]] = [(install.name, install.version)]
    while level and len(seen) <= limits.max_packages and time.monotonic() < limits.deadline:
        metas = _map_until(lambda nv: registry.npm_meta(*nv), level, limits.deadline)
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


def _cargo_tree(registry: Registry, install: Install, limits: Limits) -> list[tuple[str, int]] | None:
    crates = registry.cargo_tree(install, limits.deadline - time.monotonic())
    return [(c, 0) for c in crates] if crates else None


def _features_note(install: Install) -> str:
    parts = [f"features {','.join(install.features)}"] if install.features else []
    if not install.default_features:
        parts.append("no default features")
    return f" ({'; '.join(parts)})" if parts else ""


def assess(install: Install, registry: Registry, limits: Limits | None = None) -> Verdict | None:
    """The verdict for one package, or None when it can't be told (unknown, not public, offline)."""
    limits = limits or Limits()
    if install.name in APPROVED[install.ecosystem]:
        return Verdict(install.name, False, f"{install.name}: approved")
    if is_internal(install.name):
        return Verdict(install.name, False, f"{install.name}: ours")
    if reason := static_reason(install):
        return Verdict(install.name, True, f"{install.name}: {reason}")
    if install.name in KNOWN_LIGHT[install.ecosystem] and "[" not in install.spec:
        return Verdict(install.name, False, f"{install.name}: known light")
    if install.ecosystem == "crates.io":
        crates = _cargo_tree(registry, install, limits)
        if not crates:
            return None
        summary = f"{install.name}{_features_note(install)}: about {len(crates)} crates, all compiled from source"
        return Verdict(install.name, len(crates) > limits.max_crates, summary, len(crates))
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
    """npm scopes mapped to a registry in a project or user .npmrc / bunfig.toml: not public."""
    scopes: set[str] = set()
    for folder in [*_folders(cwd), Path.home()]:  # project levels, then the user's own ~/.npmrc / ~/bunfig.toml
        for fname in (".npmrc", "bunfig.toml", ".bunfig.toml"):
            try:
                text = (folder / fname).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            scopes |= {m.lower() for m in re.findall(r"""(@[\w.-]+)["']?\s*[:=]""", text)}
    return scopes


def _mentions(text: str, name: str) -> bool:
    """Does text name the package? `-`, `_` and `.` are interchangeable (PyPI and crates.io treat them so)."""
    body = r"[-_.]+".join(re.escape(part) for part in re.split(r"[-_.]+", name))
    return re.search(rf"(?<![\w@/.-]){body}(?![\w.-])", text, re.IGNORECASE) is not None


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


def _cargo_deps(text: str) -> dict[str, Install]:
    """Registry crates a Cargo.toml declares (every dependency table), with their features."""
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}
    kinds = ("dependencies", "dev-dependencies", "build-dependencies")
    tables = [doc.get(k) for k in kinds] + [(doc.get("workspace") or {}).get("dependencies")]
    tables += [t.get(k) for t in (doc.get("target") or {}).values() if isinstance(t, dict) for k in kinds]
    out: dict[str, Install] = {}
    for table in tables:
        for key, value in (table if isinstance(table, dict) else {}).items():
            spec = value if isinstance(value, dict) else {"version": value}
            if not isinstance(spec.get("version"), str) or {"path", "git", "workspace"} & spec.keys():
                continue
            name = str(spec.get("package", key))
            features = tuple(str(f) for f in spec.get("features") or [] if isinstance(f, str))
            default = spec.get("default-features", spec.get("default_features", True)) is not False
            out.setdefault(
                normalize_name("crates.io", name),
                Install("crates.io", normalize_name("crates.io", name), spec["version"], name, features, default),
            )
    return out


def _edited_text(tool_input: dict[str, Any], existing: str) -> str:
    """The file after a Write (its content) or Edit / MultiEdit (the replacements applied to `existing`)."""
    if isinstance(tool_input.get("content"), str):
        return tool_input["content"]
    edits = [tool_input] if "new_string" in tool_input else []
    edits += [e for e in tool_input.get("edits") or [] if isinstance(e, dict)]
    text = existing
    for edit in edits:
        old, new = edit.get("old_string"), edit.get("new_string")
        if isinstance(old, str) and isinstance(new, str) and old in text:
            text = text.replace(old, new, -1 if edit.get("replace_all") else 1)
    return text


def _pyproject_deps(text: str) -> dict[str, Install]:
    """Packages a pyproject.toml declares: dependencies, extras, dependency groups and build requirements only."""
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}
    project = doc.get("project") or {}
    specs: list[Any] = list(project.get("dependencies") or [])
    for extra in (project.get("optional-dependencies") or {}).values():
        specs += extra if isinstance(extra, list) else []
    for group in (doc.get("dependency-groups") or {}).values():
        specs += group if isinstance(group, list) else []
    specs += (doc.get("build-system") or {}).get("requires") or []
    specs += ((doc.get("tool") or {}).get("uv") or {}).get("dev-dependencies") or []
    out: dict[str, Install] = {}
    for spec in specs:
        if isinstance(spec, str) and (install := parse_spec("PyPI", spec.split(";", 1)[0].strip())):
            out.setdefault(install.name, install)
    return out


def added_in_edit(tool_input: dict[str, Any]) -> list[Install]:
    """Packages an Edit/Write puts into a manifest that its file did not name before."""
    path = str(tool_input.get("file_path", ""))
    fname = PurePosixPath(path.replace("\\", "/")).name
    if fname == "Cargo.toml":
        try:
            before = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            before = ""
        known = _cargo_deps(before)
        return [i for name, i in _cargo_deps(_edited_text(tool_input, before)).items() if name not in known]
    if fname == "pyproject.toml":
        try:
            before = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            before = ""
        known = _pyproject_deps(before)
        return [i for name, i in _pyproject_deps(_edited_text(tool_input, before)).items() if name not in known]
    ecosystem: Ecosystem
    if fname == "package.json":
        ecosystem, patterns = "npm", [_NPM_DEP]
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
    heavy: list[Verdict] = []
    for install in todo:
        if time.monotonic() >= limits.deadline:
            break  # out of time: what is left is "not known to be heavy"
        if (verdict := assess(install, registry, limits)) and verdict.heavy:
            heavy.append(verdict)
    return heavy


def _answer(decision: str, reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": reason,
        }
    }


def hook_answer(
    data: dict[str, Any], registry_factory: Callable[[], Registry] = PublicRegistry, limits: Limits | None = None
) -> dict[str, Any] | None:
    """The `PreToolUse` hook output for a Claude Code hook payload: `ask` for a heavy install, `deny` for a wrong package name (`WRONG_PACKAGES`), else None."""
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    if data.get("tool_name") == "Bash":
        candidates = installs(str(tool_input.get("command", "")), str(data.get("cwd") or ""))
    else:
        candidates = added_in_edit(tool_input)
    if not candidates:
        return None
    if wrong := [c for c in candidates if (c.ecosystem, c.name) in WRONG_PACKAGES]:
        return _answer("deny", " ".join(WRONG_PACKAGES[(c.ecosystem, c.name)] for c in wrong))
    heavy = check(candidates, str(data.get("cwd") or ""), registry_factory(), limits)
    if not heavy:
        return None
    reason = (
        "Please confirm this dependency: " + "; ".join(v.summary for v in heavy) + ". "
        "Approve only if this is really needed; a smaller alternative or an existing dependency is usually enough."
    )
    return _answer("ask", reason)


def run_hook(stdin_text: str, registry_factory: Callable[[], Registry] = PublicRegistry) -> str:
    """Hook entry: JSON in, JSON out ("" for no opinion). Never raises: any error means no opinion."""
    try:
        data = json.loads(stdin_text)
        answer = hook_answer(data, registry_factory) if isinstance(data, dict) else None
        return json.dumps(answer) if answer else ""
    except Exception:
        return ""
