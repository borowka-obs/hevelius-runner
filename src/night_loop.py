"""
The unattended night (OS-15): what ``run`` does, built from the same steps a
person can run one by one (``night-plan``, ``nina sequence``, ``nina run``).

Per night (labelled by the NINA "local time - 12h" rule):

1. fetch the night plan (login retried on each fetch; the cache covers a
   network blip) and take sunset / sunrise from it;
2. wait until sunset + ``run.start_after_sunset`` minutes;
3. fetch the plan again (tasks added during the afternoon get in), write the
   NINA sequence and run it with the hooks and per-target reporting
   (:func:`cmd_nina.run_sequence`);
4. record the outcome in ``<output_dir>/night-<date>-scope<id>.json``.

NINA is started at most once per night once it has started the sequence, also
when it quits early: a crash or a fault is recorded as ``ended_early`` rather
than relaunching NINA into a crash loop. If NINA doesn't start the sequence at
all, it is tried ``run.start_attempts`` times, ``run.retry_minutes`` apart.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Set

import requests

from night_plan import current_night_date, fetch_night_plan, plan_projects, plan_tasks
from night_schedule import (
    ENDED_EARLY,
    EXIT_CODES,
    FINISHED,
    MISSED,
    NOT_STARTED,
    NOTHING_TO_OBSERVE,
    NightWindow,
    RunSettings,
    load_history,
    night_window,
    record_run,
)

logger = logging.getLogger(__name__)

IDLE_S = 600.0  # longest single sleep, so a changed clock or a new day is noticed
FETCH_RETRY_S = 300.0


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class NightLoop:
    def __init__(
        self,
        *,
        client: Any,
        scope_id: int,
        cache_dir: str,
        output_dir: str,
        settings: RunSettings,
        generate: Callable[[Any], Any],
        run_sequence: Callable[..., Any],
        once: bool = False,
        clock: Callable[[], datetime] = _utc_now,
        sleep: Callable[[float], None] = time.sleep,
    ):
        """
        Args:
            generate: ``plan -> (sequence path or None, targets)`` (:func:`cmd_nina.generate`)
            run_sequence: ``(path, night_date, window=, attempt=) -> (started, code)``
            once: handle one night (the next one that isn't over yet), then return
        """
        self.client = client
        self.scope_id = scope_id
        self.cache_dir = cache_dir
        self.output_dir = output_dir
        self.settings = settings
        self.generate = generate
        self.run_sequence = run_sequence
        self.once = once
        self.clock = clock
        self.sleep = sleep
        self.done: Set[str] = set()
        self.attempts: Dict[str, int] = {}
        self.plans: Dict[str, Dict[str, Any]] = {}
        self.announced: Set[str] = set()
        self.result: Optional[int] = None  # exit code of the night handled (with once)

    # ------------------------------------------------------------------ loop

    def run(self) -> int:
        while True:
            try:
                wait = self.step()
            except KeyboardInterrupt:
                logger.info("Received shutdown signal")
                return 130
            except Exception as e:
                logger.error(f"Error in the night loop: {e}", exc_info=True)
                wait = FETCH_RETRY_S
            if self.once and self.result is not None:
                return self.result
            try:
                self.sleep(max(1.0, wait))
            except KeyboardInterrupt:
                logger.info("Received shutdown signal")
                return 130

    def step(self) -> float:
        """Do whatever is due now. Returns how long to sleep before the next step."""
        now = self.clock()
        night = current_night_date(now.astimezone().replace(tzinfo=None))
        if night in self.done:
            return IDLE_S
        ran = [r.get("outcome") for r in load_history(self.output_dir, night, self.scope_id) if not r.get("dry_run")]
        if FINISHED in ran or ENDED_EARLY in ran:
            # NINA already ran the sequence tonight (the runner was restarted): not again.
            if night not in self.announced:
                logger.info(f"Night {night}: NINA already ran tonight ({ran[-1]}); see the night record")
                self.announced.add(night)
            self.done.add(night)
            return IDLE_S

        plan = self.plans.get(night) or self._fetch(night)
        if plan is None:
            return FETCH_RETRY_S
        self.plans[night] = plan
        window = night_window(plan, self.settings.start_after_sunset)
        if window is None:
            logger.warning(f"Night plan for {night} has no sunset/sunrise; starting NINA now")
        else:
            if now >= window.sunrise:
                if self.attempts.get(night):
                    # Start retries ran into sunrise: NINA never got going. `run --once`
                    # must exit here or a 13:00 Task Scheduler instance idles into the next
                    # night and overlaps tomorrow's task.
                    self._finish(night, NOT_STARTED, "the night ended before NINA started the sequence", window)
                elif ran:
                    self.done.add(night)
                    if self.once and ran[-1] in EXIT_CODES:
                        self.result = EXIT_CODES[ran[-1]]
                else:
                    self._finish(night, MISSED, "the night is over (runner not running before sunrise)", window,
                                 count=False)
                return IDLE_S
            if now < window.start:
                if night not in self.announced:
                    logger.info(f"Night {night}: {window.describe()} (local time)")
                    self.announced.add(night)
                return min(IDLE_S, (window.start - now).total_seconds())
        return self._start_night(night, window)

    # ------------------------------------------------------------------ steps

    def _ensure_login(self) -> None:
        """Obtain a JWT. Dummy test clients have no ``connect`` and are left as they are."""
        connect = getattr(self.client, "connect", None)
        if not callable(connect):
            return
        connect()

    def _fetch(self, night: str) -> Optional[Dict[str, Any]]:
        try:
            self._ensure_login()
        except Exception as e:
            logger.error(f"Cannot log in to the backend: {e}")
        try:
            plan, source = fetch_night_plan(self.client, self.scope_id, cache_dir=self.cache_dir, night_date=night)
        except (requests.RequestException, LookupError, ValueError) as e:
            logger.error(f"Could not get the night plan for {night}: {e}; retrying in {FETCH_RETRY_S / 60:.0f} min")
            return None
        logger.info(
            f"Night plan for {night} ({source}): {len(plan_tasks(plan))} task(s), {len(plan_projects(plan))} project(s)"
        )
        return plan

    def _start_night(self, night: str, window: Optional[NightWindow]) -> float:
        # Fresh plan at start time: tasks added during the afternoon get in.
        fresh = self._fetch(night)
        plan = fresh or self.plans[night]
        self.plans[night] = plan
        if not plan.get("items"):
            self._finish(night, NOTHING_TO_OBSERVE, "nothing planned for tonight", window)
            return IDLE_S
        try:
            path, targets = self.generate(plan)
        except Exception as e:
            logger.error(f"Could not write the NINA sequence: {e}", exc_info=True)
            path, targets = None, []
        if path is None:
            return self._failed_start(night, window, "could not write the NINA sequence")
        if not targets:
            self._finish(night, NOTHING_TO_OBSERVE, "no plan item could be turned into a NINA target", window)
            return IDLE_S
        attempt = self.attempts.get(night, 0) + 1
        self.attempts[night] = attempt
        started, code = self.run_sequence(path, night, window=window, attempt=attempt)
        if started:
            # Never relaunched the same night, even if NINA quit early: the outcome
            # (finished / ended_early) is in the night record.
            self.done.add(night)
            self.result = code
            logger.info(f"Night {night} done (exit code {code})")
            return IDLE_S
        if attempt >= self.settings.start_attempts:
            self.done.add(night)
            self.result = EXIT_CODES[NOT_STARTED]
            logger.error(f"NINA did not start the sequence in {attempt} attempt(s); giving up on night {night}")
            return IDLE_S
        logger.error(
            f"NINA did not start the sequence (attempt {attempt}/{self.settings.start_attempts}); "
            f"retrying in {self.settings.retry_minutes:g} min"
        )
        return self.settings.retry_minutes * 60

    def _failed_start(self, night: str, window: Optional[NightWindow], why: str) -> float:
        attempt = self.attempts.get(night, 0) + 1
        self.attempts[night] = attempt
        if attempt >= self.settings.start_attempts:
            self._finish(night, NOT_STARTED, why, window)
            return IDLE_S
        logger.error(f"{why}; retrying in {self.settings.retry_minutes:g} min")
        return self.settings.retry_minutes * 60

    def _finish(
        self, night: str, outcome: str, why: str, window: Optional[NightWindow], count: bool = True
    ) -> None:
        """Mark a night handled without a NINA run, and record why."""
        logger.info(f"Night {night}: {why}")
        self.done.add(night)
        entry: Dict[str, Any] = {"outcome": outcome, "reason": why}
        if window is not None:
            entry.update(sunset=window.sunset.isoformat(), sunrise=window.sunrise.isoformat())
        record_run(self.output_dir, night, self.scope_id, entry)
        # `run --once` waits for the next night instead of stopping on one already over
        if count:
            self.result = EXIT_CODES[outcome]
