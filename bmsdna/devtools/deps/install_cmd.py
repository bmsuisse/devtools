"""Which registry packages does a shell command install? (`bdt deps heavy --hook` reads Bash commands of an agent.)

`installs("cd x && uv add torch")` returns what the command would add or run: `uv add`, `uv pip install`,
`uv run --with`, `pip install`, `bun|npm|pnpm|yarn add|install`, `bunx|npx <pkg>`. Local paths, URLs, git specs and a `bunx`
of a tool already in `node_modules/.bin` are skipped, they install nothing from a registry. Heredoc bodies are not stripped (parsing them without a real shell is
error-prone, and a stray match costs less than a missed install).
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

from bmsdna.devtools.deps.versions import Ecosystem, normalize_name

_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
_WRAPPERS = {"nohup", "setsid", "time", "command", "exec", "env", "sudo", "timeout", "xargs", "builtin"}
_KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}"}
_SHELL_PUNCT = set(";&|()\n")
# `2>`, `>>log.txt`, `</dev/null`; only at the start of a word, so a quoted `"torch>=2"` stays a spec
_REDIRECTION = re.compile(r"\d*[<>]+(.*)", re.DOTALL)
_PROGRAMS = re.compile(r"(uv|uvx|pip[\d.]*|python[\d.]*|bun|bunx|npm|npx|pnpm|pnpx|yarn|cargo)")
# options that take a value which is not a package: `pip install -r requirements.txt`
_VALUE_FLAGS = {
    *("-r", "--requirement", "-c", "--constraint", "-e", "--editable", "-i", "--index-url", "--extra-index-url"),
    *("--default-index", "--index", "-f", "--find-links", "--python", "-p", "--group", "--extra", "--registry"),
    *("--with", "--with-requirements", "--prefix", "--target", "-t", "--cwd", "--tag", "--filter", "-w", "--workspace"),
    # cargo
    *("-F", "--features", "--rename", "--manifest-path", "--branch", "--rev", "--version", "--root", "--bin"),
    *("--profile", "-j", "--jobs", "--git", "--path"),
}
_PKG_NAME = re.compile(r"^(@[^/@\s]+/[^@=<>~!\[\s]+|[^@=<>~!\[\s]+)")
_PY_PIN = re.compile(r"==\s*([\w.+!-]+)\s*$")
_NPM_PIN = re.compile(r"^@(\d+\.\d+\.\d+[\w.+-]*)$")
_CRATE_REQ = re.compile(r"^@(\S+)$")  # `serde@1`, `serde@=1.0.2`: a cargo version requirement, kept as typed


@dataclass(frozen=True)
class Install:
    ecosystem: Ecosystem
    name: str  # normalised, see `normalize_name`
    version: str | None  # exact pin (cargo: the version requirement), if the spec had one
    spec: str  # as typed
    features: tuple[str, ...] = ()  # cargo features: they change what gets built, so they change the tree
    default_features: bool = True


def split_simple_commands(command: str) -> list[list[str]]:
    """Split a command line into simple commands without redirections, respecting quotes and line continuations."""
    command = command.replace("\\\n", "")
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        tokens = command.split()
    out: list[list[str]] = [[]]
    target_next = False
    for tok in tokens:
        if target_next and tok == "&":  # `2>&1` arrives as `2>`, `&`, `1`
            continue
        is_target, target_next = target_next, False
        if tok and set(tok) <= _SHELL_PUNCT:
            out.append([])
        elif is_target:
            continue
        elif redirection := _REDIRECTION.fullmatch(tok):
            target_next = not redirection.group(1)
        else:
            out[-1].append(tok)
    return out


def _with_values(args: list[str]) -> list[str]:
    """Values of `--with X` / `--with=X` (uv run, uvx)."""
    out: list[str] = []
    for i, tok in enumerate(args):
        if tok == "--with" and i + 1 < len(args):
            out.append(args[i + 1])
        elif tok.startswith("--with="):
            out.append(tok.removeprefix("--with="))
    return out


def _positional(args: list[str]) -> list[str]:
    """Arguments that are neither options nor the value of an option that takes one."""
    out: list[str] = []
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in _VALUE_FLAGS:
            skip = True
        elif not arg.startswith("-"):
            out.append(arg)
    return out


def _cargo_features(args: list[str]) -> tuple[tuple[str, ...], bool]:
    """(`-F a,b` / `--features a b` values, default features on?) of a cargo add/install."""
    features: list[str] = []
    default = True
    for i, arg in enumerate(args):
        value: str | None = None
        if arg in ("-F", "--features") and i + 1 < len(args):
            value = args[i + 1]
        elif arg.startswith("--features="):
            value = arg.removeprefix("--features=")
        elif arg.startswith("-F") and len(arg) > 2:
            value = arg[2:]
        if value:
            features += [f for f in re.split(r"[,\s]+", value) if f]
        if arg == "--no-default-features":
            default = False
    return tuple(dict.fromkeys(features)), default


def _first_arg(args: list[str]) -> list[str]:
    return _positional(args)[:1]


def _package_flags(args: list[str]) -> list[str]:
    """Values of `-p X` / `--package X` / `--package=X` before the tool name: what `npx` fetches instead of the tool."""
    out: list[str] = []
    i = 0
    while i < len(args) and args[i].startswith("-"):
        arg = args[i]
        if arg in ("-p", "--package") and i + 1 < len(args):
            out.append(args[i + 1])
            i += 1
        elif arg.startswith(("--package=", "-p=")):
            out.append(arg.split("=", 1)[1])
        i += 1
    return out


def _exec_arg(args: list[str], cwd: Path | None) -> list[str]:
    """What `bunx|npx <pkg>` would fetch: nothing if a `node_modules/.bin` above `cwd` already has it."""
    if packages := _package_flags(args):
        return packages
    first = _first_arg(args)
    # `-p other-pkg tool` fetches `other-pkg` even when `tool` is local
    flags = args[: args.index(first[0])] if first else []  # `tsc -p x`: that `-p` is the tool's own
    if first and cwd and not any(a == "-p" or a.startswith("--package") for a in [*flags, *first]):
        bins = [d / "node_modules" / ".bin" for d in (cwd, *cwd.parents)]
        if any((b / f"{first[0]}{ext}").is_file() for b in bins for ext in ("", ".exe", ".cmd", ".bunx")):
            return []
    return first


def _specs(tokens: list[str], cwd: Path | None) -> tuple[Ecosystem, list[str]]:
    """(ecosystem, package specs) a simple command would install or run; no specs if it is not an install."""
    while tokens and (_ASSIGNMENT.match(tokens[0]) or tokens[0] in _KEYWORDS):
        tokens = tokens[1:]
    if tokens and tokens[0] in _WRAPPERS:
        # wrapper options may take values (`env -u VAR`, `timeout 30`), so look for the program itself
        tokens = tokens[
            next((i for i, t in enumerate(tokens) if _PROGRAMS.fullmatch(PurePosixPath(t).name)), len(tokens)) :
        ]
    if not tokens:
        return "PyPI", []
    prog = PurePosixPath(tokens[0]).name
    args = tokens[1:]
    if re.fullmatch(r"python[\d.]*", prog) and args[:2] == ["-m", "pip"]:
        prog, args = "pip", args[2:]
    if re.fullmatch(r"pip[\d.]*", prog):
        return "PyPI", _positional(args[1:]) if args[:1] == ["install"] else []
    if prog == "uv":
        if args[:1] == ["add"]:
            return "PyPI", _positional(args[1:])
        if args[:2] == ["pip", "install"]:
            return "PyPI", _positional(args[2:])
        return "PyPI", _with_values(args) if args[:1] == ["run"] else []
    if prog == "uvx":
        return "PyPI", _with_values(args)
    if prog == "cargo" and args[:1] in (["add"], ["install"]):
        return "crates.io", _positional(args[1:])
    if prog in ("bunx", "npx", "pnpx"):
        return "npm", _exec_arg(args, cwd)
    if prog in ("bun", "npm", "pnpm", "yarn"):
        if args[:1] in (["add"], ["install"], ["i"]):
            return "npm", _positional(args[1:])
        if prog == "bun" and args[:1] == ["x"]:
            return "npm", _exec_arg(args[1:], cwd)
    return "PyPI", []


def _is_registry_spec(spec: str) -> bool:
    if spec.startswith(("-", ".", "/", "~")) or "://" in spec or "@git+" in spec:
        return False
    if "/" in spec and not spec.startswith("@"):  # `user/repo`, `./dir/pkg`, `dir/pkg.whl`
        return False
    return not spec.endswith((".whl", ".tgz", ".tar.gz", ".zip"))


def parse_spec(ecosystem: Ecosystem, spec: str) -> Install | None:
    if not _is_registry_spec(spec) or not (m := _PKG_NAME.match(spec)):
        return None
    name = m.group(1)
    rest = spec[len(name) :]
    pin = {"PyPI": _PY_PIN.search, "crates.io": _CRATE_REQ.match}.get(ecosystem, _NPM_PIN.match)(rest)
    return Install(ecosystem, normalize_name(ecosystem, name), pin.group(1) if pin else None, spec)


def installs(command: str, cwd: str = "") -> list[Install]:
    out: list[Install] = []
    here = Path(cwd) if cwd else None
    for tokens in split_simple_commands(command):
        if here and len(tokens) == 2 and tokens[0] == "cd":
            # normalised so `..` really leaves a folder; unknown target (`~`, `$DIR`, `-`): trust no local bin
            target = Path(os.path.normpath(here / tokens[1]))
            here = target if target.is_dir() else None
        ecosystem, specs = _specs(tokens, here)
        for spec in specs:
            if install := parse_spec(ecosystem, spec):
                if ecosystem == "crates.io":
                    features, default = _cargo_features(tokens)
                    install = replace(install, features=features, default_features=default)
                out.append(install)
    return out
