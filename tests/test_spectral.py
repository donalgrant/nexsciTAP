"""The spectral axis of an image (TAP/spectral.py), and cubes and spectral images described for the table (tools/make_image_table.py)."""
from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
fits = pytest.importorskip("astropy.io.fits")
from astropy.wcs import WCS  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO), str(REPO / "tools")]
import make_image_table as mit  # noqa: E402
from TAP import spectral as sp  # noqa: E402


def sky(h, nx, ny, ra=150.0, dec=2.0, scale=6.0):
    h["CTYPE1"], h["CTYPE2"] = "RA---TAN", "DEC--TAN"
    h["CRVAL1"], h["CRVAL2"] = ra, dec
    h["CRPIX1"], h["CRPIX2"] = (nx + 1) / 2, (ny + 1) / 2
    h["CDELT1"], h["CDELT2"] = -scale / 3600, scale / 3600
    h["CUNIT1"], h["CUNIT2"] = "deg", "deg"
    return h


def linear_cube(path, ctype="WAVE", unit="um", start=1.0, step=0.01, n=20, **more):
    h = sky(fits.Header(), 30, 20)
    h["CTYPE3"], h["CUNIT3"], h["CRVAL3"], h["CDELT3"], h["CRPIX3"] = ctype, unit, start, step, 1
    for k, v in more.items():
        h[k] = v
    fits.HDUList([fits.PrimaryHDU(), fits.ImageHDU(np.ones((n, 20, 30), "float32"), h, name="SCI")]).writeto(path)
    return path


def tab_cube(path, waves, widths=None):
    """A cube whose planes' wavelengths are a lookup table, as SPHEREx's all-sky cube tiles have them."""
    n = len(waves)
    h = sky(fits.Header(), 30, 20)
    h.update({"CTYPE3": "WAVE-TAB", "CUNIT3": "um", "CRPIX3": 1, "CDELT3": 1, "CRVAL3": 1,
              "PS3_0": "WCS-WAVE", "PS3_1": "WAVELENGTHS", "PS3_2": "PLANE", "PV3_3": 1})
    cols = [fits.Column("PLANE", f"{n}J", array=np.arange(1, n + 1)[None, :]),
            fits.Column("WAVELENGTHS", f"{n}E", dim=f"(1,{n})", array=np.asarray(waves, "float32").reshape(1, n, 1))]
    if widths is not None:
        cols.append(fits.Column("BANDWIDTHS", f"{n}E", dim=f"(1,{n})", array=np.asarray(widths, "float32").reshape(1, n, 1)))
    flags = sky(fits.Header(), 30, 20)
    flags.update({"MSKN0001": "OVERFLOW", "MSKM0001": 2, "MSKN0012": "FULLSAMPLE", "MSKM0012": 4096, "MSKN0010": "HOT", "MSKM0010": 1024})
    fits.HDUList([fits.PrimaryHDU(), fits.ImageHDU(np.ones((n, 20, 30), "float32"), h, name="IMAGE"),
                  fits.ImageHDU(np.zeros((n, 20, 30), "int32"), flags, name="FLAGS"),
                  fits.BinTableHDU.from_columns(cols, name="WCS-WAVE")]).writeto(path)
    return path


def spectral_image(path, nx=64, ny=48):
    """An image whose every pixel has its own wavelength:  a grid of control points (SPHEREx's spectral images)."""
    h = sky(fits.Header(), nx, ny)
    h.update({"WCSAXESW": 2, "CTYPE1W": "WAVE-TAB", "CTYPE2W": "WAVE-TAB", "CUNIT1W": "um", "CUNIT2W": "um",
              "CRPIX1W": 1, "CRPIX2W": 1, "CDELT1W": 1, "CDELT2W": 1, "CRVAL1W": 1, "CRVAL2W": 1,
              "PV1_3W": 1, "PV2_3W": 2, "PS1_0W": "WCS-WAVE", "PS2_0W": "WCS-WAVE",
              "PS1_1W": "VALUES", "PS2_1W": "VALUES", "PS1_2W": "X", "PS2_2W": "Y"})
    xs = np.linspace(1, nx, 5).round().astype("int32")
    ys = np.linspace(1, ny, 4).round().astype("int32")
    gy, gx = np.meshgrid(ys, xs, indexing="ij")
    wave = 0.75 + 0.35 * (gy - 1) / (ny - 1) + 0.01 * (gx - 1) / (nx - 1)       # changes mostly along y, as a linear variable filter
    values = np.stack([wave, wave / 40.0], axis=-1).astype("float32")              # [y][x][wavelength, band width]
    table = fits.BinTableHDU.from_columns([
        fits.Column("X", f"{len(xs)}J", array=xs[None, :]),
        fits.Column("Y", f"{len(ys)}J", array=ys[None, :]),
        fits.Column("VALUES", f"{values.size}E", dim=f"(2,{len(xs)},{len(ys)})", array=values[None])], name="WCS-WAVE")
    fits.HDUList([fits.PrimaryHDU(), fits.ImageHDU(np.ones((ny, nx), "float32"), h, name="IMAGE"),
                  fits.ImageHDU(np.ones((ny, nx), "float32"), name="VARIANCE"), table]).writeto(path)
    return path


def run(folder):
    return mit.describe(mit.LocalSource(str(folder)), mit.settings_from("TEST"), workers=1, log=lambda *a, **k: None)


def test_a_linear_cube_is_a_cube_with_its_wavelengths(tmp_path):
    linear_cube(tmp_path / "c.fits", start=1.0, step=0.01, n=20)
    rows, report = run(tmp_path)
    assert report["ok"], report
    r, = rows
    assert r["dataproduct_type"] == "cube" and r["em_xel"] == 20 and r["hdu"] == 1
    assert r["em_min"] == pytest.approx(1.0e-6) and r["em_max"] == pytest.approx(1.19e-6)
    assert r["em_res_power"] == pytest.approx(np.median(np.arange(1.0, 1.2, 0.01)[:20] / 0.01), rel=0.02)
    waves, widths = sp.waves_of(r["spectral"])
    assert np.allclose(waves, 1e-6 * (1.0 + 0.01 * np.arange(20)))


def test_frequencies_and_velocities_become_wavelengths(tmp_path):
    linear_cube(tmp_path / "f.fits", ctype="FREQ", unit="GHz", start=115.0, step=0.01, n=10)
    rows, report = run(tmp_path)
    assert report["ok"]
    assert rows[0]["em_max"] == pytest.approx(299792458 / 115.0e9, rel=1e-6)
    (tmp_path / "f.fits").unlink()
    linear_cube(tmp_path / "v.fits", ctype="VRAD", unit="km/s", start=-50.0, step=1.0, n=10, RESTFRQ=115.2712018e9, SPECSYS="LSRK")
    rows, report = run(tmp_path)
    assert report["ok"], report
    lam0 = 299792458 / 115.2712018e9
    assert lam0 * 0.999 < rows[0]["em_min"] < rows[0]["em_max"] < lam0 * 1.001


def test_a_velocity_with_no_rest_frequency_is_refused_with_its_reason(tmp_path):
    linear_cube(tmp_path / "v.fits", ctype="VRAD", unit="km/s", start=-50.0, step=1.0, n=10)
    rows, report = run(tmp_path)
    assert not report["ok"]
    bad = {c["key"]: c for c in report["checks"]}["spectral"]
    assert bad["status"] == "fail" and "rest frequency" in bad["examples"][0]


def test_a_cube_by_lookup_table_reads_as_astropy_reads_it(tmp_path):
    waves = np.concatenate([np.linspace(0.75, 1.10, 17), np.linspace(1.11, 1.62, 17)])
    tab_cube(tmp_path / "t.fits", waves, widths=waves / 40)
    rows, report = run(tmp_path)
    assert report["ok"], report
    r, = rows
    assert r["dataproduct_type"] == "cube" and r["em_xel"] == 34
    assert r["em_res_power"] == pytest.approx(40, rel=0.01)
    got, widths = sp.waves_of(r["spectral"])
    with fits.open(tmp_path / "t.fits") as hdul, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        w = WCS(hdul[1].header, fobj=hdul)
        ref = w.sub([3]).pixel_to_world_values(np.arange(34.0))
    assert np.allclose(got * 1e6, ref, rtol=1e-6) and np.allclose(widths * 1e6, waves / 40, rtol=1e-5)
    comp = json.loads(r["companions"])
    assert comp["flags"] == 2 and comp["flag_bad"] == 2 | 1024          # OVERFLOW and HOT;  not FULLSAMPLE


def test_a_spectral_image_has_each_pixel_s_wavelength_as_astropy_has_it(tmp_path):
    spectral_image(tmp_path / "s.fits")
    rows, report = run(tmp_path)
    assert report["ok"], report
    r, = rows
    assert r["dataproduct_type"] == "image" and r["em_xel"] is None
    comp = json.loads(r["companions"])
    assert comp["variance"] == 2 and comp["layout"]["1"]["dims"] == [64, 48] and comp["layout"]["2"]["bitpix"] == -32
    rng = np.random.default_rng(5)
    x, y = rng.uniform(0, 63, 300), rng.uniform(0, 47, 300)
    wave, width = sp.at_pixels(r["spectral"], x, y)
    with fits.open(tmp_path / "s.fits") as hdul, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        ref = WCS(hdul[1].header, fobj=hdul, key="W").pixel_to_world_values(x, y)
    assert np.allclose(wave * 1e6, ref[0], rtol=1e-6) and np.allclose(width * 1e6, ref[1], rtol=1e-6)
    assert r["em_min"] == pytest.approx(0.75e-6, rel=1e-4) and r["em_max"] == pytest.approx(1.11e-6, rel=1e-4)
    assert r["em_res_power"] == pytest.approx(40, rel=1e-3)
    assert "CTYPE1" in r["sky_wcs"] and "WAVE-TAB" not in r["sky_wcs"]


def test_a_table_the_header_names_and_the_file_lacks_is_a_reason_to_refuse(tmp_path):
    p = spectral_image(tmp_path / "s.fits")
    with fits.open(p) as hdul:
        hdul[3].name = "SOMETHING"
        hdul.writeto(tmp_path / "x.fits")
    p.unlink()
    rows, report = run(tmp_path)
    bad = {c["key"]: c for c in report["checks"]}["spectral"]
    assert not report["ok"] and bad["status"] == "fail" and "WCS-WAVE" in bad["examples"][0]


def test_the_sky_of_a_cube_ignores_its_spectral_lookup_table(tmp_path):
    tab_cube(tmp_path / "t.fits", np.linspace(1, 2, 5))
    rows, report = run(tmp_path)
    r, = rows
    assert r["s_ra"] == pytest.approx(150.0, abs=1e-6) and r["s_dec"] == pytest.approx(2.0, abs=1e-6)
    assert "CTYPE3" not in r["sky_wcs"]


def test_a_cube_of_four_real_axes_is_still_refused(tmp_path):
    h = sky(fits.Header(), 10, 10)
    h["CTYPE3"], h["CTYPE4"] = "WAVE", "STOKES"
    fits.PrimaryHDU(np.ones((2, 3, 10, 10), "float32"), h).writeto(tmp_path / "four.fits")
    rows, report = run(tmp_path)
    assert not report["ok"] and {c["key"]: c for c in report["checks"]}["image"]["status"] == "fail"


def test_a_degenerate_stokes_axis_is_allowed(tmp_path):
    h = sky(fits.Header(), 10, 10)
    h.update({"CTYPE3": "FREQ", "CUNIT3": "Hz", "CRVAL3": 1.4e9, "CDELT3": 1e6, "CRPIX3": 1, "CTYPE4": "STOKES", "CRVAL4": 1, "CDELT4": 1, "CRPIX4": 1})
    fits.PrimaryHDU(np.ones((1, 8, 10, 10), "float32"), h).writeto(tmp_path / "radio.fits")
    rows, report = run(tmp_path)
    assert report["ok"], report
    assert rows[0]["dataproduct_type"] == "cube" and rows[0]["em_xel"] == 8


def test_the_kept_form_is_small_and_round_trips():
    h = fits.Header({"CTYPE3": "WAVE", "CUNIT3": "m", "CRVAL3": 1e-6, "CDELT3": 1e-8, "CRPIX3": 1, "NAXIS": 3})
    info = sp.describe(h, [5, 5, 50])
    kept = sp.compact(info)
    assert len(kept) < 4096
    w, _ = sp.waves_of(kept, [0, 49])
    assert np.allclose(w, [1e-6, 1e-6 + 49e-8])
