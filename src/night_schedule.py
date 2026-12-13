"""
When the night runs, and what happened (OS-15).

* :class:`RunSettings`: the ``run:`` section of config.yaml (start offset from
  sunset, how often to try starting NINA).
* :func:`night_window`: sunset, sunrise and the time ``run`` starts NINA, from the
  night plan's own ``night_start_utc`` / ``night_end_utc`` (the backend computes
  them for the telescope's site).
* :func:`record_run`: one line of history per NINA run (or per night that NINA
  was not run), kept in ``<paths.output_dir>/night-<date>-scope<id>.json``, so a
  night that ended early is recorded as such instead of being assumed complete.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

DEFAULT_START_AFTER_SUNSET = 0.0
DEFAULT_START_ATTEMPTS = 3
DEFAULT_RETRY_MINUTES = 5.0

# Outcomes recorded per night. "finished": NINA ran the whole sequence;
# "ended_early": NINA exited before the end of the sequence (crash, hardware fault,
# killed); "not_started": NINA never started the sequence; "nothing_to_observe":
# empty plan, NINA not started; "missed": the runner wasn't running before sunrise;
# "interrupted": stopped with Ctrl+C.
FINISHED = "finished"
ENDED_EARLY = "ended_early"
NOT_STARTED = "not_started"
NOTHING_TO_OBSERVE = "nothing_to_observe"
MISSED = "missed"
INTERRUPTED = "interrupted"

EXIT_CODES = {FINISHED: 0, NOTHING_TO_OBSERVE: 0, ENDED_EARLY: 2, NOT_STARTED: 1, MISSED: 1, INTERRUPTED: 130}


def _num(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class RunSettings:
    """The ``run:`` section of config.yaml, with defaults."""

    def __init__(self, cfg: Optional[Dict[str, Any]] = None):
        cfg = cfg or {}
        self.start_after_sunset = _num(cfg.get("start_after_sunset"), DEFAULT_START_AFTER_SUNSET)
        self.start_attempts = max(1, int(_num(cfg.get("start_attempts"), DEFAULT_START_ATTEMPTS)))
        self.retry_minutes = max(0.5, _num(cfg.get("retry_minutes"), DEFAULT_RETRY_MINUTES))

    @classmethod
    def from_config(cls, cm: Any) -> "RunSettings":
        get = getattr(cm, "get_run_config", None)
        return cls(get() if get else {})


def parse_utc(value: Any) -> Optional[datetime]:
    """ISO-8601 string (``...Z`` or with an offset) -> aware UTC datetime, or None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass
class NightWindow:
    night_date: str
    sunset: datetime
    sunrise: datetime
    start: datetime  # when `run` starts NINA: sunset + run.start_after_sunset

    def describe(self) -> str:
        """'sunset 16:21, NINA starts 16:21, sunrise 05:02' in this PC's local time."""
        def hm(dt: datetime) -> str:
            return dt.astimezone().strftime("%H:%M")

        return f"sunset {hm(self.sunset)}, NINA starts {hm(self.start)}, sunrise {hm(self.sunrise)}"


def night_window(plan: Dict[str, Any], start_after_sunset: float = 0.0) -> Optional[NightWindow]:
    """The night's times from the plan, or None if it has no usable sunset/sunrise."""
    sunset = parse_utc(plan.get("night_start_utc"))
    sunrise = parse_utc(plan.get("night_end_utc"))
    if sunset is None or sunrise is None or sunrise <= sunset:
        return None
    start = sunset + timedelta(minutes=start_after_sunset)
    return NightWindow(str(plan.get("night_date") or ""), sunset, sunrise, start)


# --------------------------------------------------------------------------- history


def history_path(output_dir: str, night_date: str, scope_id: Any) -> Path:
    return Path(output_dir) / f"night-{night_date}-scope{scope_id}.json"


def load_history(output_dir: str, night_date: str, scope_id: Any) -> List[Dict[str, Any]]:
    path = history_path(output_dir, night_date, scope_id)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        logger.warning(f"Ignoring unreadable night record {path}: {e}")
        return []
    runs = data.get("runs") if isinstance(data, dict) else None
    return runs if isinstance(runs, list) else []


def record_run(output_dir: str, night_date: str, scope_id: Any, entry: Dict[str, Any]) -> Optional[Path]:
    """Append ``entry`` (outcome, times, targets, ...) to the night's record. Returns the path."""
    path = history_path(output_dir, night_date, scope_id)
    runs = load_history(output_dir, night_date, scope_id)
    entry = dict(entry)
    entry.setdefault("recorded_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    runs.append(entry)
    data = {"night_date": night_date, "scope_id": scope_id, "runs": runs}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, default=str)
        os.replace(tmp, path)
    except OSError as e:
        logger.warning(f"Could not write the night record {path}: {e}")
        return None
    return path
