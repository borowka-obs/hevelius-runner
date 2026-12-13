import copy
import json
from pathlib import Path

import pytest

import nina_sequence as ns

ROOT = Path(__file__).resolve().parents[1]
HAKOS = ROOT / "templates" / "nina-hevelius" / "hakos-skeleton.json"
REFERENCE = ROOT / "templates" / "nina-hevelius" / "target-reference.after-run.json"


def _plan():
    return {
        "night_date": "2026-12-12",
        "scope_id": 3,
        "items": [
            {
                "kind": "task",
                "task": {"task_id": 512, "object": "M31", "ra": 0.7123, "decl": 41.269, "filter": "R",
                         "exposure": 60, "binning": 2},
            },
            {
                "kind": "project",
                "project": {
                    "project_id": 42, "name": "Horsehead", "ra": 5.68, "decl": -2.46, "rotation": 90,
                    "subframes": [
                        {"id": 7, "filter": {"short_name": "Ha"}, "exposure_time": 300, "count": 3, "goal_count": 10},
                        {"id": 8, "filter": {"short_name": "OIII"}, "exposure_time": 300, "count": 0, "goal_count": None},
                        {"id": 9, "filter": {"short_name": "L"}, "exposure_time": 60, "count": 20, "goal_count": 20},
                        {"id": 10, "filter": {"short_name": "SII"}, "exposure_time": 300, "count": 0,
                         "goal_count": 5, "active": False},
                    ],
                },
            },
        ],
    }


def _targets_area(seq):
    return ns.target_area(seq)["Items"]["$values"]


def _types(container, key="Items"):
    return [ns.type_name(i).split(".")[-1] for i in container[key]["$values"]]


def _walk(o):
    return list(ns._walk(o))


def test_target_names_round_trip():
    assert ns.target_name("task", 512) == "HEV-T512"
    assert ns.target_name("project", 42) == "HEV-P42"
    assert ns.parse_target_name("HEV-T512") == ("task", 512)
    assert ns.parse_target_name(r"y:\astro\HEV-P42\Ha\2026-12-13_HEV-P42_Ha_300.00s_LIGHT_0001.fits") == ("project", 42)
    assert ns.parse_target_name("M31") is None
    assert ns.parse_target_name("omega centauri HEV-P2") == ("project", 2)
    assert ns.parse_target_name(r"y:\astro\omega centauri HEV-P2\R\x.fits") == ("project", 2)
    # Object name already contains a HEV id: the appended (last) id wins
    assert ns.parse_target_name("Survey HEV-P1 field HEV-P42") == ("project", 42)
    assert ns.parse_target_name(r"y:\astro\Survey HEV-P1 field HEV-P42\Ha\x.fits") == ("project", 42)


def test_target_name_with_object_name():
    assert ns.target_name("project", 2, "omega centauri") == "omega centauri HEV-P2"
    assert ns.target_name("task", 5, "  M 31  ") == "M 31 HEV-T5"
    assert ns.target_name("task", 5, "") == "HEV-T5"
    # an id-like token in the name is dropped, so the appended id is the only one
    assert ns.target_name("project", 42, "Survey HEV-P1 field") == "Survey field HEV-P42"
    # ASCII only, no path or file pattern characters
    assert ns.target_name("project", 3, "Ω Cen: core/halo $$x") == "Cen- core-halo -x HEV-P3"
    assert ns.target_name("project", 4, "Mgławica Kraba") == "Mglawica Kraba HEV-P4"
    assert len(ns.target_name("project", 1, "x" * 200)) == ns.MAX_NAME_LEN + len(" HEV-P1")
    assert ns.parse_target_name(None) is None


def test_targets_from_plan_tasks_and_projects():
    targets, skipped = ns.targets_from_plan(_plan(), open_ended_frames=4)
    assert skipped == []
    t, p = targets
    assert (t.target_name, t.label) == ("M31 HEV-T512", "M31 (task 512)")
    assert [(e.filter, e.exposure, e.count, e.binning) for e in t.exposures] == [("R", 60.0, 1, 2)]
    assert (p.target_name, p.position_angle) == ("Horsehead HEV-P42", 90.0)
    # done (L) and inactive (SII) subframes are left out; open-ended OIII gets open_ended_frames
    assert [(e.filter, e.count, e.subframe_id) for e in p.exposures] == [("Ha", 7, 7), ("OIII", 4, 8)]


def test_targets_from_plan_filters_and_bad_items():
    plan = _plan()
    plan["items"].append({"kind": "task", "task": {"task_id": 9, "object": "X", "ra": None, "decl": 1}})
    targets, skipped = ns.targets_from_plan(plan, allowed_filters=["L", "Ha"])
    assert [t.target_name for t in targets] == ["Horsehead HEV-P42"]
    assert [e.filter for e in targets[0].exposures] == ["Ha"]
    reasons = dict(skipped)
    assert "not on this telescope" in reasons["M31 (task 512)"]
    assert "coordinates" in reasons["X (task 9)"]


def test_coordinate_fields():
    c = ns.coordinate_fields(0.7123, 41.269)
    assert (c["RAHours"], c["RAMinutes"], c["RASeconds"]) == (0, 42, 44.28)
    assert (c["NegativeDec"], c["DecDegrees"], c["DecMinutes"], c["DecSeconds"]) == (False, 41, 16, 8.4)
    c = ns.coordinate_fields(5.68, -2.46)
    assert (c["NegativeDec"], c["DecDegrees"], c["DecMinutes"], c["DecSeconds"]) == (True, -2, 27, 36.0)
    c = ns.coordinate_fields(23.99999999, 0.0)
    assert c["RAHours"] == 0 and c["RAMinutes"] == 0


def test_build_from_hakos_skeleton():
    skeleton = ns.load_skeleton(str(HAKOS))
    before = copy.deepcopy(skeleton)
    targets, _ = ns.targets_from_plan(_plan())
    seq = ns.build_sequence(skeleton, targets, "hevelius-test", profile_filters={"R": 1, "Ha": 4})
    assert skeleton == before, "the skeleton must not be modified"
    assert seq["Name"] == "hevelius-test"
    ns.check_references(seq)

    # Start and End areas unchanged
    start, area, end = seq["Items"]["$values"]
    assert _types(start) == _types(before["Items"]["$values"][0])
    assert _types(end) == _types(before["Items"]["$values"][2])

    dsos = _targets_area(seq)
    assert ns.sequence_target_names(seq) == ["M31 HEV-T512", "Horsehead HEV-P42"]
    task, project = dsos
    assert task["Name"] == "M31 (task 512)"
    assert task["Parent"] == {"$ref": area["$id"]}
    # template conditions kept, plus Loop For Iterations = 1 so the target runs once
    assert _types(task, "Conditions") == [
        "AboveHorizonCondition", "SunAltitudeCondition", "SafetyMonitorCondition", "LoopCondition"]
    loop = task["Conditions"]["$values"][-1]
    assert (loop["Iterations"], loop["CompletedIterations"]) == (1, 0)
    # one exposure block per filter, with the Switch Filter before it
    assert _types(task) == ["SwitchFilter", "Center", "RunAutofocus", "SwitchFilter", "SmartExposure"]
    assert _types(project) == ["SwitchFilter", "Center", "RunAutofocus",
                               "SwitchFilter", "SmartExposure", "SwitchFilter", "SmartExposure"]
    smart = [i for i in project["Items"]["$values"] if ns.type_name(i) == ns.T_SMART_EXPOSURE]
    assert [s["Conditions"]["$values"][0]["Iterations"] for s in smart] == [7, 10]
    inner = [d for d in _walk(project) if ns.type_name(d) == ns.T_SWITCH_FILTER]
    assert [d["Filter"]["_name"] for d in inner] == ["L", "Ha", "Ha", "OIII", "OIII"]
    # filter positions come from the profile; unknown ones get -1 (no silent wrong slot)
    assert [d["Filter"]["_position"] for d in inner] == [0, 4, 4, -1, -1]
    texp = [d for d in _walk(task) if ns.type_name(d) == ns.T_TAKE_EXPOSURE][0]
    assert texp["ExposureTime"] == 60.0 and texp["Binning"]["X"] == 2 and texp["Binning"]["Y"] == 2
    # coordinates: every block that repeated the template target's own is replaced
    coords = [d for d in _walk(project) if ns.type_name(d) == ns.T_COORDS]
    new = ns.coordinate_fields(5.68, -2.46)
    sun = [d for d in coords if d["RAHours"] == 0 and d["DecDegrees"] == 0]
    assert len(sun) == 1  # Sun altitude condition keeps its own (unused) coordinates
    assert all(ns._coords_key(d) == ns._coords_key(new) for d in coords if d not in sun)
    assert len(coords) == 5  # Target, Above horizon, Center, Center after drift + Sun
    assert project["Target"]["PositionAngle"] == 90.0


def test_build_ids_are_sequential_and_unique():
    seq = ns.build_sequence(ns.load_skeleton(str(HAKOS)), ns.targets_from_plan(_plan())[0], "x")
    ids = [d["$id"] for d in _walk(seq) if "$id" in d]
    assert ids == [str(i) for i in range(1, len(ids) + 1)]
    # $id and $type stay the first keys (Newtonsoft metadata handling)
    for d in _walk(seq):
        if "$id" in d:
            assert list(d)[0] == "$id"


def test_build_resets_run_state_from_used_sequence():
    used = json.loads(REFERENCE.read_text(encoding="utf-8-sig"))
    assert any(d.get("CompletedIterations") for d in _walk(used))
    targets, _ = ns.targets_from_plan(_plan())
    seq = ns.build_sequence(used, targets, "x")
    assert not any(d.get("CompletedIterations") for d in _walk(seq))
    assert all(d.get("ExposureCount", 0) == 0 for d in _walk(seq) if ns.type_name(d) == ns.T_TAKE_EXPOSURE)
    assert all(not d["ExposureInfoList"]["$values"] for d in _targets_area(seq))
    # Take Many Exposures template: no Switch Filter in the pattern, so none is added
    assert _types(_targets_area(seq)[1]) == ["TakeManyExposures", "TakeManyExposures"]


def test_empty_plan_keeps_start_and_end():
    seq = ns.build_sequence(ns.load_skeleton(str(HAKOS)), [], "x")
    assert _targets_area(seq) == []
    assert len(seq["Items"]["$values"]) == 3


def test_task_without_filter_drops_switch_filters():
    plan = {"items": [{"kind": "task", "task": {"task_id": 1, "object": "A", "ra": 1, "decl": 2, "exposure": 5}}]}
    seq = ns.build_sequence(ns.load_skeleton(str(HAKOS)), ns.targets_from_plan(plan)[0], "x")
    dso = _targets_area(seq)[0]
    assert _types(dso) == ["SwitchFilter", "Center", "RunAutofocus", "SmartExposure"]
    smart = dso["Items"]["$values"][-1]
    assert _types(smart) == ["TakeExposure"]


def test_dangling_reference_from_end_area_is_inlined():
    skeleton = ns.load_skeleton(str(HAKOS))
    template = ns.template_target(skeleton)
    filter_id = template["Items"]["$values"][0]["Filter"]["$id"]
    end = skeleton["Items"]["$values"][2]
    end["Items"]["$values"].append(
        {"$id": "9000", "$type": ns.T_SWITCH_FILTER + ", NINA.Sequencer", "Filter": {"$ref": filter_id},
         "Parent": {"$ref": end["$id"]}, "ErrorBehavior": 0, "Attempts": 1}
    )
    seq = ns.build_sequence(skeleton, [], "x")
    ns.check_references(seq)
    assert seq["Items"]["$values"][2]["Items"]["$values"][-1]["Filter"]["_name"] == "L"


def test_skeleton_errors(tmp_path):
    with pytest.raises(ns.SkeletonError, match="not found"):
        ns.load_skeleton(str(tmp_path / "missing.json"))
    one_target = ns.template_target(ns.load_skeleton(str(HAKOS)))
    p = tmp_path / "target.json"
    p.write_text(json.dumps(one_target), encoding="utf-8")
    with pytest.raises(ns.SkeletonError, match="Not a full NINA sequence"):
        ns.load_skeleton(str(p))
    skeleton = ns.load_skeleton(str(HAKOS))
    ns.target_area(skeleton)["Items"]["$values"] = []
    with pytest.raises(ns.SkeletonError, match="no target"):
        ns.template_target(skeleton)
    skeleton = ns.load_skeleton(str(HAKOS))
    t = ns.template_target(skeleton)
    t["Items"]["$values"] = [i for i in t["Items"]["$values"] if ns.type_name(i) != ns.T_SMART_EXPOSURE]
    with pytest.raises(ns.SkeletonError, match="Smart Exposure"):
        ns.template_target(skeleton)


def test_write_sequence(tmp_path):
    seq = ns.build_sequence(ns.load_skeleton(str(HAKOS)), [], "x")
    out = ns.write_sequence(seq, str(tmp_path / "sub" / "seq.json"))
    assert json.loads(out.read_text(encoding="utf-8")) == seq
