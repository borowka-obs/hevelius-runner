"""Tests for `volumes process`: calibration, plate solve helpers, source extraction."""

import os

import numpy as np
import pytest
from astropy.io import fits
from astropy.wcs import WCS

import calibration
import catalog
import cmd_process
import plate_solve
import source_extract
from cmd_process import mid_exposure_jd, process_frame

SHAPE = (300, 400)  # (height, width)
STARS = [(50.3, 60.7, 20000.0), (200.1, 150.4, 8000.0), (320.6, 240.2, 3000.0), (120.0, 250.0, 12000.0)]


def _stars_image(sigma=1.5, bkg=500.0, noise=5.0, seed=1):
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:SHAPE[0], 0:SHAPE[1]]
    img = np.full(SHAPE, bkg, dtype=np.float64)
    for x, y, flux in STARS:
        img += flux / (2 * np.pi * sigma ** 2) * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * sigma ** 2))
    img += rng.normal(0, noise, SHAPE)
    return img.astype(np.float32)


def _wcs_header():
    w = WCS(naxis=2)
    w.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    w.wcs.crval = [243.25, -19.3]
    w.wcs.crpix = [200.5, 150.5]
    scale = 1.55 / 3600.0
    w.wcs.cd = [[-scale, 0.0], [0.0, scale]]
    return w.to_header()


def _light_header(**kw):
    h = fits.Header()
    h["IMAGETYP"] = "LIGHT"
    h["EXPTIME"] = 60.0
    h["GAIN"] = 100
    h["OFFSET"] = 30
    h["XBINNING"] = 1
    h["CCD-TEMP"] = -10.0
    h["FILTER"] = "L"
    h["DATE-OBS"] = "2026-06-12T19:38:51"
    for k, v in kw.items():
        h[k] = v
    return h


def _write(path, data, header):
    fits.PrimaryHDU(data=data, header=header).writeto(path, overwrite=True)
    return str(path)


# --- calibration ------------------------------------------------------------

@pytest.mark.parametrize("imagetyp,name,expected", [
    ("Master Dark", "x.fits", "dark"),
    ("BIAS", "x.fits", "bias"),
    ("Master Flat", "x.fits", "flat"),
    ("LIGHT", "x.fits", "light"),
    ("DARKFLAT", "x.fits", None),
    ("", "masterDark_60s.xisf", "dark"),
    ("", "2026-01-01_flat_L.fits", "flat"),
    ("", "M31_L_0001.fits", None),
])
def test_frame_type(imagetyp, name, expected):
    assert calibration.frame_type({"IMAGETYP": imagetyp}, name) == expected


def test_master_matching_and_calibration(tmp_path):
    masters = tmp_path / "masters"
    masters.mkdir()
    bias = np.full(SHAPE, 100.0, np.float32)
    dark60 = np.full(SHAPE, 130.0, np.float32)
    flat = np.full(SHAPE, 20000.0, np.float32)
    flat[:, :200] = 10000.0  # left half gets half the light
    _write(masters / "bias.fits", bias, _light_header(IMAGETYP="Master Bias", EXPTIME=0.0))
    _write(masters / "dark60.fits", dark60, _light_header(IMAGETYP="Master Dark"))
    _write(masters / "dark300.fits", np.full(SHAPE, 250.0, np.float32),
           _light_header(IMAGETYP="Master Dark", EXPTIME=300.0))
    _write(masters / "dark_warm.fits", dark60, _light_header(IMAGETYP="Master Dark", **{"CCD-TEMP": 0.0}))
    _write(masters / "flat_R.fits", flat, _light_header(IMAGETYP="Master Flat", FILTER="R"))
    _write(masters / "flat_L.fits", flat, _light_header(IMAGETYP="Master Flat"))
    _write(masters / "flat_L_gain0.fits", flat, _light_header(IMAGETYP="Master Flat", GAIN=0))

    lib = calibration.MasterLibrary.scan(str(masters))
    assert lib.counts() == {"bias": 1, "dark": 3, "flat": 3}

    light = calibration.FrameInfo.from_header("l.fits", _light_header())
    found = lib.find(light)
    assert os.path.basename(found["dark"].path) == "dark60.fits"
    assert os.path.basename(found["flat"].path) == "flat_L.fits"

    # Same-exposure dark: subtract dark, divide by normalized flat.
    raw = np.full(SHAPE, 1130.0, np.float32)
    out, applied = calibration.calibrate(raw, light, lib)
    assert applied == ["dark", "flat"]
    med = np.median(flat)  # 15000 -> left 0.667, right 1.333
    assert out[0, 0] == pytest.approx(1000.0 / (10000.0 / med))
    assert out[0, 399] == pytest.approx(1000.0 / (20000.0 / med))

    # 120 s light: no exact dark; nearest is 60 s, scaled via bias.
    light120 = calibration.FrameInfo.from_header("l.fits", _light_header(EXPTIME=120.0, FILTER="Ha"))
    out, applied = calibration.calibrate(raw, light120, lib)
    assert applied == ["bias", "dark"]
    assert out[5, 5] == pytest.approx(1130.0 - 100.0 - 30.0 * 2)


def test_normalized_float_master_is_rescaled(tmp_path):
    # Siril writes 32-bit float masters in [0, 1].
    p = _write(tmp_path / "master_dark.fits", np.full(SHAPE, 0.002, np.float32),
               _light_header(IMAGETYP="Master Dark"))
    data, _ = calibration.load_image(p)
    assert data[0, 0] == pytest.approx(0.002 * 65535, rel=1e-5)
    # 16-bit and un-normalized float data are left alone.
    p2 = _write(tmp_path / "light.fits", np.full(SHAPE, 1234, np.uint16), _light_header())
    assert calibration.load_image(p2)[0][0, 0] == 1234.0


def test_xisf_master_loads_writable_and_rescaled(tmp_path):
    xisf = pytest.importorskip("xisf")
    p = str(tmp_path / "master_dark.xisf")
    meta = {"FITSKeywords": {"IMAGETYP": [{"value": "Master Dark", "comment": ""}]}}
    xisf.XISF.write(p, np.full((30, 40, 1), 0.002, np.float32), creator_app="test", image_metadata=meta)
    data, header = calibration.load_image(p)
    assert data.shape == (30, 40)
    assert data.flags.writeable
    assert data[0, 0] == pytest.approx(0.002 * 65535, rel=1e-5)
    assert calibration.frame_type(header, p) == "dark"


def test_calibrate_without_masters():
    lib = calibration.MasterLibrary()
    light = calibration.FrameInfo.from_header("l.fits", _light_header())
    data = np.ones(SHAPE, np.float32)
    out, applied = calibration.calibrate(data, light, lib)
    assert applied == []
    assert np.array_equal(out, data)


# --- plate solving helpers --------------------------------------------------

def test_hints():
    assert plate_solve.hint_radec({"RA": 243.25, "DEC": -19.3}) == (243.25, -19.3)
    ra, dec = plate_solve.hint_radec({"OBJCTRA": "16 13 00", "OBJCTDEC": "-19 18 00"})
    assert ra == pytest.approx(243.25)
    assert dec == pytest.approx(-19.3)
    assert plate_solve.hint_pixscale({"XPIXSZ": 3.76, "FOCALLEN": 500}) == pytest.approx(1.551, abs=1e-3)
    assert plate_solve.hint_pixscale({}, 2.0) == 2.0
    assert plate_solve.hint_pixscale({}) is None


def test_wcs_from_header_and_describe():
    assert plate_solve.wcs_from_header(_light_header()) is None
    h = _light_header()
    h.update(_wcs_header())
    w = plate_solve.wcs_from_header(h)
    assert w is not None
    d = plate_solve.describe(w, SHAPE[1], SHAPE[0])
    assert d["ra_center"] == pytest.approx(243.25, abs=1e-6)
    assert d["dec_center"] == pytest.approx(-19.3, abs=1e-6)
    assert d["pixscale"] == pytest.approx(1.55, rel=1e-6)
    assert d["fov_x"] == pytest.approx(1.55 * 400 / 3600)
    assert d["wcs"]["CTYPE1"] == "RA---TAN"


def test_read_astap_style_wcs_file(tmp_path):
    # ASTAP writes bare 80-char header cards; astrometry.net a FITS file. Both must parse.
    hdr = _wcs_header()
    p = tmp_path / "astap.wcs"
    p.write_text(hdr.tostring(sep="\n"), encoding="ascii")
    assert plate_solve._read_wcs_file(str(p)).wcs.crval[0] == pytest.approx(243.25)
    p2 = tmp_path / "anet.wcs"
    fits.PrimaryHDU(header=hdr).writeto(p2)
    assert plate_solve._read_wcs_file(str(p2)).wcs.crval[1] == pytest.approx(-19.3)


def test_solve_header_engine_without_wcs_fails():
    with pytest.raises(plate_solve.SolveError):
        plate_solve.solve("x.fits", np.zeros(SHAPE, np.float32), _light_header(), {"engine": "header"}, "/tmp")


def test_solve_astap_missing_binary():
    with pytest.raises(plate_solve.SolveError, match="ASTAP not found"):
        plate_solve.solve("x.fits", np.zeros(SHAPE, np.float32), _light_header(),
                          {"engine": "astap", "astap_path": "/nonexistent/astap"}, "/tmp")


# --- source extraction -------------------------------------------------------

def test_extract_finds_stars():
    img = _stars_image()
    h = _light_header()
    h.update(_wcs_header())
    w = plate_solve.wcs_from_header(h)
    dets, stats = source_extract.extract(img, exptime=60.0, wcs=w, cfg={"background_box": 64})
    assert stats["n_sources"] == len(dets)
    assert len(dets) == 4
    assert stats["bkg_median"] == pytest.approx(500.0, abs=2.0)
    # FWHM of a sigma=1.5 Gaussian is 3.53 px.
    assert stats["fwhm_median"] == pytest.approx(2.3548 * 1.5, rel=0.15)
    for x, y, flux in STARS:
        d = min(dets, key=lambda d: (d["x"] - x) ** 2 + (d["y"] - y) ** 2)
        assert d["x"] == pytest.approx(x, abs=0.1)
        assert d["y"] == pytest.approx(y, abs=0.1)
        assert d["flux"] == pytest.approx(flux, rel=0.1)
        assert d["snr"] > 20
        ra, dec = w.all_pix2world([[x, y]], 0)[0]
        assert d["ra"] == pytest.approx(ra, abs=0.5 / 3600)
        assert d["dec"] == pytest.approx(dec, abs=0.5 / 3600)
        assert 0 < d["ra_err"] < 0.1  # arcsec; bright, well sampled stars
        assert d["elongation"] == pytest.approx(1.0, abs=0.15)
    bright = max(dets, key=lambda d: d["flux"])
    assert bright["mag_inst"] == pytest.approx(-2.5 * np.log10(bright["flux"] / 60.0))


def test_extract_max_sources_and_saturation():
    img = _stars_image()
    dets, _ = source_extract.extract(img, cfg={"background_box": 64, "max_sources": 2}, saturation=1300.0)
    assert len(dets) == 2
    assert all(d["ra"] is None for d in dets)
    assert all(d["flags"] & source_extract.FLAG_SATURATED for d in dets)


# --- whole frame ---------------------------------------------------------------

def test_process_frame_end_to_end(tmp_path):
    masters = tmp_path / "masters"
    masters.mkdir()
    _write(masters / "dark.fits", np.full(SHAPE, 100.0, np.float32), _light_header(IMAGETYP="Master Dark"))
    h = _light_header()
    h.update(_wcs_header())
    light = _write(tmp_path / "light.fits", _stars_image() + 100.0, h)

    lib = calibration.MasterLibrary.scan(str(masters))
    cat = str(tmp_path / "light.cat.fits")
    res = process_frame(light, library=lib, cfg={"solver": {"engine": "header"},
                                                 "extraction": {"background_box": 64}},
                        work_dir=str(tmp_path / "work"), cat_path=cat)
    frame = res["frame"]
    assert frame["status"] == "ok"
    assert frame["calibration"] == "dark"
    assert frame["solver"] == "header"
    assert frame["n_sources"] == 4
    assert frame["bkg_median"] == pytest.approx(500.0, abs=2.0)
    assert frame["ra_center"] == pytest.approx(243.25, abs=1e-3)
    assert frame["fwhm_arcsec"] == pytest.approx(frame["fwhm_px"] * 1.55, rel=1e-3)
    assert frame["catalog_path"] == cat
    # mid-exposure: DATE-OBS 19:38:51 + 30 s
    assert frame["mid_time_jd"] == pytest.approx(2461204.3186458 + 30 / 86400, abs=1e-6)

    hdr, table = catalog.read_catalog(cat)
    assert len(table) == 4
    assert hdr["CTYPE1"] == "RA---TAN"
    assert hdr["NSOURCES"] == 4
    assert hdr["MIDJD"] == pytest.approx(frame["mid_time_jd"])
    assert (hdr["EXPTIME"], hdr["FILTER"], hdr["IMAGEW"], hdr["IMAGEH"]) == (60.0, "L", 400, 300)
    assert set(c[0] for c in catalog.COLUMNS) <= set(table.columns.names)
    assert abs(table["dec"][0] + 19.3) < 0.2


def test_process_frame_rejects_calibration_frames(tmp_path):
    p = _write(tmp_path / "dark.fits", np.zeros(SHAPE, np.float32), _light_header(IMAGETYP="DARK"))
    with pytest.raises(ValueError, match="not a light"):
        process_frame(p, library=calibration.MasterLibrary(), cfg={}, work_dir=str(tmp_path))


def test_mid_exposure_jd():
    t_start = 2461204.3186465  # 2026-06-12T19:38:51.0557 UTC
    assert mid_exposure_jd({"DATE-OBS": "2026-06-12T19:38:51.0556702"}, 300.0) == pytest.approx(
        t_start + 150 / 86400, abs=1e-7)
    # NINA's DATE-AVG wins over DATE-OBS + EXPTIME/2.
    assert mid_exposure_jd({"DATE-OBS": "2026-06-12T19:38:51", "DATE-AVG": "2026-06-12T19:41:21.6162654"},
                           300.0) == pytest.approx(t_start + 150.56 / 86400, abs=1e-7)
    with pytest.raises(ValueError):
        mid_exposure_jd({}, 10.0)


def _cli_setup(tmp_path):
    h = _light_header()
    h.update(_wcs_header())
    img = tmp_path / "light.fits"
    _write(img, _stars_image(), h)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "processing:\n"
        "  solver:\n    engine: header\n"
        "  extraction:\n    background_box: 64\n",
        encoding="utf-8",
    )
    return img, cfg


def test_cli_process_no_upload(tmp_path, runner_mod, capsys):
    img, cfg = _cli_setup(tmp_path)
    args = ["-c", str(cfg), "volumes", "process", "-f", str(img), "--no-upload"]
    assert runner_mod.main(args) == 0
    assert "sources=4" in capsys.readouterr().out
    _hdr, table = catalog.read_catalog(str(tmp_path / "light.cat.fits"))
    assert len(table) == 4
    # Second run skips the frame, --force re-processes it.
    assert runner_mod.main(args) == 0
    assert "catalogue exists" in capsys.readouterr().out
    assert runner_mod.main(args + ["--force"]) == 0
    assert "sources=4" in capsys.readouterr().out


class FakeClient:
    def __init__(self, fail_catalog=False):
        self.analysis = {}
        self.catalogs = {}
        self.fail_catalog = fail_catalog

    def post_analysis(self, task_id, analysis):
        self.analysis[task_id] = analysis

    def put_analysis_catalog(self, task_id, path):
        if self.fail_catalog:
            raise RuntimeError("network down")
        self.catalogs[task_id] = path


@pytest.mark.parametrize("fail", [False, True])
def test_cli_process_uploads(tmp_path, runner_mod, capsys, monkeypatch, fail):
    img, cfg = _cli_setup(tmp_path)
    client = FakeClient(fail_catalog=fail)
    monkeypatch.setattr(cmd_process, "_require_api", lambda cm: (0, client))
    monkeypatch.setattr(cmd_process, "get_task_by_filename", lambda c, name: (77, name))
    rc = runner_mod.main(["-c", str(cfg), "volumes", "process", "-f", str(img), "--catalog-upload"])
    cat = tmp_path / "light.cat.fits"
    if fail:
        assert rc == 1
        assert "network down" in capsys.readouterr().out
        assert not cat.exists()  # retried on the next run
        return
    assert rc == 0
    sent = client.analysis[77]
    assert sent["status"] == "ok"
    assert sent["n_sources"] == 4
    assert sent["catalog_path"] == str(cat)
    assert "wcs" in sent and "mid_time_jd" in sent
    assert client.catalogs[77] == str(cat)


def test_cli_process_summary_only_by_default(tmp_path, runner_mod, monkeypatch):
    img, cfg = _cli_setup(tmp_path)
    client = FakeClient()
    monkeypatch.setattr(cmd_process, "_require_api", lambda cm: (0, client))
    monkeypatch.setattr(cmd_process, "get_task_by_filename", lambda c, name: (77, name))
    assert runner_mod.main(["-c", str(cfg), "volumes", "process", "-f", str(img)]) == 0
    assert 77 in client.analysis
    assert client.catalogs == {}
