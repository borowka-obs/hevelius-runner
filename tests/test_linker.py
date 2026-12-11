"""Tests for the moving-object linker (src/linker.py) on synthetic catalogues."""

import math

import numpy as np
import pytest

import linker as L

RA0, DEC0 = 150.0, -20.0
HW, HH = 4.13 / 2 * 3600, 2.75 / 2 * 3600        # half field, arcsec (Epsilon-180ED + ASI6200)
PIX = 1.55
T0 = 2461385.5                                 # 2026-12-11 00:00 UTC


def make_frames(seed=1, nstar=8000, nframes=8, cadence=6.0, movers=(), noise=150, exptime=300.0,
                hot_pixels=0, dither=20.0, missing=None, filt="L", ra0=RA0, dec0=DEC0, t0=T0,
                n_sources_scale=None):
    """
    Synthetic star field plus movers. ``movers`` = [(x0, y0, rate "/min, pa deg, mag)];
    ``missing`` = {mover index: [frame indices where it is not detected]}.
    Returns (frames, truth) where truth[m] = {frame index: source index}.
    """
    rng = np.random.default_rng(seed)
    sx = rng.uniform(-HW, HW, nstar)
    sy = rng.uniform(-HH, HH, nstar)
    smag = rng.uniform(-14, -6, nstar)
    hx = rng.uniform(100, 9400, hot_pixels)
    hy = rng.uniform(100, 6200, hot_pixels)
    missing = missing or {}
    frames, truth = [], [dict() for _ in movers]
    for k in range(nframes):
        tmin = k * cadence
        dx, dy = rng.normal(0, dither, 2)
        xs, ys, ms = [sx + rng.normal(0, 0.15, nstar)], [sy + rng.normal(0, 0.15, nstar)], [smag]
        n = nstar
        for mi, (x0, y0, rate, pa, mag) in enumerate(movers):
            if k in missing.get(mi, ()):
                continue
            vx, vy = rate * math.sin(math.radians(pa)), rate * math.cos(math.radians(pa))
            xs.append(np.array([x0 + vx * tmin + rng.normal(0, 0.15)]))
            ys.append(np.array([y0 + vy * tmin + rng.normal(0, 0.15)]))
            ms.append(np.array([mag]))
            truth[mi][k] = n
            n += 1
        xs.append(rng.uniform(-HW, HW, noise))
        ys.append(rng.uniform(-HH, HH, noise))
        ms.append(rng.uniform(-8.5, -7.5, noise))
        x, y, m = np.concatenate(xs), np.concatenate(ys), np.concatenate(ms)
        ra, dec = L.from_plane(x, y, ra0, dec0)
        px, py = (x + dx) / PIX + 4788, (y + dy) / PIX + 3194
        if hot_pixels:
            hra, hdec = L.from_plane((hx - 4788) * PIX - dx, (hy - 3194) * PIX - dy, ra0, dec0)
            ra, dec = np.concatenate([ra, hra]), np.concatenate([dec, hdec])
            px, py = np.concatenate([px, hx]), np.concatenate([py, hy])
            m = np.concatenate([m, np.full(hot_pixels, -9.0)])
        nn = len(ra)
        src = {
            "x": px, "y": py, "ra": ra, "dec": dec,
            "ra_err": np.full(nn, 0.2), "dec_err": np.full(nn, 0.2),
            "mag_inst": m + rng.normal(0, 0.03, nn), "mag_err": np.full(nn, 0.03),
            "fwhm": np.full(nn, 2.6), "elongation": np.full(nn, 1.1), "theta": np.zeros(nn),
            "snr": 10 ** (-0.4 * (m + 8)) * 8, "flags": np.zeros(nn, dtype=np.int64),
        }
        if n_sources_scale and k in n_sources_scale:
            keep = np.arange(nn) < int(nn * n_sources_scale[k])
            src = {c: v[keep] for c, v in src.items()}
        frames.append(L.Frame(frame_id=f"f{k:02d}", mid_jd=t0 + tmin / 1440.0, sources=src, exptime=exptime,
                              filter=filt, fwhm_px=2.6, pixscale=PIX, center_ra=ra0, center_dec=dec0,
                              naxis1=9576, naxis2=6388))
    return frames, truth


def found(result, truth_m):
    """Tracklet matching a mover's truth, or None."""
    want = set(truth_m.items())
    for tr in result.tracklets:
        if len(want & set(tr.detections)) >= 3:
            return tr
    return None


def test_plane_roundtrip():
    xi = np.array([0.0, 3600.0, -7000.0, 12000.0])
    eta = np.array([0.0, -2000.0, 5000.0, 9000.0])
    ra, dec = L.from_plane(xi, eta, 359.5, -60.0)
    x2, y2 = L.to_plane(ra, dec, 359.5, -60.0)
    assert np.allclose(x2, xi, atol=1e-6) and np.allclose(y2, eta, atol=1e-6)


def test_night_of_uses_local_noon():
    # 2026-12-11 02:00 UTC at 16 deg E is still the night of the 10th
    assert L.night_of(T0 + 2 / 24, 16.0) == "2026-12-10"
    assert L.night_of(T0 + 20 / 24, 16.0) == "2026-12-11"


def test_grouping_fields_nights_filters():
    a, _ = make_frames(seed=1, nstar=500, nframes=4)
    b, _ = make_frames(seed=2, nstar=500, nframes=4, ra0=RA0 + 5.0)               # other field
    c, _ = make_frames(seed=3, nstar=500, nframes=4, t0=T0 + 1.0)                 # next night
    ha, _ = make_frames(seed=4, nstar=500, nframes=4, filt="Ha", t0=T0 + 0.01)    # excluded filter
    short, _ = make_frames(seed=5, nstar=500, nframes=3, cadence=2.0, ra0=RA0 + 10)  # arc 4 min < 15
    cloud, _ = make_frames(seed=6, nstar=500, nframes=5, n_sources_scale={2: 0.1}, ra0=RA0 + 20)
    groups = L.group_frames(a + b + c + ha + short + cloud)
    sizes = sorted((g.night, round(g.center_ra), len(g.frames)) for g in groups)
    assert sizes == [("2026-12-10", 150, 4), ("2026-12-10", 155, 4), ("2026-12-10", 170, 4),
                     ("2026-12-11", 150, 4)]
    cg = [g for g in groups if round(g.center_ra) == 170][0]
    assert cg.rejected and cg.rejected[0][0] == "f02"


def test_links_typical_movers_and_nothing_else():
    movers = [(-1500, 300, 0.6, 30, -9.0), (2000, -1500, 1.2, 200, -8.5), (500, 1200, 0.3, 300, -8.0)]
    frames, truth = make_frames(movers=movers, hot_pixels=50)
    res = L.link_group(L.group_frames(frames)[0])
    for m in truth:
        tr = found(res, m)
        assert tr is not None
        assert set(tr.detections) == set(m.items())
        assert tr.rms_arcsec < 0.5
    assert len(res.tracklets) == len(movers)          # noise and hot pixels do not link
    assert res.stats["sensor_static"] >= 50 * 8 * 0.9
    tr = found(res, truth[0])
    assert tr.rate == pytest.approx(0.6, rel=0.03)
    assert tr.pa == pytest.approx(30, abs=2)


def test_rate_and_position_are_on_sky():
    frames, truth = make_frames(movers=[(0, 0, 1.0, 90, -9.0)], nstar=2000)
    tr = L.link_group(L.group_frames(frames)[0]).tracklets[0]
    # moving due east at 1"/min: RA*cos(dec) rate ~ +1, Dec rate ~ 0
    assert tr.rate_ra == pytest.approx(1.0, abs=0.03)
    assert tr.rate_dec == pytest.approx(0.0, abs=0.03)
    t_min = (tr.epoch_jd - T0) * 1440
    ra, dec = L.from_plane([t_min * 1.0], [0.0], RA0, DEC0)
    assert L.angular_sep_deg(tr.ra, tr.dec, ra[0], dec[0]) * 3600 < 0.3


def test_missing_detections_and_anchor_dropout():
    movers = [(-1000, 0, 0.7, 120, -9.0), (1000, 500, 0.5, 10, -9.0)]
    frames, truth = make_frames(movers=movers, missing={0: [0], 1: [3, 7]})
    res = L.link_group(L.group_frames(frames)[0])
    assert set(found(res, truth[0]).detections) == set(truth[0].items())
    assert set(found(res, truth[1]).detections) == set(truth[1].items())


def test_long_sequence_chains_windows():
    # 30 frames over ~3 h: several windows, one tracklet per mover with all detections
    movers = [(-3000, 0, 0.6, 80, -9.0), (2000, -1000, 0.05, 45, -9.0)]
    frames, truth = make_frames(movers=movers, nframes=30, cadence=6.0, nstar=4000)
    res = L.link_group(L.group_frames(frames)[0])
    assert res.stats["windows"] > 3
    for m in truth:
        tr = found(res, m)
        assert tr is not None, m
        assert tr.n_det >= 0.9 * len(m)
    assert len(res.tracklets) == 2


def test_slow_mover_with_short_arc_is_not_linked():
    # 0.05"/min over 42 min = 2": indistinguishable from a star, should not produce a tracklet
    frames, truth = make_frames(movers=[(0, 0, 0.05, 45, -9.0)])
    res = L.link_group(L.group_frames(frames)[0])
    assert res.tracklets == []


def test_trailing_clip_and_misaligned_elongation():
    g = L.group_frames(make_frames(movers=[(0, 0, 1.0, 90, -9.0)], nstar=1000)[0])[0]
    # FWHM 2.6 px * 1.55 = 4.03"; 300 s -> rate_max = 2 * 4.03 / 5 = 1.61"/min
    assert L.effective_rate_max(g, L.LinkerConfig()) == pytest.approx(1.612, abs=0.01)
    frames, truth = make_frames(movers=[(0, 0, 1.4, 90, -9.0)], nstar=1000)
    from astropy.wcs import WCS
    for f in frames:
        w = WCS(naxis=2)
        w.wcs.ctype = ["RA---TAN", "DEC--TAN"]
        w.wcs.crval = [RA0, DEC0]
        w.wcs.crpix = [4789, 3195]
        w.wcs.cdelt = [-PIX / 3600, PIX / 3600]
        f.wcs = w
    for k, si in truth[0].items():
        frames[k].sources["elongation"][si] = 3.0
        frames[k].sources["theta"][si] = math.pi / 2      # along pixel y = north; motion is east
    assert L.link_group(L.group_frames(frames)[0]).tracklets == []
    for k, si in truth[0].items():
        frames[k].sources["theta"][si] = 0.0              # along pixel x = east-west: consistent
    assert len(L.link_group(L.group_frames(frames)[0]).tracklets) == 1


def test_load_catalog_roundtrip(tmp_path):
    from astropy.io import fits
    from astropy.wcs import WCS
    frames, truth = make_frames(movers=[(0, 0, 0.6, 30, -9.0)], nstar=300, nframes=1)
    f = frames[0]
    w = WCS(naxis=2)
    w.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    w.wcs.crval = [RA0, DEC0]
    w.wcs.crpix = [4789, 3195]
    w.wcs.cdelt = [-PIX / 3600, PIX / 3600]
    hdr = w.to_header()
    hdr["MIDJD"] = f.mid_jd
    hdr["FWHMPX"] = 2.6
    hdr["EXPTIME"] = 300.0
    hdr["FILTER"] = "L"
    hdr["IMAGEW"] = 9576
    hdr["IMAGEH"] = 6388
    cols = [fits.Column(name=c, format="J" if c == "flags" else "D", array=f.sources[c])
            for c in L.SOURCE_COLUMNS]
    path = tmp_path / "x.cat.fits"
    fits.HDUList([fits.PrimaryHDU(header=hdr), fits.BinTableHDU.from_columns(cols, name="SOURCES")]).writeto(path)
    g = L.load_catalog(str(path))
    assert g.n == f.n and g.exptime == 300.0 and g.filter == "L" and g.naxis1 == 9576
    assert g.center_ra == pytest.approx(RA0, abs=1e-3) and g.center_dec == pytest.approx(DEC0, abs=1e-3)
    assert g.pixscale == pytest.approx(PIX, rel=1e-3)
    assert np.allclose(g.sources["ra"], f.sources["ra"])


def test_tracklet_dict_is_json_ready():
    import json
    frames, truth = make_frames(movers=[(0, 0, 0.6, 30, -9.0)], nstar=1000)
    g = L.group_frames(frames)[0]
    res = L.link_group(g)
    d = L.tracklet_to_dict(res.tracklets[0], g)
    json.dumps(d)
    assert len(d["detections"]) == 8 and d["detections"][0]["frame"] == "f00"


def test_heavy_noise_gives_no_false_tracklets():
    movers = [(-2000, 500, 0.3, 200, -9.0), (2500, -800, 1.0, 45, -9.0)]
    frames, truth = make_frames(seed=7, nstar=20000, noise=5000, movers=movers)
    res = L.link_group(L.group_frames(frames)[0])
    assert res.stats["transients"] > 35000
    assert all(found(res, m) for m in truth)
    assert len(res.tracklets) == len(movers)


def _write_catalog(path, f):
    from astropy.io import fits
    from astropy.wcs import WCS
    w = WCS(naxis=2)
    w.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    w.wcs.crval = [RA0, DEC0]
    w.wcs.crpix = [4789, 3195]
    w.wcs.cdelt = [-PIX / 3600, PIX / 3600]
    hdr = w.to_header()
    hdr["MIDJD"] = f.mid_jd
    hdr["FWHMPX"] = 2.6
    hdr["EXPTIME"] = 300.0
    hdr["FILTER"] = "L"
    hdr["IMAGEW"] = 9576
    hdr["IMAGEH"] = 6388
    cols = [fits.Column(name=c, format="J" if c == "flags" else "D", array=f.sources[c]) for c in L.SOURCE_COLUMNS]
    fits.HDUList([fits.PrimaryHDU(header=hdr), fits.BinTableHDU.from_columns(cols, name="SOURCES")]).writeto(path)


def test_volumes_link_cli(tmp_path, runner_mod, capsys):
    import json
    frames, truth = make_frames(movers=[(-1500, 300, 0.6, 30, -9.0)], nstar=2000)
    d = tmp_path / "night"
    d.mkdir()
    for f in frames:
        _write_catalog(d / f"{f.frame_id}.cat.fits", f)
    cfg = tmp_path / "config.yaml"
    cfg.write_text("linker:\n  min_det: 4\n", encoding="utf-8")
    out = tmp_path / "tracklets.json"
    rc = runner_mod.main(["-c", str(cfg), "volumes", "link", "-d", str(d), "--json", str(out)])
    assert rc == 0
    text = capsys.readouterr().out
    assert "1 field-night" in text and "1 tracklet(s) in total" in text
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["config"]["min_det"] == 4
    tr = report["groups"][0]["tracklets"][0]
    assert tr["n_det"] == 8 and abs(tr["rate"] - 0.6) < 0.03
