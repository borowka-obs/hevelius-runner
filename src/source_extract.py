"""
Source extraction with SEP (Source Extractor as a Python library).

For each source: centroid, sky position and centroid error (when a WCS is
given), background subtracted aperture flux and instrumental magnitude, shape
(FWHM, elongation, a, b, theta), peak, SNR and flags. Aperture radius is ``aperture_fwhm`` x the frame's median FWHM, so
photometry adapts to seeing.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)

# Our flag on top of SEP's (which use bits 0x01..0x80).
FLAG_SATURATED = 0x1000

DEFAULTS = {
    "threshold": 5.0,        # sigma above background rms
    "min_area": 5,           # pixels
    "background_box": 128,   # pixels; SEP mesh size
    "background_filter": 3,  # mesh filter size
    "aperture_fwhm": 1.5,    # aperture radius in units of median FWHM
    "saturation": None,      # ADU; default from header SATURATE or 0.9 * max of the data type
    "max_sources": 0,        # 0 = keep all; else keep the brightest N
    "deblend_cont": 0.005,
}


def _sep():
    try:
        import sep  # pylint: disable=import-outside-toplevel
    except ImportError as e:
        raise ImportError("Source extraction needs the 'sep' package: pip install sep") from e
    return sep


def extract(
    data: np.ndarray,
    *,
    exptime: Optional[float] = None,
    wcs=None,
    cfg: Optional[Dict[str, Any]] = None,
    saturation: Optional[float] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Return ``(detections, stats)``.

    ``stats`` has ``bkg_median``, ``bkg_rms``, ``fwhm_median``, ``n_sources``
    and ``detect_threshold`` (matching the backend's frame_processing columns).
    """
    sep = _sep()
    opts = dict(DEFAULTS)
    opts.update({k: v for k, v in (cfg or {}).items() if v is not None})
    sat = opts["saturation"] if opts["saturation"] is not None else saturation

    data = np.ascontiguousarray(data, dtype=np.float32)
    box = int(opts["background_box"])
    flt = int(opts["background_filter"])
    bkg = sep.Background(data, bw=box, bh=box, fw=flt, fh=flt)
    sub = data - bkg.back()
    rms = float(bkg.globalrms)

    # Wide fields in the Milky Way have very many sources; raise SEP's limits.
    sep.set_extract_pixstack(max(300000, data.size // 10))
    sep.set_sub_object_limit(4096)

    objs = sep.extract(
        sub,
        float(opts["threshold"]),
        err=rms,
        minarea=int(opts["min_area"]),
        deblend_cont=float(opts["deblend_cont"]),
    )
    stats = {
        "bkg_median": float(bkg.globalback),
        "bkg_rms": rms,
        "fwhm_median": None,
        "n_sources": 0,
        "detect_threshold": float(opts["threshold"]),
    }
    if len(objs) == 0:
        return [], stats

    max_n = int(opts["max_sources"] or 0)
    if max_n and len(objs) > max_n:
        objs = objs[np.argsort(objs["flux"])[::-1][:max_n]]

    x, y = objs["x"], objs["y"]
    # Half-flux radius -> FWHM (exact for a Gaussian PSF).
    rmax = np.clip(6.0 * objs["a"], 3.0, 50.0)
    hfr, _ = sep.flux_radius(sub, x, y, rmax, 0.5, subpix=5)
    fwhm = 2.0 * hfr
    good = (objs["flag"] == 0) & np.isfinite(fwhm) & (fwhm > 0.5)
    fwhm_med = float(np.median(fwhm[good])) if good.any() else float(np.nanmedian(fwhm))
    if not math.isfinite(fwhm_med) or fwhm_med <= 0:
        fwhm_med = 3.0

    radius = max(1.5, float(opts["aperture_fwhm"]) * fwhm_med)
    flux, flux_err, aflag = sep.sum_circle(sub, x, y, radius, err=rms, gain=None, subpix=5)
    flags = objs["flag"].astype(np.int32) | aflag.astype(np.int32)
    if sat:
        flags = np.where(objs["peak"] + bkg.back()[np.clip(y.astype(int), 0, data.shape[0] - 1),
                                                     np.clip(x.astype(int), 0, data.shape[1] - 1)] >= sat,
                         flags | FLAG_SATURATED, flags)

    with np.errstate(divide="ignore", invalid="ignore"):
        snr = np.where(flux_err > 0, flux / flux_err, 0.0)
        t = exptime if exptime and exptime > 0 else 1.0
        mag = np.where(flux > 0, -2.5 * np.log10(flux / t), np.nan)
        mag_err = np.where(flux > 0, 1.0857 * flux_err / flux, np.nan)

    if wcs is not None:
        ra, dec = wcs.all_pix2world(x, y, 0)
        from astropy.wcs.utils import proj_plane_pixel_scales  # pylint: disable=import-outside-toplevel
        scale = float(np.mean(np.abs(proj_plane_pixel_scales(wcs.celestial)))) * 3600.0  # arcsec/px
    else:
        ra = dec = np.full(len(objs), np.nan)
        scale = float("nan")
    # 1-sigma centroid error (isotropic approximation), arcsec. RA error is on the sky (includes cos dec).
    pos_err = np.sqrt(np.clip((objs["errx2"] + objs["erry2"]) / 2.0, 0, None)) * scale
    elong = np.where(objs["b"] > 0, objs["a"] / objs["b"], np.nan)

    def f(v) -> Optional[float]:
        v = float(v)
        return v if math.isfinite(v) else None

    detections = []
    for i in range(len(objs)):
        detections.append({
            "x": float(x[i]),
            "y": float(y[i]),
            "ra": f(ra[i] % 360.0) if math.isfinite(ra[i]) else None,
            "dec": f(dec[i]),
            "ra_err": f(pos_err[i]),
            "dec_err": f(pos_err[i]),
            "flux": f(flux[i]),
            "flux_err": f(flux_err[i]),
            "mag_inst": f(mag[i]),
            "mag_err": f(mag_err[i]),
            "fwhm": f(fwhm[i]),
            "elongation": f(elong[i]),
            "a": f(objs["a"][i]),
            "b": f(objs["b"][i]),
            "theta": f(objs["theta"][i]),
            "peak": f(objs["peak"][i]),
            "snr": f(snr[i]),
            "flags": int(flags[i]),
        })

    stats["fwhm_median"] = fwhm_med
    stats["n_sources"] = len(detections)
    return detections, stats


def saturation_from_header(header, data_dtype_max: float = 65535.0) -> float:
    """``SATURATE`` keyword if present, else 90% of the 16-bit range."""
    try:
        if "SATURATE" in header:
            return float(header["SATURATE"])
    except (TypeError, ValueError):
        pass
    return 0.9 * data_dtype_max
