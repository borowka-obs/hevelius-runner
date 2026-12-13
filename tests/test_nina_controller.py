import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import nina_controller as nc

ROOT = Path(__file__).resolve().parents[1]
HAKOS = ROOT / "templates" / "nina-hevelius" / "hakos-skeleton.json"

# Lines as written by NINA 3.2.0.9001 (shortened after the target name).
DSO = "Category: * Instruction Set *, Container: NINA.Sequencer.Container.DeepSkyObjectContainer, Strategy: SequentialStrategy"
LOG = [
    "2026-12-13T12:47:55.1000|INFO|App.xaml.cs|OnStartup|170|Launched with command line arguments: -p x -s seq.json -r -x",
    "2026-12-13T12:47:57.4770|INFO|Sequence2VM.cs|TryLoadSequenceFile|420|Starting sequence from command line options",
    f"2026-12-13T12:48:05.4782|INFO|SequenceItem.cs|Run|208|Starting {DSO}, Items[CREATED]: 5, Conditions: Condition: "
    "AboveHorizonCondition, Condition: LoopCondition, Iterations: 0/1, , Target: HEV-T512 RA: 00:42:44; Dec: 41° 16' 08\"; Epoch: J2000 0",
    "2026-12-13T12:48:05.9000|ERROR|SequenceItem.cs|Run|270|Instruction Slew and center failed after 1 attempt. "
    "Error behavior is set to ContinueOnError. Continuing.",
    f"2026-12-13T12:48:07.5490|INFO|SequenceItem.cs|Run|254|Finishing {DSO}, Items[SKIPPED]: 2, Items[FAILED]: 2, "
    "Items[FINISHED]: 1, Conditions: Condition: LoopCondition, Iterations: 1/1, , Target: HEV-T512 RA: 00:42:44; Dec: 41° 16' 08\"",
    f"2026-12-13T12:48:07.5493|INFO|SequenceItem.cs|Run|208|Starting {DSO}, Items[CREATED]: 5, , Target: HEV-T513 RA: 06:00:00; Dec: -80° 00' 00\"",
    f"2026-12-13T12:48:07.5501|INFO|SequenceItem.cs|Run|254|Finishing {DSO}, Items[SKIPPED]: 5, , Target: HEV-T513 RA: 06:00:00; Dec: -80° 00' 00\"",
    f"2026-12-13T12:48:07.5502|INFO|SequenceItem.cs|Run|208|Starting {DSO}, Items[CREATED]: 7, , Target: omega centauri HEV-P42 RA: 02:31:48; Dec: 89° 15' 36\"",
    r"2026-12-13T12:48:07.8917|INFO|BaseImageData.cs|SaveToDisk|346|Saved image to C:\img\HEV-T512\LIGHT_0000.fits",
    r"2026-12-13T12:48:08.8696|INFO|BaseImageData.cs|SaveToDisk|346|Saved image to C:\img\HEV-P42\LIGHT_0000.fits",
    f"2026-12-13T12:48:14.6219|INFO|SequenceItem.cs|Run|254|Finishing {DSO}, Items[FAILED]: 2, , Target: omega centauri HEV-P42 RA: 02:31:48; Dec: 89° 15' 36\"",
    r"2026-12-13T12:48:15.0000|INFO|BaseImageData.cs|SaveToDisk|346|Saved image to C:\img\HEV-P42\LIGHT_0001.fits",
    "2026-12-13T12:49:15.8358|INFO|Sequence2VM.cs|StartSequence|548|Advanced Sequence finished",
    "2026-12-13T12:49:15.8359|INFO|Sequence2VM.cs|StartSequence|554|Quitting application after sequence is finished",
    "   at NINA.Something.Stacktrace()",
]


def _events(lines=LOG):
    return [e for e in (nc.parse_log_line(line) for line in lines) if e is not None]


def test_parse_log_lines():
    evs = _events()
    assert [e.kind for e in evs] == [
        "sequence_started", "target_started", "error", "target_finished", "target_started", "target_finished",
        "target_started", "image_saved", "image_saved", "target_finished", "image_saved", "sequence_finished",
    ]
    finished = [e for e in evs if e.kind == "target_finished"]
    assert [(e.target, e.status) for e in finished] == [
        ("HEV-T512", "finished"), ("HEV-T513", "skipped"), ("omega centauri HEV-P42", "failed")]
    assert finished[0].items == {"SKIPPED": 2, "FAILED": 2, "FINISHED": 1}
    assert evs[7].path == r"C:\img\HEV-T512\LIGHT_0000.fits"
    assert evs[2].message.startswith("Instruction Slew and center failed")


def test_log_follower_reads_only_complete_lines(tmp_path):
    p = tmp_path / "nina.log"
    p.write_text("a\nb", encoding="utf-8")
    f = nc.LogFollower(p)
    assert f.read_lines() == ["a"]
    with open(p, "a", encoding="utf-8") as fh:
        fh.write("c\nd\n")
    assert f.read_lines() == ["bc", "d"]
    assert f.read_lines() == []


def test_find_log_for_pid(tmp_path):
    (tmp_path / "20261213-124754-3.2.0.9001.11068-202612.log").write_text("x")
    (tmp_path / "20261213-124754-3.2.0.9001.110680-202612.log").write_text("x")
    assert nc.find_log_for_pid(11068, tmp_path).name.startswith("20261213-124754-3.2.0.9001.11068-")
    assert nc.find_log_for_pid(999, tmp_path) is None


def test_check_sequence_file(tmp_path):
    with pytest.raises(nc.NinaError, match="not found"):
        nc.check_sequence_file(tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    with pytest.raises(nc.NinaError, match="not valid JSON"):
        nc.check_sequence_file(bad)
    one = tmp_path / "one.json"
    one.write_text(json.dumps({"$type": "NINA.Sequencer.Container.DeepSkyObjectContainer, NINA.Sequencer"}))
    with pytest.raises(nc.NinaError, match="not a full NINA sequence"):
        nc.check_sequence_file(one)
    nc.check_sequence_file(HAKOS)


class _FakeProcess:
    def __init__(self, pid, log_path, lines, exit_after_polls=3, start=True):
        self.pid = pid
        self.log_path = log_path
        self.lines = list(lines)
        self.polls = 0
        self.exit_after = exit_after_polls
        self.returncode = None

    def poll(self):
        self.polls += 1
        # NINA writes its log while running
        if self.lines:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(self.lines.pop(0) + "\n")
        if self.polls >= self.exit_after and not self.lines:
            self.returncode = 0
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = 0
        return 0


def _launcher(tmp_path, process_factory, running=()):
    exe = tmp_path / "NINA.exe"
    exe.write_text("")
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "pid-1.profile").write_text("<Profile/>")
    logs = tmp_path / "logs"
    logs.mkdir()
    calls = []

    def popen(cmd):
        calls.append(cmd)
        return process_factory(logs)

    launcher = nc.NinaLauncher(
        str(exe), "pid-1", start_timeout=5, log_directory=logs, profiles_directory=profiles,
        poll_interval=0, popen=popen, running=lambda: list(running),
    )
    return launcher, calls


def test_launcher_runs_and_reports_events(tmp_path):
    def factory(logs):
        return _FakeProcess(4242, logs / "20261213-124754-3.2.0.9001.4242-202612.log", LOG)

    launcher, calls = _launcher(tmp_path, factory)
    seen = []
    res = launcher.run(HAKOS, on_event=seen.append)
    assert calls[0][1:] == ["-p", "pid-1", "-s", str(HAKOS.resolve()), "-r", "-x"]
    assert res.started and res.finished and res.pid == 4242
    assert [e.kind for e in seen].count("image_saved") == 3


def test_launcher_refuses_when_nina_is_running(tmp_path):
    launcher, calls = _launcher(tmp_path, lambda logs: None, running=[SimpleNamespace(pid=77)])
    with pytest.raises(nc.NinaAlreadyRunning, match="pid 77"):
        launcher.run(HAKOS)
    assert calls == []


def test_launcher_preflight_errors(tmp_path):
    launcher, calls = _launcher(tmp_path, lambda logs: None)
    with pytest.raises(nc.NinaError, match="Sequence file not found"):
        launcher.run(tmp_path / "missing.json")
    launcher.profile_id = "other"
    with pytest.raises(nc.NinaError, match="profile other not found"):
        launcher.run(HAKOS)
    launcher.profile_id = ""
    with pytest.raises(nc.NinaError, match="profile_id is not set"):
        launcher.run(HAKOS)
    assert calls == []


def test_launcher_kills_nina_that_does_not_start(tmp_path, monkeypatch):
    lines = ["2026-12-13T12:00:00.0000|INFO|Sequence2VM.cs|TryLoadSequenceFile|400|Auto load sequence file not found"]
    proc = {}

    def factory(logs):
        proc["p"] = _FakeProcess(5, logs / "x-3.2.0.9001.5-202612.log", lines, exit_after_polls=10**9)
        return proc["p"]

    launcher, _ = _launcher(tmp_path, factory)
    launcher.start_timeout = 0
    killed = []
    monkeypatch.setattr(launcher, "kill", lambda: killed.append(True))
    with pytest.raises(nc.NinaError, match="did not start the sequence.*Auto load sequence file not found"):
        launcher.run(HAKOS)
    assert killed


def test_launcher_nina_exits_without_starting(tmp_path):
    def factory(logs):
        return _FakeProcess(6, logs / "x-3.2.0.9001.6-202612.log", [], exit_after_polls=1)

    launcher, _ = _launcher(tmp_path, factory)
    with pytest.raises(nc.NinaError, match="exited without starting"):
        launcher.run(HAKOS)


def test_launcher_keep_open_leaves_nina_running(tmp_path):
    proc = {}

    def factory(logs):
        proc["p"] = _FakeProcess(4243, logs / "x-3.2.0.9001.4243-202612.log", LOG, exit_after_polls=10**9)
        return proc["p"]

    launcher, calls = _launcher(tmp_path, factory)
    launcher.keep_open = True
    launcher.finish_grace = 0
    res = launcher.run(HAKOS)
    assert "-x" not in calls[0] and calls[0][-1] == "-r"
    assert res.finished and res.left_open
    assert proc["p"].returncode is None  # not killed
