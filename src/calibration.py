"""
Frame calibration: load pixel data and apply master bias / dark / flat.

Masters are discovered by scanning ``processing.calibration.masters_dir``
(recursively, FITS and XISF) and matched to each light frame by header:

* all masters: same image size, binning, and (if present) GAIN / OFFSET
* dark: closest EXPTIME, CCD temperature within ``temp_tolerance``
* flat: same FILTER (case-insensitive); the newest-by-DATE-OBS match wins
* bias: CCD temperature within ``temp_tolerance``

The frame type is read from ``IMAGETYP`` (``BIAS``, ``DARK``, ``FLAT``,
``Master Dark``, ``Master Flat`` ... as written by NINA and PixInsight WBPP),
falling back to ``bias`` / ``dark`` / ``flat`` in the file name.

Calibration (CMOS, no dark-flats):

* dark with the same exposure (within 1%): ``light - dark`` (dark includes bias)
* dark with a different exposure and a bias: ``light - bias - (dark - bias) * t_light / t_dark``
* only bias: ``light - bias``
* flat: ``light / (flat / median(flat))``. Master flats are assumed to be already
  calibrated (Siril and WBPP do this). Set ``flat_subtract_bias: true`` if they are not.

Siril / PixInsight 32-bit float masters normalized to [0, 1] are rescaled to 16-bit
ADU on load (:func:`load_image`), so they can be applied to NINA's 16-bit lights.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

import numpy as np

from image_formats import image_files_in_dir, normalize_extension, read_header

logger = logging.getLogger(__name__)

BIAS, DARK, FLAT, LIGHT = "bias", "dark", "flat", "light"

ADU_MAX = 65535.0
NORMALIZED_MAX = 1.5  # float images with no pixel above this are treated as [0, 1] normalized


def load_image(path: str) -> Tuple[np.ndarray, Mapping[str, Any]]:
    """Return ``(data, header)`` with data as a 2-D C-contiguous float32 array."""
    ext = normalize_extension(path)
    if ext == ".xisf":
        from xisf import XISF  # pylint: disable=import-outside-toplevel

        data = XISF(path).read_image(0)
        header = read_header(path)
        if data.ndim == 3:
            data = data[:, :, 0]  # (height, width, channel); mono camera
    else:
        from astropy.io import fits  # pylint: disable=import-outside-toplevel

        with fits.open(path) as hdul:
            data = hdul[0].data
            header = hdul[0].header.copy()
    if data is None or data.ndim != 2:
        raise ValueError(f"{path}: expected a 2-D monochrome image")
    out = np.ascontiguousarray(data, dtype=np.float32)
    # Siril and PixInsight save 32-bit float images normalized to [0, 1]; bring them to
    # the 16-bit ADU scale of NINA lights so masters and lights can be combined.
    if np.issubdtype(data.dtype, np.floating):
        peak = float(np.nanmax(out)) if out.size else 0.0
        if 0.0 < peak <= NORMALIZED_MAX:
            out = out * np.float32(ADU_MAX)
    return out, header


def frame_type(header: Mapping[str, Any], path: str = "") -> Optional[str]:
    """Classify a frame as bias / dark / flat / light from IMAGETYP or the file name."""
    text = str(header.get("IMAGETYP", "") or "").lower()
    for kind in (BIAS, DARK, FLAT, LIGHT):
        if kind in text:
            # "dark flat" / "flat dark" frames are dark-flats; not used yet.
            if kind in (DARK, FLAT) and DARK in text and FLAT in text:
                return None
            return kind
    if "offset" in text or "zero" in text:
        return BIAS
    name = os.path.basename(path).lower()
    for kind in (BIAS, DARK, FLAT):
        if re.search(rf"(^|[^a-z]|master){kind}", name):
            return kind
    return None


def _num(header: Mapping[str, Any], *keys: str) -> Optional[float]:
    for key in keys:
        if key in header and header[key] not in (None, ""):
            try:
                return float(header[key])
            except (TypeError, ValueError):
                continue
    return None


def _str(header: Mapping[str, Any], key: str) -> Optional[str]:
    val = header.get(key)
    if val is None:
        return None
    s = str(val).strip()
    return s or None


@dataclass
class FrameInfo:
    """Header facts used for master matching."""
    path: str
    kind: Optional[str]
    width: Optional[int]
    height: Optional[int]
    binning: Optional[float]
    gain: Optional[float]
    offset: Optional[float]
    exptime: Optional[float]
    temp: Optional[float]
    filter: Optional[str]
    date: str = ""

    @classmethod
    def from_header(cls, path: str, header: Mapping[str, Any]) -> "FrameInfo":
        w = _num(header, "NAXIS1")
        h = _num(header, "NAXIS2")
        if w is None and "geometry" in header:  # some XISF readers
            w, h = (float(v) for v in str(header["geometry"]).split(":")[:2])
        flt = _str(header, "FILTER")
        return cls(
            path=path,
            kind=frame_type(header, path),
            width=int(w) if w else None,
            height=int(h) if h else None,
            binning=_num(header, "XBINNING"),
            gain=_num(header, "GAIN"),
            offset=_num(header, "OFFSET"),
            exptime=_num(header, "EXPTIME", "EXPOSURE"),
            temp=_num(header, "CCD-TEMP", "SET-TEMP"),
            filter=flt.lower() if flt else None,
            date=str(header.get("DATE-OBS", "") or ""),
        )


def _same(a: Optional[float], b: Optional[float], tol: float = 1e-6) -> bool:
    """True when both are known and equal, or either is unknown."""
    if a is None or b is None:
        return True
    return abs(a - b) <= tol


@dataclass
class MasterLibrary:
    """Index of master frames found under a directory."""
    masters: List[FrameInfo] = field(default_factory=list)
    temp_tolerance: float = 2.0
    _cache: Dict[str, np.ndarray] = field(default_factory=dict, repr=False)

    @classmethod
    def scan(cls, directory: Optional[str], temp_tolerance: float = 2.0) -> "MasterLibrary":
        lib = cls(temp_tolerance=temp_tolerance)
        if not directory:
            return lib
        for path in image_files_in_dir(directory):
            try:
                info = FrameInfo.from_header(path, read_header(path))
            except Exception as e:  # pylint: disable=broad-exception-caught
                logger.warning("Skipping unreadable master %s: %s", path, e)
                continue
            if info.kind in (BIAS, DARK, FLAT):
                lib.masters.append(info)
        return lib

    def counts(self) -> Dict[str, int]:
        out = {BIAS: 0, DARK: 0, FLAT: 0}
        for m in self.masters:
            out[m.kind] += 1
        return out

    def _compatible(self, m: FrameInfo, light: FrameInfo) -> bool:
        return (
            _same(m.width, light.width)
            and _same(m.height, light.height)
            and _same(m.binning, light.binning)
            and _same(m.gain, light.gain)
            and _same(m.offset, light.offset)
        )

    def _temp_ok(self, m: FrameInfo, light: FrameInfo) -> bool:
        return _same(m.temp, light.temp, self.temp_tolerance)

    def find(self, light: FrameInfo) -> Dict[str, Optional[FrameInfo]]:
        """Pick the best bias, dark and flat for a light frame (None where missing)."""
        cands = [m for m in self.masters if self._compatible(m, light)]

        biases = [m for m in cands if m.kind == BIAS and self._temp_ok(m, light)]
        darks = [m for m in cands if m.kind == DARK and self._temp_ok(m, light)]
        flats = [m for m in cands if m.kind == FLAT and m.filter and m.filter == light.filter]

        dark = None
        if darks:
            lt = light.exptime or 0.0
            dark = min(darks, key=lambda m: (abs((m.exptime or 0.0) - lt), m.date))
        flat = max(flats, key=lambda m: m.date) if flats else None
        bias = max(biases, key=lambda m: m.date) if biases else None
        return {BIAS: bias, DARK: dark, FLAT: flat}

    def data(self, info: FrameInfo) -> np.ndarray:
        """Pixel data for a master, cached (masters are reused across many lights)."""
        if info.path not in self._cache:
            self._cache[info.path] = load_image(info.path)[0]
        return self._cache[info.path]


def calibrate(
    data: np.ndarray,
    light: FrameInfo,
    library: MasterLibrary,
    *,
    flat_subtract_bias: bool = False,
) -> Tuple[np.ndarray, List[str]]:
    """Apply matching masters to ``data``. Returns ``(calibrated, applied_kinds)``."""
    found = library.find(light)
    applied: List[str] = []
    out = data.astype(np.float32, copy=True)
    bias, dark, flat = found[BIAS], found[DARK], found[FLAT]

    bias_data = library.data(bias) if bias else None
    if dark is not None:
        dark_data = library.data(dark)
        lt, dt = light.exptime, dark.exptime
        if lt and dt and abs(lt - dt) <= 0.01 * dt:
            out -= dark_data
            applied.append(DARK)
        elif lt and dt and bias_data is not None:
            out -= bias_data + (dark_data - bias_data) * np.float32(lt / dt)
            applied += [BIAS, DARK]
        elif bias_data is not None:
            logger.warning("Dark %s exposure does not match %s; using bias only", dark.path, light.path)
            out -= bias_data
            applied.append(BIAS)
        else:
            logger.warning("Dark %s exposure %s != light %s and no bias to scale it; dark skipped",
                           dark.path, dt, lt)
    elif bias_data is not None:
        out -= bias_data
        applied.append(BIAS)

    if flat is not None:
        f = library.data(flat)
        if flat_subtract_bias and bias_data is not None:
            f = f - bias_data
        med = float(np.median(f))
        if med > 0:
            norm = f / np.float32(med)
            norm = np.where(norm > 0.05, norm, np.float32(1.0))  # guard dead pixels / edges
            out /= norm
            applied.append(FLAT)
        else:
            logger.warning("Master flat %s has non-positive median; skipped", flat.path)

    return out, applied
