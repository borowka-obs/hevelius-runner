import io
import subprocess
import sys

import pytest

import night_run as nr
from nina_controller import parse_log_line
from nina_profile import file_pattern_problems, read_profile
from test_nina_controller import LOG


class _Client:
    def __init__(self, subframes=None, task_ok=True):
        self.tasks = []
        self.patches = []
        self.subframes = subframes if subframes is not None else [
            {"id": 7, "filter": {"short_name": "Ha"}, "exposure_time": 300.0, "count": 3, "goal_count": 10},
        ]
        self.task_ok = task_ok

    def task_update(self, payload):
        self.tasks.append(payload)
        return {"status": self.task_ok, "msg": "nope"}

    def get_project(self, project_id):
        return {"project_id": project_id, "subframes": self.subframes}

    def update_subframe(self, project_id, subframe_id, payload):
        self.patches.append((project_id, subframe_id, payload))
        return {"status": True}


def _frames(path):
    if "P42" in path:
        return nr.Frame(path, "Ha", 300.0, "LIGHT")
    return nr.Frame(path, "R", 60.0, "LIGHT")


def _replay(reporter, lines=LOG):
    for line in lines:
        ev = parse_log_line(line)
        if ev:
            reporter.on_event(ev)
    return reporter.finish()


def test_reporter_reports_tasks_and_projects_with_late_frames(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    client = _Client()
    out = io.StringIO()
    rep = nr.ProgressReporter(client=client, out=out, frame_reader=_frames)
    assert _replay(rep) == 0
    # T512's frame is logged after its target finished: reported at the next target end
    assert client.tasks == [{"task_id": 512, "imagename": r"C:\img\HEV-T512\LIGHT_0000.fits", "state": 6}]
    # P42: one frame before its end, one after (at finish) -> two increments
    assert client.patches == [(42, 7, {"count": 4}), (42, 7, {"count": 5})]
    text = out.getvalue()
    assert "HEV-T513 skipped" in text
    assert "HEV-T512 finished, 2 step(s) failed" in text


def test_reporter_task_reported_once():
    client = _Client()
    rep = nr.ProgressReporter(client=client, out=io.StringIO(), frame_reader=_frames)
    rep.on_event(parse_log_line(LOG[2]))  # T512 starts
    for i in range(3):
        rep.on_event(nr.NinaEvent("image_saved", path=rf"C:\img\HEV-T512\f{i}.fits"))
        rep.flush(include_current=True)
    assert len(client.tasks) == 1


def test_reporter_counts_failures(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    client = _Client(subframes=[], task_ok=False)
    out = io.StringIO()
    rep = nr.ProgressReporter(client=client, out=out, frame_reader=_frames)
    assert _replay(rep) == 3  # task refused, two batches without a subframe
    assert "no subframe for Ha 300s" in out.getvalue()


def test_reporter_dry_run_and_non_light_frames(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    out = io.StringIO()
    rep = nr.ProgressReporter(client=None, out=out, frame_reader=lambda p: nr.Frame(p, "L", 1.0, "DARK"))
    rep.on_event(nr.NinaEvent("image_saved", path=r"C:\img\HEV-T1\a.fits"))
    rep.on_event(nr.NinaEvent("image_saved", path=r"C:\img\other\a.fits"))
    assert rep.finish() == 0
    text = out.getvalue()
    assert "DARK, not reported" in text and "not a Hevelius target" in text
    rep = nr.ProgressReporter(client=None, out=out, frame_reader=_frames)
    _replay(rep)
    assert "[dry run] task 512" in out.getvalue()
    assert "[dry run] project 42: +1 frame(s) Ha 300.0s" in out.getvalue()


def test_frame_target_falls_back_to_running_target():
    assert nr.frame_target(r"C:\img\HEV-P42\x.fits") == ("project", 42)
    assert nr.frame_target(r"C:\img\M31\x.fits", "HEV-T5") == ("task", 5)
    assert nr.frame_target(r"C:\img\M31\x.fits", "") is None


def test_hook_command():
    assert nr.hook_command("a.py") == [sys.executable, "a.py"]
    assert nr.hook_command("a.ps1")[:2] == ["powershell", "-NoProfile"]
    assert nr.hook_command("a.bat") == ["cmd", "/c", "a.bat"]
    assert nr.hook_command("a.exe") == ["a.exe"]


def test_run_hook(tmp_path):
    script = tmp_path / "hook.py"
    script.write_text("x")
    seen = {}

    def fake_run(cmd, env=None, **kw):
        seen["cmd"], seen["env"] = cmd, env
        return subprocess.CompletedProcess(cmd, 3, stdout="hello\n", stderr="")

    assert nr.run_hook("before_sequence", {}, run=fake_run) is None
    assert nr.run_hook("before_sequence", {"before_sequence": str(tmp_path / "nope.py")}, run=fake_run) == 1
    rc = nr.run_hook("before_sequence", {"before_sequence": str(script)}, {"HEVELIUS_NIGHT_DATE": "2026-12-12"}, run=fake_run)
    assert rc == 3
    assert seen["env"]["HEVELIUS_HOOK"] == "before_sequence"
    assert seen["env"]["HEVELIUS_NIGHT_DATE"] == "2026-12-12"

    def slow(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)

    assert nr.run_hook("after_sequence", {"after_sequence": str(script)}, run=slow) == 1


def test_run_hook_really_runs_python(tmp_path):
    script = tmp_path / "hook.py"
    script.write_text("import os, sys\nsys.exit(0 if os.environ['HEVELIUS_HOOK'] == 'after_sequence' else 5)\n")
    assert nr.run_hook("after_sequence", {"after_sequence": str(script)}) == 0


PROFILE = """<?xml version="1.0" encoding="utf-8"?>
<Profile xmlns:i="http://www.w3.org/2001/XMLSchema-instance" xmlns="http://schemas.datacontract.org/2004/07/NINA.Profile">
<FilterWheelSettings i:type="FilterWheelSettings"><FilterWheelFilters xmlns:a="http://schemas.datacontract.org/2004/07/NINA.Core.Model.Equipment">
<a:FilterInfo><a:_name>L</a:_name><a:_position>0</a:_position></a:FilterInfo>
<a:FilterInfo><a:_name>Ha</a:_name><a:_position>4</a:_position></a:FilterInfo>
</FilterWheelFilters><Id>No_Device</Id></FilterWheelSettings>
<Id>abc</Id>
<ImageFileSettings i:type="ImageFileSettings"><FilePath>y:\\astro</FilePath><FilePattern>$$TARGETNAME$$\\$$DATETIME$$_$$FRAMENR$$</FilePattern></ImageFileSettings>
<Name>Hakos</Name><PlanetariumSettings/>
</Profile>
"""


def test_read_profile(tmp_path):
    p = tmp_path / "abc.profile"
    p.write_text(PROFILE, encoding="utf-8")
    prof = read_profile(p)
    assert (prof.id, prof.name) == ("abc", "Hakos")
    assert prof.filters == {"L": 0, "Ha": 4}
    assert prof.file_pattern == r"$$TARGETNAME$$\$$DATETIME$$_$$FRAMENR$$"
    assert prof.image_path == r"y:\astro"


def test_file_pattern_problems():
    hakos = r"$$TARGETNAME$$\$$FILTER$$\$$DATETIME$$_$$TARGETNAME$$_$$FILTER$$_$$EXPOSURETIME$$s_$$IMAGETYPE$$_$$FRAMENR$$"
    assert file_pattern_problems(hakos) == []
    assert file_pattern_problems(r"$$DATEMINUS12$$\$$TARGETNAME$$_$$TIME$$_$$FRAMENR$$") == []
    problems = file_pattern_problems(r"$$IMAGETYPE$$_$$FRAMENR$$")
    assert len(problems) == 2
