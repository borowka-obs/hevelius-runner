"""
``volumes link``: find moving objects in source catalogues (``*.cat.fits``).

Reads the sidecar catalogues written by ``volumes process``, groups them into
field-nights and runs the moving-object linker (``linker.py``) on each.
Results are printed and, with ``--json``, written to a file for upload.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from typing import List

from console_color import DIM, GREEN, RED, YELLOW, color_segment
import linker

logger = logging.getLogger(__name__)

CATALOG_SUFFIX = ".cat.fits"


def _find_catalogs(args) -> List[str]:
    paths: List[str] = []
    if getattr(args, "file", None):
        paths.append(args.file)
    if getattr(args, "list", None):
        with open(args.list, encoding="utf-8") as fh:
            paths.extend(line.strip() for line in fh if line.strip())
    if getattr(args, "dir", None):
        for root, _dirs, files in os.walk(args.dir):
            paths.extend(os.path.join(root, f) for f in files if f.lower().endswith(CATALOG_SUFFIX))
    return sorted(set(paths))


def _config_from(cm, args) -> linker.LinkerConfig:
    cfg = linker.LinkerConfig()
    raw = getattr(cm, "raw", None) or {}
    overrides = dict(raw.get("linker") or {})
    for key, value in overrides.items():
        if hasattr(cfg, key):
            setattr(cfg, key, tuple(value) if key == "exclude_filters" else value)
        else:
            logger.warning("linker.%s: unknown option, ignored", key)
    if getattr(args, "longitude", None) is not None:
        cfg.site_longitude_deg = args.longitude
    return cfg


def cmd_volumes_link(cm, args) -> int:
    out = sys.stdout
    paths = _find_catalogs(args)
    if not paths:
        print(color_segment(YELLOW, "No catalogues found (use -f, -l or -d with *.cat.fits files).", out))
        return 1
    cfg = _config_from(cm, args)

    frames = []
    for p in paths:
        try:
            frames.append(linker.load_catalog(p))
        except Exception as e:
            print(f"{color_segment(RED, 'skip', out)} {p}: {e}")
    groups = linker.group_frames(frames, cfg)
    print(f"{len(frames)} catalogues, {color_segment(GREEN, str(len(groups)), out)} field-night(s) "
          f"{color_segment(DIM, f'(linker {linker.LINKER_VERSION})', out)}")

    report = {"linker_version": linker.LINKER_VERSION, "config": cfg.as_dict(), "groups": []}
    total = 0
    for g in groups:
        res = linker.link_group(g, cfg)
        total += len(res.tracklets)
        s = res.stats
        head = (f"\nNight {g.night}  RA {g.center_ra:8.4f}  Dec {g.center_dec:+8.4f}  "
                f"{len(g.frames)} frames over {g.arc_min:.0f} min  [{g.filters or '-'}]")
        print(head)
        print(color_segment(DIM, f"  sources {s['sources']}, transients {s['transients']}, "
                                 f"candidates {s['candidates']}, rate limit {res.rate_max:.2f}\"/min", out))
        for fid, why in g.rejected:
            print(f"  {color_segment(YELLOW, 'dropped', out)} {fid}: {why}")
        if not res.tracklets:
            print(color_segment(DIM, "  no tracklets", out))
        for i, tr in enumerate(res.tracklets, 1):
            mag = f"{tr.mag_mean:6.2f}" if tr.mag_mean is not None else "     -"
            print(f"  {color_segment(GREEN, f'#{i:<3}', out)} RA {tr.ra:9.5f} Dec {tr.dec:+9.5f}  "
                  f"{tr.rate:5.2f}\"/min PA {tr.pa:5.1f}  n={tr.n_det:<3} arc {tr.arc_min:5.1f} min  "
                  f"rms {tr.rms_arcsec:4.2f}\"  inst mag {mag}")
        report["groups"].append({
            "night": g.night,
            "center_ra": g.center_ra,
            "center_dec": g.center_dec,
            "t_start_jd": g.frames[0].mid_jd,
            "t_end_jd": g.frames[-1].mid_jd,
            "filters": g.filters,
            "frames": [f.path or f.frame_id for f in g.frames],
            "rejected": [{"frame": f, "reason": r} for f, r in g.rejected],
            "stats": s,
            "tracklets": [linker.tracklet_to_dict(tr, g) for tr in res.tracklets],
        })

    print(f"\n{color_segment(GREEN, str(total), out)} tracklet(s) in total.")
    if getattr(args, "json", None):
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=1)
        print(color_segment(DIM, f"Written {args.json}", out))
    return 0
