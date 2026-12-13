"""OS-11 spike helper: build NINA 3.2 Advanced Sequencer JSON by hand, plus a simulator-only
test profile, so NINA can be driven unattended (`NINA.exe -p <id> -s <file> -r -x`).

This is throwaway spike code kept for reference by OS-13 (sequence generator); it is not part
of the runner CLI. Findings: doc/nina-integration.md.

Usage:
  python tools/nina_os11_spike.py profile <source.profile> <profiles_dir> <image_dir>
      Copy an existing NINA profile (%LOCALAPPDATA%\\NINA\\Profiles\\<id>.profile) under a new id,
      with the Camera Simulator, lat 52 / lon 21, files saved to <image_dir> as
      $$TARGETNAME$$\\$$IMAGETYPE$$_$$FRAMENR$$. Prints the new profile id.
  python tools/nina_os11_spike.py sequence <out.json> <all|reference> [save_dir]
      all:       three targets (plain run-once; Loop while Above Horizon on a target that never
                 rises -> skipped; Loop For Iterations x2)
      reference: one target, HEV-T512, Take Many Exposures x3, AboveHorizon + Loop x1
      save_dir:  add SaveSequence instructions in Start/End that make NINA itself write the
                 sequence (before and after the run) into that folder
"""
import json
import re
import sys
import uuid
from pathlib import Path

SEQ = "NINA.Sequencer"
COLL_COND = "System.Collections.ObjectModel.ObservableCollection`1[[NINA.Sequencer.Conditions.ISequenceCondition, NINA.Sequencer]], System.ObjectModel"
COLL_ITEM = "System.Collections.ObjectModel.ObservableCollection`1[[NINA.Sequencer.SequenceItem.ISequenceItem, NINA.Sequencer]], System.ObjectModel"
COLL_TRIG = "System.Collections.ObjectModel.ObservableCollection`1[[NINA.Sequencer.Trigger.ISequenceTrigger, NINA.Sequencer]], System.ObjectModel"
STRATEGY = {"$type": "NINA.Sequencer.Container.ExecutionStrategy.SequentialStrategy, NINA.Sequencer"}


class Builder:
    def __init__(self):
        self.n = 0

    def id(self):
        self.n += 1
        return str(self.n)

    def coll(self, t, values):
        return {"$id": self.id(), "$type": t, "$values": values}

    def container(self, cls, name, parent_id, items_fn, conditions_fn=None, extra=None):
        cid = self.id()
        obj = {"$id": cid, "$type": f"{cls}, {SEQ}"}
        if extra:
            obj.update(extra(cid))
        obj["Strategy"] = dict(STRATEGY)
        obj["Name"] = name
        obj["Conditions"] = self.coll(COLL_COND, conditions_fn(cid) if conditions_fn else [])
        obj["IsExpanded"] = True
        obj["Items"] = self.coll(COLL_ITEM, items_fn(cid))
        obj["Triggers"] = self.coll(COLL_TRIG, [])
        obj["Parent"] = {"$ref": parent_id} if parent_id else None
        obj["ErrorBehavior"] = 0
        obj["Attempts"] = 1
        return obj

    def coords(self, ra_h, dec_d):
        neg = dec_d < 0
        d = abs(dec_d)
        rh = int(ra_h); rm = int((ra_h - rh) * 60); rs = round(((ra_h - rh) * 60 - rm) * 60, 3)
        dd = int(d); dm = int((d - dd) * 60); ds = round(((d - dd) * 60 - dm) * 60, 3)
        return {"$id": self.id(), "$type": "NINA.Astrometry.InputCoordinates, NINA.Astrometry",
                "RAHours": rh, "RAMinutes": rm, "RASeconds": rs, "NegativeDec": neg,
                "DecDegrees": -dd if neg else dd, "DecMinutes": dm, "DecSeconds": ds}

    def item(self, cls, parent_id, **fields):
        o = {"$id": self.id(), "$type": f"{cls}, {SEQ}"}
        o.update(fields)
        o["Parent"] = {"$ref": parent_id}
        o["ErrorBehavior"] = 0
        o["Attempts"] = 1
        return o

    def take_exposure(self, parent_id, seconds, count, image_type="LIGHT"):
        return self.item("NINA.Sequencer.SequenceItem.Imaging.TakeExposure", parent_id,
                         ExposureTime=float(seconds), Gain=-1, Offset=-1,
                         Binning={"$id": self.id(), "$type": "NINA.Core.Model.Equipment.BinningMode, NINA.Core", "X": 1, "Y": 1},
                         ImageType=image_type, ExposureCount=count)

    def condition(self, cls, parent_id, **fields):
        o = {"$id": self.id(), "$type": f"{cls}, {SEQ}"}
        o.update(fields)
        o["Parent"] = {"$ref": parent_id}
        return o

    def dso(self, parent_id, name, target_name, ra_h, dec_d, items_fn, conditions_fn=None):
        def extra(cid):
            return {
                "Target": {"$id": self.id(), "$type": "NINA.Astrometry.InputTarget, NINA.Astrometry",
                           "Expanded": True, "TargetName": target_name, "PositionAngle": 0.0,
                           "InputCoordinates": self.coords(ra_h, dec_d)},
                "ExposureInfoListExpanded": False,
                "ExposureInfoList": self.coll("NINA.Core.Utility.AsyncObservableCollection`1[[NINA.Sequencer.Utility.ExposureInfo, NINA.Sequencer]], NINA.Core", []),
            }
        return self.container("NINA.Sequencer.Container.DeepSkyObjectContainer", name, parent_id,
                              items_fn, conditions_fn, extra)


def above_horizon(b, cid, ra_h, dec_d, offset=0.0):
    return b.condition("NINA.Sequencer.Conditions.AboveHorizonCondition", cid,
                       HasDsoParent=True,
                       Data={"$id": b.id(), "$type": "NINA.Sequencer.SequenceItem.Utility.WaitLoopData, NINA.Sequencer",
                             "Coordinates": b.coords(ra_h, dec_d), "Offset": float(offset), "Comparator": 3})


def take_many(b, parent_id, seconds, count, image_type="LIGHT"):
    """'Take Many Exposures' = SequentialContainer subclass + LoopCondition(Iterations=count) + TakeExposure."""
    return b.container("NINA.Sequencer.SequenceItem.Imaging.TakeManyExposures", "Take Many Exposures", parent_id,
                       lambda cid: [b.take_exposure(cid, seconds, 0, image_type)],
                       lambda cid: [b.condition("NINA.Sequencer.Conditions.LoopCondition", cid,
                                                CompletedIterations=0, Iterations=count)])


def build_sequence(scenario, save_dir=None):
    b = Builder()

    def root_items(rid):
        def start_items(cid):
            out = [b.item("NINA.Sequencer.SequenceItem.Connect.ConnectEquipment", cid, SelectedDevice="Camera")]
            if save_dir:
                out.append(b.item("NINA.Sequencer.SequenceItem.Utility.SaveSequence", cid,
                                  filePath=str(Path(save_dir) / "nina-saved-before-run.json")))
            return out

        start = b.container("NINA.Sequencer.Container.StartAreaContainer", "Start", rid, start_items)

        def targets(tid):
            out = []
            if scenario == "reference":
                # One Hevelius task as one NINA target: stable id in TargetName, human name in container Name.
                out.append(b.dso(tid, "M 31 (task 512)", "HEV-T512", 0.7123, 41.269,
                                 lambda cid: [take_many(b, cid, 1, 3)],
                                 # A condition turns the container into a loop ("loop while all conditions true").
                                 # LoopCondition(1) makes it run once; AboveHorizon skips/interrupts it when too low.
                                 lambda cid: [above_horizon(b, cid, 0.7123, 41.269, 0.0),
                                              b.condition("NINA.Sequencer.Conditions.LoopCondition", cid,
                                                          CompletedIterations=0, Iterations=1)]))
                return out
            # A: plain target, no conditions -> runs once. Container Name differs from TargetName on purpose.
            out.append(b.dso(tid, "Display name A", "HEV-T512", 0.7123, 41.269,
                             lambda cid: [b.take_exposure(cid, 1, 2)]))
            if scenario in ("conditions", "all"):
                # B: never rises at lat 52N (dec -80) + Loop while Above Horizon -> expected: skipped
                out.append(b.dso(tid, "Display name B", "HEV-T513", 6.0, -80.0,
                                 lambda cid: [b.take_exposure(cid, 1, 1)],
                                 lambda cid: [b.condition("NINA.Sequencer.Conditions.AboveHorizonCondition", cid,
                                                          HasDsoParent=True,
                                                          Data={"$id": b.id(), "$type": "NINA.Sequencer.SequenceItem.Utility.WaitLoopData, NINA.Sequencer",
                                                                "Coordinates": b.coords(6.0, -80.0), "Offset": 0.0, "Comparator": 3})]))
                # C: Loop For Iterations x2 -> expected: container body repeated twice (2 frames)
                out.append(b.dso(tid, "Display name C", "HEV-P42-S7", 0.7123, 41.269,
                                 lambda cid: [b.take_exposure(cid, 1, 1)],
                                 lambda cid: [b.condition("NINA.Sequencer.Conditions.LoopCondition", cid,
                                                          CompletedIterations=0, Iterations=2)]))
            return out

        target_area = b.container("NINA.Sequencer.Container.TargetAreaContainer", "Targets", rid, targets)
        def end_items(cid):
            out = []
            if save_dir:
                out.append(b.item("NINA.Sequencer.SequenceItem.Utility.SaveSequence", cid,
                                  filePath=str(Path(save_dir) / "nina-saved-after-run.json")))
            out.append(b.item("NINA.Sequencer.SequenceItem.Connect.DisconnectEquipment", cid, SelectedDevice="Camera"))
            return out

        end = b.container("NINA.Sequencer.Container.EndAreaContainer", "End", rid, end_items)
        return [start, target_area, end]

    root = b.container("NINA.Sequencer.Container.SequenceRootContainer", f"hevelius-os11-{scenario}", None, root_items)
    del root["Parent"], root["ErrorBehavior"], root["Attempts"]
    return root


def make_profile(src, out_dir, image_dir):
    s = Path(src).read_text(encoding="utf-8-sig")
    new_id = str(uuid.uuid4())

    def sub_in_section(section, tag, value, s):
        m = re.search(rf"<{section} [^>]*>.*?</{section}>", s, re.S)
        assert m, section
        sec = m.group(0)
        sec2, n = re.subn(rf"<{tag}>[^<]*</{tag}>|<{tag}/>", lambda _m: f"<{tag}>{value}</{tag}>", sec, count=1)
        assert n == 1, (section, tag)
        return s.replace(sec, sec2)

    s = sub_in_section("CameraSettings", "Id", "4C0BBF74-0D95-41F6-AAD8-D6D58668CF2C", s)
    s = sub_in_section("ImageFileSettings", "FilePath", str(image_dir), s)
    s = sub_in_section("ImageFileSettings", "FilePattern", "$$TARGETNAME$$\\$$IMAGETYPE$$_$$FRAMENR$$", s)
    s = sub_in_section("AstrometrySettings", "Latitude", "52.0", s)
    s = sub_in_section("AstrometrySettings", "Longitude", "21.0", s)
    # The profile's own <Id> equals the source file name; its <Name> is the direct child before <PlanetariumSettings>.
    old_id = Path(src).stem
    s = s.replace(f"<Id>{old_id}</Id>", f"<Id>{new_id}</Id>")
    s = re.sub(r"<Name>([^<]*)</Name>(<PlanetariumSettings)",
               lambda m: f"<Name>Hevelius OS-11 spike (simulators)</Name>{m.group(2)}", s, count=1)
    out = Path(out_dir) / f"{new_id}.profile"
    out.write_text(s, encoding="utf-8")
    return new_id, out


if __name__ == "__main__":
    if sys.argv[1] == "profile":
        pid, path = make_profile(sys.argv[2], sys.argv[3], sys.argv[4])
        print(pid, path)
    else:
        save_dir = sys.argv[4] if len(sys.argv) > 4 else None
        Path(sys.argv[2]).write_text(json.dumps(build_sequence(sys.argv[3], save_dir), indent=2), encoding="utf-8")
        print("wrote", sys.argv[2])
