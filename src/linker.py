"""
Moving-object linker: turns per-frame source catalogues into tracklets.

Design: ``doc/moving-object-linker.md`` in hevelius-backend. This module is the
on-site core (sections 4 and 5 of that document) and has no database or
network dependency: catalogue files in, field-nights and tracklets out.

Pipeline::

    frames = [load_catalog(p) for p in paths]
    for group in group_frames(frames, cfg):
        result = link_group(group, cfg)
        # result.tracklets, result.transients, result.stats

Glossary:

* **frame**: one image's source catalogue (``<stem>.cat.fits``) plus metadata.
* **field-night**: 3+ frames of the same field from one telescope and night.
* **transient**: a detection that is not at a fixed sky or sensor position.
* **tracklet**: transients from 3+ frames that fit uniform motion on the sky.

All geometry is in a gnomonic tangent plane (arcsec) around the group centre;
times are minutes since the group's first frame.
"""

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

import numpy as np
from scipy.spatial import cKDTree

logger = logging.getLogger(__name__)

LINKER_VERSION = "0.1.0"

# Bits in the catalogue ``flags`` column (SEP's own bits, plus FLAG_SATURATED
# from source_extract.py).
SEP_OBJ_TRUNC = 0x02
SEP_APER_TRUNC = 0x10
SEP_APER_HASMASKED = 0x20
FLAG_SATURATED = 0x1000

# Reasons a detection is not a transient (``LinkResult.reasons``).
REASON_TRANSIENT = 0
REASON_SKY_STATIC = 1
REASON_SENSOR_STATIC = 2
REASON_FLAGS = 3
REASON_EDGE = 4
REASON_SHARP = 5
REASON_LOW_SNR = 6
REASON_BRIGHT_STAR = 7


@dataclass
class LinkerConfig:
    """All tunables in one place. Units: arcsec, minutes, magnitudes."""

    # --- grouping (section 4)
    min_frames: int = 3
    min_arc_min: float = 15.0
    max_center_sep_deg: float = 0.7
    min_sources_frac: float = 0.33           # drop frames with < frac * group median sources
    exclude_filters: Tuple[str, ...] = ("ha", "h-alpha", "halpha", "oiii", "o3", "sii", "s2")
    site_longitude_deg: float = 0.0          # east positive; sets the "night" boundary (local noon)

    # --- stationary removal (section 5.1)
    r_static_min_arcsec: float = 1.0
    r_static_fwhm_frac: float = 0.5
    static_compare_frames: int = 4           # compare each frame with up to N others
    static_match_frac: float = 0.5           # static if matched in >= frac of compared frames
    r_sensor_px: float = 1.5
    sensor_static_min_frames: int = 2        # other frames with a source at the same pixel
    reject_flags: int = SEP_OBJ_TRUNC | SEP_APER_TRUNC | FLAG_SATURATED
    edge_margin_px: float = 10.0
    sharp_fwhm_frac: float = 0.5             # FWHM below frac * frame FWHM = cosmic ray / hot pixel
    min_snr: float = 5.0
    bright_snr: float = 5000.0               # static sources above this (or saturated) mask their surroundings
    bright_radius_fwhm: float = 4.0          # radius at bright_snr, grows with sqrt(snr / bright_snr)

    # --- linking (section 5.2 - 5.5)
    rate_min: float = 0.02                   # arcsec/min
    rate_max: float = 10.0                   # arcsec/min, before trailing clip
    k_trail: float = 2.0                     # rate_max <= k_trail * FWHM / exptime
    min_motion_sigma: float = 5.0            # anchor separation >= this many sigma
    n_sigma: float = 3.0
    r_tol_max: float = 15.0                  # arcsec, cap on prediction radius
    sigma_floor: float = 0.15                # arcsec, added in quadrature to centroid errors
    min_det: int = 3
    min_frac: float = 0.6                    # of frames the object should be on
    window_frames: int = 6
    window_minutes: float = 60.0
    max_anchor_pairs: int = 3
    chi2_max: float = 3.0
    rms_max: float = 1.0
    outlier_sigma: float = 3.0
    quad_arc_min: float = 120.0              # fit quadratic motion beyond this arc
    mag_std_max: float = 0.4
    elongated: float = 1.5                   # a/b above this must align with motion
    pa_tol_deg: float = 25.0

    def as_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["exclude_filters"] = list(self.exclude_filters)
        return d


# ---------------------------------------------------------------------------
# Frames and catalogues
# ---------------------------------------------------------------------------

SOURCE_COLUMNS = ("x", "y", "ra", "dec", "ra_err", "dec_err", "mag_inst", "mag_err",
                  "fwhm", "elongation", "theta", "snr", "flags")


@dataclass
class Frame:
    """One frame's catalogue and the metadata the linker needs."""

    frame_id: str
    mid_jd: float                          # UTC JD of mid-exposure
    sources: Dict[str, np.ndarray]         # SOURCE_COLUMNS -> arrays of equal length
    exptime: Optional[float] = None        # seconds
    filter: Optional[str] = None
    fwhm_px: Optional[float] = None
    pixscale: Optional[float] = None       # arcsec/px
    naxis1: Optional[int] = None
    naxis2: Optional[int] = None
    center_ra: Optional[float] = None
    center_dec: Optional[float] = None
    wcs: Any = None                        # astropy.wcs.WCS, optional
    path: Optional[str] = None

    @property
    def n(self) -> int:
        return len(self.sources["ra"])

    @property
    def fwhm_arcsec(self) -> Optional[float]:
        if self.fwhm_px and self.pixscale:
            return self.fwhm_px * self.pixscale
        return None


def _header_value(header: Mapping[str, Any], *keys: str):
    for k in keys:
        if k in header and header[k] not in (None, ""):
            return header[k]
    return None


def load_catalog(path: str, image_header: Optional[Mapping[str, Any]] = None, **overrides) -> Frame:
    """
    Read a ``<stem>.cat.fits`` sidecar (format in ``catalog.py``): WCS and frame
    keywords in the primary header, sources in the ``SOURCES`` extension.

    ``FILTER``, ``EXPTIME`` and the image size are taken from the catalogue
    header when present, otherwise from ``image_header`` (the source image's
    header). Keyword arguments override anything read.
    """
    from astropy.io import fits
    from astropy.wcs import WCS

    with fits.open(path) as hdul:
        hdr = hdul[0].header.copy()
        data = hdul["SOURCES"].data
        sources = {}
        for col in SOURCE_COLUMNS:
            if col in data.columns.names:
                sources[col] = np.asarray(data[col], dtype=np.int64 if col == "flags" else np.float64)
        if "mag_inst" not in sources and "mag" in data.columns.names:
            sources["mag_inst"] = np.asarray(data["mag"], dtype=np.float64)
    n = len(sources["ra"])
    for col in SOURCE_COLUMNS:
        if col not in sources:
            sources[col] = np.zeros(n, dtype=np.int64) if col == "flags" else np.full(n, np.nan)

    merged: Dict[str, Any] = dict(image_header or {})
    merged.update({k: hdr[k] for k in hdr.keys() if k})

    wcs = None
    try:
        if "CTYPE1" in hdr:
            import warnings
            with warnings.catch_warnings():
                # the catalogue's primary HDU has no image (NAXIS = 0); that is expected
                warnings.simplefilter("ignore")
                wcs = WCS(hdr, relax=True)
    except Exception as e:  # pragma: no cover - malformed headers
        logger.warning("%s: unusable WCS (%s)", path, e)

    naxis1 = _header_value(merged, "IMAGEW", "NAXIS1", "ZNAXIS1")
    naxis2 = _header_value(merged, "IMAGEH", "NAXIS2", "ZNAXIS2")
    # The catalogue's own primary HDU has NAXIS = 0; only trust the image's.
    if not naxis1 and image_header:
        naxis1 = _header_value(image_header, "NAXIS1")
        naxis2 = _header_value(image_header, "NAXIS2")

    frame = Frame(
        frame_id=os.path.basename(path),
        mid_jd=float(_header_value(merged, "MIDJD") or 0.0),
        sources=sources,
        exptime=_float_or_none(_header_value(merged, "EXPTIME", "EXPOSURE")),
        filter=_header_value(merged, "FILTER"),
        fwhm_px=_float_or_none(_header_value(merged, "FWHMPX")),
        pixscale=_float_or_none(_header_value(merged, "PIXSCALE")),
        naxis1=int(naxis1) if naxis1 else None,
        naxis2=int(naxis2) if naxis2 else None,
        wcs=wcs,
        path=path,
    )
    for k, v in overrides.items():
        setattr(frame, k, v)
    if not frame.mid_jd:
        raise ValueError(f"{path}: no mid-exposure time (MIDJD)")
    _fill_center(frame)
    return frame


def _float_or_none(v) -> Optional[float]:
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _fill_center(frame: Frame) -> None:
    if frame.center_ra is not None and frame.center_dec is not None:
        return
    if frame.wcs is not None and frame.naxis1 and frame.naxis2:
        ra, dec = frame.wcs.all_pix2world([[(frame.naxis1 - 1) / 2.0, (frame.naxis2 - 1) / 2.0]], 0)[0]
        frame.center_ra, frame.center_dec = float(ra), float(dec)
    elif frame.n:
        frame.center_ra, frame.center_dec = _mean_radec(frame.sources["ra"], frame.sources["dec"])
    if frame.pixscale is None and frame.wcs is not None:
        try:
            from astropy.wcs.utils import proj_plane_pixel_scales
            frame.pixscale = float(np.mean(proj_plane_pixel_scales(frame.wcs.celestial)) * 3600.0)
        except Exception:  # pragma: no cover
            pass
    if frame.fwhm_px is None and frame.n:
        f = frame.sources["fwhm"]
        f = f[np.isfinite(f) & (f > 0)]
        if len(f):
            frame.fwhm_px = float(np.median(f))


def _mean_radec(ra: np.ndarray, dec: np.ndarray) -> Tuple[float, float]:
    r, d = np.radians(ra), np.radians(dec)
    x, y, z = np.mean(np.cos(d) * np.cos(r)), np.mean(np.cos(d) * np.sin(r)), np.mean(np.sin(d))
    return float(np.degrees(np.arctan2(y, x)) % 360.0), float(np.degrees(np.arctan2(z, math.hypot(x, y))))


# ---------------------------------------------------------------------------
# Sky geometry
# ---------------------------------------------------------------------------

ARCSEC_PER_RAD = 206264.80624709636


def to_plane(ra, dec, ra0: float, dec0: float) -> Tuple[np.ndarray, np.ndarray]:
    """Gnomonic projection about (ra0, dec0); degrees in, arcsec out (xi east, eta north)."""
    ra, dec = np.radians(np.asarray(ra, dtype=float)), np.radians(np.asarray(dec, dtype=float))
    a0, d0 = math.radians(ra0), math.radians(dec0)
    cosc = math.sin(d0) * np.sin(dec) + math.cos(d0) * np.cos(dec) * np.cos(ra - a0)
    xi = np.cos(dec) * np.sin(ra - a0) / cosc
    eta = (math.cos(d0) * np.sin(dec) - math.sin(d0) * np.cos(dec) * np.cos(ra - a0)) / cosc
    return xi * ARCSEC_PER_RAD, eta * ARCSEC_PER_RAD


def from_plane(xi, eta, ra0: float, dec0: float) -> Tuple[np.ndarray, np.ndarray]:
    """Inverse of ``to_plane``; arcsec in, degrees out."""
    x = np.asarray(xi, dtype=float) / ARCSEC_PER_RAD
    y = np.asarray(eta, dtype=float) / ARCSEC_PER_RAD
    a0, d0 = math.radians(ra0), math.radians(dec0)
    rho = np.hypot(x, y)
    c = np.arctan(rho)
    with np.errstate(invalid="ignore", divide="ignore"):
        dec = np.arcsin(np.cos(c) * math.sin(d0) + np.where(rho > 0, y * np.sin(c) * math.cos(d0) / rho, 0.0))
    ra = a0 + np.arctan2(x * np.sin(c), rho * math.cos(d0) * np.cos(c) - y * math.sin(d0) * np.sin(c))
    return np.degrees(ra) % 360.0, np.degrees(dec)


def angular_sep_deg(ra1, dec1, ra2, dec2):
    r1, d1, r2, d2 = (np.radians(v) for v in (ra1, dec1, ra2, dec2))
    s = np.sin((d2 - d1) / 2) ** 2 + np.cos(d1) * np.cos(d2) * np.sin((r2 - r1) / 2) ** 2
    return np.degrees(2 * np.arcsin(np.sqrt(np.clip(s, 0, 1))))


# ---------------------------------------------------------------------------
# Grouping into field-nights (section 4)
# ---------------------------------------------------------------------------

@dataclass
class FieldNight:
    night: str                        # YYYY-MM-DD, evening date
    frames: List[Frame]               # sorted by time
    center_ra: float
    center_dec: float
    rejected: List[Tuple[str, str]] = field(default_factory=list)  # (frame_id, reason)

    @property
    def t0_jd(self) -> float:
        return self.frames[0].mid_jd

    @property
    def arc_min(self) -> float:
        return (self.frames[-1].mid_jd - self.frames[0].mid_jd) * 1440.0

    @property
    def filters(self) -> str:
        return ",".join(sorted({str(f.filter) for f in self.frames if f.filter}))


def night_of(jd: float, longitude_deg: float = 0.0) -> str:
    """Evening date of the night containing ``jd``: local mean solar time minus 12 h."""
    from astropy.time import Time
    shifted = jd + longitude_deg / 360.0 - 0.5
    return Time(shifted, format="jd", scale="utc").datetime.strftime("%Y-%m-%d")


def group_frames(frames: Iterable[Frame], cfg: Optional[LinkerConfig] = None) -> List[FieldNight]:
    """
    Split frames into field-nights: same night, field centres within
    ``max_center_sep_deg`` of each other (single-link), quality cuts applied.
    Groups that end up with fewer than ``min_frames`` frames or a shorter arc
    than ``min_arc_min`` are dropped. All frames are assumed to be from one
    telescope; call once per telescope.
    """
    cfg = cfg or LinkerConfig()
    excluded = {f.lower() for f in cfg.exclude_filters}
    by_night: Dict[str, List[Frame]] = {}
    for f in frames:
        if f.filter and str(f.filter).strip().lower() in excluded:
            logger.info("%s: filter %s excluded", f.frame_id, f.filter)
            continue
        if f.center_ra is None:
            _fill_center(f)
        if f.center_ra is None:
            logger.info("%s: no position, skipped", f.frame_id)
            continue
        by_night.setdefault(night_of(f.mid_jd, cfg.site_longitude_deg), []).append(f)

    groups: List[FieldNight] = []
    for night in sorted(by_night):
        fl = by_night[night]
        ras = np.array([f.center_ra for f in fl])
        decs = np.array([f.center_dec for f in fl])
        # single-link clustering by centre separation (union-find)
        parent = list(range(len(fl)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for i in range(len(fl)):
            sep = angular_sep_deg(ras[i], decs[i], ras[i + 1:], decs[i + 1:])
            for j in np.nonzero(sep <= cfg.max_center_sep_deg)[0]:
                parent[find(i)] = find(i + 1 + int(j))
        clusters: Dict[int, List[Frame]] = {}
        for i, f in enumerate(fl):
            clusters.setdefault(find(i), []).append(f)

        for members in clusters.values():
            members.sort(key=lambda f: f.mid_jd)
            rejected = []
            med = float(np.median([f.n for f in members]))
            keep = []
            for f in members:
                if f.n < cfg.min_sources_frac * med:
                    rejected.append((f.frame_id, f"few sources ({f.n} vs median {med:.0f})"))
                else:
                    keep.append(f)
            if len(keep) < cfg.min_frames:
                continue
            arc = (keep[-1].mid_jd - keep[0].mid_jd) * 1440.0
            if arc < cfg.min_arc_min:
                continue
            cra, cdec = _mean_radec(np.array([f.center_ra for f in keep]), np.array([f.center_dec for f in keep]))
            groups.append(FieldNight(night=night, frames=keep, center_ra=cra, center_dec=cdec, rejected=rejected))
    return groups


# ---------------------------------------------------------------------------
# Linking (section 5)
# ---------------------------------------------------------------------------

@dataclass
class Tracklet:
    detections: List[Tuple[int, int]]     # (frame index in group, source index in frame)
    epoch_jd: float
    ra: float                             # deg, at epoch
    dec: float
    rate_ra: float                        # arcsec/min, includes cos(dec)
    rate_dec: float
    n_det: int
    arc_min: float
    rms_arcsec: float
    chi2: float
    mag_mean: Optional[float]
    mag_std: Optional[float]
    score: float
    residuals: List[Tuple[float, float]] = field(default_factory=list)  # arcsec, per detection

    @property
    def rate(self) -> float:
        return math.hypot(self.rate_ra, self.rate_dec)

    @property
    def pa(self) -> float:
        """Position angle of motion, degrees east of north."""
        return math.degrees(math.atan2(self.rate_ra, self.rate_dec)) % 360.0


@dataclass
class LinkResult:
    group: FieldNight
    tracklets: List[Tracklet]
    transients: List[np.ndarray]          # per frame: indices of transient sources
    reasons: List[np.ndarray]             # per frame: REASON_* for every source
    mag_offsets: np.ndarray               # per frame: zero-point offset vs frame 0 (mag)
    rate_max: float
    stats: Dict[str, Any]


class _Prepared:
    """Per-group arrays in tangent-plane coordinates."""

    def __init__(self, group: FieldNight, cfg: LinkerConfig):
        self.group = group
        self.cfg = cfg
        self.t = np.array([(f.mid_jd - group.t0_jd) * 1440.0 for f in group.frames])
        self.xi: List[np.ndarray] = []
        self.eta: List[np.ndarray] = []
        self.sig: List[np.ndarray] = []
        for f in group.frames:
            xi, eta = to_plane(f.sources["ra"], f.sources["dec"], group.center_ra, group.center_dec)
            self.xi.append(xi)
            self.eta.append(eta)
            self.sig.append(_position_sigma(f, cfg))


def _position_sigma(f: Frame, cfg: LinkerConfig) -> np.ndarray:
    """1-sigma position error per source (arcsec), with a floor."""
    s = f.sources
    e = np.sqrt((np.nan_to_num(s["ra_err"], nan=0.0) ** 2 + np.nan_to_num(s["dec_err"], nan=0.0) ** 2) / 2.0)
    missing = ~(e > 0)
    if missing.any():
        fwhm = f.fwhm_arcsec or 3.0
        snr = np.where(np.isfinite(s["snr"]) & (s["snr"] > 0), s["snr"], 10.0)
        e = np.where(missing, 0.6 * fwhm / snr, e)
    return np.sqrt(e ** 2 + cfg.sigma_floor ** 2)


def effective_rate_max(group: FieldNight, cfg: LinkerConfig) -> float:
    """``rate_max`` clipped so objects stay point-like (trail <= k_trail * FWHM)."""
    limits = [cfg.rate_max]
    for f in group.frames:
        if f.exptime and f.fwhm_arcsec:
            limits.append(cfg.k_trail * f.fwhm_arcsec / (f.exptime / 60.0))
    return float(min(limits))


def _static_mask(p: _Prepared, cfg: LinkerConfig) -> Tuple[List[np.ndarray], np.ndarray]:
    """
    Reasons per source (sections 5.1.1 - 5.1.3) and per-frame magnitude offsets.

    Sky-static: a source has a counterpart within r_static in frames far enough
    in time that anything moving at >= rate_min would have left the radius.
    """
    frames = p.group.frames
    nf = len(frames)
    reasons = [np.zeros(f.n, dtype=np.int8) for f in frames]
    trees = [cKDTree(np.column_stack([p.xi[i], p.eta[i]])) if frames[i].n else None for i in range(nf)]
    fwhms = [f.fwhm_arcsec or 3.0 for f in frames]
    mag_offsets = np.zeros(nf)

    for i, f in enumerate(frames):
        if not f.n:
            continue
        r_static = max(cfg.r_static_min_arcsec, cfg.r_static_fwhm_frac * fwhms[i])
        dt_needed = r_static / cfg.rate_min
        far = [j for j in range(nf) if j != i and abs(p.t[j] - p.t[i]) >= dt_needed and trees[j] is not None]
        if not far:
            # Arc too short to separate the slowest movers from stars: use the most
            # distant frames only (closer ones would match a slow mover to itself).
            far = sorted((j for j in range(nf) if j != i and trees[j] is not None),
                         key=lambda j: -abs(p.t[j] - p.t[i]))[: cfg.static_compare_frames]
        elif len(far) > cfg.static_compare_frames:
            # spread the comparison frames over the available ones
            idx = np.linspace(0, len(far) - 1, cfg.static_compare_frames).round().astype(int)
            far = [far[k] for k in idx]
        pts = np.column_stack([p.xi[i], p.eta[i]])
        hits = np.zeros(f.n, dtype=int)
        for j in far:
            d, _ = trees[j].query(pts, k=1, distance_upper_bound=r_static)
            hits += np.isfinite(d)
        need = max(1, int(math.ceil(cfg.static_match_frac * len(far))))
        reasons[i][hits >= need] = REASON_SKY_STATIC

    # Zero-point offsets vs frame 0 from matched static sources (handles mixed filters, clouds).
    ref = 0
    for i in range(nf):
        if i == ref or trees[ref] is None or not frames[i].n:
            continue
        static = reasons[i] == REASON_SKY_STATIC
        if static.sum() < 5:
            continue
        pts = np.column_stack([p.xi[i][static], p.eta[i][static]])
        d, k = trees[ref].query(pts, k=1, distance_upper_bound=2.0)
        ok = np.isfinite(d)
        if ok.sum() >= 5:
            dm = frames[i].sources["mag_inst"][static][ok] - frames[ref].sources["mag_inst"][k[ok]]
            dm = dm[np.isfinite(dm)]
            if len(dm) >= 5:
                mag_offsets[i] = float(np.median(dm))

    # Sensor-static: same pixel in other frames (hot pixels, dust, amp glow).
    xy_trees = [cKDTree(np.column_stack([f.sources["x"], f.sources["y"]])) if f.n and np.isfinite(f.sources["x"]).all()
                else None for f in frames]
    for i, f in enumerate(frames):
        if xy_trees[i] is None:
            continue
        cand = reasons[i] == REASON_TRANSIENT
        if not cand.any():
            continue
        pts = np.column_stack([f.sources["x"][cand], f.sources["y"][cand]])
        hits = np.zeros(len(pts), dtype=int)
        for j in range(nf):
            if j == i or xy_trees[j] is None:
                continue
            # only frames where a sky-fixed source would have moved on the sensor (dithered)
            d, _ = xy_trees[j].query(pts, k=1, distance_upper_bound=cfg.r_sensor_px)
            hits += np.isfinite(d)
        idx = np.nonzero(cand)[0]
        reasons[i][idx[hits >= cfg.sensor_static_min_frames]] = REASON_SENSOR_STATIC

    # Per-detection masks.
    for i, f in enumerate(frames):
        s = f.sources
        r = reasons[i]
        free = r == REASON_TRANSIENT
        r[free & ((s["flags"].astype(np.int64) & cfg.reject_flags) != 0)] = REASON_FLAGS
        free = r == REASON_TRANSIENT
        r[free & np.isfinite(s["snr"]) & (s["snr"] < cfg.min_snr)] = REASON_LOW_SNR
        if f.fwhm_px:
            free = r == REASON_TRANSIENT
            r[free & np.isfinite(s["fwhm"]) & (s["fwhm"] < cfg.sharp_fwhm_frac * f.fwhm_px)] = REASON_SHARP
        if f.naxis1 and f.naxis2:
            m = cfg.edge_margin_px
            free = r == REASON_TRANSIENT
            edge = (s["x"] < m) | (s["y"] < m) | (s["x"] > f.naxis1 - 1 - m) | (s["y"] > f.naxis2 - 1 - m)
            r[free & edge] = REASON_EDGE
        # bright-star halos and spikes
        snr_b = np.where(np.isfinite(s["snr"]), s["snr"], 0.0)
        saturated = (s["flags"].astype(np.int64) & FLAG_SATURATED) != 0
        snr_b = np.where(saturated, np.maximum(snr_b, cfg.bright_snr), snr_b)
        bright = (reasons[i] == REASON_SKY_STATIC) & (snr_b >= cfg.bright_snr)
        free = r == REASON_TRANSIENT
        if bright.any() and free.any():
            radius = cfg.bright_radius_fwhm * fwhms[i] * np.sqrt(snr_b[bright] / cfg.bright_snr)
            bt = cKDTree(np.column_stack([p.xi[i][bright], p.eta[i][bright]]))
            fidx = np.nonzero(free)[0]
            near = bt.query_ball_point(np.column_stack([p.xi[i][fidx], p.eta[i][fidx]]), r=float(radius.max()))
            bx, by = p.xi[i][bright], p.eta[i][bright]
            for k, lst in zip(fidx, near):
                if lst:
                    d = np.hypot(bx[lst] - p.xi[i][k], by[lst] - p.eta[i][k])
                    if np.any(d < radius[lst]):
                        r[k] = REASON_BRIGHT_STAR
    return reasons, mag_offsets


def _windows(t: np.ndarray, cfg: LinkerConfig) -> List[List[int]]:
    """Overlapping windows of frame indices (section 5.3)."""
    n = len(t)
    out: List[List[int]] = []
    s = 0
    while True:
        e = s
        while e + 1 < n and (e + 1 - s) < cfg.window_frames and t[e + 1] - t[s] <= cfg.window_minutes:
            e += 1
        if e - s + 1 >= cfg.min_det:
            out.append(list(range(s, e + 1)))
        if e >= n - 1:
            break
        s = max(s + 1, s + (e - s + 1) // 2)
    if not out and n >= cfg.min_det:
        out.append(list(range(n)))
    # Longer baselines for slow movers: frames spread evenly over the whole arc,
    # and over each half of it. Extension (``_Linker.extend``) fills in the rest.
    if n > cfg.window_frames or (n and t[-1] - t[0] > cfg.window_minutes):
        for lo, hi in ((0, n - 1), (0, (n - 1) // 2), ((n - 1) // 2, n - 1)):
            k = min(cfg.window_frames, hi - lo + 1)
            if k >= cfg.min_det:
                idx = sorted(set(np.linspace(lo, hi, k).round().astype(int).tolist()))
                if idx not in out and len(idx) >= cfg.min_det:
                    out.append(idx)
    return out


def _fit(t: np.ndarray, x: np.ndarray, y: np.ndarray, s: np.ndarray, quad: bool):
    """Weighted LSQ of x(t), y(t); returns (coef_x, coef_y, t_ref, resid_x, resid_y, chi2_red)."""
    t_ref = float(np.average(t, weights=1 / s ** 2))
    dt = t - t_ref
    cols = [np.ones_like(dt), dt] + ([dt ** 2] if quad else [])
    A = np.column_stack(cols)
    w = 1.0 / s
    cx, *_ = np.linalg.lstsq(A * w[:, None], x * w, rcond=None)
    cy, *_ = np.linalg.lstsq(A * w[:, None], y * w, rcond=None)
    rx, ry = x - A @ cx, y - A @ cy
    dof = max(1, 2 * len(t) - 2 * A.shape[1])
    chi2 = float(np.sum((rx / s) ** 2 + (ry / s) ** 2) / dof)
    return cx, cy, t_ref, rx, ry, chi2


def _predict(cx, cy, t_ref, t):
    dt = np.asarray(t, dtype=float) - t_ref
    x = cx[0] + cx[1] * dt + (cx[2] * dt ** 2 if len(cx) > 2 else 0.0)
    y = cy[0] + cy[1] * dt + (cy[2] * dt ** 2 if len(cy) > 2 else 0.0)
    return x, y


class _Linker:
    def __init__(self, group: FieldNight, cfg: LinkerConfig):
        self.cfg = cfg
        self.group = group
        self.p = _Prepared(group, cfg)
        self.reasons, self.mag_offsets = _static_mask(self.p, cfg)
        self.transients = [np.nonzero(r == REASON_TRANSIENT)[0] for r in self.reasons]
        self.rate_max = effective_rate_max(group, cfg)
        self.trees: List[Optional[cKDTree]] = []
        for i in range(len(group.frames)):
            idx = self.transients[i]
            self.trees.append(cKDTree(np.column_stack([self.p.xi[i][idx], self.p.eta[i][idx]])) if len(idx) else None)

    # -- helpers ----------------------------------------------------------
    def _xy(self, fi: int, si: int) -> Tuple[float, float]:
        return float(self.p.xi[fi][si]), float(self.p.eta[fi][si])

    def _nearest(self, fi: int, x: float, y: float, r: float) -> Optional[int]:
        tree = self.trees[fi]
        if tree is None:
            return None
        d, k = tree.query([x, y], k=1, distance_upper_bound=r)
        if not np.isfinite(d):
            return None
        return int(self.transients[fi][k])

    def _on_chip(self, fi: int, x: float, y: float) -> bool:
        f = self.group.frames[fi]
        if f.wcs is None or not (f.naxis1 and f.naxis2):
            return True
        ra, dec = from_plane([x], [y], self.group.center_ra, self.group.center_dec)
        px, py = f.wcs.all_world2pix(ra, dec, 0)
        m = self.cfg.edge_margin_px
        return bool(m <= px[0] <= f.naxis1 - 1 - m and m <= py[0] <= f.naxis2 - 1 - m)

    # -- candidate generation (5.2) -----------------------------------------
    def candidates(self, window: List[int]) -> List[Dict[int, int]]:
        cfg, p = self.cfg, self.p
        pairs = [(window[0], window[-1])]
        if len(window) > 3:
            pairs += [(window[0], window[-2]), (window[1], window[-1])]
        pairs = pairs[: cfg.max_anchor_pairs]
        out: List[Dict[int, int]] = []
        for a, b in pairs:
            if self.trees[a] is None or self.trees[b] is None:
                continue
            dt = p.t[b] - p.t[a]
            if dt <= 0:
                continue
            ia = self.transients[a]
            pts_a = np.column_stack([p.xi[a][ia], p.eta[a][ia]])
            neigh = self.trees[b].query_ball_point(pts_a, r=self.rate_max * dt)
            ib = self.transients[b]
            for ka, lst in enumerate(neigh):
                if not lst:
                    continue
                sa = int(ia[ka])
                xa, ya = pts_a[ka]
                sig_a = p.sig[a][sa]
                for kb in lst:
                    sb = int(ib[kb])
                    xb, yb = p.xi[b][sb], p.eta[b][sb]
                    sig_b = p.sig[b][sb]
                    dist = math.hypot(xb - xa, yb - ya)
                    sig_ab = math.hypot(sig_a, sig_b)
                    if dist < max(cfg.rate_min * dt, cfg.min_motion_sigma * sig_ab):
                        continue
                    vx, vy = (xb - xa) / dt, (yb - ya) / dt
                    sig_v = sig_ab / dt
                    hits = {a: sa, b: sb}
                    for k in window:
                        if k in hits:
                            continue
                        dtk = p.t[k] - p.t[a]
                        px, py = xa + vx * dtk, ya + vy * dtk
                        r_tol = min(cfg.r_tol_max,
                                    cfg.n_sigma * math.sqrt(2 * sig_a ** 2 + (sig_v * dtk) ** 2) + cfg.sigma_floor)
                        s = self._nearest(k, px, py, r_tol)
                        if s is not None:
                            hits[k] = s
                    if len(hits) >= cfg.min_det:
                        out.append(hits)
        return out

    # -- fit and vet (5.4) --------------------------------------------------
    def evaluate(self, hits: Dict[int, int], check_frac: bool = True) -> Optional[Tracklet]:
        """Fit and vet; ``check_frac=False`` skips the detection-fraction test (before extension)."""
        cfg, p = self.cfg, self.p
        fis = np.array(sorted(hits))
        sis = np.array([hits[k] for k in fis])
        if len(fis) < cfg.min_det:
            return None
        t = p.t[fis]
        x = np.array([p.xi[f][s] for f, s in zip(fis, sis)])
        y = np.array([p.eta[f][s] for f, s in zip(fis, sis)])
        sg = np.array([p.sig[f][s] for f, s in zip(fis, sis)])
        arc = float(t[-1] - t[0])
        quad = arc > cfg.quad_arc_min and len(t) >= 5
        cx, cy, t_ref, rx, ry, chi2 = _fit(t, x, y, sg, quad)
        # one round of outlier rejection
        z = np.hypot(rx, ry) / sg
        worst = int(np.argmax(z))
        if z[worst] > cfg.outlier_sigma * math.sqrt(2) and len(t) - 1 >= cfg.min_det:
            keep = np.ones(len(t), dtype=bool)
            keep[worst] = False
            fis, sis, t, x, y, sg = fis[keep], sis[keep], t[keep], x[keep], y[keep], sg[keep]
            arc = float(t[-1] - t[0])
            quad = quad and len(t) >= 5
            cx, cy, t_ref, rx, ry, chi2 = _fit(t, x, y, sg, quad)
        rms = float(np.sqrt(np.mean(rx ** 2 + ry ** 2)))
        if chi2 > cfg.chi2_max or rms > cfg.rms_max:
            return None
        rate = math.hypot(cx[1], cy[1])
        if rate < cfg.rate_min or rate > self.rate_max:
            return None
        # total motion must be significant
        if rate * arc < cfg.min_motion_sigma * float(np.median(sg)) * math.sqrt(2):
            return None

        # fraction of frames where the object should be on chip: within the arc,
        # plus up to window_minutes either side (a real mover does not vanish)
        in_arc = [k for k in range(len(p.t))
                  if t[0] - cfg.window_minutes <= p.t[k] <= t[-1] + cfg.window_minutes]
        if in_arc and check_frac:
            px, py = _predict(cx, cy, t_ref, p.t[in_arc])
            expected = sum(1 for k, a, b in zip(in_arc, px, py) if self._on_chip(k, a, b))
            if expected and len(t) < cfg.min_frac * expected:
                return None

        # photometric consistency after per-frame zero-point offsets
        mags = np.array([self.group.frames[f].sources["mag_inst"][s] - self.mag_offsets[f] for f, s in zip(fis, sis)])
        good = np.isfinite(mags)
        mag_mean = float(np.mean(mags[good])) if good.any() else None
        mag_std = float(np.std(mags[good])) if good.sum() >= 2 else None
        if mag_std is not None and mag_std > cfg.mag_std_max:
            return None

        # shape consistency: elongated detections must align with the motion
        if not self._shape_ok(fis, sis, cx[1], cy[1]):
            return None

        snr = np.array([self.group.frames[f].sources["snr"][s] for f, s in zip(fis, sis)])
        snr_med = float(np.nanmedian(snr)) if np.isfinite(snr).any() else 5.0
        score = len(t) * (1.0 + math.log10(max(snr_med, 1.0))) / (1.0 + chi2)

        ra, dec = from_plane([cx[0]], [cy[0]], self.group.center_ra, self.group.center_dec)
        rate_ra, rate_dec = self._sky_rate(cx, cy, t_ref)
        return Tracklet(
            detections=[(int(f), int(s)) for f, s in zip(fis, sis)],
            epoch_jd=self.group.t0_jd + t_ref / 1440.0,
            ra=float(ra[0]), dec=float(dec[0]),
            rate_ra=rate_ra, rate_dec=rate_dec,
            n_det=len(t), arc_min=arc, rms_arcsec=rms, chi2=chi2,
            mag_mean=mag_mean, mag_std=mag_std, score=score,
            residuals=[(float(a), float(b)) for a, b in zip(rx, ry)],
        )

    def _sky_rate(self, cx, cy, t_ref) -> Tuple[float, float]:
        """Rate in a tangent plane at the object itself (RA*cos dec, Dec), arcsec/min."""
        x, y = _predict(cx, cy, t_ref, [t_ref - 0.5, t_ref + 0.5])
        ra, dec = from_plane(x, y, self.group.center_ra, self.group.center_dec)
        lx, ly = to_plane(ra, dec, float(ra[0]), float(dec[0]))
        return float(lx[1] - lx[0]), float(ly[1] - ly[0])

    def _shape_ok(self, fis, sis, vx, vy) -> bool:
        cfg = self.cfg
        n_checked = n_bad = 0
        for f, s in zip(fis, sis):
            fr = self.group.frames[f]
            el = fr.sources["elongation"][s]
            th = fr.sources["theta"][s]
            if not (np.isfinite(el) and np.isfinite(th)) or el < cfg.elongated or fr.wcs is None:
                continue
            # motion direction in this frame's pixel coordinates
            x0, y0 = self.p.xi[f][s], self.p.eta[f][s]
            ra, dec = from_plane([x0, x0 + vx], [y0, y0 + vy], self.group.center_ra, self.group.center_dec)
            px, py = fr.wcs.all_world2pix(ra, dec, 0)
            ang = math.atan2(py[1] - py[0], px[1] - px[0])
            diff = abs((math.degrees(ang - th) + 90.0) % 180.0 - 90.0)
            n_checked += 1
            if diff > cfg.pa_tol_deg:
                n_bad += 1
        return not (n_checked and n_bad * 2 > n_checked)

    # -- merging, extension, conflicts (5.3, 5.5) ---------------------------
    def extend(self, tr: Tracklet) -> Dict[int, int]:
        """Add detections in frames the tracklet's fit passes through (gap fill and chaining)."""
        cfg, p = self.cfg, self.p
        hits = dict(tr.detections)
        fis = np.array(sorted(hits))
        t = p.t[fis]
        x = np.array([p.xi[f][hits[f]] for f in fis])
        y = np.array([p.eta[f][hits[f]] for f in fis])
        sg = np.array([p.sig[f][hits[f]] for f in fis])
        quad = (t[-1] - t[0]) > cfg.quad_arc_min and len(t) >= 5
        cx, cy, t_ref, _, _, _ = _fit(t, x, y, sg, quad)
        span = max(t[-1] - t[0], 1.0)
        sig_v = float(np.median(sg)) * math.sqrt(2) / span
        for k in range(len(p.t)):
            if k in hits:
                continue
            dtk = min(abs(p.t[k] - t[0]), abs(p.t[k] - t[-1])) if not (t[0] <= p.t[k] <= t[-1]) else 0.0
            if dtk > cfg.window_minutes:
                continue
            px, py = _predict(cx, cy, t_ref, [p.t[k]])
            r_tol = min(cfg.r_tol_max, cfg.n_sigma * math.sqrt(2 * float(np.median(sg)) ** 2 + (sig_v * dtk) ** 2)
                        + cfg.sigma_floor)
            s = self._nearest(k, float(px[0]), float(py[0]), r_tol)
            if s is not None:
                hits[k] = s
        return hits

    def run(self) -> LinkResult:
        cfg = self.cfg
        raw: List[Dict[int, int]] = []
        windows = _windows(self.p.t, cfg)
        for w in windows:
            raw.extend(self.candidates(w))

        # merge candidates that share a detection (same object seen from overlapping windows/anchors)
        parent = list(range(len(raw)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        owner: Dict[Tuple[int, int], int] = {}
        for ci, h in enumerate(raw):
            for det in h.items():
                if det in owner:
                    parent[find(ci)] = find(owner[det])
                else:
                    owner[det] = ci
        merged: Dict[int, List[Dict[int, int]]] = {}
        for ci in range(len(raw)):
            merged.setdefault(find(ci), []).append(raw[ci])

        evaluated: List[Tracklet] = []
        for members in merged.values():
            best = self._best_combination(members)
            if best is None:
                continue
            ext = self.extend(best)
            final_tr = self.evaluate(ext) if len(ext) > best.n_det else None
            if final_tr is None or final_tr.n_det < best.n_det:
                final_tr = self.evaluate(dict(best.detections))
            if final_tr is not None:
                evaluated.append(final_tr)

        # conflict resolution: each detection in at most one tracklet
        evaluated.sort(key=lambda tr: -tr.score)
        claimed = set()
        final: List[Tracklet] = []
        for tr in evaluated:
            free = {f: s for f, s in tr.detections if (f, s) not in claimed}
            if len(free) < len(tr.detections):
                tr = self.evaluate(free) if len(free) >= cfg.min_det else None
                if tr is None:
                    continue
            final.append(tr)
            claimed.update(tr.detections)

        final.sort(key=lambda tr: tr.epoch_jd)
        stats = {
            "frames": len(self.group.frames),
            "sources": int(sum(f.n for f in self.group.frames)),
            "transients": int(sum(len(i) for i in self.transients)),
            "windows": len(windows),
            "candidates": len(raw),
            "tracklets": len(final),
            "rate_max": self.rate_max,
            "linker_version": LINKER_VERSION,
        }
        for name, code in (("sky_static", REASON_SKY_STATIC), ("sensor_static", REASON_SENSOR_STATIC),
                           ("flags", REASON_FLAGS), ("edge", REASON_EDGE), ("sharp", REASON_SHARP),
                           ("low_snr", REASON_LOW_SNR), ("bright_star", REASON_BRIGHT_STAR)):
            stats[name] = int(sum(int((r == code).sum()) for r in self.reasons))
        return LinkResult(self.group, final, self.transients, self.reasons, self.mag_offsets, self.rate_max, stats)

    def _best_combination(self, members: List[Dict[int, int]]) -> Optional[Tracklet]:
        """Union of the members' detections (one per frame, closest to a joint fit), else the best member."""
        union: Dict[int, set] = {}
        for h in members:
            for f, s in h.items():
                union.setdefault(f, set()).add(s)
        if all(len(v) == 1 for v in union.values()):
            tr = self.evaluate({f: next(iter(v)) for f, v in union.items()}, check_frac=False)
            if tr is not None:
                return tr
        results = [r for r in (self.evaluate(h, check_frac=False) for h in members) if r is not None]
        if not results:
            return None
        return max(results, key=lambda tr: tr.score)


def link_group(group: FieldNight, cfg: Optional[LinkerConfig] = None) -> LinkResult:
    """Stationary-source removal and linking for one field-night."""
    return _Linker(group, cfg or LinkerConfig()).run()


def tracklet_to_dict(tr: Tracklet, group: FieldNight) -> Dict[str, Any]:
    """JSON-ready tracklet, including each detection's catalogue values (for upload / ADES)."""
    dets = []
    for (fi, si), (rx, ry) in zip(tr.detections, tr.residuals or [(None, None)] * len(tr.detections)):
        f = group.frames[fi]
        s = f.sources
        dets.append({
            "frame": f.frame_id,
            "source_index": si,
            "mid_jd": f.mid_jd,
            "filter": f.filter,
            "x": float(s["x"][si]), "y": float(s["y"][si]),
            "ra": float(s["ra"][si]), "dec": float(s["dec"][si]),
            "ra_err": _f(s["ra_err"][si]), "dec_err": _f(s["dec_err"][si]),
            "mag_inst": _f(s["mag_inst"][si]), "mag_err": _f(s["mag_err"][si]),
            "snr": _f(s["snr"][si]), "fwhm": _f(s["fwhm"][si]),
            "resid_ra": rx, "resid_dec": ry,
        })
    return {
        "epoch_jd": tr.epoch_jd, "ra": tr.ra, "dec": tr.dec,
        "rate_ra": tr.rate_ra, "rate_dec": tr.rate_dec, "rate": tr.rate, "pa": tr.pa,
        "n_det": tr.n_det, "arc_min": tr.arc_min, "rms_arcsec": tr.rms_arcsec, "chi2": tr.chi2,
        "mag_mean": tr.mag_mean, "mag_std": tr.mag_std, "score": tr.score,
        "detections": dets,
    }


def _f(v) -> Optional[float]:
    v = float(v)
    return v if math.isfinite(v) else None
