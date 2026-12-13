"""
Start NINA unattended on a generated sequence and follow it through its log (OS-13).

NINA 3.2 is started as ``NINA.exe -p <profile id> -s <sequence> -r -x``: load the
sequence, run it without the validation prompt, quit when it ends. NINA writes
nothing to stdout and its exit code is always 0, so everything the runner learns
comes from NINA's own log file (``%LOCALAPPDATA%\\NINA\\Logs``, one file per process,
named after the PID). See ``doc/nina-integration.md`` §2 for the pitfalls handled here:

* a second NINA on the same profile drops its arguments and exits, so the runner
  refuses to start while any ``NINA.exe`` runs;
* a missing or unreadable sequence leaves NINA open for ever, even with ``-x``, so
  the runner checks the file first and kills NINA if the log doesn't show the
  sequence starting within ``start_timeout`` seconds.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Sequence

import psutil

from nina_profile import logs_dir, profile_path
from nina_sequence import T_ROOT, type_name

logger = logging.getLogger(__name__)

NINA_PROCESS_NAMES = ("nina.exe", "nina")
DEFAULT_START_TIMEOUT = 90

LOG_STARTED = "Starting sequence from command line options"


class NinaError(RuntimeError):
    """NINA could not be started, or did not start the sequence."""


class NinaAlreadyRunning(NinaError):
    pass


def running_nina_processes() -> List[psutil.Process]:
    """Every running NINA process, whoever started it."""
    out = []
    for p in psutil.process_iter(["name"]):
        try:
            if (p.info.get("name") or "").lower() in NINA_PROCESS_NAMES:
                out.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return out


def find_log_for_pid(pid: int, directory: Optional[Path] = None) -> Optional[Path]:
    """NINA names its log ``<date>-<time>-<version>.<pid>-<yyyymm>.log``."""
    d = directory or logs_dir()
    matches = sorted(d.glob(f"*.{int(pid)}-*.log"), key=lambda p: p.stat().st_mtime)
    return matches[-1] if matches else None


# --------------------------------------------------------------------------- log parsing

_LINE = re.compile(r"^(?P<time>\d{4}-\d\d-\d\dT[\d:.]+)\|(?P<level>[A-Z]+)\|[^|]*\|[^|]*\|\d+\|(?P<msg>.*)$")
_DSO = re.compile(
    r"^(?P<what>Starting|Finishing) Category: \* Instruction Set \*, "
    r"Container: NINA\.Sequencer\.Container\.DeepSkyObjectContainer\b(?P<rest>.*)$"
)
_TARGET = re.compile(r"Target: (?P<name>.+?) RA: ")
_ITEMS = re.compile(r"Items\[(?P<state>[A-Z]+)\]: (?P<n>\d+)")
_SAVED = re.compile(r"^Saved image to (?P<path>.+?)\s*$")


@dataclass
class NinaEvent:
    kind: str  # sequence_started, target_started, target_finished, image_saved, sequence_finished, error
    time: str = ""
    target: str = ""
    status: str = ""  # target_finished: finished, skipped, failed
    path: str = ""
    message: str = ""
    items: Dict[str, int] = field(default_factory=dict)


def parse_log_line(line: str) -> Optional[NinaEvent]:
    """One NINA log line -> the event the runner cares about, or None."""
    m = _LINE.match(line.rstrip("\r\n"))
    if not m:
        return None
    t, level, msg = m.group("time"), m.group("level"), m.group("msg")
    if msg.startswith(LOG_STARTED):
        return NinaEvent("sequence_started", t)
    if msg.startswith("Advanced Sequence finished"):
        return NinaEvent("sequence_finished", t)
    saved = _SAVED.match(msg)
    if saved:
        return NinaEvent("image_saved", t, path=saved.group("path"))
    dso = _DSO.match(msg)
    if dso:
        tm = _TARGET.search(dso.group("rest"))
        name = tm.group("name") if tm else ""
        if dso.group("what") == "Starting":
            return NinaEvent("target_started", t, target=name)
        items = {}
        for im in _ITEMS.finditer(dso.group("rest")):
            items[im.group("state")] = items.get(im.group("state"), 0) + int(im.group("n"))
        # A target whose steps all were skipped never ran (a condition was false at its
        # start). One with any finished step ran, even if some steps (Center, Autofocus)
        # failed; with none finished it failed.
        if items and set(items) == {"SKIPPED"}:
            status = "skipped"
        elif items.get("FINISHED"):
            status = "finished"
        else:
            status = "failed"
        return NinaEvent("target_finished", t, target=name, status=status, items=items)
    if level in ("ERROR", "FATAL"):
        return NinaEvent("error", t, message=msg)
    return None


class LogFollower:
    """Reads new complete lines from a growing log file."""

    def __init__(self, path: Path):
        self.path = path
        self._pos = 0
        self._partial = ""

    def read_lines(self) -> List[str]:
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as f:
                f.seek(self._pos)
                data = f.read()
                self._pos = f.tell()
        except FileNotFoundError:
            return []
        data = self._partial + data
        lines = data.split("\n")
        self._partial = lines.pop()
        return lines


# --------------------------------------------------------------------------- launcher


def check_sequence_file(path: Path) -> None:
    """NINA hangs on a missing or unreadable file, so check it before starting NINA."""
    if not path.is_file():
        raise NinaError(f"Sequence file not found: {path}")
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            root = json.load(f)
    except (OSError, ValueError) as e:
        raise NinaError(f"Sequence file {path} is not valid JSON: {e}") from None
    if type_name(root) != T_ROOT:
        raise NinaError(f"Sequence file {path} is not a full NINA sequence (root is {type_name(root) or '?'})")


@dataclass
class NinaRunResult:
    pid: int
    log_path: Optional[Path]
    started: bool
    finished: bool  # the log reached "Advanced Sequence finished"
    elapsed_s: float
    left_open: bool = False  # keep_open: NINA still runs after the sequence
    events: List[NinaEvent] = field(default_factory=list)


class NinaLauncher:
    def __init__(
        self,
        executable: str,
        profile_id: str,
        start_timeout: float = DEFAULT_START_TIMEOUT,
        log_directory: Optional[Path] = None,
        profiles_directory: Optional[Path] = None,
        poll_interval: float = 2.0,
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
        running: Callable[[], Sequence[psutil.Process]] = running_nina_processes,
        keep_open: bool = False,
        finish_grace: float = 15.0,
    ):
        self.executable = Path(str(executable)) if executable else None
        self.profile_id = str(profile_id or "").strip()
        self.start_timeout = float(start_timeout)
        self.log_directory = log_directory
        self.profiles_directory = profiles_directory
        self.poll_interval = poll_interval
        self._popen = popen
        self._running = running
        self.keep_open = keep_open
        # keep_open: how long to keep reading the log after the sequence ends, for the
        # images NINA saves in the background
        self.finish_grace = finish_grace
        self.process: Optional[subprocess.Popen] = None

    def command(self, sequence: Path) -> List[str]:
        cmd = [str(self.executable), "-p", self.profile_id, "-s", str(sequence), "-r"]
        # -x quits NINA when the sequence ends; without it NINA stays open for inspection
        return cmd if self.keep_open else cmd + ["-x"]

    def preflight(self, sequence: Path) -> None:
        """Every check that can be done before NINA starts. Raises NinaError."""
        if not self.executable or not self.executable.is_file():
            raise NinaError(f"NINA executable not found: {self.executable} (set nina.executable_path)")
        if not self.profile_id:
            raise NinaError(
                "nina.profile_id is not set. Run `hevelius-runner nina profiles` and add the id to the "
                "config:\n  nina:\n    profile_id: <Profile id>"
            )
        prof = profile_path(self.profile_id, self.profiles_directory)
        if not prof.is_file():
            raise NinaError(f"NINA profile {self.profile_id} not found ({prof}); NINA would exit at once")
        check_sequence_file(sequence)
        others = list(self._running())
        if others:
            pids = ", ".join(str(p.pid) for p in others)
            raise NinaAlreadyRunning(
                f"NINA is already running (pid {pids}). Close it first: a second NINA can't take the "
                "profile and would drop the sequence. The runner does not drive an open NINA."
            )

    def run(
        self,
        sequence: Path,
        on_event: Optional[Callable[[NinaEvent], None]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
    ) -> NinaRunResult:
        """
        Start NINA on ``sequence`` and block until it exits (with ``keep_open``: until
        the sequence has finished; NINA is then left running), passing log events to
        ``on_event`` as they appear. Raises NinaError when NINA can't be started or
        doesn't start the sequence in time (NINA is then killed).
        """
        sequence = Path(sequence).resolve()
        self.preflight(sequence)
        cmd = self.command(sequence)
        logger.info("Starting NINA: " + " ".join(f'"{c}"' if " " in c else c for c in cmd))
        t0 = time.monotonic()
        self.process = self._popen(cmd)
        pid = self.process.pid
        result = NinaRunResult(pid=pid, log_path=None, started=False, finished=False, elapsed_s=0.0)
        follower: Optional[LogFollower] = None
        last_error = ""
        finished_at: Optional[float] = None

        def handle(lines: Iterator[str]) -> None:
            nonlocal last_error
            for line in lines:
                ev = parse_log_line(line)
                if ev is None:
                    if "Auto load sequence file not found" in line or "Failed to load sequence" in line:
                        last_error = line.strip()
                    continue
                if ev.kind == "sequence_started":
                    result.started = True
                elif ev.kind == "sequence_finished":
                    result.finished = True
                elif ev.kind == "error" and not result.started:
                    last_error = ev.message
                result.events.append(ev)
                if on_event:
                    try:
                        on_event(ev)
                    except Exception as e:  # a reporting problem must not stop the night
                        logger.error(f"Error handling NINA event {ev.kind}: {e}", exc_info=True)

        try:
            while True:
                exited = self.process.poll() is not None
                if follower is None:
                    log_path = find_log_for_pid(pid, self.log_directory)
                    if log_path is not None:
                        follower = LogFollower(log_path)
                        result.log_path = log_path
                        logger.info(f"Following NINA log {log_path}")
                if follower is not None:
                    handle(iter(follower.read_lines()))
                if exited:
                    break
                if self.keep_open and result.finished:
                    finished_at = finished_at or time.monotonic()
                    if time.monotonic() - finished_at >= self.finish_grace:
                        result.left_open = True
                        logger.info(f"Sequence finished; leaving NINA open (pid {pid})")
                        break
                if not result.started and time.monotonic() - t0 > self.start_timeout:
                    self.kill()
                    if follower is not None:
                        handle(iter(follower.read_lines()))
                    why = f" Last log message: {last_error}" if last_error else ""
                    raise NinaError(
                        f"NINA did not start the sequence within {self.start_timeout:.0f}s; killed it.{why}"
                    )
                if should_stop and should_stop():
                    logger.warning("Stop requested; stopping NINA")
                    self.kill()
                    break
                time.sleep(self.poll_interval)
        finally:
            result.elapsed_s = time.monotonic() - t0
        if follower is not None:
            handle(iter(follower.read_lines() + ([follower._partial] if follower._partial else [])))
        if not result.started:
            why = f" ({last_error})" if last_error else ""
            raise NinaError(
                "NINA exited without starting the sequence" + why + ". Is the profile already in use, "
                "or the profile id wrong?"
            )
        return result

    def kill(self) -> None:
        if not self.process or self.process.poll() is not None:
            return
        try:
            proc = psutil.Process(self.process.pid)
            for child in proc.children(recursive=True):
                child.kill()
            proc.kill()
        except psutil.NoSuchProcess:
            pass
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            logger.error(f"NINA (pid {self.process.pid}) did not exit after kill")
