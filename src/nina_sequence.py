"""
NINA Advanced Sequencer file generation from the night plan (OS-13).

The observatory owner keeps one *skeleton* sequence per site, saved from NINA 3.2
(example: ``templates/nina-hevelius/hakos-skeleton.json``). The generator:

* keeps its Start and End areas as they are;
* takes the first target (``DeepSkyObjectContainer``) in its Targets area as the
  per-target template, and replaces the Targets area with one copy per plan item;
* in each copy sets the container name (human label), ``Target.TargetName`` (the
  Hevelius id: ``HEV-T<task_id>`` or ``HEV-P<project_id>``), the coordinates
  (every coordinate block that repeats the template target's own), the position
  angle, and replaces the template's exposure block (Smart Exposure or Take Many
  Exposures, with the Switch Filter steps right before it) with one block per
  filter/exposure to shoot;
* resets the run-state counters NINA saves with a sequence, and renumbers the
  Newtonsoft ``$id``/``$ref`` references.

The file format and the reasons behind these rules are in ``doc/nina-integration.md``.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

T_ROOT = "NINA.Sequencer.Container.SequenceRootContainer"
T_TARGET_AREA = "NINA.Sequencer.Container.TargetAreaContainer"
T_DSO = "NINA.Sequencer.Container.DeepSkyObjectContainer"
T_SMART_EXPOSURE = "NINA.Sequencer.SequenceItem.Imaging.SmartExposure"
T_TAKE_MANY = "NINA.Sequencer.SequenceItem.Imaging.TakeManyExposures"
T_TAKE_EXPOSURE = "NINA.Sequencer.SequenceItem.Imaging.TakeExposure"
T_SWITCH_FILTER = "NINA.Sequencer.SequenceItem.FilterWheel.SwitchFilter"
T_LOOP = "NINA.Sequencer.Conditions.LoopCondition"
T_COORDS = "NINA.Astrometry.InputCoordinates"
T_FILTER_INFO = "NINA.Core.Model.Equipment.FilterInfo"

EXPOSURE_BLOCK_TYPES = (T_SMART_EXPOSURE, T_TAKE_MANY)
_COORD_KEYS = ("RAHours", "RAMinutes", "RASeconds", "NegativeDec", "DecDegrees", "DecMinutes", "DecSeconds")

#: Frames to plan for a project subframe without a goal_count (open-ended).
DEFAULT_OPEN_ENDED_FRAMES = 10

TARGET_ID_RE = re.compile(r"\bHEV-(T|P)(\d+)\b", re.IGNORECASE)


class SkeletonError(ValueError):
    """The skeleton sequence can't be used as a template."""


@dataclass
class ExposurePlan:
    filter: Optional[str]
    exposure: float
    count: int
    binning: Optional[int] = None
    subframe_id: Optional[int] = None


@dataclass
class SequenceTarget:
    kind: str  # "task" or "project"
    item_id: int
    label: str
    ra_hours: float
    dec_deg: float
    position_angle: float = 0.0
    exposures: List[ExposurePlan] = field(default_factory=list)
    name: Optional[str] = None  # object (task) or project name

    @property
    def target_name(self) -> str:
        return target_name(self.kind, self.item_id, self.name)

    @property
    def frames(self) -> int:
        return sum(e.count for e in self.exposures)


_UNSAFE = re.compile(r'[\\/:*?"<>|$]+')
MAX_NAME_LEN = 48
# Letters NFKD doesn't split into ASCII + accent
_NO_DECOMPOSITION = str.maketrans({"ł": "l", "Ł": "L", "đ": "d", "Đ": "D", "ø": "o", "Ø": "O", "ß": "ss",
                                   "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE"})


def safe_name(name: Optional[str]) -> str:
    """
    A name that survives as a NINA target name, FITS ``OBJECT`` value and folder name:
    ASCII only (NINA folds the rest anyway), no path or pattern characters, single spaces.
    """
    if not name:
        return ""
    text = str(name).translate(_NO_DECOMPOSITION)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = TARGET_ID_RE.sub(" ", text)  # only the id the generator appends may look like one
    text = _UNSAFE.sub("-", text)
    text = " ".join(text.split()).strip(" .-")
    return text[:MAX_NAME_LEN].rstrip(" .-")


def target_name(kind: str, item_id: int, name: Optional[str] = None) -> str:
    """
    The NINA ``TargetName`` for a plan item, e.g. ``omega centauri HEV-P2`` or ``M31 HEV-T512``
    (just ``HEV-P2`` without a name). It names the image folder, so a project keeps one folder
    for all its nights; the ``HEV-…`` id is what frames are matched by.
    """
    ident = f"HEV-{'T' if kind == 'task' else 'P'}{int(item_id)}"
    prefix = safe_name(name)
    return f"{prefix} {ident}" if prefix else ident


def parse_target_name(text: Optional[str]) -> Optional[Tuple[str, int]]:
    """``"HEV-T512"`` -> ``("task", 512)``; ``"…\\HEV-P42\\…"`` -> ``("project", 42)``; else None.

    When several ``HEV-…`` tokens appear (e.g. an object name that already contains one),
    the last match wins — the generator always appends the id.
    """
    if not text:
        return None
    matches = list(TARGET_ID_RE.finditer(str(text)))
    if not matches:
        return None
    m = matches[-1]
    return ("task" if m.group(1).upper() == "T" else "project"), int(m.group(2))


# --------------------------------------------------------------------------- plan -> targets


def _float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _filter_name(value: Any) -> Optional[str]:
    if isinstance(value, dict):
        value = value.get("short_name")
    if value is None or not str(value).strip():
        return None
    return str(value).strip()


def _filter_allowed(name: Optional[str], allowed: Optional[Sequence[str]]) -> bool:
    return name is None or allowed is None or name in allowed


def targets_from_plan(
    plan: Dict[str, Any],
    allowed_filters: Optional[Sequence[str]] = None,
    open_ended_frames: int = DEFAULT_OPEN_ENDED_FRAMES,
) -> Tuple[List[SequenceTarget], List[Tuple[str, str]]]:
    """
    Turn night plan items into sequence targets, in plan order.

    A task gives one frame in its filter. A project gives one exposure block per
    pending subframe: ``goal_count - count`` frames, or ``open_ended_frames`` when
    it has no goal. ``allowed_filters`` (exact names, as in the NINA profile) drops
    exposures in other filters. Returns ``(targets, skipped)``, where skipped holds
    ``(item label, reason)`` for items that produced nothing.
    """
    targets: List[SequenceTarget] = []
    skipped: List[Tuple[str, str]] = []
    for item in plan.get("items") or []:
        kind = item.get("kind")
        if kind == "task":
            task = item.get("task") or {}
            tid = task.get("task_id")
            label = f"{task.get('object') or '?'} (task {tid})"
            ra, dec, exp = _float(task.get("ra")), _float(task.get("decl")), _float(task.get("exposure"))
            if tid is None or ra is None or dec is None:
                skipped.append((label, "no task id or coordinates"))
                continue
            if not exp or exp <= 0:
                skipped.append((label, "no exposure time"))
                continue
            filt = _filter_name(task.get("filter"))
            if not _filter_allowed(filt, allowed_filters):
                skipped.append((label, f"filter {filt!r} is not on this telescope"))
                continue
            binning = task.get("binning")
            binning = int(binning) if isinstance(binning, (int, float)) and binning > 0 else None
            targets.append(
                SequenceTarget(
                    kind="task",
                    item_id=int(tid),
                    label=label,
                    ra_hours=ra,
                    dec_deg=dec,
                    exposures=[ExposurePlan(filt, exp, 1, binning)],
                    name=task.get("object"),
                )
            )
        elif kind == "project":
            project = item.get("project") or {}
            pid = project.get("project_id")
            label = f"{project.get('name') or '?'} (project {pid})"
            ra, dec = _float(project.get("ra")), _float(project.get("decl"))
            if pid is None or ra is None or dec is None:
                skipped.append((label, "no project id or coordinates"))
                continue
            exposures: List[ExposurePlan] = []
            for sf in project.get("subframes") or []:
                if sf.get("active") is False:
                    continue
                filt = _filter_name(sf.get("filter"))
                exp = _float(sf.get("exposure_time"))
                if not exp or exp <= 0:
                    continue
                if not _filter_allowed(filt, allowed_filters):
                    logger.warning(f"{label}: subframe {sf.get('id')} filter {filt!r} is not on this telescope")
                    continue
                goal = sf.get("goal_count")
                if goal is None:
                    count = int(open_ended_frames)
                else:
                    count = int(goal) - int(sf.get("count") or 0)
                if count <= 0:
                    continue
                exposures.append(ExposurePlan(filt, exp, count, None, sf.get("id")))
            if not exposures:
                skipped.append((label, "no pending subframes to shoot"))
                continue
            rotation = _float(project.get("rotation"))
            targets.append(
                SequenceTarget(
                    kind="project",
                    item_id=int(pid),
                    label=label,
                    ra_hours=ra,
                    dec_deg=dec,
                    position_angle=rotation if rotation is not None else 0.0,
                    exposures=exposures,
                    name=project.get("name"),
                )
            )
        else:
            skipped.append((str(kind), "unknown plan item kind"))
    return targets, skipped


# --------------------------------------------------------------------------- JSON tree helpers


def type_name(obj: Any) -> str:
    """``"NINA.Sequencer.Container.DeepSkyObjectContainer, NINA.Sequencer"`` -> class name part."""
    if isinstance(obj, dict):
        return str(obj.get("$type") or "").split(",")[0].strip()
    return ""


def _walk(obj: Any) -> Iterator[Dict[str, Any]]:
    """Every dict in the tree, in document order."""
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def _values(container: Dict[str, Any], key: str) -> List[Any]:
    coll = container.get(key)
    if not isinstance(coll, dict) or not isinstance(coll.get("$values"), list):
        raise SkeletonError(f"{type_name(container) or 'object'} has no {key} collection")
    return coll["$values"]


class _Ids:
    """Hands out temporary ids that can't clash with the skeleton's numeric ones."""

    def __init__(self) -> None:
        self.n = 0

    def new(self) -> str:
        self.n += 1
        return f"gen{self.n}"


def _reid(subtree: Any, ids: _Ids) -> None:
    """Give every ``$id`` in a copied subtree a fresh id, and repoint ``$ref``s inside it."""
    mapping: Dict[str, str] = {}
    for d in _walk(subtree):
        if "$id" in d:
            mapping[str(d["$id"])] = d["$id"] = ids.new()
    for d in _walk(subtree):
        ref = d.get("$ref")
        if ref is not None and str(ref) in mapping:
            d["$ref"] = mapping[str(ref)]


def _renumber(root: Dict[str, Any]) -> None:
    """Number ``$id``s 1..n in document order and update every ``$ref``."""
    mapping: Dict[str, str] = {}
    for d in _walk(root):
        if "$id" in d:
            mapping[str(d["$id"])] = d["$id"] = str(len(mapping) + 1)
    for d in _walk(root):
        if "$ref" in d:
            d["$ref"] = mapping.get(str(d["$ref"]), d["$ref"])


def _inline_dangling_refs(root: Dict[str, Any], originals: Dict[str, Dict[str, Any]], ids: _Ids) -> None:
    """
    Replace ``$ref``s whose target is gone (it lived in the removed template target)
    or comes later in the file with a copy of the original object. ``Parent`` refs
    are never inlined: they always point at an enclosing container.
    """
    for _ in range(10000):
        seen = set()
        fixed = False
        for d in _walk(root):
            if "$id" in d:
                seen.add(str(d["$id"]))
            for key, val in list(d.items()):
                if key == "Parent" or not isinstance(val, dict) or set(val) != {"$ref"}:
                    continue
                ref = str(val["$ref"])
                if ref in seen:
                    continue
                src = originals.get(ref)
                if src is None:
                    raise SkeletonError(f"Reference to unknown object $id {ref} in the skeleton")
                clone = copy.deepcopy(src)
                _reid(clone, ids)
                d[key] = clone
                fixed = True
                break
            if fixed:
                break
        if not fixed:
            return
    raise SkeletonError("Could not resolve object references in the skeleton")


def check_references(root: Dict[str, Any]) -> None:
    """Raise if a ``$ref`` points at no object or at one defined later in the file."""
    seen = set()
    for d in _walk(root):
        if "$id" in d:
            seen.add(str(d["$id"]))
        ref = d.get("$ref")
        if ref is not None and str(ref) not in seen:
            raise SkeletonError(f"$ref {ref} has no earlier $id")


def reset_run_state(root: Any) -> None:
    """Zero the counters NINA saves with a sequence (frames taken, loop iterations done)."""
    for d in _walk(root):
        if "CompletedIterations" in d:
            d["CompletedIterations"] = 0
        t = type_name(d)
        if t == T_TAKE_EXPOSURE and "ExposureCount" in d:
            d["ExposureCount"] = 0
        if t == T_DSO and isinstance(d.get("ExposureInfoList"), dict):
            d["ExposureInfoList"]["$values"] = []


# --------------------------------------------------------------------------- coordinates


def coordinate_fields(ra_hours: float, dec_deg: float) -> Dict[str, Any]:
    """RA hours / Dec degrees -> NINA ``InputCoordinates`` fields."""
    ra = float(ra_hours) % 24.0
    total = round(ra * 3600.0, 3) % 86400.0
    rh = int(total // 3600)
    rm = int((total - rh * 3600) // 60)
    rs = round(total - rh * 3600 - rm * 60, 3)
    neg = dec_deg < 0
    dtotal = round(abs(float(dec_deg)) * 3600.0, 3)
    dd = int(dtotal // 3600)
    dm = int((dtotal - dd * 3600) // 60)
    ds = round(dtotal - dd * 3600 - dm * 60, 3)
    return {
        "RAHours": rh,
        "RAMinutes": rm,
        "RASeconds": rs,
        "NegativeDec": neg,
        "DecDegrees": -dd if neg else dd,
        "DecMinutes": dm,
        "DecSeconds": ds,
    }


def _coords_key(d: Dict[str, Any]) -> Tuple[Any, ...]:
    return tuple(d.get(k) for k in _COORD_KEYS)


# --------------------------------------------------------------------------- skeleton


def load_skeleton(path: str) -> Dict[str, Any]:
    """Read a skeleton sequence and check that it has what the generator needs."""
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            root = json.load(f)
    except FileNotFoundError:
        raise SkeletonError(f"Skeleton sequence not found: {path}") from None
    except (OSError, ValueError) as e:
        raise SkeletonError(f"Cannot read skeleton sequence {path}: {e}") from None
    template_target(root)
    return root


def target_area(root: Dict[str, Any]) -> Dict[str, Any]:
    if type_name(root) != T_ROOT:
        raise SkeletonError(
            f"Not a full NINA sequence (root is {type_name(root) or 'unknown'}, expected SequenceRootContainer). "
            "Save the whole sequence from NINA's Advanced Sequencer, not a single target or template."
        )
    for item in _values(root, "Items"):
        if type_name(item) == T_TARGET_AREA:
            return item
    raise SkeletonError("The sequence has no Targets area")


def template_target(root: Dict[str, Any]) -> Dict[str, Any]:
    """The first target in the Targets area; checks it has an exposure block."""
    for item in _values(target_area(root), "Items"):
        if type_name(item) == T_DSO:
            if not isinstance(item.get("Target"), dict):
                raise SkeletonError("The template target has no Target (name/coordinates)")
            _exposure_group(_values(item, "Items"))
            return item
    raise SkeletonError(
        "The Targets area has no target to use as template. Add one target (Deep Sky Object "
        "Sequence) with the steps every Hevelius target should get."
    )


def _exposure_group(items: List[Any]) -> Tuple[int, int]:
    """
    ``(start, end)`` slice of the template exposure block in a target's items: the
    first Smart Exposure / Take Many Exposures, plus the Switch Filter steps right
    before it.
    """
    for i, it in enumerate(items):
        if type_name(it) in EXPOSURE_BLOCK_TYPES:
            start = i
            while start > 0 and type_name(items[start - 1]) == T_SWITCH_FILTER:
                start -= 1
            return start, i + 1
    raise SkeletonError(
        "The template target has no Smart Exposure or Take Many Exposures instruction; "
        "the generator needs one to copy per filter."
    )


CONNECT_TYPES = (
    "NINA.Sequencer.SequenceItem.Connect.ConnectEquipment",
    "NINA.Sequencer.SequenceItem.Connect.ConnectAllEquipment",
)
T_SUN_ALTITUDE_CONDITION = "NINA.Sequencer.Conditions.SunAltitudeCondition"
# Start-area steps that hold the sequence until it is dark enough
WAIT_FOR_DARK_TYPES = (
    "NINA.Sequencer.SequenceItem.Utility.WaitForSunAltitude",
    "NINA.Sequencer.SequenceItem.Utility.WaitForTime",
)


def skeleton_warnings(root: Dict[str, Any]) -> List[str]:
    """Things in a usable skeleton that are likely to spoil an unattended night."""
    warnings = []
    start = next((i for i in _values(root, "Items") if type_name(i).endswith("StartAreaContainer")), None)
    if start is not None and not any(type_name(d) in CONNECT_TYPES for d in _walk(start)):
        warnings.append(
            "the Start area connects no equipment (add Connect All Equipment): NINA started by the "
            "runner does not connect the camera, mount, … by itself"
        )
    try:
        template = template_target(root)
    except SkeletonError:
        template = None
    sun_gated = template is not None and any(
        type_name(c) == T_SUN_ALTITUDE_CONDITION for c in ((template.get("Conditions") or {}).get("$values") or [])
    )
    if sun_gated and start is not None and not any(type_name(d) in WAIT_FOR_DARK_TYPES for d in _walk(start)):
        warnings.append(
            "targets are skipped while the Sun is too high (Sun altitude condition), but the Start area "
            "doesn't wait for darkness (add Wait if Sun Altitude): `run` starts NINA around sunset, so "
            "every target would be skipped"
        )
    return warnings


def filter_catalog(root: Any) -> Dict[str, Dict[str, Any]]:
    """Full ``FilterInfo`` objects found in the skeleton, by filter name."""
    out: Dict[str, Dict[str, Any]] = {}
    for d in _walk(root):
        if type_name(d) == T_FILTER_INFO and d.get("_name") and str(d["_name"]) not in out:
            out[str(d["_name"])] = d
    return out


def _all_objects(root: Any) -> Dict[str, Dict[str, Any]]:
    return {str(d["$id"]): d for d in _walk(root) if "$id" in d}


# --------------------------------------------------------------------------- build


class SequenceBuilder:
    def __init__(self, skeleton: Dict[str, Any], profile_filters: Optional[Dict[str, int]] = None):
        """
        Args:
            skeleton: the site skeleton sequence (as loaded by :func:`load_skeleton`)
            profile_filters: filter name -> filter wheel position, from the NINA profile
        """
        self.skeleton = skeleton
        self.template = template_target(skeleton)
        self.profile_filters = profile_filters or {}
        self.catalog = filter_catalog(skeleton)
        self.originals = _all_objects(skeleton)
        self.ids = _Ids()

    def build(self, targets: Sequence[SequenceTarget], name: str) -> Dict[str, Any]:
        root = copy.deepcopy(self.skeleton)
        area = target_area(root)
        area_values = _values(area, "Items")
        area_values[:] = [self._target(t, area["$id"]) for t in targets]
        root["Name"] = name
        reset_run_state(root)
        _inline_dangling_refs(root, self.originals, self.ids)
        _renumber(root)
        check_references(root)
        return root

    # -- one target

    def _target(self, t: SequenceTarget, parent_id: str) -> Dict[str, Any]:
        c = copy.deepcopy(self.template)
        old_coords = _coords_key(c["Target"].get("InputCoordinates") or {})
        _reid(c, self.ids)
        c["Parent"] = {"$ref": parent_id}
        c["Name"] = t.label
        c["Target"]["TargetName"] = t.target_name
        c["Target"]["PositionAngle"] = float(t.position_angle)
        new_coords = coordinate_fields(t.ra_hours, t.dec_deg)
        # Every coordinate block that repeats the template target's own (Target, Center,
        # Loop while Above Horizon, Center after drift, …) gets the new coordinates.
        for d in _walk(c):
            if type_name(d) == T_COORDS and _coords_key(d) == old_coords:
                d.update(new_coords)
        self._run_once(c)
        items = _values(c, "Items")
        start, end = _exposure_group(items)
        pattern = items[start:end]
        rest_before = items[:start]
        blocks: List[Any] = []
        for exp in t.exposures:
            blocks.extend(self._exposure_block(pattern, exp))
        items[:] = rest_before + blocks + _without_exposure_blocks(items[end:])
        return c

    def _run_once(self, c: Dict[str, Any]) -> None:
        """
        A container repeats while all its conditions hold, so a target with only
        "Loop while Above Horizon" would loop until it sets. Make sure each target
        runs once: set or add *Loop For Iterations* = 1.
        """
        conditions = _values(c, "Conditions")
        if not conditions:
            return
        for cond in conditions:
            if type_name(cond) == T_LOOP:
                cond["Iterations"] = 1
                cond["CompletedIterations"] = 0
                return
        conditions.append(
            {
                "$id": self.ids.new(),
                "$type": f"{T_LOOP}, NINA.Sequencer",
                "CompletedIterations": 0,
                "Iterations": 1,
                "Parent": {"$ref": c["$id"]},
            }
        )

    def _exposure_block(self, pattern: List[Any], exp: ExposurePlan) -> List[Any]:
        block = copy.deepcopy(pattern)
        _reid(block, self.ids)
        if exp.filter is None:
            _remove_switch_filters(block)
        for d in list(_walk(block)):
            t = type_name(d)
            if t == T_SWITCH_FILTER:
                d["Filter"] = self._filter_info(exp.filter)
            elif t == T_TAKE_EXPOSURE:
                d["ExposureTime"] = float(exp.exposure)
                d["ExposureCount"] = 0
                if exp.binning and isinstance(d.get("Binning"), dict):
                    d["Binning"]["X"] = d["Binning"]["Y"] = int(exp.binning)
        for item in block:
            if type_name(item) in EXPOSURE_BLOCK_TYPES:
                for cond in _values(item, "Conditions"):
                    if type_name(cond) == T_LOOP:
                        cond["Iterations"] = int(exp.count)
                        cond["CompletedIterations"] = 0
        return block

    def _filter_info(self, name: str) -> Dict[str, Any]:
        """
        A ``FilterInfo`` for ``name``. NINA re-resolves it against the profile's filter
        wheel by name on load, falling back to the position, so the position is set
        from the profile when known and to -1 otherwise (no silent wrong filter).
        """
        base = self.catalog.get(name)
        if base is not None:
            info = copy.deepcopy(base)
        elif self.catalog:
            info = copy.deepcopy(next(iter(self.catalog.values())))
            info["_name"] = name
            info["_position"] = -1
        else:
            info = {
                "$id": "",
                "$type": f"{T_FILTER_INFO}, NINA.Core",
                "_name": name,
                "_focusOffset": 0,
                "_position": -1,
            }
        if name in self.profile_filters:
            info["_position"] = int(self.profile_filters[name])
        _reid(info, self.ids)
        info["$id"] = info["$id"] or self.ids.new()
        return info


def _remove_switch_filters(block: List[Any]) -> None:
    block[:] = [it for it in block if type_name(it) != T_SWITCH_FILTER]
    for d in _walk(block):
        vals = d.get("$values")
        if isinstance(vals, list):
            vals[:] = [v for v in vals if type_name(v) != T_SWITCH_FILTER]


def _without_exposure_blocks(items: List[Any]) -> List[Any]:
    """
    Items after the template exposure block, minus any further exposure blocks (with
    their Switch Filter steps): the generated blocks replace them all.
    """
    out: List[Any] = []
    for it in items:
        if type_name(it) in EXPOSURE_BLOCK_TYPES:
            while out and type_name(out[-1]) == T_SWITCH_FILTER:
                out.pop()
            continue
        out.append(it)
    return out


def build_sequence(
    skeleton: Dict[str, Any],
    targets: Sequence[SequenceTarget],
    name: str,
    profile_filters: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    return SequenceBuilder(skeleton, profile_filters).build(targets, name)


def write_sequence(sequence: Dict[str, Any], path: str) -> Path:
    """Write the sequence atomically (NINA may be pointed at it right after)."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(sequence, f, indent=2, ensure_ascii=False)
    os.replace(tmp, out)
    return out


def sequence_target_names(sequence: Dict[str, Any]) -> List[str]:
    """``TargetName`` of every target in the Targets area, in order."""
    return [
        str((item.get("Target") or {}).get("TargetName") or "")
        for item in _values(target_area(sequence), "Items")
        if type_name(item) == T_DSO
    ]
