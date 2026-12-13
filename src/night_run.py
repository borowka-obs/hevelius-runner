"""
One unattended night (OS-13): runner hooks around NINA, and per-target reporting.

* ``before_sequence`` hook (just before NINA starts) and ``after_sequence`` hook
  (after NINA exits): user scripts for what NINA can't do, such as power switches
  or a file sync. They are the only runner hooks; steps in the middle of the night
  belong in the skeleton sequence (NINA's *External Script* instruction).
* :class:`ProgressReporter` turns NINA log events into backend updates as each
  target finishes: a task gets its image name and state DONE, a project subframe
  its captured count increased by the frames taken tonight. Frames are matched by
  the ``HEV-T<task>`` / ``HEV-P<project>`` target name (FITS ``OBJECT``).
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, TextIO, Tuple

from console_color import DIM, GREEN, RED, YELLOW, color_segment
from nina_controller import NinaEvent
from nina_sequence import parse_target_name

logger = logging.getLogger(__name__)

HOOKS = ("before_sequence", "after_sequence")
DEFAULT_HOOK_TIMEOUT = 600
TASK_STATE_DONE = 6


# --------------------------------------------------------------------------- hooks


def hook_command(path: str) -> List[str]:
    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".py":
        return [sys.executable, str(p)]
    if ext == ".ps1":
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(p)]
    if ext in (".bat", ".cmd"):
        return ["cmd", "/c", str(p)]
    return [str(p)]


def run_hook(
    name: str,
    scripts_cfg: Dict[str, Any],
    env: Optional[Dict[str, str]] = None,
    timeout: float = DEFAULT_HOOK_TIMEOUT,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> Optional[int]:
    """
    Run the ``scripts.<name>`` hook and wait for it. Returns its exit code, or None
    when no hook is configured. Extra information goes in ``HEVELIUS_*`` environment
    variables. A missing script file or a timeout counts as exit code 1.
    """
    path = scripts_cfg.get(name)
    if not path or not str(path).strip():
        return None
    path = str(path).strip()
    if not Path(path).is_file():
        logger.error(f"Hook {name}: script not found: {path}")
        return 1
    full_env = dict(os.environ)
    full_env["HEVELIUS_HOOK"] = name
    full_env.update({k: str(v) for k, v in (env or {}).items() if v is not None})
    cmd = hook_command(path)
    logger.info(f"Hook {name}: running {path}")
    try:
        res = run(cmd, env=full_env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        logger.error(f"Hook {name}: {path} did not finish within {timeout:.0f}s")
        return 1
    except OSError as e:
        logger.error(f"Hook {name}: cannot run {path}: {e}")
        return 1
    for line in (res.stdout or "").splitlines():
        logger.info(f"  [{name}] {line}")
    for line in (res.stderr or "").splitlines():
        logger.warning(f"  [{name}] {line}")
    if res.returncode == 0:
        logger.info(f"Hook {name}: done")
    else:
        logger.error(f"Hook {name}: exit code {res.returncode}")
    return res.returncode


# --------------------------------------------------------------------------- reporting


@dataclass
class Frame:
    path: str
    filter: Optional[str]
    exposure: Optional[float]
    image_type: Optional[str]


def read_frame(path: str) -> Frame:
    """Filter, exposure and image type from the file header (FITS or XISF)."""
    from image_formats import read_header
    from fits import gets

    def get(h: Any, key: str) -> Optional[str]:
        try:
            v = gets(h, key)
        except Exception:
            return None
        s = str(v).strip() if v is not None else ""
        return s or None

    h = read_header(path)
    exp = get(h, "EXPTIME") or get(h, "EXPOSURE")
    try:
        exp_f = float(exp) if exp is not None else None
    except ValueError:
        exp_f = None
    return Frame(path, get(h, "FILTER"), exp_f, get(h, "IMAGETYP"))


def frame_target(path: str, current_target: str = "") -> Optional[Tuple[str, int]]:
    """Which plan item a saved frame belongs to: by HEV id in its path, else the running target."""
    return parse_target_name(path) or parse_target_name(current_target)


def _is_light(frame: Frame) -> bool:
    return frame.image_type is None or frame.image_type.strip().upper() in ("LIGHT", "LIGHT FRAME")


class ProgressReporter:
    """
    Collects the frames NINA saves per Hevelius target and reports them to the
    backend as targets finish. With ``client`` None (or ``dry_run``) it only prints
    what it would report.

    NINA saves images in the background, so the last frame of a target is often
    logged *after* the target's "Finishing" line. Frames are therefore reported in
    batches: whatever has arrived for the targets that are not running is sent when
    a target finishes, and the rest at :meth:`finish` (after NINA has exited).
    A project subframe count goes up by each batch; a task is reported once.
    """

    def __init__(
        self,
        client: Any = None,
        dry_run: bool = False,
        out: Optional[TextIO] = None,
        frame_reader: Callable[[str], Frame] = read_frame,
    ):
        self.client = client
        self.dry_run = dry_run or client is None
        self.out = out or sys.stdout
        self.read_frame = frame_reader
        self.frames: Dict[Tuple[str, int], List[Frame]] = {}
        self.sent: Dict[Tuple[str, int], int] = {}  # frames already reported, per target
        self.status: Dict[Tuple[str, int], str] = {}
        self.current = ""
        self.failures = 0

    def _print(self, color: Optional[str], text: str) -> None:
        print(color_segment(color, text, self.out) if color else text, file=self.out)

    def on_event(self, ev: NinaEvent) -> None:
        if ev.kind == "sequence_started":
            self._print(GREEN, "NINA started the sequence")
        elif ev.kind == "target_started":
            self.current = ev.target
            self._print(None, f"▶ {ev.target or '?'} started")
        elif ev.kind == "image_saved":
            self._image(ev.path)
        elif ev.kind == "target_finished":
            key = parse_target_name(ev.target)
            n = len(self.frames.get(key, [])) if key else 0
            color = {"finished": GREEN, "skipped": YELLOW, "failed": RED}.get(ev.status, None)
            failed = ev.items.get("FAILED", 0)
            note = f", {failed} step(s) failed" if failed and ev.status == "finished" else ""
            self._print(color, f"■ {ev.target or '?'} {ev.status}{note}, {n} frame(s) so far")
            if key:
                self.status[key] = ev.status
            self.current = ""
            self.flush()
        elif ev.kind == "sequence_finished":
            self._print(GREEN, "NINA finished the sequence")
        elif ev.kind == "error":
            # NINA logs many repeated errors with no gear connected (e.g. every meridian
            # flip check); show failed instructions, keep the rest for the debug log.
            if ev.message.startswith("Instruction ") and "failed" in ev.message:
                self._print(YELLOW, f"  NINA: {ev.message}")
            else:
                logger.debug(f"NINA: {ev.message}")

    def _image(self, path: str) -> None:
        key = frame_target(path, self.current)
        if key is None:
            self._print(DIM, f"  frame {path} (not a Hevelius target)")
            return
        try:
            frame = self.read_frame(path)
        except Exception as e:
            logger.warning(f"Cannot read header of {path}: {e}")
            frame = Frame(path, None, None, None)
        name = f"HEV-{key[0][0].upper()}{key[1]}"
        if not _is_light(frame):
            self._print(DIM, f"  {name} frame {Path(path).name} ({frame.image_type}, not reported)")
            return
        self.frames.setdefault(key, []).append(frame)
        detail = " ".join(x for x in (frame.filter, f"{frame.exposure:g}s" if frame.exposure else None) if x)
        self._print(DIM, f"  {name} frame {Path(path).name} {detail}")

    def flush(self, include_current: bool = False) -> None:
        """Report frames not yet reported, except for the running target."""
        running = parse_target_name(self.current)
        for key in list(self.frames):
            if key == running and not include_current:
                continue
            self.report(key)

    def finish(self) -> int:
        """Report everything left (call after NINA has exited). Returns the failure count."""
        self.flush(include_current=True)
        return self.failures

    def summary(self) -> List[Dict[str, Any]]:
        """Per Hevelius target seen tonight: its id, how NINA ended it, and the light frames saved."""
        keys = list(dict.fromkeys(list(self.status) + list(self.frames)))
        return [
            {
                "target": f"HEV-{kind[0].upper()}{item_id}",
                "status": self.status.get((kind, item_id), "unfinished"),
                "frames": len(self.frames.get((kind, item_id), [])),
            }
            for kind, item_id in keys
        ]

    def report(self, key: Tuple[str, int]) -> None:
        frames = self.frames.get(key) or []
        done = self.sent.get(key, 0)
        new = frames[done:]
        if not new:
            return
        self.sent[key] = len(frames)
        kind, item_id = key
        try:
            if kind == "task":
                if done == 0:
                    self._report_task(item_id, new)
            else:
                self._report_project(item_id, new)
        except Exception as e:
            self.failures += 1
            self._print(RED, f"  report for HEV-{kind[0].upper()}{item_id} failed: {e}")

    def _report_task(self, task_id: int, frames: List[Frame]) -> None:
        payload = {"task_id": task_id, "imagename": frames[-1].path, "state": TASK_STATE_DONE}
        if self.dry_run:
            self._print(YELLOW, f"  [dry run] task {task_id}: imagename={frames[-1].path!r}, state DONE")
            return
        res = self.client.task_update(payload)
        if isinstance(res, dict) and res.get("status") is False:
            raise RuntimeError(res.get("msg") or "task-update refused")
        self._print(GREEN, f"  task {task_id} reported done ({len(frames)} frame(s))")

    def _report_project(self, project_id: int, frames: List[Frame]) -> None:
        from cmd_volumes import _match_subframe

        buckets: Dict[Tuple[Optional[str], Optional[float]], int] = {}
        for f in frames:
            buckets[(f.filter, f.exposure)] = buckets.get((f.filter, f.exposure), 0) + 1
        if self.dry_run:
            for (filt, exp), n in sorted(buckets.items(), key=lambda kv: (str(kv[0][0]), kv[0][1] or 0)):
                self._print(YELLOW, f"  [dry run] project {project_id}: +{n} frame(s) {filt} {exp}s")
            return
        project = self.client.get_project(project_id)
        subframes = project.get("subframes") or []
        for (filt, exp), n in buckets.items():
            if filt is None or exp is None:
                self.failures += 1
                self._print(RED, f"  project {project_id}: {n} frame(s) without FILTER/EXPTIME, not counted")
                continue
            sf = _match_subframe(subframes, filt, float(exp))
            if sf is None or sf.get("id") is None:
                self.failures += 1
                self._print(
                    RED,
                    f"  project {project_id}: no subframe for {filt} {exp:g}s; {n} frame(s) not counted "
                    "(run `volumes --projects` after adding it)",
                )
                continue
            new_count = int(sf.get("count") or 0) + n
            res = self.client.update_subframe(project_id, int(sf["id"]), {"count": new_count})
            if isinstance(res, dict) and res.get("status") is False:
                raise RuntimeError(res.get("msg") or "subframe update refused")
            sf["count"] = new_count
            goal = sf.get("goal_count")
            self._print(
                GREEN,
                f"  project {project_id} {filt} {exp:g}s: +{n} -> {new_count}" + (f"/{goal}" if goal else ""),
            )


def replay_log(path: Path, reporter: ProgressReporter) -> int:
    """Feed a finished NINA log through a reporter (recovery after a runner crash)."""
    from nina_controller import parse_log_line

    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            ev = parse_log_line(line)
            if ev is not None:
                reporter.on_event(ev)
    return reporter.finish()
