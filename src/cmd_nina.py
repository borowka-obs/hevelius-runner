"""``nina`` command: generate tonight's NINA sequence, run NINA on it, report progress (OS-13, OS-15)."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from cmd_night_plan import night_plan_cache_dir
from cmd_projects import _require_api, _require_loaded, _scope_id_from_config, _table_lines
from config_manager import ConfigManager
from console_color import DIM, GREEN, RED, YELLOW, color_segment
from nina_controller import DEFAULT_START_TIMEOUT, NinaError, NinaLauncher
from nina_profile import NinaProfile, file_pattern_problems, list_profiles, load_profile, logs_dir
from nina_sequence import (
    DEFAULT_OPEN_ENDED_FRAMES,
    SequenceTarget,
    SkeletonError,
    build_sequence,
    load_skeleton,
    skeleton_warnings,
    targets_from_plan,
    write_sequence,
)
from night_plan import current_night_date, fetch_night_plan
from night_run import ProgressReporter, replay_log, run_hook
from night_schedule import (
    ENDED_EARLY,
    FINISHED,
    INTERRUPTED,
    NOT_STARTED,
    NightWindow,
    RunSettings,
    night_window,
    record_run,
)

logger = logging.getLogger(__name__)

DEFAULT_OUTPUT_DIR = "output"


def _err(msg: str) -> None:
    print(color_segment(RED, msg, sys.stderr), file=sys.stderr)


def _warn(msg: str) -> None:
    print(color_segment(YELLOW, msg, sys.stderr), file=sys.stderr)


class NinaSettings:
    """The ``nina:`` section of config.yaml, with defaults."""

    def __init__(self, cm: ConfigManager):
        cfg = cm.get_nina_config()
        self.executable = str(cfg.get("executable_path") or "").strip()
        self.profile_id = str(cfg.get("profile_id") or "").strip()
        self.skeleton = str(cfg.get("skeleton_sequence") or "").strip()
        raw_filters = cfg.get("filters")
        self.filters: Optional[List[str]] = (
            [str(f).strip() for f in raw_filters if str(f).strip()] if isinstance(raw_filters, list) else None
        )
        self.open_ended_frames = int(cfg.get("open_ended_frames") or DEFAULT_OPEN_ENDED_FRAMES)
        self.start_timeout = float(cfg.get("start_timeout") or DEFAULT_START_TIMEOUT)
        out = cm.get_paths_config().get("output_dir")
        self.output_dir = str(out).strip() if out and str(out).strip() else DEFAULT_OUTPUT_DIR

    def profile(self) -> Optional[NinaProfile]:
        if not self.profile_id:
            return None
        try:
            return load_profile(self.profile_id)
        except (OSError, ValueError) as e:
            _warn(f"Cannot read NINA profile {self.profile_id}: {e}")
            return None

    def allowed_filters(self, profile: Optional[NinaProfile]) -> Optional[List[str]]:
        """The NINA profile's filter wheel names win; config ``nina.filters`` is the fallback."""
        if profile is not None and profile.filters:
            return list(profile.filters)
        return self.filters


def _get_plan(cm: ConfigManager, args: argparse.Namespace) -> Tuple[int, Optional[Dict[str, Any]], Any]:
    """Fetch (or load from cache) the plan. Returns ``(code, plan, client)``."""
    scope_id = _scope_id_from_config(cm)
    if scope_id is None:
        _err("api.scope_id is not set. Run: hevelius-runner telescope set <id_or_name>")
        return 1, None, None
    offline = bool(getattr(args, "offline", False))
    client = None
    if not offline:
        _code, client = _require_api(cm)
        if client is None:
            _warn("Falling back to the local night plan cache.")
            offline = True
    try:
        plan, source = fetch_night_plan(
            client, scope_id, cache_dir=night_plan_cache_dir(cm), night_date=getattr(args, "date", None), offline=offline
        )
    except LookupError as e:
        _err(str(e))
        return 1, None, client
    except (requests.RequestException, ValueError) as e:
        _err(f"Could not get the night plan: {e}")
        return 1, None, client
    if source == "cache":
        _warn(f"Using the cached night plan for {plan.get('night_date')}")
    return 0, plan, client


def generate(
    settings: NinaSettings, plan: Dict[str, Any], output: Optional[str] = None, out=None
) -> Tuple[Optional[Path], List[SequenceTarget]]:
    """Build and write the sequence for ``plan``. Returns ``(path or None, targets)``."""
    out = out or sys.stdout
    if not settings.skeleton:
        _err(
            "nina.skeleton_sequence is not set. Add the site's skeleton sequence (saved from NINA) to "
            "the config, e.g.\n  nina:\n    skeleton_sequence: templates/nina-hevelius/hakos-skeleton.json"
        )
        return None, []
    profile = settings.profile()
    allowed = settings.allowed_filters(profile)
    targets, skipped = targets_from_plan(plan, allowed_filters=allowed, open_ended_frames=settings.open_ended_frames)
    night = str(plan.get("night_date") or datetime.now().date().isoformat())
    scope = plan.get("scope_id", "x")
    try:
        skeleton = load_skeleton(settings.skeleton)
        for w in skeleton_warnings(skeleton):
            _warn(f"Skeleton {settings.skeleton}: {w}")
        seq = build_sequence(
            skeleton, targets, f"hevelius-{night}-scope{scope}", profile.filters if profile else None
        )
    except SkeletonError as e:
        _err(f"Skeleton {settings.skeleton}: {e}")
        return None, targets
    path = Path(output) if output else Path(settings.output_dir) / f"nina-{night}-scope{scope}.json"
    path = write_sequence(seq, str(path))
    print_targets(targets, skipped, out)
    if allowed is None:
        print(color_segment(DIM, "Filters not checked (no filter list in the NINA profile or nina.filters)", out), file=out)
    print(color_segment(GREEN, f"Sequence written to {path}", out), file=out)
    return path, targets


def print_targets(targets: List[SequenceTarget], skipped: List[Tuple[str, str]], out=None) -> None:
    out = out or sys.stdout
    if targets:
        rows = []
        for i, t in enumerate(targets, start=1):
            blocks = ", ".join(
                f"{e.filter or '-'} {e.count}x{e.exposure:g}s" + (f" bin{e.binning}" if e.binning else "")
                for e in t.exposures
            )
            rows.append([str(i), t.target_name, t.label, blocks])
        for line in _table_lines(["#", "Target", "Name", "Exposures"], rows, aligns=["r", "l", "l", "l"]):
            print(line, file=out)
        frames = sum(t.frames for t in targets)
        print(color_segment(GREEN, f"{len(targets)} target(s), {frames} frame(s) planned", out), file=out)
    else:
        print(color_segment(YELLOW, "No targets for tonight: the sequence has only the Start and End areas.", out), file=out)
    for label, reason in skipped:
        print(color_segment(YELLOW, f"  left out: {label}: {reason}", out), file=out)


def run_sequence(
    cm: ConfigManager,
    settings: NinaSettings,
    sequence: Path,
    night_date: str,
    client: Any = None,
    dry_run: bool = False,
    keep_open: bool = False,
    window: Optional[NightWindow] = None,
    attempt: Optional[int] = None,
) -> Tuple[bool, int]:
    """
    Hooks + NINA + reporting for one generated sequence. Returns ``(started, code)``:
    whether NINA started the sequence, and an exit code (0 ok, 1 error, 2 NINA quit early).
    Each run is added to the night's record (:func:`night_schedule.record_run`).
    """
    scripts = cm.get_scripts_config()
    seq_path = Path(sequence).resolve()
    env = {"HEVELIUS_NIGHT_DATE": night_date, "HEVELIUS_SEQUENCE": str(seq_path)}
    entry: Dict[str, Any] = {"sequence": str(seq_path), "dry_run": dry_run}
    if attempt is not None:
        entry["attempt"] = attempt
    if window is not None:
        entry.update(sunset=window.sunset.isoformat(), sunrise=window.sunrise.isoformat())

    def record(outcome: str, **fields: Any) -> None:
        entry.update(outcome=outcome, **fields)
        path = record_run(settings.output_dir, night_date, _scope_id_from_config(cm) or "x", entry)
        if path is not None:
            print(color_segment(DIM, f"Night record: {path} ({outcome})", sys.stdout))

    launcher = NinaLauncher(
        settings.executable, settings.profile_id, start_timeout=settings.start_timeout, keep_open=keep_open
    )
    try:
        launcher.preflight(seq_path)
    except NinaError as e:
        _err(str(e))
        record(NOT_STARTED, error=str(e))
        return False, 1
    rc = run_hook("before_sequence", scripts, env)
    if rc:
        _err("before_sequence hook failed; NINA not started")
        record(NOT_STARTED, error=f"before_sequence hook failed (exit code {rc})")
        return False, 1
    reporter = ProgressReporter(client=client, dry_run=dry_run)
    code = 0
    result = None
    interrupted = False
    error = ""
    started_at = datetime.now(timezone.utc)
    try:
        result = launcher.run(seq_path, on_event=reporter.on_event)
    except NinaError as e:
        _err(str(e))
        error = str(e)
        code = 1
    except KeyboardInterrupt:
        _warn("Interrupted; stopping NINA")
        launcher.kill()
        code = 130
        interrupted = True
    ended_at = datetime.now(timezone.utc)
    failures = reporter.finish()
    if result is not None:
        state = "finished" if result.finished else "exited before the sequence finished"
        color = GREEN if result.finished else YELLOW
        print(color_segment(color, f"NINA {state} after {result.elapsed_s / 60:.0f} min (log: {result.log_path})", sys.stdout))
        if not result.finished:
            code = code or 2
        if result.left_open:
            print(color_segment(YELLOW, f"NINA left open (pid {result.pid}); close it before the next run.", sys.stdout))
    if failures:
        _err(f"{failures} report(s) to the backend failed; run `volumes --tasks --projects` to reconcile")
        code = code or 1
    if interrupted:
        outcome = INTERRUPTED
    elif result is None:
        outcome = NOT_STARTED
    elif result.finished:
        outcome = FINISHED
    else:
        outcome = ENDED_EARLY
    if outcome == ENDED_EARLY and window is not None and ended_at < window.sunrise:
        left = (window.sunrise - ended_at).total_seconds() / 3600
        _warn(f"NINA quit {left:.1f} h before sunrise; it is not restarted tonight (partial night recorded).")
    record(
        outcome,
        started_at=started_at.isoformat(timespec="seconds"),
        ended_at=ended_at.isoformat(timespec="seconds"),
        nina_log=str(result.log_path) if result and result.log_path else None,
        targets=reporter.summary(),
        report_failures=failures,
        exit_code=code,
        **({"error": error} if error else {}),
    )
    env["HEVELIUS_NINA_LOG"] = str(result.log_path) if result and result.log_path else ""
    env["HEVELIUS_NINA_FINISHED"] = "1" if result and result.finished else "0"
    env["HEVELIUS_NIGHT_OUTCOME"] = outcome
    run_hook("after_sequence", scripts, env)
    if interrupted:
        # Propagate so `run`'s main loop shuts down instead of treating this as a
        # failed start and relaunching NINA ~60s later (and re-reporting frames).
        raise KeyboardInterrupt
    return result is not None, code


# --------------------------------------------------------------------------- subcommands


def cmd_nina(cm: ConfigManager, args: argparse.Namespace) -> int:
    code = _require_loaded(cm)
    if code:
        return code
    sub = getattr(args, "nina_cmd", None)
    settings = NinaSettings(cm)
    if sub == "profiles":
        return _cmd_profiles(settings)
    if sub == "sequence":
        code, plan, _client = _get_plan(cm, args)
        if plan is None:
            return code
        path, _targets = generate(settings, plan, getattr(args, "output", None))
        return 0 if path else 1
    if sub == "run":
        return _cmd_run(cm, settings, args)
    if sub == "report":
        return _cmd_report(cm, args)
    return 2


def _cmd_run(cm: ConfigManager, settings: NinaSettings, args: argparse.Namespace) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    client = None
    window = None
    if getattr(args, "sequence", None):
        sequence = Path(args.sequence)
        night = getattr(args, "date", None) or current_night_date()
        if not dry_run:
            _code, client = _require_api(cm)
    else:
        code, plan, client = _get_plan(cm, args)
        if plan is None:
            return code
        path, targets = generate(settings, plan)
        if path is None:
            return 1
        if not targets and not getattr(args, "always", False):
            print(color_segment(YELLOW, "Nothing to observe; NINA not started (use --always to run the Start/End areas anyway).", sys.stdout))
            return 0
        sequence, night = path, str(plan.get("night_date") or "")
        window = night_window(plan, RunSettings.from_config(cm).start_after_sunset)
    if client is None and not dry_run:
        _warn("Backend not reachable: frames will only be listed, not reported. Reconcile later with `volumes`.")
    try:
        _started, code = run_sequence(
            cm, settings, sequence, night, client=client, dry_run=dry_run,
            keep_open=bool(getattr(args, "keep_open", False)), window=window,
        )
    except KeyboardInterrupt:
        return 130
    return code


def _cmd_report(cm: ConfigManager, args: argparse.Namespace) -> int:
    log = Path(args.log)
    if not log.is_file():
        candidate = logs_dir() / args.log
        if candidate.is_file():
            log = candidate
        else:
            _err(f"NINA log not found: {args.log}")
            return 1
    client = None
    if not args.dry_run:
        code, client = _require_api(cm)
        if client is None:
            return code or 1
    failures = replay_log(log, ProgressReporter(client=client, dry_run=args.dry_run))
    return 1 if failures else 0


def _cmd_profiles(settings: NinaSettings) -> int:
    profiles = list_profiles()
    if not profiles:
        _warn("No NINA profiles found in %LOCALAPPDATA%\\NINA\\Profiles")
        return 1
    rows = []
    for p in profiles:
        mark = "*" if p.id == settings.profile_id else ""
        rows.append([mark, p.id, p.name, ",".join(p.filters) or "-", p.file_pattern])
    for line in _table_lines(["", "Profile id", "Name", "Filters", "File pattern"], rows):
        print(line)
    for p in profiles:
        for problem in file_pattern_problems(p.file_pattern):
            print(color_segment(YELLOW, f"  {p.name}: file pattern has {problem}", sys.stdout))
    if not settings.profile_id:
        print(color_segment(DIM, "Set nina.profile_id in config.yaml to the profile the runner should use.", sys.stdout))
    return 0


def add_nina_parser(sub: Any) -> None:
    p = sub.add_parser("nina", help="Generate tonight's NINA sequence from the night plan and run NINA on it.")
    nsub = p.add_subparsers(dest="nina_cmd", metavar="SUBCOMMAND", required=True)

    def plan_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--date", help="Observing night (YYYY-MM-DD, 'local time - 12h'). Default: tonight.")
        sp.add_argument("--offline", action="store_true", help="Use the cached night plan; don't contact the backend.")

    sp = nsub.add_parser("sequence", help="Write the NINA sequence for the night plan (does not start NINA).")
    plan_args(sp)
    sp.add_argument("-o", "--output", help="Output file (default: <paths.output_dir>/nina-<night>-scope<id>.json).")

    rp = nsub.add_parser(
        "run",
        help="Generate the sequence, run before_sequence, start NINA (-p -s -r -x), report frames per target, "
        "run after_sequence.",
    )
    plan_args(rp)
    rp.add_argument("--sequence", help="Run this sequence file instead of generating one.")
    rp.add_argument("--dry-run", action="store_true", help="Run NINA but only print what would be reported.")
    rp.add_argument("--always", action="store_true", help="Start NINA even when the plan has no targets.")
    rp.add_argument(
        "--keep-open",
        action="store_true",
        help="Don't quit NINA when the sequence ends (no -x), to look at it afterwards. "
        "The runner reports, runs after_sequence and exits; NINA stays open.",
    )

    rep = nsub.add_parser("report", help="Report the frames of a finished NINA run from its log (recovery).")
    rep.add_argument("log", help="NINA log file (path, or a file name in %%LOCALAPPDATA%%\\NINA\\Logs).")
    rep.add_argument("--dry-run", action="store_true", help="Only print what would be reported.")

    nsub.add_parser("profiles", help="List NINA profiles (id, name, filters, file pattern).")
