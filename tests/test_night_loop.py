"""OS-15: the unattended night loop (`run`), night times and the night record. No NINA needed."""

import copy
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

import cmd_nina
import night_loop as nl
import night_schedule as ns
from nina_controller import NinaRunResult
from nina_sequence import load_skeleton, skeleton_warnings

ROOT = Path(__file__).resolve().parents[1]
HAKOS = ROOT / "templates" / "nina-hevelius" / "hakos-skeleton.json"


def utc(s):
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


def _plan(night="2026-12-12", items=None):
    d = date.fromisoformat(night)
    return {
        "scope_id": 3,
        "night_date": night,
        "night_start_utc": f"{d.isoformat()}T15:00:00Z",
        "night_end_utc": f"{(d + timedelta(days=1)).isoformat()}T06:00:00Z",
        "items": [{"kind": "task", "task": {"task_id": 1}}] if items is None else items,
    }


class _Client:
    def __init__(self, items=None, error=None):
        self.items = items
        self.error = error
        self.calls = []

    def get_night_plan(self, date=None, strategy=None, explain=False):
        self.calls.append(date)
        if self.error:
            raise self.error
        return _plan(date, self.items)


class _Clock:
    def __init__(self, start):
        self.now = start
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += timedelta(seconds=s)
        if len(self.sleeps) > 500:
            raise RuntimeError("loop did not end")


def _loop(tmp_path, monkeypatch, clock, client=None, run_result=(True, 0), targets=("t",), settings=None):
    # Night label by the "-12h" rule on UTC, so the test doesn't depend on this PC's time zone.
    monkeypatch.setattr(nl, "current_night_date", lambda _local: (clock() - timedelta(hours=12)).date().isoformat())
    runs, generated = [], []

    def generate(plan):
        generated.append(plan)
        return "seq.json", list(targets)

    def run_sequence(path, night, window=None, attempt=None):
        runs.append((night, clock(), window, attempt))
        return run_result(len(runs)) if callable(run_result) else run_result

    loop = nl.NightLoop(
        client=client or _Client(),
        scope_id=3,
        cache_dir=str(tmp_path / "cache"),
        output_dir=str(tmp_path / "out"),
        settings=settings or ns.RunSettings(),
        generate=generate,
        run_sequence=run_sequence,
        once=True,
        clock=clock,
        sleep=clock.sleep,
    )
    return loop, runs, generated


def _record(tmp_path, night="2026-12-12"):
    return json.loads((tmp_path / "out" / f"night-{night}-scope3.json").read_text(encoding="utf-8"))["runs"]


def test_waits_for_sunset_then_runs_nina_once(tmp_path, monkeypatch):
    clock = _Clock(utc("2026-12-12T13:00:00"))
    client = _Client()
    loop, runs, generated = _loop(tmp_path, monkeypatch, clock, client)
    assert loop.run() == 0
    assert len(runs) == 1
    night, started_at, window, attempt = runs[0]
    assert night == "2026-12-12" and attempt == 1
    assert started_at == utc("2026-12-12T15:00:00")
    assert window.sunrise == utc("2026-12-13T06:00:00")
    # once in the afternoon for the times, once more at sunset for a fresh plan
    assert client.calls == ["2026-12-12", "2026-12-12"]
    assert max(clock.sleeps) <= nl.IDLE_S


def test_start_offset_from_sunset(tmp_path, monkeypatch):
    clock = _Clock(utc("2026-12-12T13:00:00"))
    loop, runs, _ = _loop(
        tmp_path, monkeypatch, clock, settings=ns.RunSettings({"start_after_sunset": -30})
    )
    loop.run()
    assert runs[0][1] == utc("2026-12-12T14:30:00")


def test_started_after_sunset_runs_at_once(tmp_path, monkeypatch):
    clock = _Clock(utc("2026-12-12T22:00:00"))
    loop, runs, _ = _loop(tmp_path, monkeypatch, clock)
    loop.run()
    assert runs[0][1] == utc("2026-12-12T22:00:00")
    assert clock.sleeps == []


def test_nina_quitting_early_is_not_relaunched(tmp_path, monkeypatch):
    clock = _Clock(utc("2026-12-12T16:00:00"))
    loop, runs, _ = _loop(tmp_path, monkeypatch, clock, run_result=(True, 2))
    loop.once = False
    # step by step: first runs NINA, later steps the same night do nothing
    loop.step()
    for _ in range(5):
        clock.now += timedelta(minutes=30)
        loop.step()
    assert len(runs) == 1
    assert loop.result == 2


def test_nina_not_starting_is_retried_then_given_up(tmp_path, monkeypatch):
    clock = _Clock(utc("2026-12-12T16:00:00"))
    settings = ns.RunSettings({"start_attempts": 3, "retry_minutes": 5})
    loop, runs, _ = _loop(tmp_path, monkeypatch, clock, run_result=(False, 1), settings=settings)
    assert loop.run() == 1
    assert [r[3] for r in runs] == [1, 2, 3]
    assert clock.sleeps == [300, 300]


def test_nina_starting_on_second_attempt(tmp_path, monkeypatch):
    clock = _Clock(utc("2026-12-12T16:00:00"))
    loop, runs, _ = _loop(tmp_path, monkeypatch, clock, run_result=lambda n: (n == 2, 0 if n == 2 else 1))
    assert loop.run() == 0
    assert len(runs) == 2


def test_empty_plan_is_recorded_and_nina_not_started(tmp_path, monkeypatch):
    clock = _Clock(utc("2026-12-12T16:00:00"))
    loop, runs, generated = _loop(tmp_path, monkeypatch, clock, client=_Client(items=[]))
    assert loop.run() == 0
    assert runs == [] and generated == []
    assert _record(tmp_path)[0]["outcome"] == ns.NOTHING_TO_OBSERVE


def test_no_targets_is_recorded(tmp_path, monkeypatch):
    clock = _Clock(utc("2026-12-12T16:00:00"))
    loop, runs, _ = _loop(tmp_path, monkeypatch, clock, targets=())
    assert loop.run() == 0
    assert runs == []
    assert _record(tmp_path)[0]["outcome"] == ns.NOTHING_TO_OBSERVE


def test_generate_failing_counts_as_a_failed_start(tmp_path, monkeypatch):
    clock = _Clock(utc("2026-12-12T16:00:00"))
    loop, runs, _ = _loop(tmp_path, monkeypatch, clock)
    loop.generate = lambda plan: (_ for _ in ()).throw(RuntimeError("bad skeleton"))
    assert loop.run() == 1
    assert runs == []
    assert _record(tmp_path)[0]["outcome"] == ns.NOT_STARTED


def test_after_sunrise_night_is_missed_and_once_waits_for_the_next(tmp_path, monkeypatch):
    clock = _Clock(utc("2026-12-13T08:00:00"))
    loop, runs, _ = _loop(tmp_path, monkeypatch, clock)
    assert loop.run() == 0
    assert _record(tmp_path, "2026-12-12")[0]["outcome"] == ns.MISSED
    assert runs[0][0] == "2026-12-13"
    assert runs[0][1] == utc("2026-12-13T15:00:00")


def test_restarted_runner_does_not_rerun_a_night_nina_already_ran(tmp_path, monkeypatch):
    ns.record_run(str(tmp_path / "out"), "2026-12-12", 3, {"outcome": ns.ENDED_EARLY})
    clock = _Clock(utc("2026-12-12T23:00:00"))
    loop, runs, _ = _loop(tmp_path, monkeypatch, clock)
    loop.once = False
    loop.step()
    assert runs == []
    assert "2026-12-12" in loop.done


def test_dry_run_does_not_count_as_tonights_run(tmp_path, monkeypatch):
    ns.record_run(str(tmp_path / "out"), "2026-12-12", 3, {"outcome": ns.FINISHED, "dry_run": True})
    clock = _Clock(utc("2026-12-12T23:00:00"))
    loop, runs, _ = _loop(tmp_path, monkeypatch, clock)
    loop.run()
    assert len(runs) == 1


def test_fetch_failure_without_cache_retries(tmp_path, monkeypatch):
    clock = _Clock(utc("2026-12-12T16:00:00"))
    client = _Client(error=requests.ConnectionError("down"))
    loop, runs, _ = _loop(tmp_path, monkeypatch, clock, client=client)
    assert loop.step() == nl.FETCH_RETRY_S
    client.error = None
    loop.run()
    assert len(runs) == 1


class _LoginClient(_Client):
    """Fails ``connect`` a given number of times; ``get_night_plan`` 401s until logged in."""

    def __init__(self, fail_logins=1):
        super().__init__()
        self.fail_logins = fail_logins
        self.logins = 0
        self.connected = False

    def connect(self):
        self.logins += 1
        if self.logins <= self.fail_logins:
            raise RuntimeError("backend down")
        self.connected = True

    def get_night_plan(self, date=None, strategy=None, explain=False):
        if not self.connected:
            raise requests.HTTPError("401 Unauthorized")
        return super().get_night_plan(date)


def test_login_is_retried_on_each_plan_fetch(tmp_path, monkeypatch):
    clock = _Clock(utc("2026-12-12T16:00:00"))
    client = _LoginClient(fail_logins=1)
    loop, runs, _ = _loop(tmp_path, monkeypatch, clock, client=client)
    assert loop.step() == nl.FETCH_RETRY_S
    assert client.logins == 1 and not client.connected
    assert loop.run() == 0
    assert len(runs) == 1
    assert client.logins >= 2 and client.connected


def test_once_exits_when_sunrise_arrives_during_nina_start_retries(tmp_path, monkeypatch):
    clock = _Clock(utc("2026-12-13T05:50:00"))
    settings = ns.RunSettings({"start_attempts": 3, "retry_minutes": 20})
    loop, runs, _ = _loop(tmp_path, monkeypatch, clock, run_result=(False, 1), settings=settings)
    assert loop.run() == 1
    assert len(runs) == 1
    assert _record(tmp_path)[-1]["outcome"] == ns.NOT_STARTED
    assert clock.now < utc("2026-12-13T15:00:00")


def test_once_started_after_an_earlier_process_gave_up_does_the_next_night(tmp_path, monkeypatch):
    # A fresh `run --once` in the morning is for the coming night, not last night's result.
    ns.record_run(str(tmp_path / "out"), "2026-12-12", 3, {"outcome": ns.NOT_STARTED})
    clock = _Clock(utc("2026-12-13T08:00:00"))
    loop, runs, _ = _loop(tmp_path, monkeypatch, clock)
    assert loop.run() == 0
    assert [r[0] for r in runs] == ["2026-12-13"]
    assert len(_record(tmp_path, "2026-12-12")) == 1  # no extra "missed" entry


def test_failed_relogin_keeps_the_earlier_token(monkeypatch):
    from api_client import APIClient

    client = APIClient({"base_url": "https://h.example/api/", "timeout": 5, "username": "u", "password": "p"})
    client._token = "old-jwt"
    monkeypatch.setattr(client, "get_version", lambda: (_ for _ in ()).throw(requests.ConnectionError("down")))
    with pytest.raises(requests.ConnectionError):
        client.connect()
    assert client._token == "old-jwt" and not client.connected


def test_keyboard_interrupt_stops_the_loop(tmp_path, monkeypatch):
    clock = _Clock(utc("2026-12-12T16:00:00"))

    def boom(*a, **k):
        raise KeyboardInterrupt

    loop, _, _ = _loop(tmp_path, monkeypatch, clock)
    loop.run_sequence = boom
    assert loop.run() == 130


# --------------------------------------------------------------------------- night_schedule


def test_night_window_and_settings():
    w = ns.night_window(_plan(), 45)
    assert w.sunset == utc("2026-12-12T15:00:00")
    assert w.start == utc("2026-12-12T15:45:00")
    assert ns.night_window({"night_start_utc": None}) is None
    assert ns.night_window({"night_start_utc": "2026-12-13T06:00:00Z", "night_end_utc": "2026-12-12T15:00:00Z"}) is None
    s = ns.RunSettings({"start_after_sunset": "x", "start_attempts": 0})
    assert (s.start_after_sunset, s.start_attempts, s.retry_minutes) == (0.0, 1, 5.0)


def test_record_appends_runs(tmp_path):
    ns.record_run(str(tmp_path), "2026-12-12", 3, {"outcome": ns.NOT_STARTED})
    ns.record_run(str(tmp_path), "2026-12-12", 3, {"outcome": ns.FINISHED})
    assert [r["outcome"] for r in ns.load_history(str(tmp_path), "2026-12-12", 3)] == ["not_started", "finished"]
    (tmp_path / "night-2026-12-13-scope3.json").write_text("{", encoding="utf-8")
    assert ns.load_history(str(tmp_path), "2026-12-13", 3) == []


# --------------------------------------------------------------------------- run_sequence records the outcome


class _FakeLauncher:
    result = None

    def __init__(self, *a, **k):
        pass

    def preflight(self, sequence):
        pass

    def run(self, sequence, on_event=None):
        return self.result

    def kill(self):
        pass


def _cm(tmp_path):
    return SimpleNamespace(
        get_scripts_config=lambda: {},
        get_api_config=lambda: {"scope_id": 3},
        get_run_config=lambda: {},
        loaded=True,
        raw={"api": {"scope_id": 3}},
    )


@pytest.mark.parametrize("finished, outcome, code", [(True, ns.FINISHED, 0), (False, ns.ENDED_EARLY, 2)])
def test_run_sequence_records_the_outcome(tmp_path, monkeypatch, finished, outcome, code):
    _FakeLauncher.result = NinaRunResult(pid=1, log_path=None, started=True, finished=finished, elapsed_s=60)
    monkeypatch.setattr(cmd_nina, "NinaLauncher", _FakeLauncher)
    monkeypatch.setattr(cmd_nina, "_scope_id_from_config", lambda cm: 3)
    hooks = []
    monkeypatch.setattr(cmd_nina, "run_hook", lambda name, scripts, env: hooks.append((name, dict(env))) or None)
    settings = SimpleNamespace(executable="x", profile_id="p", start_timeout=1, output_dir=str(tmp_path))
    window = ns.night_window(_plan())
    started, rc = cmd_nina.run_sequence(_cm(tmp_path), settings, tmp_path / "s.json", "2026-12-12", window=window)
    assert started and rc == code
    run = ns.load_history(str(tmp_path), "2026-12-12", 3)[0]
    assert run["outcome"] == outcome and run["exit_code"] == code
    assert run["sunrise"].startswith("2026-12-13T06:00")
    assert hooks[-1][0] == "after_sequence" and hooks[-1][1]["HEVELIUS_NIGHT_OUTCOME"] == outcome


def test_run_sequence_records_a_failed_start(tmp_path, monkeypatch):
    class Failing(_FakeLauncher):
        def preflight(self, sequence):
            raise cmd_nina.NinaError("NINA is already running")

    monkeypatch.setattr(cmd_nina, "NinaLauncher", Failing)
    monkeypatch.setattr(cmd_nina, "_scope_id_from_config", lambda cm: 3)
    settings = SimpleNamespace(executable="x", profile_id="p", start_timeout=1, output_dir=str(tmp_path))
    assert cmd_nina.run_sequence(_cm(tmp_path), settings, tmp_path / "s.json", "2026-12-12") == (False, 1)
    run = ns.load_history(str(tmp_path), "2026-12-12", 3)[0]
    assert run["outcome"] == ns.NOT_STARTED and "already running" in run["error"]


# --------------------------------------------------------------------------- skeleton: wait for darkness


def test_hakos_skeleton_waits_for_darkness():
    assert skeleton_warnings(load_skeleton(str(HAKOS))) == []


def test_skeleton_without_a_wait_for_darkness_is_flagged():
    root = load_skeleton(str(HAKOS))
    start = root["Items"]["$values"][0]
    start["Items"]["$values"] = [
        i for i in start["Items"]["$values"] if "WaitForSunAltitude" not in i["$type"]
    ]
    warnings = skeleton_warnings(copy.deepcopy(root))
    assert any("wait for darkness" in w for w in warnings)
