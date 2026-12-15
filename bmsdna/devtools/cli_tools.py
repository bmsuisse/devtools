"""Locating required external CLIs (psql) with clear errors when missing.

Uses `shutil.which` rather than a bare command name so Windows .cmd/.bat/.exe
shims (e.g. az.cmd from the MSI installer) resolve correctly via PATHEXT —
the same lookup `where`/`Get-Command` would do — instead of guessing an
extension or relying on shell=True (which also avoids any shell-quoting
concerns for arguments that come from user input, e.g. PR titles).
"""

from __future__ import annotations

import contextlib
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import FrameType, TracebackType
from typing import TYPE_CHECKING, NoReturn

if TYPE_CHECKING:
    from bmsdna.devtools.github_api import GitHubClient

PSQL_INSTALL_HINT = "Install the PostgreSQL client tools (psql): https://www.postgresql.org/download/"

# `pr status --wait` exits with this code (not 0=success, not 1=CI failure) when it stops
# because a build/check needs a human to approve it — there's nothing more the CLI can do
# but wait indefinitely, which defeats the point of --wait. Deliberately not 2: that's
# Click/Typer's own exit code for a CLI usage error (e.g. typer.BadParameter elsewhere in
# this tool), and callers branching on exit code shouldn't confuse the two.
EXIT_NEEDS_APPROVAL = 3

# `pr status --wait --timeout N` exits with this code when the checks are still running after N seconds
# (same code as `issue watch` / `issue search --wait` use for "gave up waiting"). The caller learns the
# current state from the output and can simply run the same command again to keep waiting.
EXIT_WAIT_TIMEOUT = 4

# How long a `--wait` poll loop may go without printing anything before `PollHeartbeat`
# forces a line out anyway. Every `--wait` loop in this tool polls every 30s but used to
# print only when the status text changed -- for a check/build that sits in the same
# state for a long CI run, that meant long stretches of complete silence, indistinguishable
# from a hang. 10 minutes is short enough to reassure someone watching it live, long enough
# not to spam a captured log.
POLL_HEARTBEAT_SECS = 600.0

# How long before an enclosing `timeout N bdt pr status --wait` would kill us the wait loop gives up on its own
# (see `limit_by_enclosing_timeout`): enough for a poll that is in flight (HTTP_TIMEOUT_SECS) plus printing the
# per-build details of the final status.
ENCLOSING_TIMEOUT_MARGIN_SECS = 30.0

# Bounds a single call to an external CLI (`gh`/`az`/`git`) or a single Azure DevOps REST
# request. Without a timeout, a stalled network call or the CLI blocking on an interactive
# prompt (e.g. an expired `az`/`gh` login) could hang a command -- most importantly a
# `--wait` poll loop -- forever with no way to know why. 30s is generous for any single
# call these commands make (none of them are large/slow by nature) while still bounding
# the wait to something a human would notice and investigate.
CLI_TIMEOUT_SECS = 30.0
HTTP_TIMEOUT_SECS = 30.0


class PollHeartbeat:
    """Tracks a repeatedly-polled status line for a `--wait` loop and decides when to
    (re)print it: on every change, as before, plus at least once every `heartbeat_secs`
    even when the status hasn't changed -- so the loop can never go silent long enough to
    look stuck.

    An unchanged status reprints as a fresh, timestamped line rather than the plain
    `\\r`-prefixed overwrite a real change gets: overwriting the same line in place would
    be invisible on both a live terminal (nothing looks different) and a captured log
    (the `\\r` produces no new line at all), defeating the point of a heartbeat.
    """

    def __init__(self, heartbeat_secs: float = POLL_HEARTBEAT_SECS) -> None:
        self._heartbeat_secs = heartbeat_secs
        self._last_line = ""
        self._last_print: float | None = None

    def show(self, msg: str) -> None:
        now = time.monotonic()
        if msg == self._last_line and self._last_print is not None and now - self._last_print < self._heartbeat_secs:
            return
        if msg != self._last_line:
            print(msg, end="", flush=True)
        else:
            print(f"\n[{time.strftime('%H:%M:%S')}] still waiting: {msg.lstrip(chr(13))}", flush=True)
        self._last_line = msg
        self._last_print = now


# Windows: how long `WaitDeadline.sleep` sleeps at a time, so a stop signal is answered within about that long.
WINDOWS_SLEEP_SLICE_SECS = 1.0

# What asks a `--wait` loop to stop and report: SIGTERM (what `timeout`, `kill`, `docker stop` and most agent harnesses
# send first) and, on Windows, where SIGTERM is never delivered by the OS, Ctrl+Break. Windows lacks the rest.
_STOP_SIGNALS = tuple(
    sig for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGBREAK", None)) if sig is not None
)


_SignalHandler = Callable[[int, FrameType | None], object] | int | None  # what `signal.getsignal` returns


class _WaitStoppedError(Exception):
    """Raised by the stop-signal handler inside `WaitDeadline.sleep` to cut the sleep short."""


class WaitDeadline:
    """Optional overall time limit of a `--wait` poll loop (`timeout_secs` of 0 / None = wait forever).

    Exists because a caller often can't wait as long as CI takes: an agent's shell tool kills a command
    after a few minutes and throws its output away. Giving up on our own terms lets us report where things
    stand and exit with `EXIT_WAIT_TIMEOUT` so the caller knows to re-run.

    With `stop_on_signal` (use it as a context manager, which puts the previous signal handlers back) a stop signal
    does the same thing at once: `expired()` turns true and a running `sleep` ends, so the loop reports and exits
    on its own instead of dying silently. The handler only sets a flag, and a second signal terminates as usual --
    a loop stuck in a slow request can still be killed.
    """

    def __init__(self, timeout_secs: float | None, *, stop_on_signal: bool = False) -> None:
        self.timeout_secs = timeout_secs or 0.0
        self._end = time.monotonic() + self.timeout_secs if self.timeout_secs else None
        self.stopped_by_signal = False
        self._sleeping = False
        self._previous_handlers: dict[int, _SignalHandler] = {}
        if stop_on_signal:
            for sig in _STOP_SIGNALS:
                # not the main thread (ValueError), or the OS refuses this signal
                with contextlib.suppress(ValueError, OSError):
                    self._previous_handlers[sig] = signal.signal(sig, self._on_stop_signal)

    def __enter__(self) -> WaitDeadline:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self._restore_handlers()

    def _restore_handlers(self) -> None:
        for sig, previous in self._previous_handlers.items():
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, previous if previous is not None else signal.SIG_DFL)
        self._previous_handlers.clear()

    def _on_stop_signal(self, signum: int, frame: FrameType | None) -> None:
        self.stopped_by_signal = True
        self._restore_handlers()
        if self._sleeping:
            raise _WaitStoppedError

    def expired(self) -> bool:
        return self.stopped_by_signal or (self._end is not None and time.monotonic() >= self._end)

    def sleep(self, secs: float) -> None:
        """`time.sleep(secs)`, cut short so the loop wakes up right at the deadline (or when a stop signal arrives).
        `_sleeping` goes up before the signal check, so a signal landing anywhere in between still ends the sleep;
        the outer `try` also covers one landing in the `finally` that puts it back down."""
        try:
            self._sleeping = True
            try:
                if not self.stopped_by_signal:
                    self._sleep(secs if self._end is None else max(0.0, min(secs, self._end - time.monotonic())))
            finally:
                self._sleeping = False
        except _WaitStoppedError:
            pass

    def _sleep(self, secs: float) -> None:
        if sys.platform != "win32":
            time.sleep(secs)
            return
        # Windows only runs a signal handler once `time.sleep` returns (it is woken by Ctrl+C alone): in slices, so
        # a Ctrl+Break is answered within a second instead of after the full sleep
        end = time.monotonic() + secs
        while not self.stopped_by_signal and (left := end - time.monotonic()) > 0:
            time.sleep(min(left, WINDOWS_SLEEP_SLICE_SECS))


def status_rerun_cmd(pr_id: int | None, timeout_secs: float) -> str:
    """The command that keeps waiting where a timed-out `pr status --wait` stopped. Pins `--pr-id` to the PR that
    was being watched, so re-running can't resolve to a different PR (e.g. another branch checked out since)."""
    cmd = f"bdt pr status --pr-id {pr_id} --wait" if pr_id else "bdt pr status --wait"
    return f"{cmd} --timeout {timeout_secs:g}" if timeout_secs else cmd


# The "typical build time" hint of a timed-out `--wait`: newest succeeded PR builds of the last N days.
AVG_BUILD_DAYS = 7
AVG_BUILD_MAX_BUILDS = 20


def avg_build_line(name: str, average_secs: float, count: int) -> str:
    minutes, seconds = divmod(round(average_secs), 60)
    duration = f"{minutes} min {seconds:02d} s" if minutes else f"{seconds} s"
    return f"{name}: {duration} (average of {count} succeeded PR build(s), last {AVG_BUILD_DAYS} days)"


def avg_build_hint_text(lines: list[str]) -> str | None:
    return "Typical build time -- " + "; ".join(lines) if lines else None


def exit_wait_timeout(
    msg: str,
    print_details: Callable[[], object],
    deadline: WaitDeadline,
    rerun_cmd: str,
    hint: Callable[[], str | None] | None = None,
) -> NoReturn:
    """Report where a `--wait` loop stands when its `deadline` ran out (status line, per-item details), then
    exit `EXIT_WAIT_TIMEOUT`. `hint` (best effort, may return None) is printed after the details. The last line
    tells the caller what to run to keep waiting."""
    print(msg)
    print("\nDetails:")
    print_details()
    if hint and (hint_text := hint()):
        print(f"\n{hint_text}")
    if deadline.stopped_by_signal:
        print(f"\nTerminated while still running. Re-run `{rerun_cmd}` to keep waiting.")
    else:
        print(f"\nStill running after {deadline.timeout_secs:g} s. Re-run `{rerun_cmd}` to keep waiting.")
    sys.exit(EXIT_WAIT_TIMEOUT)


_TIMEOUT_COMMANDS = ("timeout", "gtimeout")  # GNU coreutils; macOS has it as `gtimeout` unless aliased
_TIMEOUT_LONG_OPTIONS_WITH_VALUE = ("--kill-after", "--signal")
_DURATION_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
_ETIME_RE = re.compile(r"^(?:(?:(\d+)-)?(\d+):)?(\d+):(\d+)$")  # [[dd-]hh:]mm:ss, as printed by `ps -o etime`
_MAX_ANCESTORS = 8


def parse_timeout_command(args: list[str]) -> float | None:
    """The duration (seconds) of a `timeout [OPTION]... DURATION COMMAND...` command line, or None if `args` isn't
    one, the duration is 0 / infinite (= no limit) or the options can't be read with confidence: not detecting a
    limit is harmless, a wrong one would cut the wait short."""
    if not args or Path(args[0]).name not in _TIMEOUT_COMMANDS:
        return None
    rest = iter(args[1:])
    for arg in rest:
        if arg == "--":
            return _parse_duration(next(rest, ""))
        if arg.startswith("--"):
            # getopt accepts any unambiguous prefix of a long option (`--kill 5`)
            if "=" not in arg and len(arg) > 2 and any(opt.startswith(arg) for opt in _TIMEOUT_LONG_OPTIONS_WITH_VALUE):
                next(rest, None)
            continue
        if arg.startswith("-") and arg != "-":
            for pos, flag in enumerate(arg[1:], start=1):
                if flag in "ks":  # the value is the rest of the cluster (`-k5`), else the next argument
                    if pos == len(arg) - 1:
                        next(rest, None)
                    break
                if flag not in "fpv":
                    return None
            continue
        return _parse_duration(arg)
    return None


def _parse_duration(text: str) -> float | None:
    m = re.fullmatch(r"(.+?)([smhd]?)", text)
    try:
        seconds = float(m.group(1)) * _DURATION_UNITS[m.group(2)] if m else 0.0
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _parse_etime(text: str) -> float | None:
    m = _ETIME_RE.match(text.strip())
    if not m:
        return None
    days, hours, minutes, seconds = (int(g or 0) for g in m.groups())
    return float(((days * 24 + hours) * 60 + minutes) * 60 + seconds)


def _process_info(pid: int) -> tuple[int, float, list[str]] | None:
    """(parent pid, seconds since it started, command line) of process `pid`, via `ps` (Linux and macOS; None
    anywhere it isn't available, e.g. Windows)."""
    try:
        r = subprocess.run(
            ["ps", "-o", "ppid=,etime=,args=", "-p", str(pid)],
            capture_output=True,
            encoding="utf-8",
            timeout=CLI_TIMEOUT_SECS,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    parts = r.stdout.split(None, 2)
    if r.returncode != 0 or len(parts) < 3 or not parts[0].isdigit():
        return None
    elapsed = _parse_etime(parts[1])
    return (int(parts[0]), elapsed, parts[2].split()) if elapsed is not None else None


def enclosing_timeout_remaining() -> float | None:
    """Seconds until a `timeout N ...` wrapped around this process (as in `timeout 590 bdt pr status --wait`) kills
    it, or None when there is none (the closest limit when several are nested). Best-effort: walks up the parent
    processes, so it also sees through the shells and launcher shims in between."""
    remaining: float | None = None
    pid = os.getppid()
    for _ in range(_MAX_ANCESTORS):
        if pid < 1 or (info := _process_info(pid)) is None:
            break
        ppid, elapsed, args = info
        limit = parse_timeout_command(args)
        if limit is not None:
            remaining = min(remaining if remaining is not None else limit, max(limit - elapsed, 0.0))
        pid = ppid
    return remaining


def limit_by_enclosing_timeout(timeout_secs: float) -> float:
    """`timeout_secs` of a `--wait` loop (0 = forever), cut down to end `ENCLOSING_TIMEOUT_MARGIN_SECS` before an
    enclosing `timeout N` would kill us. Otherwise that kill drops everything we would have printed, which is
    exactly what `--timeout` is there to avoid -- and callers (agents) keep wrapping the command in `timeout`
    instead of passing `--timeout`."""
    remaining = enclosing_timeout_remaining()
    if remaining is None:
        return timeout_secs
    limit = max(remaining - ENCLOSING_TIMEOUT_MARGIN_SECS, 1.0)
    if timeout_secs and timeout_secs <= limit:
        return timeout_secs
    print(
        f"Enclosing `timeout` ends in {remaining:.0f} s: giving up waiting after {limit:.0f} s so the status gets printed first.",
        file=sys.stderr,
    )
    return limit


def is_claude_code() -> bool:
    """True if this process is running as a subprocess of Claude Code.

    Claude Code sets `CLAUDECODE=1` on every subprocess it spawns — confirmed
    empirically, not a documented/stable contract, so treat this as best-effort
    (spoofable, and could change in a future Claude Code release).
    """
    return os.environ.get("CLAUDECODE") == "1"


@dataclass(frozen=True)
class AgentSession:
    """A detected coding agent plus a session identifier worth recording for traceability."""

    name: str
    session_id: str


def _claude_session_id() -> str | None:
    """A Claude Code session identifier, preferring a browsable link.

    `CLAUDE_CODE_BRIDGE_SESSION_ID` is only set when the session is bridged to
    claude.ai (e.g. remote/cloud sessions) -- that's what turns into the
    `https://claude.ai/code/<id>` link a human can actually open.
    `CLAUDE_CODE_SESSION_ID` (a local uuid, no hosted page) is the fallback for a
    plain local CLI session, so there's still *something* recorded either way.
    """
    bridge_id = os.environ.get("CLAUDE_CODE_BRIDGE_SESSION_ID")
    if bridge_id:
        return f"https://claude.ai/code/{bridge_id}"
    return os.environ.get("CLAUDE_CODE_SESSION_ID")


# Tool-specific env var(s) known to carry a session id, keyed by the substring
# that would appear in AI_AGENT's value (see `detect_agent_session`) for that
# tool. Tried in order; first one present wins. Codex CLI and Gemini CLI mark
# their subprocesses too (CODEX_SANDBOX*/GEMINI_CLI=1) but don't currently
# expose a session id via any documented env var, so there's nothing
# distinguishing to look up for them -- no entry needed, they just fall
# through to recording the raw AI_AGENT tag instead.
_SESSION_ID_ENV_VARS: dict[str, tuple[str, ...]] = {
    "claude": ("CLAUDE_CODE_BRIDGE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"),
    "goose": ("GOOSE_SESSION",),
    "opencode": ("OPENCODE_SESSION_ID",),
}

# Display names for the AI_AGENT tags above (and other known agents) that a plain
# `tag.title()` wouldn't get right -- e.g. "opencode" -> "OpenCode", not "Opencode".
_AGENT_DISPLAY_NAMES = {
    "claude": "Claude",
    "goose": "Goose",
    "opencode": "OpenCode",
    "codex": "Codex",
    "gemini": "Gemini",
}


def detect_agent_session() -> AgentSession | None:
    """Best-effort: which coding agent (if any) `bdt` is running under, plus a session
    identifier for it -- so PR/issue content bdt creates can be traced back to the
    session that made it. Returns None when no agent is detected, or none of the
    lookups below found an actual identifier for it; callers must treat that as
    "nothing to record", never as an error.

    `AI_AGENT` is the agent-agnostic signal here: `gh` itself reads this env var (any
    AI coding tool can set it to self-identify, for GitHub-side attribution), so any
    tool following that convention is picked up here without this function needing a
    hardcoded check per tool. Claude Code sets it to something like
    "claude-code_2-1-270_agent" -- CLAUDECODE=1 is checked first as a decisive,
    Claude-specific signal so Claude still gets its richer session link (see
    `_claude_session_id`) even if AI_AGENT's format or value ever changes.
    """
    if os.environ.get("CLAUDECODE") == "1":
        session_id = _claude_session_id()
        if session_id:
            return AgentSession("Claude", session_id)

    ai_agent = os.environ.get("AI_AGENT", "").strip()
    if ai_agent:
        tag = ai_agent.split("_")[0].lower()
        name = _AGENT_DISPLAY_NAMES.get(tag, tag.replace("-", " ").title())
        for known_tag, env_vars in _SESSION_ID_ENV_VARS.items():
            if known_tag in tag:
                for var in env_vars:
                    value = os.environ.get(var)
                    if value:
                        return AgentSession(name, value)
                break
        return AgentSession(name, ai_agent)

    # No AI_AGENT (a tool that doesn't follow that convention, or an older
    # version of one that does) -- fall back to each agent's own presence
    # signal, for the ones known to also expose a session id this way.
    goose_session = os.environ.get("GOOSE_SESSION")
    if goose_session:
        return AgentSession("Goose", goose_session)
    if os.environ.get("OPENCODE"):
        opencode_session = os.environ.get("OPENCODE_SESSION_ID")
        if opencode_session:
            return AgentSession("OpenCode", opencode_session)
    return None


def ensure_agent_session_note(text: str | None, *, also_check: str | None = None) -> str | None:
    """`text` with a trailing `"<Agent> Session: <id>"` line appended, if bdt is running
    under a detected coding agent (see `detect_agent_session`) and neither `text` nor
    `also_check` (e.g. a title, checked but never modified) already mentions that
    session. Returns `text` unchanged when no agent is detected or the session is
    already referenced -- including unchanged `None`, so callers for whom `None`
    means "leave this field alone" (e.g. an update that didn't touch it) keep that
    meaning.
    """
    session = detect_agent_session()
    if session is None:
        return text
    if session.session_id in (text or "") or (also_check and session.session_id in also_check):
        return text
    note = f"{session.name} Session: {session.session_id}"
    body = text or ""
    return f"{body}\n\n{note}" if body.strip() else note


def require_tool(name: str, install_hint: str) -> str:
    path = shutil.which(name)
    if not path:
        sys.exit(f"'{name}' is required for this command but wasn't found on PATH.\n{install_hint}")
    return path


def require_gh() -> GitHubClient:
    """An authenticated raw-HTTP GitHub client (see `github_api`); exits with a hint when no token is found."""
    from bmsdna.devtools.github_api import get_client

    return get_client()


def require_psql() -> str:
    return require_tool("psql", PSQL_INSTALL_HINT)
