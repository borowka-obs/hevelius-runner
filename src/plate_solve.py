"""
Plate solving: get a WCS for a frame.

Engines (``processing.solver.engine``):

* ``header``          use a WCS already in the file (e.g. written by PixInsight or ASTAP -update)
* ``astap``           ASTAP command line (default; fast, offline, Windows-friendly, used by NINA)
* ``astrometry.net``  local ``solve-field`` (e.g. under WSL/Linux)

Any engine first checks the header: an already solved frame is never re-solved.
Hints (RA/Dec, pixel scale) come from the header (NINA writes ``RA``/``DEC`` in
degrees, ``XPIXSZ``/``FOCALLEN``) or from config.
"""

from __future__ import annotations

import logging
import math
import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional

import numpy as np
from astropy.io import fits
from astropy.wcs import WCS

logger = logging.getLogger(__name__)

ENGINES = ("astap", "astrometry.net", "header")


class SolveError(RuntimeError):
    """Plate solving failed."""


@dataclass
class Solution:
    wcs: WCS
    solver: str


def _num(header: Mapping[str, Any], *keys: str) -> Optional[float]:
    for key in keys:
        if key in header and header[key] not in (None, ""):
            try:
                return float(header[key])
            except (TypeError, ValueError):
                continue
    return None


def _sexagesimal(text: str, hours: bool) -> Optional[float]:
    parts = str(text).replace(":", " ").split()
    if not parts:
        return None
    try:
        sign = -1.0 if parts[0].strip().startswith("-") else 1.0
        vals = [abs(float(p)) for p in parts[:3]] + [0.0, 0.0]
        deg = sign * (vals[0] + vals[1] / 60.0 + vals[2] / 3600.0)
    except ValueError:
        return None
    return deg * 15.0 if hours else deg


def hint_radec(header: Mapping[str, Any]) -> Optional[tuple]:
    """Approximate pointing (deg) from NINA ``RA``/``DEC`` or ``OBJCTRA``/``OBJCTDEC``."""
    ra, dec = _num(header, "RA"), _num(header, "DEC")
    if ra is not None and dec is not None:
        return ra, dec
    if "OBJCTRA" in header and "OBJCTDEC" in header:
        ra = _sexagesimal(header["OBJCTRA"], hours=True)
        dec = _sexagesimal(header["OBJCTDEC"], hours=False)
        if ra is not None and dec is not None:
            return ra, dec
    return None


def hint_pixscale(header: Mapping[str, Any], configured: Optional[float] = None) -> Optional[float]:
    """Pixel scale in arcsec/px: config value, else ``XPIXSZ`` (um) and ``FOCALLEN`` (mm)."""
    if configured:
        return float(configured)
    pix = _num(header, "XPIXSZ", "PIXSIZE1")
    focal = _num(header, "FOCALLEN")
    if pix and focal:
        return 206.265 * pix / focal
    return None


def wcs_from_header(header: Mapping[str, Any]) -> Optional[WCS]:
    """Return a celestial WCS if the header carries a usable one."""
    if not all(k in header for k in ("CTYPE1", "CTYPE2", "CRVAL1", "CRVAL2", "CRPIX1", "CRPIX2")):
        return None
    if not str(header["CTYPE1"]).startswith("RA"):
        return None
    has_scale = all(k in header for k in ("CD1_1", "CD2_2")) or all(k in header for k in ("CDELT1", "CDELT2"))
    if not has_scale:
        return None
    hdr = fits.Header()
    for key, value in header.items():
        if key in ("COMMENT", "HISTORY", ""):
            continue
        try:
            hdr[key] = value
        except (ValueError, TypeError):
            continue
    try:
        wcs = WCS(hdr, naxis=2, relax=True)
    except Exception:  # pylint: disable=broad-exception-caught
        return None
    return wcs if wcs.has_celestial else None


def _read_wcs_file(path: str) -> WCS:
    """Read a ``.wcs`` file: a FITS file (astrometry.net) or bare header cards (ASTAP)."""
    try:
        header = fits.getheader(path)
    except Exception:  # pylint: disable=broad-exception-caught
        header = None
    if header is None:
        with open(path, encoding="ascii", errors="replace") as f:
            text = f.read()
        sep = "\n" if "\n" in text else ""
        header = fits.Header.fromstring(text, sep=sep)
    wcs = wcs_from_header(header)
    if wcs is None:
        raise SolveError(f"no usable WCS in {path}")
    return wcs


def _write_temp_fits(data: np.ndarray, header: Mapping[str, Any], path: str) -> None:
    hdr = fits.Header()
    for key in ("DATE-OBS", "EXPTIME", "XPIXSZ", "YPIXSZ", "FOCALLEN", "RA", "DEC", "OBJCTRA", "OBJCTDEC"):
        if key in header:
            hdr[key] = header[key]
    fits.PrimaryHDU(data=data.astype(np.float32), header=hdr).writeto(path, overwrite=True)


def _find_executable(configured: Optional[str], names: List[str]) -> Optional[str]:
    if configured:
        if os.path.isfile(configured):
            return configured
        found = shutil.which(configured)
        if found:
            return found
        return None
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    for path in (r"C:\Program Files\astap\astap_cli.exe", r"C:\Program Files\astap\astap.exe"):
        if names[0].startswith("astap") and os.path.isfile(path):
            return path
    return None


def _run(cmd: List[str], timeout: int) -> subprocess.CompletedProcess:
    logger.debug("Running: %s", " ".join(cmd))
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as e:
        raise SolveError(f"{os.path.basename(cmd[0])} timed out after {timeout}s") from e
    except OSError as e:
        raise SolveError(f"cannot run {cmd[0]}: {e}") from e


def solve(
    image_path: str,
    data: np.ndarray,
    header: Mapping[str, Any],
    cfg: Dict[str, Any],
    work_dir: str,
) -> Solution:
    """Return a WCS for the frame or raise :class:`SolveError`.

    ``data`` is only written to disk when the solver cannot read ``image_path``
    directly (XISF).
    """
    wcs = wcs_from_header(header)
    if wcs is not None:
        return Solution(wcs, "header")

    engine = str(cfg.get("engine", "astap")).lower()
    if engine == "header":
        raise SolveError("no WCS in header and solver.engine is 'header'")
    if engine not in ENGINES:
        raise SolveError(f"unknown solver.engine {engine!r} (use one of {', '.join(ENGINES)})")

    os.makedirs(work_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(image_path))[0]
    src = image_path
    if not image_path.lower().endswith((".fit", ".fits", ".fts")):
        src = os.path.join(work_dir, stem + ".fits")
        _write_temp_fits(data, header, src)

    timeout = int(cfg.get("timeout", 120))
    radec = hint_radec(header)
    scale = hint_pixscale(header, cfg.get("pixscale"))
    height = data.shape[0]

    try:
        if engine == "astap":
            return Solution(_solve_astap(src, work_dir, stem, cfg, radec, scale, height, timeout), "astap")
        return Solution(_solve_astrometry_net(src, work_dir, stem, cfg, radec, scale, timeout), "astrometry.net")
    finally:
        if src != image_path and not cfg.get("keep_temp"):
            try:
                os.remove(src)
            except OSError:
                pass


def _solve_astap(src, work_dir, stem, cfg, radec, scale, height, timeout) -> WCS:
    exe = _find_executable(cfg.get("astap_path"), ["astap_cli", "astap"])
    if not exe:
        raise SolveError("ASTAP not found; set processing.solver.astap_path")
    out_base = os.path.join(work_dir, stem)
    cmd = [exe, "-f", src, "-o", out_base, "-r", str(cfg.get("search_radius", 30)), "-z", "0", "-wcs"]
    if scale:
        cmd += ["-fov", f"{scale * height / 3600.0:.4f}"]
    if radec:
        ra, dec = radec
        cmd += ["-ra", f"{ra / 15.0:.6f}", "-spd", f"{dec + 90.0:.6f}"]
    if cfg.get("astap_args"):
        cmd += str(cfg["astap_args"]).split()
    res = _run(cmd, timeout)
    wcs_path = out_base + ".wcs"
    try:
        if not os.path.isfile(wcs_path):
            msg = (res.stdout or res.stderr or "").strip().splitlines()
            raise SolveError(f"ASTAP failed (exit {res.returncode}): {msg[-1] if msg else 'no output'}")
        return _read_wcs_file(wcs_path)
    finally:
        for ext in (".wcs", ".ini"):
            if not cfg.get("keep_temp") and os.path.isfile(out_base + ext):
                os.remove(out_base + ext)


def _solve_astrometry_net(src, work_dir, stem, cfg, radec, scale, timeout) -> WCS:
    exe = _find_executable(cfg.get("solve_field_path"), ["solve-field"])
    if not exe:
        raise SolveError("solve-field not found; set processing.solver.solve_field_path")
    cmd = [exe, "--no-plots", "--overwrite", "--dir", work_dir, "--out", stem,
           "--new-fits", "none", "--corr", "none", "--rdls", "none", "--match", "none",
           "--solved", "none", "--index-xyls", "none", "--cpulimit", str(timeout),
           "--downsample", "2"]
    if scale:
        cmd += ["--scale-units", "arcsecperpix", "--scale-low", f"{scale * 0.9:.3f}",
                "--scale-high", f"{scale * 1.1:.3f}"]
    if radec:
        cmd += ["--ra", f"{radec[0]:.5f}", "--dec", f"{radec[1]:.5f}",
                "--radius", str(cfg.get("search_radius", 30))]
    cmd.append(src)
    res = _run(cmd, timeout + 30)
    wcs_path = os.path.join(work_dir, stem + ".wcs")
    try:
        if not os.path.isfile(wcs_path):
            raise SolveError(f"solve-field did not solve (exit {res.returncode})")
        return _read_wcs_file(wcs_path)
    finally:
        if not cfg.get("keep_temp"):
            for ext in (".wcs", ".axy", "-indx.xyls"):
                p = os.path.join(work_dir, stem + ext)
                if os.path.isfile(p):
                    os.remove(p)


def describe(wcs: WCS, width: int, height: int) -> Dict[str, Any]:
    """Frame-level numbers for the backend: center, scale, rotation, FOV, WCS keywords."""
    center = wcs.pixel_to_world_values((width - 1) / 2.0, (height - 1) / 2.0)
    ra, dec = float(center[0]) % 360.0, float(center[1])
    cd = wcs.pixel_scale_matrix  # deg/px
    scale_x = math.hypot(cd[0, 0], cd[1, 0]) * 3600.0
    scale_y = math.hypot(cd[0, 1], cd[1, 1]) * 3600.0
    # Position angle of the +Y axis, east of north.
    rotation = math.degrees(math.atan2(-cd[0, 1], cd[1, 1])) % 360.0
    keywords = {}
    for card in wcs.to_header(relax=True).cards:
        if card.keyword and card.keyword not in ("COMMENT", "HISTORY"):
            value = card.value
            if isinstance(value, (bool, int, float, str)):
                keywords[card.keyword] = value
    return {
        "ra_center": ra,
        "dec_center": dec,
        "pixscale": (scale_x + scale_y) / 2.0,
        "rotation": rotation,
        "fov_x": scale_x * width / 3600.0,
        "fov_y": scale_y * height / 3600.0,
        "wcs": keywords,
    }
