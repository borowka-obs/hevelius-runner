"""
``volumes process``: calibrate, plate solve and extract sources from light frames.

Per frame:

1. skip the frame if its catalogue sidecar already exists (unless ``--force``)
2. load pixels, apply matching master bias/dark/flat (:mod:`calibration`)
3. plate solve (:mod:`plate_solve`; header WCS, ASTAP or astrometry.net)
4. extract sources (:mod:`source_extract`)
5. write the full source list to ``<image stem>.cat.fits`` (:mod:`catalog`)
6. find the frame's task and upload the frame summary
   (``POST /api/tasks/{task_id}/analysis``); with ``--catalog-upload`` (or
   ``processing.upload_catalog: true``) also the gzipped catalogue
   (``PUT /api/tasks/{task_id}/analysis/catalog``). Off by default: the
   moving-object linker runs on the observatory PC and reads the sidecar files.

``--no-upload`` stops after step 5 and needs no backend.
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import time
from typing import Any, Dict, Mapping, Optional

from astropy.time import Time

from api_client import APIClient
from calibration import LIGHT, FrameInfo, MasterLibrary, calibrate, load_image
from catalog import catalog_path, write_catalog
from cmd_volumes import _collect_target_paths, _require_api, get_task_by_filename
from config_manager import ConfigManager
from console_color import DIM, GREEN, RED, YELLOW, color_segment
from plate_solve import SolveError, describe, hint_pixscale, solve
from source_extract import extract, saturation_from_header
from version import VERSION

logger = logging.getLogger(__name__)

# frame dict keys sent to POST /api/tasks/{task_id}/analysis
ANALYSIS_FIELDS = (
    "status", "mid_time_jd", "time_err_s", "catalog_path", "extractor", "n_sources",
    "fwhm_arcsec", "astrom_rms", "zero_point", "lim_mag", "phot_band",
    "runner_version", "solver", "calibration", "ra_center", "dec_center", "pixscale",
    "rotation", "fov_x", "fov_y", "wcs", "bkg_median", "bkg_rms", "fwhm_px", "detect_threshold",
)


def _c(code: str, text: str) -> str:
    return color_segment(code, text, sys.stdout)


def _tag(status: str) -> str:
    color = {"done": GREEN, "skipped": YELLOW, "failed": RED}.get(status, DIM)
    return f"[{_c(color, f'{status:<7}')}]"


def mid_exposure_jd(header: Mapping[str, Any], exptime: Optional[float]) -> float:
    """UTC JD of mid-exposure.

    NINA writes ``DATE-OBS`` as the exposure start and ``DATE-AVG`` as the midpoint;
    use ``DATE-AVG`` when present, else ``DATE-OBS + EXPTIME / 2``.
    """
    if header.get("DATE-AVG"):
        return float(Time(str(header["DATE-AVG"]).strip(), scale="utc").jd)
    if not header.get("DATE-OBS"):
        raise ValueError("no DATE-OBS in header")
    t = Time(str(header["DATE-OBS"]).strip(), scale="utc")
    return float(t.jd + (exptime or 0.0) / 2.0 / 86400.0)


def _extractor_name() -> str:
    try:
        import sep  # pylint: disable=import-outside-toplevel
        return f"sep {sep.__version__}"
    except ImportError:
        return "sep"


def process_frame(
    path: str,
    *,
    library: MasterLibrary,
    cfg: Dict[str, Any],
    work_dir: str,
    cat_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Calibrate, solve and extract one file; write its catalogue if ``cat_path`` is given.

    Returns ``{"frame": summary, "detections": [...], "seconds": float}``.
    """
    t0 = time.monotonic()
    data, header = load_image(path)
    info = FrameInfo.from_header(path, header)
    if info.kind not in (None, LIGHT):
        raise ValueError(f"not a light frame (IMAGETYP={header.get('IMAGETYP')!r})")
    height, width = data.shape

    frame: Dict[str, Any] = {
        "status": "ok",
        "runner_version": VERSION,
        "extractor": _extractor_name(),
        "mid_time_jd": mid_exposure_jd(header, info.exptime),
        "time_err_s": cfg.get("time_err_s"),
    }

    cal_cfg = cfg.get("calibration") or {}
    data, applied = calibrate(data, info, library, flat_subtract_bias=bool(cal_cfg.get("flat_subtract_bias")))
    frame["calibration"] = ",".join(applied) or None

    solver_cfg = dict(cfg.get("solver") or {})
    wcs = None
    try:
        solution = solve(path, data, header, solver_cfg, work_dir)
        wcs = solution.wcs
        frame["solver"] = solution.solver
        frame.update(describe(wcs, width, height))
    except SolveError as e:
        if not cfg.get("allow_unsolved"):
            raise
        logger.warning("%s: %s (continuing without WCS)", path, e)
        frame["status"] = "unsolved"
        frame["solver"] = None

    detections, stats = extract(
        data,
        exptime=info.exptime,
        wcs=wcs,
        cfg=cfg.get("extraction") or {},
        saturation=saturation_from_header(header),
    )
    frame["fwhm_px"] = stats.pop("fwhm_median")
    frame.update(stats)
    scale = frame.get("pixscale") or hint_pixscale(header, solver_cfg.get("pixscale"))
    if frame["fwhm_px"] and scale:
        frame["fwhm_arcsec"] = frame["fwhm_px"] * scale

    if cat_path:
        image_meta = {
            "exptime": info.exptime,
            "filter": str(header.get("FILTER")).strip() if header.get("FILTER") else None,
            "image_width": width,
            "image_height": height,
        }
        write_catalog(cat_path, detections, {**frame, **image_meta}, wcs=wcs, source_image=path)
        frame["catalog_path"] = cat_path
    return {"frame": frame, "detections": detections, "seconds": time.monotonic() - t0}


def _summary(frame: Dict[str, Any]) -> str:
    parts = [f"cal={frame.get('calibration') or 'none'}"]
    if frame.get("solver"):
        parts.append(f"solver={frame['solver']}")
        parts.append(f"center={frame['ra_center']:.3f},{frame['dec_center']:+.3f}")
        parts.append(f"scale={frame['pixscale']:.2f}\"/px")
    else:
        parts.append(_c(YELLOW, "unsolved"))
    if frame.get("fwhm_arcsec"):
        parts.append(f"fwhm={frame['fwhm_arcsec']:.1f}\"")
    elif frame.get("fwhm_px"):
        parts.append(f"fwhm={frame['fwhm_px']:.2f}px")
    parts.append(f"sources={frame.get('n_sources', 0)}")
    return " ".join(parts)


def cmd_volumes_process(cm: ConfigManager, args) -> int:
    """Entry point for ``hevelius-runner volumes process``."""
    cfg = cm.get_processing_config()
    if args.solver:
        cfg["solver"] = dict(cfg.get("solver") or {}, engine=args.solver)
    if args.allow_unsolved:
        cfg["allow_unsolved"] = True

    client: Optional[APIClient] = None
    if not args.no_upload:
        code, client = _require_api(cm)
        if code != 0:
            return code

    code, paths = _collect_target_paths(cm, args)
    if code != 0:
        return code
    paths = [p for p in paths if not p.lower().endswith(".cat.fits")]
    if not paths:
        print("No image files found.")
        return 0

    cal_cfg = cfg.get("calibration") or {}
    masters_dir = cal_cfg.get("masters_dir")
    masters_dir = os.path.expanduser(os.path.expandvars(str(masters_dir))) if masters_dir else None
    library = MasterLibrary.scan(masters_dir, temp_tolerance=float(cal_cfg.get("temp_tolerance", 2.0)))
    # Masters must not be processed as lights if they live under a scanned volume.
    if masters_dir:
        master_paths = {os.path.normcase(os.path.abspath(m.path)) for m in library.masters}
        paths = [p for p in paths if os.path.normcase(os.path.abspath(p)) not in master_paths]
        counts = library.counts()
        print(f"Masters in {masters_dir}: {counts['bias']} bias, {counts['dark']} dark, {counts['flat']} flat")
    else:
        print(_c(YELLOW, "processing.calibration.masters_dir not set: frames will not be calibrated"))

    work_dir = cfg.get("work_dir") or os.path.join(tempfile.gettempdir(), "hevelius-runner")
    work_dir = os.path.expanduser(os.path.expandvars(str(work_dir)))
    cat_dir = cfg.get("catalog_dir")
    cat_dir = os.path.expanduser(os.path.expandvars(str(cat_dir))) if cat_dir else None
    # Off by default: bandwidth from the observatory is limited and the linker runs on site.
    upload_catalog = bool(args.catalog_upload or cfg.get("upload_catalog"))

    done = skipped = failed = 0
    total = len(paths)
    width = len(str(total))
    for idx, path in enumerate(paths, 1):
        prefix = f"[{idx:>{width}}/{total}] "
        cat = catalog_path(path, cat_dir)
        wrote_catalog = False
        try:
            if os.path.exists(cat) and not args.force:
                print(f"{prefix}{_tag('skipped')} {path}  {_c(DIM, 'catalogue exists (use --force)')}")
                skipped += 1
                continue

            task_id = None
            if client is not None:
                task = get_task_by_filename(client, os.path.basename(path))
                if task is None:
                    print(f"{prefix}{_tag('skipped')} {path}  {_c(DIM, 'no task (run volumes --tasks first)')}")
                    skipped += 1
                    continue
                task_id = task[0]

            result = process_frame(path, library=library, cfg=cfg, work_dir=work_dir, cat_path=cat)
            frame = result["frame"]
            wrote_catalog = True

            if client is not None and task_id is not None:
                client.post_analysis(task_id, {k: frame.get(k) for k in ANALYSIS_FIELDS if frame.get(k) is not None})
                if upload_catalog:
                    client.put_analysis_catalog(task_id, cat)

            tid = f" task_id={task_id}" if task_id is not None else ""
            secs = _c(DIM, f"{result['seconds']:.1f}s")
            print(f"{prefix}{_tag('done')} {path}  {_summary(frame)}{tid} {secs}")
            done += 1
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.debug("Processing %s failed", path, exc_info=True)
            if wrote_catalog and client is not None and os.path.exists(cat):
                os.remove(cat)  # upload failed: let the next run retry this frame
            print(f"{prefix}{_tag('failed')} {path}  {_c(RED, str(e))}")
            failed += 1

    print()
    print(f"Processed: {_c(GREEN, str(done))}  skipped: {_c(YELLOW, str(skipped))}  "
          f"failed: {_c(RED if failed else GREEN, str(failed))}")
    return 0 if failed == 0 else 1
