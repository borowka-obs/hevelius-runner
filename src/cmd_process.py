"""
``volumes process``: calibrate, plate solve and extract sources from light frames,
then upload the results to the backend (``POST /api/tasks/{task_id}/detections``).

Per frame:

1. find the task for the file (``/api/task-find-by-filename``); frames without a
   task are skipped (run ``volumes -a --tasks`` first)
2. skip frames the backend already has results for (unless ``--force``)
3. load pixels, apply matching master bias/dark/flat (:mod:`calibration`)
4. plate solve (:mod:`plate_solve`; header WCS, ASTAP or astrometry.net)
5. extract sources (:mod:`source_extract`)
6. upload the frame summary and all detections (or write CSV with ``--no-upload``)
"""

from __future__ import annotations

import csv
import logging
import os
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional

from api_client import APIClient
from calibration import LIGHT, FrameInfo, MasterLibrary, calibrate, load_image
from cmd_volumes import _collect_target_paths, _require_api, get_task_by_filename
from config_manager import ConfigManager
from console_color import DIM, GREEN, RED, YELLOW, color_segment
from plate_solve import SolveError, describe, solve
from source_extract import extract, saturation_from_header
from version import VERSION

logger = logging.getLogger(__name__)

DETECTION_FIELDS = ("x", "y", "ra", "decl", "flux", "flux_err", "mag_inst", "mag_err",
                    "fwhm", "a", "b", "theta", "peak", "snr", "flags")


def _c(code: str, text: str) -> str:
    return color_segment(code, text, sys.stdout)


def _tag(status: str) -> str:
    color = {"done": GREEN, "skipped": YELLOW, "failed": RED}.get(status, DIM)
    return f"[{_c(color, f'{status:<7}')}]"


def _write_csv(path: str, detections: List[Dict[str, Any]]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=DETECTION_FIELDS)
        w.writeheader()
        w.writerows(detections)


def process_frame(
    path: str,
    *,
    library: MasterLibrary,
    cfg: Dict[str, Any],
    work_dir: str,
) -> Dict[str, Any]:
    """Run calibration, solving and extraction on one file. Returns frame + detections."""
    t0 = time.monotonic()
    data, header = load_image(path)
    info = FrameInfo.from_header(path, header)
    if info.kind not in (None, LIGHT):
        raise ValueError(f"not a light frame (IMAGETYP={header.get('IMAGETYP')!r})")
    height, width = data.shape

    cal_cfg = cfg.get("calibration") or {}
    data, applied = calibrate(data, info, library, flat_subtract_bias=bool(cal_cfg.get("flat_subtract_bias")))

    solver_cfg = dict(cfg.get("solver") or {})
    frame: Dict[str, Any] = {"runner_version": VERSION, "calibration": ",".join(applied) or None}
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
        frame["solver"] = None

    detections, stats = extract(
        data,
        exptime=info.exptime,
        wcs=wcs,
        cfg=cfg.get("extraction") or {},
        saturation=saturation_from_header(header),
    )
    frame.update(stats)
    return {"frame": frame, "detections": detections, "seconds": time.monotonic() - t0}


def _summary(frame: Dict[str, Any]) -> str:
    parts = [f"cal={frame.get('calibration') or 'none'}"]
    if frame.get("solver"):
        parts.append(f"solver={frame['solver']}")
        parts.append(f"center={frame['ra']:.3f},{frame['decl']:+.3f}")
        parts.append(f"scale={frame['pixscale']:.2f}\"/px")
    else:
        parts.append(_c(YELLOW, "unsolved"))
    if frame.get("fwhm_median"):
        parts.append(f"fwhm={frame['fwhm_median']:.2f}px")
    parts.append(f"sources={frame.get('n_sources', 0)}")
    return " ".join(parts)


def cmd_volumes_process(cm: ConfigManager, args) -> int:
    """Entry point for ``hevelius-runner volumes process``."""
    cfg = cm.get_processing_config()
    if args.solver:
        cfg["solver"] = dict(cfg.get("solver") or {}, engine=args.solver)
    if args.allow_unsolved:
        cfg["allow_unsolved"] = True

    upload = not args.no_upload
    client: Optional[APIClient] = None
    if upload:
        code, client = _require_api(cm)
        if code != 0:
            return code
    elif not args.csv:
        print("--no-upload without --csv would throw the results away; add --csv DIR.", file=sys.stderr)
        return 1

    code, paths = _collect_target_paths(cm, args)
    if code != 0:
        return code
    if not paths:
        print("No image files found.")
        return 0

    cal_cfg = cfg.get("calibration") or {}
    masters_dir = cal_cfg.get("masters_dir")
    library = MasterLibrary.scan(
        os.path.expanduser(os.path.expandvars(str(masters_dir))) if masters_dir else None,
        temp_tolerance=float(cal_cfg.get("temp_tolerance", 2.0)),
    )
    counts = library.counts()
    if masters_dir:
        print(f"Masters in {masters_dir}: {counts['bias']} bias, {counts['dark']} dark, {counts['flat']} flat")
    else:
        print(_c(YELLOW, "processing.calibration.masters_dir not set: frames will not be calibrated"))

    work_dir = cfg.get("work_dir") or os.path.join(tempfile.gettempdir(), "hevelius-runner")
    work_dir = os.path.expanduser(os.path.expandvars(str(work_dir)))
    if args.csv:
        os.makedirs(args.csv, exist_ok=True)

    done = skipped = failed = 0
    total = len(paths)
    width = len(str(total))
    for idx, path in enumerate(paths, 1):
        prefix = f"[{idx:>{width}}/{total}] "
        task_id = None
        try:
            if client is not None:
                task = get_task_by_filename(client, os.path.basename(path))
                if task is None:
                    print(f"{prefix}{_tag('skipped')} {path}  {_c(DIM, 'no task (run volumes --tasks first)')}")
                    skipped += 1
                    continue
                task_id = task[0]
                if not args.force:
                    existing = client.get_detections(task_id, limit=1)
                    if existing.get("frame"):
                        print(f"{prefix}{_tag('skipped')} {path}  {_c(DIM, f'task_id={task_id} already processed')}")
                        skipped += 1
                        continue

            result = process_frame(path, library=library, cfg=cfg, work_dir=work_dir)
            frame, detections = result["frame"], result["detections"]

            if args.csv:
                stem = os.path.splitext(os.path.basename(path))[0]
                _write_csv(os.path.join(args.csv, stem + ".csv"), detections)
            if client is not None and task_id is not None:
                client.upload_detections(task_id, frame, detections,
                                         chunk_size=int(cfg.get("upload_chunk", 20000)))

            tid = f" task_id={task_id}" if task_id is not None else ""
            secs = _c(DIM, f"{result['seconds']:.1f}s")
            print(f"{prefix}{_tag('done')} {path}  {_summary(frame)}{tid} {secs}")
            done += 1
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.debug("Processing %s failed", path, exc_info=True)
            print(f"{prefix}{_tag('failed')} {path}  {_c(RED, str(e))}")
            failed += 1

    print()
    print(f"Processed: {_c(GREEN, str(done))}  skipped: {_c(YELLOW, str(skipped))}  "
          f"failed: {_c(RED if failed else GREEN, str(failed))}")
    return 0 if failed == 0 else 1
