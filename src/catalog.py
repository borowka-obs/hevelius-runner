"""
Per-frame source catalogue sidecar files.

The full source list of a frame stays on local disk, next to the image (or under
``processing.catalog_dir``), as a FITS file:

* primary HDU: no data; header holds the full WCS (incl. SIP distortion terms if
  the solver wrote them) plus frame summary keywords (``MIDJD``, ``FWHMPX``,
  ``NSOURCES``, ``SOLVER`` ...)
* extension ``SOURCES``: binary table, one row per detection (see ``COLUMNS``)

Only the frame summary goes to the backend (``frame_analysis``); the
moving-object linker reads these files and puts transients in the database.
These files are also the input for variable-star photometry.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Mapping, Optional

import numpy as np
from astropy.io import fits

SUFFIX = ".cat.fits"

# (name, FITS format, unit)
COLUMNS = (
    ("x", "E", "pix"),            # 0-based
    ("y", "E", "pix"),
    ("ra", "D", "deg"),
    ("dec", "D", "deg"),
    ("ra_err", "E", "arcsec"),    # on the sky (includes cos dec)
    ("dec_err", "E", "arcsec"),
    ("flux", "E", "adu"),
    ("flux_err", "E", "adu"),
    ("mag_inst", "E", "mag"),     # -2.5 log10(flux / exptime)
    ("mag_err", "E", "mag"),
    ("fwhm", "E", "pix"),
    ("elongation", "E", ""),      # a / b
    ("a", "E", "pix"),
    ("b", "E", "pix"),
    ("theta", "E", "rad"),
    ("peak", "E", "adu"),
    ("snr", "E", ""),
    ("flags", "J", ""),
)

# frame dict key -> (FITS keyword, comment)
FRAME_KEYWORDS = {
    "mid_time_jd": ("MIDJD", "UTC JD of mid-exposure"),
    "exptime": ("EXPTIME", "[s] exposure time"),
    "filter": ("FILTER", "filter name"),
    "image_width": ("IMAGEW", "[px] source image width"),
    "image_height": ("IMAGEH", "[px] source image height"),
    "solver": ("SOLVER", "plate solver"),
    "calibration": ("CALIB", "applied master frames"),
    "extractor": ("EXTRACTR", "source extractor and version"),
    "pixscale": ("PIXSCALE", "[arcsec/px] mean pixel scale"),
    "fwhm_px": ("FWHMPX", "[px] median FWHM"),
    "fwhm_arcsec": ("FWHMAS", "[arcsec] median FWHM"),
    "bkg_median": ("BKGMED", "[adu] background median"),
    "bkg_rms": ("BKGRMS", "[adu] background rms"),
    "detect_threshold": ("DETTHR", "[sigma] extraction threshold"),
    "n_sources": ("NSOURCES", "number of sources"),
    "runner_version": ("HRUNVER", "hevelius-runner version"),
}


def catalog_path(image_path: str, catalog_dir: Optional[str] = None) -> str:
    """Sidecar path: ``<image stem>.cat.fits`` next to the image, or in ``catalog_dir``."""
    stem = os.path.splitext(os.path.basename(image_path))[0]
    directory = catalog_dir or os.path.dirname(image_path)
    return os.path.join(directory, stem + SUFFIX)


def write_catalog(
    path: str,
    detections: List[Dict[str, Any]],
    frame: Mapping[str, Any],
    wcs=None,
    source_image: Optional[str] = None,
) -> None:
    """Write the sidecar file atomically (temp file + rename)."""
    primary = fits.PrimaryHDU()
    hdr = primary.header
    if wcs is not None:
        hdr.update(wcs.to_header(relax=True))
    for key, (kw, comment) in FRAME_KEYWORDS.items():
        value = frame.get(key)
        if value is not None:
            hdr[kw] = (value, comment)
    if source_image:
        hdr["IMAGE"] = (os.path.basename(source_image)[:68], "source image file")

    cols = []
    n = len(detections)
    for name, fmt, unit in COLUMNS:
        if fmt == "J":
            arr = np.array([d.get(name) or 0 for d in detections], dtype=np.int32)
        else:
            dtype = np.float64 if fmt == "D" else np.float32
            arr = np.array([np.nan if d.get(name) is None else d[name] for d in detections], dtype=dtype)
        cols.append(fits.Column(name=name, format=fmt, unit=unit or None, array=arr if n else arr[:0]))
    table = fits.BinTableHDU.from_columns(cols, name="SOURCES")

    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    fits.HDUList([primary, table]).writeto(tmp, overwrite=True)
    os.replace(tmp, path)


def read_catalog(path: str):
    """Return ``(primary_header, table)``; ``table`` is an astropy FITS_rec."""
    with fits.open(path) as hdul:
        return hdul[0].header.copy(), hdul["SOURCES"].data.copy()
