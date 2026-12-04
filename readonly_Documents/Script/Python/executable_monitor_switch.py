#!/usr/bin/env python3
"""Switch Windows displays through NirSoft MultiMonitorTool.

The model
---------
A display setup is just *the set of monitors that are currently active*.
Switching is therefore a set operation:

    only <A>   target  = {A}
    not  <A>   target  = every connected monitor except A

    enable  = target - active
    disable = active - target

Both commands share one code path, and the single real hazard becomes obvious:
an empty active set is a blank screen. So the executor enables first, proves
that at least one target monitor is on, and only then disables the rest. That
proof is free: ``disable`` is only non-empty when ``enable`` already ran (or
when ``target`` was active to begin with), because ``enable = target - active``.

``<A>`` is anything MultiMonitorTool accepts for a monitor: short monitor id,
monitor name, display number, monitor id, or serial number. If it is not
present, nothing is touched and the exit code is 2.

Usage
-----
    monitor_switch.py status
    monitor_switch.py only <A>
    monitor_switch.py not  <A>

    -n, --dry-run   print the plan and the exact command lines, change nothing
    -v, --verbose   print every command line
    -t, --tool      path to MultiMonitorTool.exe
    --timeout       seconds to keep retrying until the state settles (default 30)

A single /enable or /disable does not always stick, and on some systems Windows
keeps re-applying the topology it remembers for a set of monitors, so every
further /enable is silently ignored. When the attach phase stalls, the executor
falls back to DisplaySwitch /extend -- Windows' own "show on every attached
display" switch -- and then re-plans from the new state before disabling what
should be off.
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
CSV_TIMEOUT = 5.0
POLL_INTERVAL = 0.35


class Exit(IntEnum):
    OK = 0
    ERROR = 1
    NOT_FOUND = 2
    UNSAFE = 3
    UNSETTLED = 4


class SwitchError(Exception):
    """A failure that maps to a process exit code."""

    code: Exit = Exit.ERROR


class NotFound(SwitchError):
    code = Exit.NOT_FOUND


class UnsafeState(SwitchError):
    code = Exit.UNSAFE


class Unsettled(SwitchError):
    code = Exit.UNSETTLED


# --------------------------------------------------------------------------- #
# Model: a monitor, and a snapshot (the set of monitors at one point in time)
# --------------------------------------------------------------------------- #

@dataclass(frozen=True, slots=True)
class Monitor:
    name: str                 # e.g. the "Name" column
    short_id: str = ""        # e.g. the "Short Monitor ID" column
    monitor_id: str = ""
    serial: str = ""
    active: bool = False
    disconnected: bool = False
    primary: bool = False
    resolution: str = ""
    adapter: str = ""

    @property
    def label(self) -> str:
        return f"{self.name} ({self.short_id})" if self.short_id else self.name

    @property
    def state(self) -> str:
        match (self.disconnected, self.active):
            case (True, _):
                return "disconnected"
            case (_, True):
                return "on"
            case _:
                return "off"

    @property
    def number(self) -> int | None:
        found = re.search(r"DISPLAY(\d+)", self.name, re.IGNORECASE)
        return int(found[1]) if found else None

    def matches(self, spec: str) -> bool:
        return bool(spec) and spec in {
            self.name.casefold(),
            self.short_id.casefold(),
            self.monitor_id.casefold(),
            self.serial.casefold(),
        }

    @property
    def ids(self) -> frozenset[str]:
        """Identities that survive a topology change: display name and EDID id."""
        return frozenset(filter(None, (self.name, self.short_id)))


def _ids(monitors: Iterable[Monitor]) -> frozenset[str]:
    return frozenset().union(*(m.ids for m in monitors))


@dataclass(frozen=True, slots=True)
class Snapshot:
    monitors: tuple[Monitor, ...]

    def __iter__(self) -> Iterator[Monitor]:
        return iter(self.monitors)

    @property
    def active_ids(self) -> frozenset[str]:
        """Every identity of every active monitor (name *or* EDID short id).

        A monitor keeps its EDID id across a topology change, but Windows may
        briefly report an empty or renumbered display name mid-switch, so
        predicates must accept either identity.
        """
        return _ids(m for m in self.monitors if m.active)

    def where(self, spec: str) -> tuple[Monitor, ...]:
        """Resolve a user-supplied identifier to monitors (possibly several)."""
        spec = spec.strip()
        if not spec:
            return ()
        folded = spec.casefold()

        if hits := tuple(m for m in self.monitors if m.matches(folded)):
            return hits
        if folded.isdigit():
            if hits := tuple(m for m in self.monitors if m.number == int(folded)):
                return hits

        bare = folded.removeprefix("\\\\.\\").removeprefix("\\\\?\\")
        return tuple(m for m in self.monitors if m.name.casefold().endswith("\\" + bare))

    def describe(self) -> str:
        return "\n".join(
            f"    {m.name:<16} {m.short_id or '-':<10} {m.state}" for m in self.monitors
        )


# --------------------------------------------------------------------------- #
# Planning: pure, no I/O beyond the snapshot it is given
# --------------------------------------------------------------------------- #

class Mode(StrEnum):
    ONLY = "only"
    NOT = "not"


@dataclass(frozen=True, slots=True)
class Plan:
    subject: str
    wanted: frozenset[str]      # identities that must end up active
    doomed: frozenset[str]      # identities that must end up inactive
    enable: tuple[str, ...]     # arguments for /enable
    disable: tuple[str, ...]    # arguments for /disable

    @property
    def empty(self) -> bool:
        return not self.enable and not self.disable


def make_plan(snapshot: Snapshot, spec: str, mode: Mode) -> Plan:
    hits = snapshot.where(spec)
    if not hits:
        raise NotFound(
            f"{spec!r} is not present on this system; nothing changed.\n"
            f"available:\n{snapshot.describe()}"
        )

    if mode is Mode.ONLY:
        wanted = hits
    else:
        hit_names = {m.name for m in hits}
        wanted = tuple(
            m
            for m in snapshot.monitors
            if m.name and m.name not in hit_names and not m.disconnected
        )

    if not wanted:
        raise UnsafeState(
            f"{spec!r} is the only connected screen; turning it off would leave "
            "nothing to show, aborted."
        )

    wanted_names = {m.name for m in wanted}
    dropping = tuple(m for m in snapshot.monitors if m.active and m.name not in wanted_names)

    return Plan(
        subject=", ".join(m.label for m in hits),
        wanted=_ids(wanted),
        doomed=_ids(dropping),
        enable=tuple(sorted(_argument(m) for m in wanted if not m.active)),
        disable=tuple(sorted(_argument(m) for m in dropping)),
    )


def _argument(monitor: Monitor) -> str:
    """The token handed to MultiMonitorTool for one monitor."""
    return monitor.name or monitor.short_id


# --------------------------------------------------------------------------- #
# Adapter: the only place that talks to the external tool
# --------------------------------------------------------------------------- #

def find_tool(explicit: str | None = None) -> Path:
    here = Path(__file__).resolve().parent
    for candidate in (
        explicit,
        os.environ.get("MULTIMONITORTOOL"),
        str(here / "MultiMonitorTool.exe"),
        str(here.parent / "MultiMonitorTool.exe"),
    ):
        if candidate and (path := Path(candidate).expanduser()).exists():
            return _resolve_shim(path)

    for name in ("MultiMonitorTool.exe", "MultiMonitorTool", "multimonitortool.exe"):
        if found := shutil.which(name):
            return _resolve_shim(Path(found))

    raise SwitchError(
        "MultiMonitorTool.exe not found.\n"
        "  download: https://www.nirsoft.net/utils/multi_monitor_tool.html\n"
        "  then pass --tool <path>, drop it next to this script, "
        "or set MULTIMONITORTOOL"
    )


def _resolve_shim(path: Path) -> Path:
    """Package managers install a forwarding shim; prefer the real executable."""
    for shim in (Path(f"{path}.shim"), path.with_suffix(".shim")):
        if not shim.is_file():
            continue
        for line in shim.read_text(encoding="utf-8", errors="ignore").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip().lower() == "path":
                target = Path(value.strip().strip('"'))
                if target.is_file():
                    return target
    return path


class MultiMonitorTool:
    def __init__(self, exe: Path, *, verbose: bool = False) -> None:
        self.exe = exe
        self.verbose = verbose

    def command(self, *args: str) -> str:
        return subprocess.list2cmdline([str(self.exe), *args])

    def _run(self, *args: str) -> None:
        if self.verbose:
            print(f"  $ {self.command(*args)}")
        try:
            subprocess.run(
                [str(self.exe), *args],
                creationflags=CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise Unsettled(f"{self.exe.name} did not exit: {' '.join(args)}") from exc

    def enable(self, *names: str) -> None:
        self._run("/enable", *names)

    def disable(self, *names: str) -> None:
        self._run("/disable", *names)

    def snapshot(self) -> Snapshot:
        with tempfile.TemporaryDirectory(prefix="monitor-switch-") as tmp:
            dump = Path(tmp) / "monitors.csv"
            self._run("/scomma", str(dump))
            _wait_for_dump(dump)
            return Snapshot(parse_monitors(dump.read_bytes()))


class DisplaySwitch:
    """Windows' own topology switch, used when the vendor tool cannot attach.

    ``/extend`` shows every attached display. It overrides the topology Windows
    remembers for the current monitor set, which is what keeps silently undoing
    a plain /enable on some systems.
    """

    def __init__(self, exe: Path, *, verbose: bool = False) -> None:
        self.exe = exe
        self.verbose = verbose

    def extend(self) -> None:
        if self.verbose:
            print(f"  $ {subprocess.list2cmdline([str(self.exe), '/extend'])}")
        try:
            subprocess.run(
                [str(self.exe), "/extend"],
                creationflags=CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"  ! DisplaySwitch failed: {exc}", file=sys.stderr)


def find_displayswitch() -> Path:
    root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    exe = root / "System32" / "DisplaySwitch.exe"
    if exe.is_file():
        return exe
    if found := shutil.which("DisplaySwitch.exe"):
        return Path(found)
    raise SwitchError("DisplaySwitch.exe not found (expected in %SystemRoot%\\System32)")


def _wait_for_dump(path: Path, timeout: float = CSV_TIMEOUT) -> None:
    """Wait until the file exists and its size stops growing."""
    deadline = time.monotonic() + timeout
    last_size = -1
    while time.monotonic() < deadline:
        if path.is_file():
            size = path.stat().st_size
            if size and size == last_size:
                return
            last_size = size
        time.sleep(0.05)
    raise Unsettled("MultiMonitorTool did not produce a monitor list")


def decode_text(raw: bytes) -> str:
    """The tool writes UTF-8 or ANSI; accept either without guessing."""
    for encoding in ("utf-8-sig", "mbcs", "utf-16", "latin-1"):
        try:
            text = raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
        if "\x00" not in text:
            return text
    return raw.decode("utf-8", "replace")


def parse_monitors(raw: bytes) -> tuple[Monitor, ...]:
    monitors: list[Monitor] = []
    for row in csv.DictReader(io.StringIO(decode_text(raw))):
        name = _field(row, "Name")
        short_id = _field(row, "Short Monitor ID")
        monitor_id = _field(row, "Monitor ID")
        if not (name or short_id or monitor_id):
            continue

        monitors.append(
            Monitor(
                name=name,
                short_id=short_id,
                monitor_id=monitor_id,
                serial=_field(row, "Monitor Serial Number"),
                active=_field(row, "Active").casefold() == "yes",
                disconnected=_field(row, "Disconnected").casefold() == "yes",
                primary=_field(row, "Primary").casefold() == "yes",
                resolution=_field(row, "Resolution"),
                adapter=_field(row, "Adapter"),
            )
        )
    return tuple(monitors)


def _field(row: Mapping[str, str | None], key: str) -> str:
    return (row.get(key) or "").strip()


# --------------------------------------------------------------------------- #
# Execution
# --------------------------------------------------------------------------- #

STALL_AFTER = 4.0


def execute(
    tool: MultiMonitorTool,
    spec: str,
    mode: Mode,
    *,
    timeout: float,
    fallback: Callable[[], None] | None = None,
) -> Snapshot:
    """Drive the system to the planned state, never letting the active set empty.

    Re-plans whenever the fallback fires, because forcing the Windows topology
    can switch on screens that the original plan never accounted for.
    """
    plan = make_plan(tool.snapshot(), spec, mode)
    if plan.empty:
        return tool.snapshot()

    if plan.enable:
        tool.enable(*plan.enable)
        # No re-issue here: on the systems where this stalls, every additional
        # /enable is ignored too, so retrying only wastes calls. The fallback
        # is the actual remedy.
        if converge(
            tool,
            lambda s: bool(s.active_ids & plan.wanted),
            timeout=min(timeout, STALL_AFTER),
            label="enable",
        ) is None:
            if fallback is None:
                raise UnsafeState(
                    "the screen(s) that should stay on did not become active; "
                    "nothing was disabled. Try a larger --timeout."
                )
            print("  .. attach stalled, forcing the Windows display topology",
                  file=sys.stderr)
            fallback()
            return execute(tool, spec, mode, timeout=timeout)

    if plan.disable:
        # `disable` is non-empty only if `enable` ran or the wanted screens were
        # already active, so the live set is guaranteed non-empty right here.
        tool.disable(*plan.disable)
        if converge(
            tool,
            lambda s: not (s.active_ids & plan.doomed),
            timeout=timeout,
            reissue=lambda: tool.disable(*plan.disable),
            label="disable",
        ) is None:
            raise Unsettled(
                "the screen(s) to turn off are still on; the display state did "
                "not settle. Try a larger --timeout."
            )

    return tool.snapshot()


def converge(
    tool: MultiMonitorTool,
    predicate: Callable[[Snapshot], bool],
    *,
    timeout: float,
    reissue: Callable[[], None] | None = None,
    retry_every: float = 4.0,
    label: str = "",
) -> Snapshot | None:
    """Poll until ``predicate`` holds, re-issuing the command periodically.

    A single /enable or /disable often does not stick on complex setups (the
    vendor's own config loader applies a change five times for the same reason),
    and a 4K mode set can take well over ten seconds. So: keep asking, and
    report progress instead of giving up on the first timeout.
    """
    start = time.monotonic()
    next_retry = start + retry_every
    next_beat = start + 2.0

    while True:
        snapshot = tool.snapshot()
        if predicate(snapshot):
            return snapshot

        now = time.monotonic()
        elapsed = now - start
        if elapsed >= timeout:
            return None

        if reissue is not None and now >= next_retry:
            reissue()
            next_retry = now + retry_every

        if now >= next_beat:
            print(f"  .. {label} {elapsed:.0f}s: {_states(snapshot)}", file=sys.stderr)
            next_beat = now + 1.0

        time.sleep(POLL_INTERVAL)


def _states(snapshot: Snapshot) -> str:
    return ", ".join(f"{m.label}={m.state}" for m in snapshot.monitors)


def run_action(tool: MultiMonitorTool, topology: DisplaySwitch, spec: str, mode: Mode,
               *, dry_run: bool, timeout: float) -> None:
    plan = make_plan(tool.snapshot(), spec, mode)
    print(f"-> {mode} {plan.subject}")

    if plan.empty:
        print("ok already in that state.")
        return

    if dry_run:
        if plan.enable:
            print(f"  + enable  {', '.join(plan.enable)}")
            print(f"  $ {tool.command('/enable', *plan.enable)}")
        if plan.disable:
            print(f"  - disable {', '.join(plan.disable)}")
            print(f"  $ {tool.command('/disable', *plan.disable)}")
        print("  (dry-run, nothing executed)")
        return

    final = execute(tool, spec, mode, timeout=timeout, fallback=topology.extend)
    print(f"ok on: {', '.join(m.label for m in final if m.active) or '(none)'}")


def show_status(tool: MultiMonitorTool) -> None:
    monitors = tool.snapshot().monitors
    if not monitors:
        print("no monitors detected.")
        return

    print(f"{'Name':<16} {'Short ID':<10} {'State':<13} {'Primary':<8} "
          f"{'Resolution':<13} Adapter")
    print("-" * 88)
    for m in monitors:
        print(f"{m.name:<16} {m.short_id or '-':<10} {m.state:<13} "
              f"{'yes' if m.primary else '-':<8} {m.resolution:<13} {m.adapter}")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def add_global_options(parser: argparse.ArgumentParser, *, in_subparser: bool) -> None:
    """Declare the global flags on the main parser and on every subparser.

    Argparse copies a subparser's defaults over the main namespace, so the
    subparser copies use SUPPRESS: that way ``-n only <A>`` and
    ``only <A> -n`` both work and neither clobbers the other.
    """
    default = argparse.SUPPRESS if in_subparser else None
    parser.add_argument("-t", "--tool", default=default, metavar="PATH",
                        help="path to MultiMonitorTool.exe")
    parser.add_argument("-n", "--dry-run", action="store_true",
                        default=argparse.SUPPRESS if in_subparser else False,
                        help="print the plan and command lines, change nothing")
    parser.add_argument("-v", "--verbose", action="store_true",
                        default=argparse.SUPPRESS if in_subparser else False,
                        help="print every command line")
    parser.add_argument("--timeout", type=float,
                        default=argparse.SUPPRESS if in_subparser else 30.0,
                        metavar="SECONDS",
                        help="how long to wait for the display state to settle "
                             "(default: 30)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="monitor_switch.py",
        description="Switch displays by set arithmetic on the active monitors.",
        epilog="examples:\n"
               "  monitor_switch.py status\n"
               "  monitor_switch.py only <A>\n"
               "  monitor_switch.py not  <A> -n",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add_global_options(parser, in_subparser=False)

    subparsers = parser.add_subparsers(dest="action", required=True, metavar="{only,not,status}")

    for mode in Mode:
        sub = subparsers.add_parser(
            mode,
            help=f"{'enable A only, disable' if mode is Mode.ONLY else 'disable A, enable'} "
                 f"the rest",
        )
        add_global_options(sub, in_subparser=True)
        sub.add_argument("monitor", metavar="A",
                         help="short monitor id, monitor name, or display number")

    status = subparsers.add_parser("status", help="list monitors and their state")
    add_global_options(status, in_subparser=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    # Keep stdout and stderr in step when the output is redirected to a pipe.
    sys.stdout.reconfigure(line_buffering=True)

    args = build_parser().parse_args(argv)
    try:
        tool = MultiMonitorTool(
            find_tool(args.tool), verbose=args.verbose or args.dry_run
        )
        if args.action == "status":
            show_status(tool)
            return Exit.OK

        topology = DisplaySwitch(find_displayswitch(), verbose=args.verbose)
        run_action(tool, topology, args.monitor, Mode(args.action),
                   dry_run=args.dry_run, timeout=args.timeout)
        return Exit.OK
    except SwitchError as exc:
        print(f"x {exc}", file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
