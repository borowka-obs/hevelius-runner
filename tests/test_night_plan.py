import io
import json
from datetime import date, datetime

import pytest
import requests
from types import SimpleNamespace

import night_plan
from api_client import APIClient
from cmd_night_plan import print_night_plan
from night_plan import (
    SOURCE_API,
    SOURCE_CACHE,
    cache_path,
    current_night_date,
    fetch_night_plan,
    load_plan,
    plan_projects,
    plan_tasks,
    prune_cache,
    save_plan,
)


def _plan(night_date="2026-12-12", items=None):
    return {
        "scope_id": 3,
        "scope_name": "Hevelius 1",
        "night_date": night_date,
        "timezone": "Europe/Warsaw",
        "night_start_utc": "2026-12-12T14:30:00Z",
        "night_end_utc": "2026-12-13T06:40:00Z",
        "moon_illumination_pct": 42.0,
        "generated_at": "2026-12-12T13:00:00Z",
        "strategy": "priority",
        "items": items
        if items is not None
        else [
            {
                "kind": "task",
                "task": {"task_id": 501, "object": "M31", "ra": 0.712, "decl": 41.27, "filter": "L", "exposure": 300},
                "visibility": {"altitude_deg": 62.3, "moon_separation_deg": 88.0},
            },
            {
                "kind": "project",
                "project": {"project_id": 7, "name": "Horsehead", "ra": 5.68, "decl": -2.46, "subframes_remaining": 12},
                "visibility": {"altitude_deg": 35.1, "moon_separation_deg": 40.2},
            },
        ],
    }


class _Response:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def _client(scope_id=3):
    c = APIClient({"base_url": "https://h.example/api/", "timeout": 5, "username": "u", "password": "p", "scope_id": scope_id})
    return c


def test_get_night_plan_sends_params_and_returns_whole_response(monkeypatch):
    c = _client()
    seen = {}

    def fake_get(url, params=None, timeout=None, headers=None):
        seen["url"] = url
        seen["params"] = params
        return _Response(_plan())

    monkeypatch.setattr(c.session, "get", fake_get)
    plan = c.get_night_plan(date="2026-12-12", strategy="setting_first", explain=True)
    assert seen["url"] == "https://h.example/api/night-plan"
    assert seen["params"] == {"scope_id": 3, "date": "2026-12-12", "strategy": "setting_first", "explain": "true"}
    assert plan["night_date"] == "2026-12-12"
    assert len(plan["items"]) == 2


def test_get_night_plan_omits_optional_params(monkeypatch):
    c = _client()
    seen = {}
    monkeypatch.setattr(
        c.session, "get", lambda url, params=None, **kw: seen.update(params=params) or _Response(_plan())
    )
    c.get_night_plan()
    assert seen["params"] == {"scope_id": 3}


def test_get_night_plan_rejects_old_tasks_shape(monkeypatch):
    c = _client()
    monkeypatch.setattr(c.session, "get", lambda *a, **kw: _Response({"tasks": []}))
    with pytest.raises(ValueError, match="old"):
        c.get_night_plan()


def test_get_night_plan_requires_scope():
    c = _client(scope_id=None)
    with pytest.raises(ValueError, match="scope_id"):
        c.get_night_plan()


def test_current_night_date_uses_minus_12h_rule():
    assert current_night_date(datetime(2026, 12, 13, 1, 30)) == "2026-12-12"
    assert current_night_date(datetime(2026, 12, 12, 23, 0)) == "2026-12-12"
    assert current_night_date(datetime(2026, 12, 12, 11, 59)) == "2026-12-11"
    assert current_night_date(datetime(2026, 12, 12, 12, 0)) == "2026-12-12"


def test_save_and_load_roundtrip(tmp_path):
    path = save_plan(str(tmp_path), 3, _plan())
    assert path == cache_path(str(tmp_path), 3, "2026-12-12")
    assert not path.with_suffix(".json.tmp").exists()
    assert load_plan(str(tmp_path), 3, "2026-12-12") == _plan()
    assert load_plan(str(tmp_path), 3, "2026-12-13") is None
    assert load_plan(str(tmp_path), 4, "2026-12-12") is None


def test_load_ignores_corrupt_file(tmp_path):
    p = cache_path(str(tmp_path), 3, "2026-12-12")
    p.parent.mkdir(parents=True)
    p.write_text("{not json", encoding="utf-8")
    assert load_plan(str(tmp_path), 3, "2026-12-12") is None
    p.write_text(json.dumps({"tasks": []}), encoding="utf-8")
    assert load_plan(str(tmp_path), 3, "2026-12-12") is None


def test_save_skips_plan_without_night_date(tmp_path):
    plan = _plan()
    del plan["night_date"]
    assert save_plan(str(tmp_path), 3, plan) is None


def test_prune_cache_removes_only_old_nights(tmp_path):
    for d in ("2026-11-01", "2026-11-28", "2026-12-12"):
        save_plan(str(tmp_path), 3, _plan(night_date=d))
    (tmp_path / "scope-3" / "notes.txt").write_text("keep me")
    removed = prune_cache(str(tmp_path), 3, keep_days=14, today=date(2026, 12, 12))
    assert removed == 1
    names = sorted(e.name for e in (tmp_path / "scope-3").iterdir())
    assert names == ["2026-11-28.json", "2026-12-12.json", "notes.txt"]


class _FakeClient:
    def __init__(self, plan=None, error=None):
        self.plan = plan
        self.error = error
        self.calls = []

    def get_night_plan(self, date=None, strategy=None, explain=False):
        self.calls.append((date, strategy, explain))
        if self.error:
            raise self.error
        return self.plan


def test_fetch_online_caches_the_plan(tmp_path):
    client = _FakeClient(plan=_plan())
    plan, source = fetch_night_plan(client, 3, cache_dir=str(tmp_path), night_date="2026-12-12", strategy="priority")
    assert source == SOURCE_API
    assert client.calls == [("2026-12-12", "priority", False)]
    assert load_plan(str(tmp_path), 3, "2026-12-12") == plan


def test_fetch_caches_under_backend_night_date_when_no_date_given(tmp_path, monkeypatch):
    monkeypatch.setattr(night_plan, "current_night_date", lambda now=None: "2026-12-12")
    client = _FakeClient(plan=_plan(night_date="2026-12-11"))
    fetch_night_plan(client, 3, cache_dir=str(tmp_path))
    assert client.calls == [(None, None, False)]
    # Canonical backend date plus local lookup alias so fallback can find it.
    assert cache_path(str(tmp_path), 3, "2026-12-11").exists()
    assert cache_path(str(tmp_path), 3, "2026-12-12").exists()
    assert load_plan(str(tmp_path), 3, "2026-12-12")["night_date"] == "2026-12-11"


def test_fetch_falls_back_via_lookup_alias_when_backend_date_differed(tmp_path, monkeypatch):
    monkeypatch.setattr(night_plan, "current_night_date", lambda now=None: "2026-12-12")
    client = _FakeClient(plan=_plan(night_date="2026-12-11"))
    fetch_night_plan(client, 3, cache_dir=str(tmp_path))
    client.error = requests.ConnectionError("down")
    client.plan = None
    plan, source = fetch_night_plan(client, 3, cache_dir=str(tmp_path))
    assert source == SOURCE_CACHE
    assert plan["night_date"] == "2026-12-11"


def test_fetch_falls_back_to_cache_on_network_error(tmp_path):
    save_plan(str(tmp_path), 3, _plan())
    client = _FakeClient(error=requests.ConnectionError("down"))
    plan, source = fetch_night_plan(client, 3, cache_dir=str(tmp_path), night_date="2026-12-12")
    assert source == SOURCE_CACHE
    assert plan == _plan()


def test_fetch_without_date_falls_back_to_tonight_by_local_clock(tmp_path, monkeypatch):
    save_plan(str(tmp_path), 3, _plan(night_date="2026-12-12"))
    monkeypatch.setattr(night_plan, "current_night_date", lambda now=None: "2026-12-12")
    client = _FakeClient(error=requests.Timeout("slow"))
    _, source = fetch_night_plan(client, 3, cache_dir=str(tmp_path))
    assert source == SOURCE_CACHE


def test_fetch_reraises_when_nothing_cached(tmp_path):
    client = _FakeClient(error=requests.ConnectionError("down"))
    with pytest.raises(requests.ConnectionError):
        fetch_night_plan(client, 3, cache_dir=str(tmp_path), night_date="2026-12-12")


def test_fetch_offline_does_not_call_api(tmp_path):
    save_plan(str(tmp_path), 3, _plan())
    client = _FakeClient(plan=_plan(night_date="2099-01-01"))
    plan, source = fetch_night_plan(client, 3, cache_dir=str(tmp_path), night_date="2026-12-12", offline=True)
    assert source == SOURCE_CACHE
    assert client.calls == []
    assert plan["night_date"] == "2026-12-12"


def test_fetch_offline_without_cache_raises_lookup_error(tmp_path):
    with pytest.raises(LookupError, match="2026-12-12"):
        fetch_night_plan(None, 3, cache_dir=str(tmp_path), night_date="2026-12-12", offline=True)


def test_fetch_still_returns_plan_if_cache_write_fails(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    client = _FakeClient(plan=_plan())
    plan, source = fetch_night_plan(client, 3, cache_dir=str(blocker), night_date="2026-12-12")
    assert source == SOURCE_API
    assert plan == _plan()


def test_plan_tasks_and_projects_keep_order():
    plan = _plan()
    assert [t["task_id"] for t in plan_tasks(plan)] == [501]
    assert [p["project_id"] for p in plan_projects(plan)] == [7]
    assert plan_tasks({"items": []}) == []


def test_print_night_plan_renders_items_and_excluded(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    plan = _plan()
    plan["excluded"] = [{"kind": "task", "task_id": 512, "name": "M42", "reason": "moon_too_close"}]
    out = io.StringIO()
    print_night_plan(plan, SOURCE_CACHE, out=out)
    text = out.getvalue()
    assert "Hevelius 1" in text and "night of 2026-12-12" in text
    assert "from local cache" in text
    assert "T501" in text and "M31" in text and "300s" in text
    assert "P7" in text and "Horsehead" in text and "12 subframe(s) left" in text
    assert "2 item(s): 1 task(s), 1 project(s)" in text
    assert "T512" in text and "moon_too_close" in text


def test_print_night_plan_empty(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    out = io.StringIO()
    print_night_plan(_plan(items=[]), SOURCE_API, out=out)
    assert "Nothing observable tonight." in out.getvalue()


def test_cli_parses_night_plan(runner_mod):
    args = runner_mod.build_parser().parse_args(
        ["night-plan", "--date", "2026-12-12", "--strategy", "setting_first", "--explain", "--offline"]
    )
    assert args.command == "night-plan"
    assert args.date == "2026-12-12"
    assert args.strategy == "setting_first"
    assert args.explain and args.offline


def _run_app(runner_mod, monkeypatch, tmp_path, client, started=True, generate=None, targets=("t",)):
    import logging

    app = object.__new__(runner_mod.ObservatoryAutomation)
    app.logger = logging.getLogger("test")
    app.scope_id = 3
    app.night_plan_cache_dir = str(tmp_path)
    app.planned_night = None
    app.api_client = client
    app.config = SimpleNamespace()
    app.nina_settings = SimpleNamespace()
    generated = []
    runs = []

    def fake_generate(settings, plan, output=None, out=None):
        generated.append(plan)
        return "seq.json", list(targets)

    monkeypatch.setattr(runner_mod, "generate", generate or fake_generate)
    monkeypatch.setattr(
        runner_mod,
        "run_sequence",
        lambda cm, settings, path, night, client=None, dry_run=False: runs.append((path, night)) or (started, 0),
    )
    return app, generated, runs


def test_run_loop_fetches_once_per_night_and_runs_nina(runner_mod, monkeypatch, tmp_path):
    app, generated, runs = _run_app(runner_mod, monkeypatch, tmp_path, _FakeClient(plan=_plan()))
    app.process_night_plan("2026-12-12")
    app.process_night_plan("2026-12-12")
    assert len(app.api_client.calls) == 1
    assert app.planned_night == "2026-12-12"
    assert [i["kind"] for i in generated[0]["items"]] == ["task", "project"]
    assert runs == [("seq.json", "2026-12-12")]


def test_run_loop_retries_when_nina_does_not_start(runner_mod, monkeypatch, tmp_path):
    app, _, runs = _run_app(runner_mod, monkeypatch, tmp_path, _FakeClient(plan=_plan()), started=False)
    app.process_night_plan("2026-12-12")
    assert app.planned_night is None
    monkeypatch.setattr(runner_mod, "run_sequence", lambda *a, **k: (True, 2))
    app.process_night_plan("2026-12-12")
    # NINA started (even if it quit early): not relaunched the same night.
    assert app.planned_night == "2026-12-12"
    assert len(app.api_client.calls) == 2


def test_run_loop_propagates_keyboard_interrupt(runner_mod, monkeypatch, tmp_path):
    def boom(*a, **k):
        raise KeyboardInterrupt

    app, _, _ = _run_app(runner_mod, monkeypatch, tmp_path, _FakeClient(plan=_plan()))
    monkeypatch.setattr(runner_mod, "run_sequence", boom)
    with pytest.raises(KeyboardInterrupt):
        app.process_night_plan("2026-12-12")
    # Must not mark the night done as a failed start (would relaunch ~60s later).
    assert app.planned_night is None


def test_run_loop_retries_when_generate_raises(runner_mod, monkeypatch, tmp_path):
    def boom(*a, **k):
        raise RuntimeError("seq write failed")

    app, _, runs = _run_app(runner_mod, monkeypatch, tmp_path, _FakeClient(plan=_plan()), generate=boom)
    app.process_night_plan("2026-12-12")
    assert app.planned_night is None
    assert runs == []
    assert len(app.api_client.calls) == 1


def test_run_loop_marks_planned_when_no_targets(runner_mod, monkeypatch, tmp_path):
    app, _, runs = _run_app(runner_mod, monkeypatch, tmp_path, _FakeClient(plan=_plan()), targets=())
    app.process_night_plan("2026-12-12")
    assert app.planned_night == "2026-12-12"
    assert runs == []


def test_run_loop_does_not_mark_planned_when_fetch_fails(runner_mod, monkeypatch, tmp_path):
    app, _, _ = _run_app(
        runner_mod, monkeypatch, tmp_path, _FakeClient(error=requests.ConnectionError("down"))
    )
    app.process_night_plan("2026-12-12")
    assert app.planned_night is None


def test_run_loop_marks_planned_when_plan_empty(runner_mod, monkeypatch, tmp_path):
    app, generated, _ = _run_app(runner_mod, monkeypatch, tmp_path, _FakeClient(plan=_plan(items=[])))
    app.process_night_plan("2026-12-12")
    app.process_night_plan("2026-12-12")
    assert app.planned_night == "2026-12-12"
    assert generated == []
    assert len(app.api_client.calls) == 1


def test_observatory_automation_init_requires_scope_id(runner_mod, monkeypatch):
    monkeypatch.setattr(runner_mod, "setup_logging", lambda: None)
    monkeypatch.setattr(runner_mod, "APIClient", lambda cfg: object())
    cm = SimpleNamespace(
        get_api_config=lambda: {
            "base_url": "https://h.example/api/",
            "timeout": 5,
            "username": "u",
            "password": "p",
        },
        get_paths_config=lambda: {},
        get_scripts_config=lambda: {},
        get_nina_config=lambda: {},
    )
    with pytest.raises(ValueError, match="scope_id"):
        runner_mod.ObservatoryAutomation(cm)
