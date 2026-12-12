"""
Night plan consumption (OS-12): fetch ``GET /api/night-plan`` and cache it locally.

The backend does all the astronomy (visibility, sun, moon); the runner only
fetches the plan and keeps a copy on disk, so a transient network problem at
dusk doesn't stall sequence generation. Cached plans are stored as
``<cache_dir>/scope-<scope_id>/<night_date>.json``.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import date as date_cls, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

DEFAULT_CACHE_DIR = "cache/night-plan"
DEFAULT_KEEP_DAYS = 14

SOURCE_API = "api"
SOURCE_CACHE = "cache"

_NIGHT_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json$")

logger = logging.getLogger(__name__)


def current_night_date(now: Optional[datetime] = None) -> str:
    """
    Observing night label for ``now`` (local time of this PC), by the NINA
    "local time - 12h" rule: 01:30 on the 13th still belongs to the night of the 12th.
    """
    now = now or datetime.now()
    return (now - timedelta(hours=12)).date().isoformat()


def cache_path(cache_dir: str, scope_id: int, night_date: str) -> Path:
    return Path(cache_dir) / f"scope-{int(scope_id)}" / f"{night_date}.json"


def save_plan(
    cache_dir: str,
    scope_id: int,
    plan: Dict[str, Any],
    cache_as: Optional[str] = None,
) -> Optional[Path]:
    """
    Write ``plan`` to the cache (atomically).

    The filename uses ``cache_as`` when given, otherwise ``plan["night_date"]``.
    Returns the path, or None if there is no valid date to name the file.
    The JSON content is left unchanged (including the backend ``night_date``).
    """
    night_date = cache_as if cache_as is not None else plan.get("night_date")
    if not night_date or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(night_date)):
        logger.warning("Night plan has no valid night_date; not caching it")
        return None
    path = cache_path(cache_dir, scope_id, str(night_date))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(plan, f, indent=2, sort_keys=True)
    os.replace(tmp, path)
    return path


def load_plan(cache_dir: str, scope_id: int, night_date: str) -> Optional[Dict[str, Any]]:
    """Return the cached plan for that night, or None if there isn't a readable one."""
    path = cache_path(cache_dir, scope_id, night_date)
    try:
        with open(path, "r", encoding="utf-8") as f:
            plan = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.warning(f"Ignoring unreadable cached night plan {path}: {e}")
        return None
    if not isinstance(plan, dict) or not isinstance(plan.get("items"), list):
        logger.warning(f"Ignoring cached night plan with unexpected content: {path}")
        return None
    return plan


def prune_cache(
    cache_dir: str,
    scope_id: int,
    keep_days: int = DEFAULT_KEEP_DAYS,
    today: Optional[date_cls] = None,
) -> int:
    """Delete cached plans for nights more than ``keep_days`` old. Returns how many were removed."""
    folder = Path(cache_dir) / f"scope-{int(scope_id)}"
    if not folder.is_dir():
        return 0
    cutoff = (today or datetime.now().date()) - timedelta(days=keep_days)
    removed = 0
    for entry in folder.iterdir():
        m = _NIGHT_FILE.match(entry.name)
        if not m:
            continue
        try:
            night = date_cls.fromisoformat(m.group(1))
        except ValueError:
            continue
        if night < cutoff:
            try:
                entry.unlink()
                removed += 1
            except OSError as e:
                logger.warning(f"Could not remove old cached night plan {entry}: {e}")
    return removed


def fetch_night_plan(
    client: Any,
    scope_id: int,
    cache_dir: str = DEFAULT_CACHE_DIR,
    night_date: Optional[str] = None,
    strategy: Optional[str] = None,
    explain: bool = False,
    offline: bool = False,
) -> Tuple[Dict[str, Any], str]:
    """
    Get the night plan, preferring the API and falling back to the local cache.

    A successful fetch is cached. If the request fails (network error, timeout,
    HTTP error) and a cached copy exists for that night, the cached copy is
    returned instead. With ``offline`` the API is not contacted at all.
    ``night_date`` None means "the night in progress": the backend decides it
    when online; the cache lookup uses this PC's clock (:func:`current_night_date`).

    Returns ``(plan, source)`` where source is ``"api"`` or ``"cache"``.
    Raises ``LookupError`` when offline with nothing cached, or re-raises the
    request error when online fails with nothing cached.
    """
    # Fallback/offline always load by this key. When online with no explicit date,
    # the backend may return a different night_date (telescope TZ); cache under both.
    lookup_date = night_date or current_night_date()
    if not offline:
        try:
            plan = client.get_night_plan(date=night_date, strategy=strategy, explain=explain)
        except requests.RequestException as e:
            cached = load_plan(cache_dir, scope_id, lookup_date)
            if cached is None:
                raise
            logger.warning(
                f"Night plan request failed ({e}); using the cached plan for {lookup_date}"
            )
            return cached, SOURCE_CACHE
        try:
            backend_date = plan.get("night_date")
            save_plan(cache_dir, scope_id, plan)
            if (
                backend_date
                and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(backend_date))
                and str(backend_date) != lookup_date
            ):
                save_plan(cache_dir, scope_id, plan, cache_as=lookup_date)
            prune_cache(cache_dir, scope_id)
        except OSError as e:
            logger.warning(f"Could not cache the night plan in {cache_dir}: {e}")
        return plan, SOURCE_API

    cached = load_plan(cache_dir, scope_id, lookup_date)
    if cached is None:
        raise LookupError(
            f"No cached night plan for {lookup_date} "
            f"(looked in {cache_path(cache_dir, scope_id, lookup_date)})"
        )
    return cached, SOURCE_CACHE


def plan_tasks(plan: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The task objects of the plan's items, in plan order."""
    return [
        item["task"]
        for item in plan.get("items", [])
        if item.get("kind") == "task" and isinstance(item.get("task"), dict)
    ]


def plan_projects(plan: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The project objects of the plan's items, in plan order."""
    return [
        item["project"]
        for item in plan.get("items", [])
        if item.get("kind") == "project" and isinstance(item.get("project"), dict)
    ]
