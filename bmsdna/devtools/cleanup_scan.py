"""Disk-usage reports behind `bdt cleanup caches`, `bdt cleanup stale-envs` and `bdt cleanup inspect`.

The reports are read-only: each cache row carries the command that would clean it, for the caller to run after the
user picked it (see the dev-cleanup skill). The only code here that deletes is `plan_clean` / `run_clean`, behind
`bdt cleanup caches --clean`. Sizes come from `du -sk` where available (it counts hard links once, which matters for
the uv/pnpm stores), else from a plain directory walk.
"""

from __future__ import annotations

import contextlib
import fnmatch
import os
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from bmsdna.devtools import worktree as worktree_mod

# `target`, `bin` and `obj` are common names: they only count next to the manifest that makes them build output.
_ENV_DIR_NAMES = frozenset({"node_modules", ".venv", "target", "bin", "obj", ".next", ".turbo"})
_DOTNET_PROJECTS = (".csproj", ".fsproj", ".vbproj")


def _run_out(cmd: list[str], timeout: float = 30) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False).stdout.strip()
    except OSError, subprocess.TimeoutExpired:
        return ""


def _walk_size_mb(path: Path) -> float:
    total, seen = 0, set()
    for dp, _, files in os.walk(path):
        for f in files:
            with contextlib.suppress(OSError):
                st = Path(dp, f).lstat()
                if st.st_nlink > 1:
                    if (st.st_dev, st.st_ino) in seen:
                        continue
                    seen.add((st.st_dev, st.st_ino))
                total += st.st_size
    return total / 2**20


def size_mb(path: Path) -> float:
    if not path.exists():
        return 0.0
    if shutil.which("du"):
        out = _run_out(["du", "-sk", str(path)], timeout=300).split()
        if out and out[0].isdigit():
            return int(out[0]) / 1024
    return _walk_size_mb(path)


# --- caches ---------------------------------------------------------------


@dataclass
class CacheRow:
    id: str
    label: str
    path: Path
    clean: str
    risk: str
    size_mb: float = 0.0


def _first_existing(*paths: Path) -> Path:
    return next((p for p in paths if p.exists()), paths[0])


def _rm(path: Path) -> str:
    return f"rm -rf {shlex.quote(str(path))}"


def _podman_content() -> str:
    """`podman system df` shows real content; the folder size is the VM's raw disk, which never shrinks by itself."""
    out = _run_out(["podman", "system", "df", "--format", "{{.Type}}: {{.Size}} ({{.Reclaimable}} reclaimable)"])
    return (
        " | ".join(out.splitlines()) if out else "podman not reachable (start `podman machine`) - real content unknown"
    )


def _dir_of(tool: str, *args: str, fallback: Path) -> Path:
    out = _run_out([tool, *args]) if shutil.which(tool) else ""
    return Path(out.splitlines()[-1]) if out else fallback


def cache_specs(home: Path) -> list[CacheRow]:
    lib = home / "Library"
    sccache = _first_existing(lib / "Caches/Mozilla.sccache", home / ".cache/sccache")
    pnpm = _first_existing(lib / "pnpm/store", home / ".local/share/pnpm/store")
    pip = _first_existing(lib / "Caches/pip", home / ".cache/pip")
    playwright = _first_existing(lib / "Caches/ms-playwright", home / ".cache/ms-playwright")
    huggingface = home / ".cache/huggingface"
    return [
        CacheRow(
            "podman",
            "Podman VM disk file; real content inside: " + _podman_content(),
            home / ".local/share/containers",
            "podman machine ssh -- sudo fstrim -av  (shrinks the VM disk file), then podman system prune -a -f; "
            "--volumes only if user agrees",
            "medium: prune -a removes every image not used by a running container; folder size is the VM disk, "
            "real gain is often much smaller",
        ),
        CacheRow(
            "docker", "Docker Desktop data", lib / "Containers/com.docker.docker", "docker system prune -a -f", "medium"
        ),
        CacheRow(
            "uv",
            "uv cache",
            _dir_of("uv", "cache", "dir", fallback=home / ".cache/uv"),
            "uv cache clean",
            "low: re-downloaded on next sync",
        ),
        CacheRow("npm", "npm cache", home / ".npm", "npm cache clean --force", "low"),
        CacheRow("bun", "bun install cache", home / ".bun/install/cache", "bun pm cache rm", "low"),
        CacheRow("pnpm", "pnpm store", pnpm, "pnpm store prune", "low"),
        CacheRow("pip", "pip cache", pip, "pip cache purge", "low"),
        CacheRow(
            "cargo",
            "cargo registry + git checkouts",
            home / ".cargo/registry",
            "rm -rf ~/.cargo/registry/cache ~/.cargo/git/checkouts",
            "low: re-downloaded on build",
        ),
        CacheRow(
            "sccache",
            "sccache compile cache",
            sccache,
            f"sccache --stop-server; {_rm(sccache)}",
            "low: slower next build",
        ),
        CacheRow(
            "rustup",
            "rustup toolchains (`rustup toolchain list`)",
            home / ".rustup/toolchains",
            "rustup toolchain uninstall <name>   # list first, keep the default",
            "medium: a repo pinning that toolchain re-installs it",
        ),
        CacheRow(
            "nuget",
            "NuGet package cache",
            home / ".nuget/packages",
            "dotnet nuget locals all --clear",
            "low: re-downloaded on restore",
        ),
        CacheRow("gradle", "gradle caches", home / ".gradle/caches", "rm -rf ~/.gradle/caches", "low: slow next build"),
        CacheRow(
            "huggingface",
            "HuggingFace model cache",
            huggingface,
            f"rm -rf {shlex.quote(str(huggingface))}/<model>   # list models first, they can be many GB",
            "medium: models must be re-downloaded",
        ),
        CacheRow(
            "playwright",
            "Playwright browsers",
            playwright,
            _rm(playwright),
            "low: `playwright install` restores",
        ),
        CacheRow(
            "homebrew",
            "Homebrew downloads",
            _dir_of("brew", "--cache", fallback=lib / "Caches/Homebrew"),
            "brew cleanup --prune=all",
            "low",
        ),
        CacheRow(
            "xcode-derived",
            "Xcode DerivedData",
            lib / "Developer/Xcode/DerivedData",
            _rm(lib / "Developer/Xcode/DerivedData"),
            "low: rebuilt",
        ),
        CacheRow(
            "xcode-sim",
            "Xcode simulators (unavailable)",
            lib / "Developer/CoreSimulator",
            "xcrun simctl delete unavailable",
            "low",
        ),
        CacheRow("trash", "Trash", home / ".Trash", "empty Trash (user does it in Finder)", "check first"),
        CacheRow("logs", "~/Library/Logs", lib / "Logs", "rm -rf ~/Library/Logs/*", "low"),
    ]


def _app_caches(home: Path, known: set[Path]) -> list[CacheRow]:
    """Each app cache under ~/Library/Caches as its own row, so the user can pick them one by one."""
    root = home / "Library/Caches"
    if not root.is_dir():
        return []
    return [
        CacheRow(f"appcache:{d.name}", f"App cache {d.name}", d, _rm(d), "low: app rebuilds it")
        for d in sorted(root.iterdir())
        if d.is_dir() and d not in known
    ]


def scan_caches(home: Path, min_mb: float) -> list[CacheRow]:
    rows = cache_specs(home)
    rows += _app_caches(home, {r.path for r in rows})
    with ThreadPoolExecutor(8) as ex:
        for row, mb in zip(rows, ex.map(lambda r: size_mb(r.path), rows), strict=True):
            row.size_mb = mb
    return sorted((r for r in rows if r.size_mb >= min_mb), key=lambda r: -r.size_mb)


# --- cleaning caches ------------------------------------------------------


@dataclass(frozen=True)
class Run:
    """Run a tool's own cleaner. If the tool is not installed, `fallback` runs instead (file based), else the step
    is skipped: a missing CLI is never an error."""

    argv: tuple[str, ...]
    fallback: tuple[Step, ...] = ()
    env: tuple[tuple[str, str], ...] = ()  # pins the tool to the cache dir that was listed
    timeout: float = 3600
    busy: str = ""  # on timeout: skip with this note instead of failing (the tool waits on a lock)
    target: Path | None = None  # the cache dir the tool deletes in: must resolve inside $HOME

    def describe(self) -> str:
        return shlex.join(self.argv)


@dataclass(frozen=True)
class Remove:
    path: Path

    def describe(self) -> str:
        return _rm(self.path)


@dataclass(frozen=True)
class PruneOld:
    """Delete by file date (mtime) for tools without an age option: single files, or with `entries` (a glob relative
    to `path`) whole entries judged by their newest file or directory (for caches where half an entry is useless,
    and whose files may carry old tarball dates)."""

    path: Path
    days: int
    entries: str | None = None
    lock: Path | None = None  # flock file of the tool (uv): held exclusively while deleting, else the step is skipped
    keep_linked_from: Path | None = None  # keep entries that node_modules / venvs below this dir symlink into
    link_kind: str = ""  # "bun" | "uv": how those links look
    note: str = ""

    def describe(self) -> str:
        what = f"entries {self.entries}" if self.entries else "files"
        text = f"delete {what} not modified for {self.days} days under {shlex.quote(str(self.path))}"
        return f"{text}  ({self.note})" if self.note else text


@dataclass(frozen=True)
class PruneDangling:
    """Remove symlinks whose target is gone (after entries were pruned), then the directories left empty."""

    path: Path

    def describe(self) -> str:
        return f"delete dangling symlinks and empty directories under {shlex.quote(str(self.path))}"


Step = Run | Remove | PruneOld | PruneDangling


@dataclass
class CleanPlan:
    row: CacheRow
    steps: list[Step] = field(default_factory=list)
    skipped: str = ""


@dataclass
class CleanResult:
    id: str
    status: str  # dry-run | cleaned | failed | skipped
    detail: str
    steps: list[str]
    size_mb_before: float
    size_mb_after: float | None = None


# uv blocks on a cache lock while any other uv process runs (including `uv run bdt ...` itself)
_UV_WAIT = 30
_UV_BUSY = "uv cache is in use by another uv process (e.g. `uv run`); run it again from a plain shell"


def _full_steps(row: CacheRow) -> list[Step] | None:
    """The whole cache; None = needs a human (placeholders in the command, or "check first")."""
    own = {
        "docker": ("docker", "system", "prune", "-a", "-f"),
        "pnpm": ("pnpm", "store", "prune", "--store-dir", str(row.path)),
        "homebrew": ("brew", "cleanup", "--prune=all"),
        "xcode-sim": ("xcrun", "simctl", "delete", "unavailable"),
    }
    if row.id in own:
        return [Run(own[row.id], target=row.path if row.id == "pnpm" else None)]
    # tools whose cache is plain files: without the CLI, delete them directly
    by_file = {
        "uv": ("uv", "--cache-dir", str(row.path), "cache", "clean"),
        "npm": ("npm", "cache", "clean", "--force", "--cache", str(row.path)),
        "bun": ("bun", "pm", "cache", "rm"),
        "pip": ("pip", "--cache-dir", str(row.path), "cache", "purge"),
        "nuget": ("dotnet", "nuget", "locals", "global-packages", "--clear"),
    }
    if row.id in by_file:
        target = row.path / "_cacache" if row.id == "npm" else row.path
        env_var = {"bun": "BUN_INSTALL_CACHE_DIR", "nuget": "NUGET_PACKAGES"}.get(row.id)
        env = ((env_var, str(row.path)),) if env_var else ()
        busy = _UV_BUSY if row.id == "uv" else ""
        # uv's fallback must not delete under a uv running in another shell: empty the cache under its lock instead
        fallback: Step = (
            PruneOld(row.path, 0, entries="*", lock=row.path / ".lock") if row.id == "uv" else Remove(target)
        )
        return [
            Run(
                by_file[row.id],
                fallback=(fallback,),
                env=env,
                timeout=_UV_WAIT if busy else 3600,
                busy=busy,
                target=row.path,
            )
        ]
    if row.id == "podman":
        steps: list[Step] = [Run(("podman", "system", "prune", "-a", "-f"))]
        if sys.platform != "linux":  # the VM disk file only shrinks after an fstrim inside the VM
            steps.append(Run(("podman", "machine", "ssh", "--", "sudo", "fstrim", "-av")))
        return steps
    if row.id == "cargo":
        return [Remove(row.path / "cache"), Remove(row.path.parent / "git/checkouts")]
    if row.id == "sccache":
        return [Run(("sccache", "--stop-server")), Remove(row.path)]
    if row.id == "logs":
        return [Remove(p) for p in sorted(row.path.iterdir())] if row.path.is_dir() else []
    if row.id in {"gradle", "playwright", "xcode-derived"} or row.id.startswith("appcache:"):
        return [Remove(row.path)]
    return None  # rustup, huggingface, trash


def _aged_steps(row: CacheRow, days: int, home: Path) -> list[Step] | None:
    """Only what `days` can be applied to: the tool's own age option, or file dates where partial deletion is safe.
    None = skipped (caches such as npm, pnpm, NuGet or cargo have no age option and break or lose in-use entries when
    cut by file date)."""
    if row.id in {"podman", "docker"}:
        return [Run((row.id, "system", "prune", "-a", "-f", "--filter", f"until={days * 24}h"))]
    if row.id == "homebrew":
        return [Run(("brew", "cleanup", f"--prune={days}"))]
    if row.id in {"pip", "sccache", "logs"} or row.id.startswith("appcache:"):
        return [PruneOld(row.path, days)]
    if row.id == "xcode-derived":
        return [PruneOld(row.path, days, entries="*")]
    if row.id == "bun":
        # `<pkg>@<ver>@@@1` dirs (scoped ones one level down) and the `<hash>.npm` manifests; bun re-downloads
        # whatever is missing, even through the dangling `<pkg>/<ver>` symlinks, which we remove anyway
        # `bun install --backend=symlink` (a CLI flag only, bunfig cannot set it) links every file of a package into
        # its cache entry, so entries that a node_modules under $HOME links into are kept
        keep = f"entries linked from node_modules under {home} are kept (bun install --backend=symlink)"
        return [
            PruneOld(row.path, days, entries="*@@@*", keep_linked_from=home, link_kind="bun", note=keep),
            PruneOld(row.path, days, entries="@*/*@@@*", keep_linked_from=home, link_kind="bun"),
            PruneOld(row.path, days, entries="*.npm"),
            PruneDangling(row.path),
        ]
    if row.id == "uv":
        # unpacked wheels (content addressed, re-created on demand) and index metadata; the other buckets hold lock
        # files, source trees and git checkouts that must stay whole. uv does not support deleting in its cache
        # while it runs, so the deletes hold uv's own cache lock (skipped when uv is busy). No `uv cache prune`
        # afterwards: it ignores the cutoff and would drop fresh orphans too.
        lock = row.path / ".lock"
        keep = f"archives linked from virtualenvs under {home} are kept (uv --link-mode=symlink)"
        return [
            PruneOld(
                row.path / "archive-v0", days, entries="*", lock=lock, keep_linked_from=home, link_kind="uv", note=keep
            ),
            *[PruneOld(d, days, lock=lock) for d in sorted(row.path.glob("simple-v*"))],
        ]
    return None


def plan_clean(
    rows: list[CacheRow], only: list[str] | None, older_than_days: int | None, home: Path
) -> list[CleanPlan]:
    """What `--clean` would do. Without `only` it takes the rows whose risk is `low`; naming ids also allows the
    medium ones. Rows that cannot be cleaned unattended (or not by age) come back with `skipped` set."""
    chosen = [r for r in rows if r.id in only] if only else [r for r in rows if r.risk.startswith("low")]
    plans = []
    for row in chosen:
        steps = _full_steps(row) if older_than_days is None else _aged_steps(row, older_than_days, home)
        if steps is None:
            why = "no safe age-based clean for this cache" if older_than_days is not None else "clean it by hand"
            plans.append(CleanPlan(row, skipped=f"{why}: {row.clean}"))
        else:
            plans.append(CleanPlan(row, steps))
    return plans


def _newest_mtime(path: Path) -> float:
    """Newest mtime in the tree. Raises when part of it cannot be read: an entry whose age is unknown is kept."""
    newest = path.lstat().st_mtime
    if path.is_symlink() or not path.is_dir():
        return newest

    def unreadable(e: OSError) -> None:
        raise e

    for dp, dirs, files in os.walk(path, onerror=unreadable):
        for name in files + dirs:
            newest = max(newest, Path(dp, name).lstat().st_mtime)
    return newest


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _inside(path: Path, root: Path) -> bool:
    """`path` really lives below `root` once symlinks in its parents are resolved. A symlink that is itself `path`
    is not followed: removing it only removes the link."""
    return root.resolve() in (path.parent.resolve() / path.name).parents


def _gone_or(errors: list[str], what: Path) -> contextlib.AbstractContextManager[None]:
    """Collect real failures (permissions, I/O) instead of hiding them; a file that vanished meanwhile is fine."""

    @contextlib.contextmanager
    def guard() -> Generator[None]:
        try:
            yield
        except FileNotFoundError:
            pass
        except OSError as e:
            errors.append(f"{what}: {e.strerror or e}")

    return guard()


@contextlib.contextmanager
def _exclusive(lock: Path | None) -> Generator[bool]:
    """Hold `lock` (a flock file, as uv uses) exclusively. False when someone else holds it or flock does not exist
    (Windows); any other error (permissions, I/O) is raised, not read as "busy"."""
    if lock is None:
        yield True
        return
    try:
        import fcntl
    except ImportError:
        yield False
        return
    fd = os.open(lock, os.O_RDWR | os.O_CREAT)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)  # drops the lock


# the link scan does not look into these tool / cache dirs of the scanned root (never a project)
_LINK_SCAN_SKIP = frozenset({".cache", ".npm", ".cargo", ".rustup", ".nuget", ".gradle", ".bun", "Library/Caches"})


def _env_dirs(root: Path) -> Iterator[tuple[str, Path]]:
    """("node_modules", dir) and ("venv", dir) below `root`; a venv is any dir holding a pyvenv.cfg."""
    for dp, dirs, files in os.walk(root):  # unreadable dirs are skipped: they hold no project we can read
        if "pyvenv.cfg" in files:
            dirs.clear()
            yield "venv", Path(dp)
            continue
        keep = []
        for d in dirs:
            if d == "node_modules":
                yield "node_modules", Path(dp, d)
            elif d == ".git" or (d == "target" and "Cargo.toml" in files):
                continue
            elif Path(dp, d).relative_to(root).as_posix() not in _LINK_SCAN_SKIP:
                keep.append(d)
        dirs[:] = keep


def _site_packages(venv: Path) -> list[Path]:
    """site-packages dirs of a venv; an unreadable `lib` raises instead of looking empty."""
    found = []
    for lib in (venv / "lib", venv / "Lib"):
        if lib.is_dir():
            found += [p / "site-packages" for p in lib.iterdir() if p.name.startswith("python")]
            found.append(lib / "site-packages")
    return [p for p in found if p.is_dir()]


def find_bun_links(cache: Path, root: Path) -> set[Path]:
    """Bun cache entries that a `node_modules` below `root` links into. Only `bun install --backend=symlink` does
    that (hardlink/copy/clonefile installs are independent of the cache), and it links every file of a package, so
    the first symlinked file of each package dir tells. Raises when a node_modules cannot be read completely."""
    cache_real = cache.resolve()
    linked: set[Path] = set()

    def package_dirs(nm: Path) -> Iterator[Path]:
        for pkg in nm.iterdir():
            if pkg.is_dir() and not pkg.is_symlink():
                if pkg.name.startswith("@"):
                    yield from (p for p in pkg.iterdir() if p.is_dir() and not p.is_symlink())
                else:
                    yield pkg

    def scan(nm: Path) -> None:
        for pkg in package_dirs(nm):
            if (pkg / "node_modules").is_dir():
                scan(pkg / "node_modules")  # nested dependencies
            for f in pkg.iterdir():
                if not f.is_symlink():
                    continue
                target = f.resolve()
                if cache_real not in target.parents:
                    break
                parts = target.relative_to(cache_real).parts
                end = next((i for i, part in enumerate(parts) if "@@@" in part), None)
                if end is not None:
                    linked.add(cache_real.joinpath(*parts[: end + 1]))
                break

    for kind, path in _env_dirs(root):
        if kind == "node_modules":
            scan(path)
    return linked


def find_uv_links(archive_dir: Path, root: Path) -> set[Path]:
    """uv `archive-v0` entries that a virtualenv below `root` links into (`--link-mode=symlink`, also settable in
    uv's config): every file of an installed wheel is a symlink to its archive. Raises when a venv cannot be read."""
    base = archive_dir.resolve()
    linked: set[Path] = set()

    def unreadable(e: OSError) -> None:
        raise e

    for kind, venv in _env_dirs(root):
        if kind != "venv":
            continue
        for site in _site_packages(venv):
            for dp, _, files in os.walk(site, onerror=unreadable):
                for name in files:
                    link = Path(dp, name)
                    if link.is_symlink():
                        target = link.resolve()
                        if base in target.parents:
                            linked.add(base / target.relative_to(base).parts[0])
    return linked


def _linked(step: PruneOld, found: dict[tuple[str, Path, Path], set[Path]]) -> set[Path]:
    if not step.keep_linked_from:
        return set()
    key = (step.link_kind, step.path, step.keep_linked_from)
    if key not in found:
        scan = find_uv_links if step.link_kind == "uv" else find_bun_links
        found[key] = scan(step.path, step.keep_linked_from)
    return found[key]


def _entries(root: Path, pattern: str) -> list[Path]:
    """Like `root.glob(pattern)` (`/`-separated parts matched with fnmatch) but a directory that cannot be read raises
    instead of silently matching nothing. Symlinked directories are not entered."""
    level = [root]
    parts = pattern.split("/")
    for i, part in enumerate(parts):
        found = []
        for d in level:
            try:
                children = sorted(d.iterdir())
            except FileNotFoundError:
                continue
            found += [
                c
                for c in children
                if fnmatch.fnmatchcase(c.name, part) and (i == len(parts) - 1 or (c.is_dir() and not c.is_symlink()))
            ]
        level = found
    return level


def _prune_old(step: PruneOld, found: dict[tuple[str, Path, Path], set[Path]]) -> list[str]:
    cutoff = time.time() - step.days * 86400
    errors: list[str] = []
    root = step.path.resolve()
    if step.entries:
        try:
            linked = _linked(step, found)  # incomplete discovery would unprotect entries: delete nothing then
            entries = _entries(step.path, step.entries)
        except OSError as e:
            return [f"{e.filename or step.path}: {e.strerror or e}; deleted nothing"]
        for entry in entries:
            if entry.name == ".lock" or not _inside(entry, root):
                continue
            if (entry.parent.resolve() / entry.name) in linked:
                continue
            with _gone_or(errors, entry):
                if _newest_mtime(entry) < cutoff:
                    _remove(entry)
        return errors
    for dp, _, files in os.walk(
        step.path, topdown=False, onerror=lambda e: errors.append(f"{e.filename}: {e.strerror}")
    ):
        for name in files:
            file = Path(dp, name)
            with _gone_or(errors, file):
                if file.lstat().st_mtime < cutoff:
                    file.unlink()
        if Path(dp) != step.path:
            with contextlib.suppress(OSError):  # only succeeds once empty
                Path(dp).rmdir()
    return errors


def _prune_dangling(path: Path) -> list[str]:
    errors: list[str] = []
    for dp, _, files in os.walk(path, topdown=False, onerror=lambda e: errors.append(f"{e.filename}: {e.strerror}")):
        for name in files:
            link = Path(dp, name)
            with _gone_or(errors, link):
                if link.is_symlink() and not link.exists():
                    link.unlink()
        if Path(dp) != path:
            with contextlib.suppress(OSError):  # only succeeds once empty
                Path(dp).rmdir()
    return errors


def _missing_tool(step: Run, home: Path, found: dict[tuple[str, Path, Path], set[Path]]) -> list[tuple[str, str]]:
    tool = step.argv[0]
    if not step.fallback:
        return [("skipped", f"{tool} not installed")]
    return [("note", f"{tool} not installed, deleted the files directly")] + [
        o for fb in step.fallback for o in _exec(fb, home, found)
    ]


def _exec(step: Step, home: Path, found: dict[tuple[str, Path, Path], set[Path]]) -> list[tuple[str, str]]:
    """(status, detail) per executed step, status ok | skipped | note | failed. Never deletes outside `home`."""
    if isinstance(step, Run):
        if not shutil.which(step.argv[0]):
            return _missing_tool(step, home, found)
        if step.target and home.resolve() not in step.target.resolve().parents:
            # the tool follows its pinned path: a symlinked ~/.npm would make it delete somewhere else
            return [("failed", f"refusing to run {step.describe()}: {step.target} resolves outside {home}")]
        try:
            done = subprocess.run(
                step.argv,
                capture_output=True,
                text=True,
                timeout=step.timeout,
                check=False,
                env={**os.environ, **dict(step.env)},
            )
        except subprocess.TimeoutExpired:
            if step.busy:
                return [("skipped", step.busy)]
            return [("failed", f"{step.describe()}: timed out after {step.timeout:.0f}s")]
        except FileNotFoundError, PermissionError:  # vanished since `which`, or a script without its interpreter
            return _missing_tool(step, home, found)
        except OSError as e:
            return [("failed", f"{step.describe()}: {e}")]
        if done.returncode:
            return [
                ("failed", f"{step.describe()}: exit {done.returncode} {(done.stderr or done.stdout).strip()[-300:]}")
            ]
        return [("ok", "")]
    if home not in step.path.absolute().parents:
        return [("failed", f"refusing to delete {step.path}: not inside {home}")]
    # a symlinked parent (e.g. ~/.gradle -> /mnt/data) would send the delete somewhere else
    if not (_inside(step.path, home) if isinstance(step, Remove) else home.resolve() in step.path.resolve().parents):
        return [("failed", f"refusing to delete {step.path}: it resolves outside {home}")]
    if not step.path.exists() and not step.path.is_symlink():
        return [("skipped", f"{step.path} does not exist")]
    if isinstance(step, Remove):
        errors: list[str] = []
        with _gone_or(errors, step.path):
            _remove(step.path)
    elif isinstance(step, PruneOld):
        try:
            with _exclusive(step.lock) as held:
                if not held:
                    return [("skipped", f"{step.lock} is held (the tool is running) or locking is unsupported here")]
                errors = _prune_old(step, found)
        except OSError as e:
            return [("failed", f"{step.describe()}: {e.strerror or e}")]
    else:
        errors = _prune_dangling(step.path)
    if errors:
        return [("failed", f"{step.describe()}: {'; '.join(errors[:3])}")]
    return [("ok", "")]


def run_clean(plan: CleanPlan, home: Path, *, execute: bool) -> CleanResult:
    row = plan.row
    steps = [s.describe() for s in plan.steps]
    if plan.skipped:
        return CleanResult(row.id, "skipped", plan.skipped, steps, row.size_mb)
    if not execute:
        return CleanResult(row.id, "dry-run", "", steps, row.size_mb)
    found: dict[tuple[str, Path, Path], set[Path]] = {}  # link scans, shared by the steps of this row
    outcomes = [o for s in plan.steps for o in _exec(s, home, found)]
    problems = [d for status, d in outcomes if status == "failed"]
    notes = [d for status, d in outcomes if status in {"skipped", "note"}]
    after = size_mb(row.path)
    if problems:
        return CleanResult(row.id, "failed", "; ".join(problems), steps, row.size_mb, after)
    status = "cleaned" if any(status == "ok" for status, _ in outcomes) else "skipped"
    return CleanResult(row.id, status, "; ".join(notes), steps, row.size_mb, after)


# --- stale build / dependency dirs ---------------------------------------


@dataclass(frozen=True)
class StaleEnv:
    path: Path
    size_mb: float


def _is_env_dir(name: str, parent_files: list[str]) -> bool:
    if name == "target":
        return "Cargo.toml" in parent_files
    if name in {"bin", "obj"}:
        return any(f.endswith(_DOTNET_PROJECTS) for f in parent_files)
    return name in _ENV_DIR_NAMES


def _last_touched(env_dir: Path) -> float:
    """Newest mtime of the dir and its top-level entries: a dir's own mtime only moves when entries are added or
    removed, so a `uv sync`/`cargo build`/`npm install` into an existing env would otherwise look untouched."""
    newest = env_dir.stat().st_mtime
    with contextlib.suppress(OSError):
        for entry in env_dir.iterdir():
            with contextlib.suppress(OSError):
                newest = max(newest, entry.stat().st_mtime)
    return newest


def find_stale_envs(root: Path, days: float, min_mb: float) -> list[StaleEnv]:
    """node_modules, .venv, Rust `target`, .NET `bin`/`obj` (and .next/.turbo) untouched for `days` days (age: see
    `_last_touched`).
    They all regenerate (`bun install`, `uv sync`, `cargo build`, `dotnet build`)."""
    cutoff = time.time() - days * 86400
    candidates: list[Path] = []
    for dp, dirs, files in os.walk(root):
        keep = []
        for d in dirs:
            if _is_env_dir(d, files):
                if _last_touched(Path(dp, d)) < cutoff:
                    candidates.append(Path(dp, d))
            elif d != ".git":
                keep.append(d)
        dirs[:] = keep  # never descend into the env dirs themselves
    with ThreadPoolExecutor(8) as ex:
        found = [StaleEnv(p, mb) for p, mb in zip(candidates, ex.map(size_mb, candidates), strict=True)]
    return sorted((e for e in found if e.size_mb >= min_mb), key=lambda e: -e.size_mb)


# --- worktrees ------------------------------------------------------------


@dataclass
class WorktreeRow:
    repo: Path
    path: Path
    branch: str
    locked: bool
    size_mb: float = 0.0
    dirty: bool = False
    unpushed: int = 0
    active: bool = False
    idle_h: float = 0.0
    verdict: str = ""


def _git_out(path: Path, *args: str) -> str | None:
    """Stdout of a git command, or None when it failed: a failed probe must not read as "clean / nothing unpushed"."""
    try:
        result = subprocess.run(
            ["git", "-C", str(path), *args], capture_output=True, text=True, timeout=120, check=False
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    return result.stdout if result.returncode == 0 else None


def active_cwds() -> list[str] | None:
    """Working dirs of all running processes (a per-worktree `lsof +D` is far too slow), or None when this
    platform offers no way to list them (Windows): callers must not read that as "nothing is running"."""
    if shutil.which("lsof"):
        # at least this process has a cwd: an empty listing means lsof failed or timed out, not "nothing runs"
        cwds = [line[1:] for line in _run_out(["lsof", "-w", "-d", "cwd", "-Fn"], 120).splitlines() if line[:2] == "n/"]
        if cwds:
            return cwds
    proc = Path("/proc")
    if not proc.is_dir():
        return None
    cwds = []
    for p in proc.glob("[0-9]*/cwd"):
        with contextlib.suppress(OSError):
            cwds.append(str(p.readlink()))
    return cwds


def _inspect(wt: WorktreeRow, cwds: list[str] | None, idle_hours: float) -> WorktreeRow:
    if not wt.path.is_dir():
        wt.verdict = "prunable (dir missing): git worktree prune"
        return wt
    wt.size_mb = round(size_mb(wt.path))
    status = _git_out(wt.path, "status", "--porcelain")
    wt.dirty = bool((status or "").strip())
    # commits reachable from HEAD but from no remote branch: lost if the worktree+branch were deleted
    unpushed = _git_out(wt.path, "log", "--oneline", "HEAD", "--not", "--remotes")
    wt.unpushed = len((unpushed or "").splitlines())
    p = str(wt.path)
    wt.active = any(c == p or c.startswith(p + os.sep) for c in cwds or [])
    last_commit = _git_out(wt.path, "log", "-1", "--format=%ct")
    touched = [wt.path.stat().st_mtime, int((last_commit or "").strip() or 0)]
    top_level = [f for f in wt.path.iterdir() if f.name != "node_modules"][:200]
    for f in top_level:
        with contextlib.suppress(OSError):
            touched.append(f.stat().st_mtime)
    wt.idle_h = round((time.time() - max(touched)) / 3600)
    why = [
        w
        for w, bad in [
            ("git check failed", None in (status, unpushed, last_commit)),
            ("dirty", wt.dirty),
            (f"{wt.unpushed} unpushed", wt.unpushed),
            ("locked", wt.locked),
            ("active process", wt.active),
            ("cannot tell if a process is inside (no lsof or /proc)", cwds is None),
            (f"touched {wt.idle_h:.0f}h ago", wt.idle_h < idle_hours),
        ]
        if bad
    ]
    wt.verdict = "safe" if not why else "review: " + ", ".join(why)
    return wt


def inspect_worktrees(root: Path, idle_hours: float) -> list[WorktreeRow]:
    """Every linked worktree of every repo under `root`. Verdict `safe` = clean, nothing unpushed, not locked,
    no process inside, idle for at least `idle_hours`."""
    rows = [
        WorktreeRow(repo, Path(e["path"]), e.get("branch", "(detached)"), bool(e.get("locked")))
        for repo in sorted(worktree_mod.find_repos(root))
        for e in worktree_mod._parse_worktree_list(repo)[1:]
        if not e.get("bare")
    ]
    cwds = active_cwds()
    with ThreadPoolExecutor(8) as ex:
        done = list(ex.map(lambda r: _inspect(r, cwds, idle_hours), rows))
    return sorted(done, key=lambda r: -r.size_mb)
