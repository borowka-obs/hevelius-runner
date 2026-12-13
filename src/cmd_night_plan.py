"""``night-plan`` command: fetch, cache and print the night plan for the configured telescope."""

import argparse
import sys
from datetime import datetime
from typing import Any, Dict, List

import requests

from cmd_projects import (
    _dec_sexagesimal,
    _ra_sexagesimal,
    _require_api,
    _require_loaded,
    _scope_id_from_config,
    _table_lines,
)
from config_manager import ConfigManager
from console_color import DIM, GREEN, RED, YELLOW, color_segment
from night_plan import DEFAULT_CACHE_DIR, SOURCE_CACHE, cache_path, fetch_night_plan
from night_schedule import RunSettings, night_window


def night_plan_cache_dir(cm: ConfigManager) -> str:
    raw = cm.get_paths_config().get("night_plan_cache_dir")
    return str(raw).strip() if raw is not None and str(raw).strip() else DEFAULT_CACHE_DIR


def _local_time(value: Any) -> str:
    """ISO-8601 UTC string -> 'YYYY-MM-DD HH:MM' in this PC's local time."""
    if not value:
        return "—"
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    if dt.tzinfo is not None:
        dt = dt.astimezone()
    return dt.strftime("%Y-%m-%d %H:%M")


def _num(value: Any, fmt: str = "{:.0f}") -> str:
    try:
        return fmt.format(float(value))
    except (TypeError, ValueError):
        return "—"


def _item_row(index: int, item: Dict[str, Any]) -> List[str]:
    kind = str(item.get("kind") or "?")
    vis = item.get("visibility") or {}
    if kind == "task":
        obj = item.get("task") or {}
        ident = f"T{obj.get('task_id', '?')}"
        name = str(obj.get("object") or "")
        detail_parts = [str(obj[k]) for k in ("filter",) if obj.get(k)]
        if obj.get("exposure") is not None:
            detail_parts.append(f"{_num(obj.get('exposure'), '{:g}')}s")
        detail = " ".join(detail_parts)
    else:
        obj = item.get("project") or {}
        ident = f"P{obj.get('project_id', '?')}"
        name = str(obj.get("name") or "")
        left = obj.get("subframes_remaining")
        if left is None:
            left = len(obj.get("subframes") or [])
        detail = f"{left} subframe(s) left"
    return [
        str(index),
        ident,
        name,
        _ra_sexagesimal(obj.get("ra")),
        _dec_sexagesimal(obj.get("decl")),
        _num(vis.get("altitude_deg")) + "°",
        _num(vis.get("moon_separation_deg")) + "°",
        detail,
    ]


def print_night_plan(plan: Dict[str, Any], source: str, path_hint: str = "", out=None) -> None:
    out = out or sys.stdout
    scope = plan.get("scope_name") or f"scope {plan.get('scope_id', '?')}"
    print(f"Night plan for {scope}, night of {plan.get('night_date', '?')}", file=out)
    if source == SOURCE_CACHE:
        msg = "from local cache (backend not contacted or unreachable)"
        if plan.get("generated_at"):
            msg += f", generated {_local_time(plan.get('generated_at'))}"
        print("  " + color_segment(YELLOW, msg, out), file=out)
    print(
        color_segment(
            DIM,
            f"  sunset {_local_time(plan.get('night_start_utc'))}  "
            f"sunrise {_local_time(plan.get('night_end_utc'))}  "
            f"moon {_num(plan.get('moon_illumination_pct'))}% lit  "
            f"(times local to this PC; strategy {plan.get('strategy', '?')})",
            out,
        ),
        file=out,
    )

    items = plan.get("items") or []
    if items:
        headers = ["#", "ID", "Name", "RA", "Dec", "Alt", "Moon", "Detail"]
        rows = [_item_row(i, item) for i, item in enumerate(items, start=1)]
        for line in _table_lines(headers, rows, aligns=["r", "l", "l", "r", "r", "r", "r", "l"]):
            print(line, file=out)
        n_tasks = sum(1 for i in items if i.get("kind") == "task")
        summary = f"{len(items)} item(s): {n_tasks} task(s), {len(items) - n_tasks} project(s)"
        print(color_segment(GREEN, summary, out), file=out)
    else:
        print(color_segment(YELLOW, "Nothing observable tonight.", out), file=out)

    excluded = plan.get("excluded")
    if excluded:
        print(f"Excluded ({len(excluded)}):", file=out)
        for ex in excluded:
            if ex.get("kind") == "task":
                ident = f"T{ex.get('task_id', '?')}"
            else:
                ident = f"P{ex.get('project_id', '?')}"
            name = ex.get("name") or ""
            print(f"  {ident:<8} {name:<24} " + color_segment(DIM, str(ex.get("reason", "")), out), file=out)
    if path_hint:
        print(color_segment(DIM, f"Cached at {path_hint}", out), file=out)


def cmd_night_plan(cm: ConfigManager, args: argparse.Namespace) -> int:
    code = _require_loaded(cm)
    if code != 0:
        return code
    scope_id = _scope_id_from_config(cm)
    if scope_id is None:
        print(
            "api.scope_id is not set. Run: hevelius-runner telescope list\n"
            "Then: hevelius-runner telescope set <id_or_name>",
            file=sys.stderr,
        )
        return 1
    cache_dir = night_plan_cache_dir(cm)
    offline = bool(getattr(args, "offline", False))

    client = None
    if not offline:
        code, client = _require_api(cm)
        if client is None:
            # Can't reach or log in to the backend: still show tonight's plan if it was cached.
            print(color_segment(YELLOW, "Falling back to the local cache.", sys.stderr), file=sys.stderr)
            offline = True

    try:
        plan, source = fetch_night_plan(
            client,
            scope_id,
            cache_dir=cache_dir,
            night_date=getattr(args, "date", None),
            strategy=getattr(args, "strategy", None),
            explain=bool(getattr(args, "explain", False)),
            offline=offline,
        )
    except LookupError as e:
        print(color_segment(RED, str(e), sys.stderr), file=sys.stderr)
        return 1
    except (requests.RequestException, ValueError) as e:
        print(color_segment(RED, f"Could not get the night plan: {e}", sys.stderr), file=sys.stderr)
        return 1

    hint = ""
    if source != SOURCE_CACHE and plan.get("night_date"):
        hint = str(cache_path(cache_dir, scope_id, str(plan["night_date"])))
    print_night_plan(plan, source, hint)
    run_settings = RunSettings.from_config(cm)
    window = night_window(plan, run_settings.start_after_sunset)
    if window is not None:
        offset = run_settings.start_after_sunset
        when = "at sunset" if not offset else f"sunset {offset:+g} min, run.start_after_sunset"
        print(
            color_segment(DIM, f"`run` starts NINA at {_local_time(window.start.isoformat())} ({when})", sys.stdout)
        )
    return 0


def add_night_plan_parser(sub: Any) -> None:
    p = sub.add_parser(
        "night-plan",
        help="Fetch tonight's plan for api.scope_id from the backend, cache it locally and print it.",
    )
    p.add_argument("--date", help="Observing night (YYYY-MM-DD, NINA 'local time - 12h' rule). Default: tonight.")
    p.add_argument(
        "--strategy",
        choices=["priority", "setting_first"],
        help="Ordering: priority (backend default) or setting_first (west to east).",
    )
    p.add_argument("--explain", action="store_true", help="Also list what was left out and why.")
    p.add_argument(
        "--offline",
        action="store_true",
        help="Don't contact the backend; print the cached plan for that night.",
    )
