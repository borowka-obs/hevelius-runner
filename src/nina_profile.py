"""
Read the few NINA profile settings the runner cares about.

NINA keeps each profile as DataContract XML in
``%LOCALAPPDATA%\\NINA\\Profiles\\<profile id>.profile``. The runner reads it, never
writes it: the filter wheel's filter names (to check plan filters before NINA
would silently skip them) and the image file pattern (a deployment step that
``doctor`` checks).
"""

from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional


def nina_data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "NINA"


def profiles_dir() -> Path:
    return nina_data_dir() / "Profiles"


def logs_dir() -> Path:
    return nina_data_dir() / "Logs"


def profile_path(profile_id: str, directory: Optional[Path] = None) -> Path:
    return (directory or profiles_dir()) / f"{profile_id}.profile"


@dataclass
class NinaProfile:
    id: str
    name: str = ""
    filters: Dict[str, int] = field(default_factory=dict)  # name -> filter wheel position
    file_pattern: str = ""
    image_path: str = ""


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el: Optional[ET.Element], name: str) -> Optional[ET.Element]:
    if el is None:
        return None
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _text(el: Optional[ET.Element]) -> str:
    return (el.text or "").strip() if el is not None else ""


def read_profile(path: Path) -> NinaProfile:
    """Parse a ``.profile`` file. Raises OSError / ValueError when it can't be read."""
    try:
        root = ET.parse(str(path)).getroot()
    except ET.ParseError as e:
        raise ValueError(f"Cannot parse NINA profile {path}: {e}") from None
    prof = NinaProfile(id=_text(_child(root, "Id")) or Path(path).stem, name=_text(_child(root, "Name")))
    fw = _child(root, "FilterWheelSettings")
    filters_el = _child(fw, "FilterWheelFilters")
    for info in list(filters_el) if filters_el is not None else []:
        name = _text(_child(info, "_name"))
        if not name:
            continue
        try:
            pos = int(_text(_child(info, "_position")))
        except ValueError:
            pos = -1
        prof.filters[name] = pos
    files = _child(root, "ImageFileSettings")
    prof.file_pattern = _text(_child(files, "FilePattern"))
    prof.image_path = _text(_child(files, "FilePath"))
    return prof


def load_profile(profile_id: str, directory: Optional[Path] = None) -> NinaProfile:
    path = profile_path(profile_id, directory)
    if not path.is_file():
        raise FileNotFoundError(f"NINA profile {profile_id} not found ({path})")
    return read_profile(path)


def list_profiles(directory: Optional[Path] = None) -> List[NinaProfile]:
    out = []
    for p in sorted((directory or profiles_dir()).glob("*.profile")):
        try:
            out.append(read_profile(p))
        except (OSError, ValueError):
            continue
    return out


def file_pattern_problems(pattern: str) -> List[str]:
    """What is missing from an image file pattern for Hevelius (empty list: fine)."""
    problems = []
    if "$$TARGETNAME$$" not in pattern:
        problems.append("no $$TARGETNAME$$ (frames can't be matched to Hevelius tasks/projects by name)")
    if not any(tok in pattern for tok in ("$$DATETIME$$", "$$DATETIMEUTC$$")) and not (
        any(t in pattern for t in ("$$DATE$$", "$$DATEUTC$$", "$$DATEMINUS12$$"))
        and any(t in pattern for t in ("$$TIME$$", "$$TIMEUTC$$"))
    ):
        problems.append("no $$DATETIME$$ (file names repeat between nights; NINA then adds ' (1)')")
    return problems
