"""Cutouts of cubes by BAND, and of spectral images with the planes beside them (TAP/cutout.py)."""
from __future__ import annotations

import io
import json
import sys
import warnings
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
fits = pytest.importorskip("astropy.io.fits")
from astropy.wcs import WCS  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO), str(REPO / "tests")]
from TAP import cutout, spectral as sp  # noqa: E402
import test_spectral as ts  # noqa: E402


def reader(path):
    data = Path(path).read_bytes()
    return lambda a, b: data[a:b + 1]


def kept(path, hdu=1):
    with fits.open(path) as hdul:
        h = hdul[hdu].header
        dims = [h[f"NAXIS{i}"] for i in range(1, h["NAXIS"] + 1)]
        tables = {t.name: {c: t.data[c][0] for c in t.columns.names} for t in hdul if isinstance(t, fits.BinTableHDU) and not isinstance(t, fits.CompImageHDU)}
        return sp.compact(sp.describe(h, dims, tables))


def opened(body):
    return fits.open(io.BytesIO(body))


def test_band_is_read_in_meters_with_open_ends():
    assert cutout.band_of([("BAND", "1e-6 2e-6")]) == (1e-6, 2e-6)
    assert cutout.band_of([("BAND", "-Inf 2e-6")]) == (0.0, 2e-6)
    assert cutout.band_of([("BAND", "1.5e-6")]) == (1.5e-6, 1.5e-6)
    assert cutout.band_of([("ID", "x")]) is None
    for bad in ("2e-6 1e-6", "a b", "1 2 3", "NaN 1"):
        with pytest.raises(cutout.CutoutError):
            cutout.band_of([("BAND", bad)])


def test_a_cube_is_cut_by_band_alone_to_the_planes_in_it(tmp_path):
    p = ts.linear_cube(tmp_path / "c.fits", start=1.0, step=0.01, n=20)
    with fits.open(p) as hdul:
        hdul[1].data = np.arange(20 * 20 * 30, dtype="float32").reshape(20, 20, 30)
        hdul.writeto(tmp_path / "d.fits")
    body, about = cutout.cut(reader(tmp_path / "d.fits"), 1, None, "d.fits", band=(1.045e-6, 1.075e-6), spectral=kept(tmp_path / "d.fits"))
    assert about["planes"] == (5, 7)
    with opened(body) as out, fits.open(tmp_path / "d.fits") as src:
        assert np.array_equal(out[0].data, src[1].data[5:8])
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            a = WCS(out[0].header).sub([3]).pixel_to_world_values(np.arange(3.0))
            b = WCS(src[1].header).sub([3]).pixel_to_world_values(np.arange(5.0, 8.0))
        assert np.allclose(a, b)


def test_a_cube_is_cut_by_band_and_region_together(tmp_path):
    p = ts.linear_cube(tmp_path / "c.fits", start=1.0, step=0.01, n=20)
    with fits.open(p) as hdul:
        hdul[1].data = np.random.default_rng(3).normal(size=(20, 20, 30)).astype("float32")
        hdul.writeto(tmp_path / "d.fits")
    body, about = cutout.cut(reader(tmp_path / "d.fits"), 1, ("circle", (150.0, 2.0, 0.005)), "d.fits",
                             band=(1.10e-6, 1.12e-6), spectral=kept(tmp_path / "d.fits"))
    x0, x1, y0, y1 = about["box"]
    p0, p1 = about["planes"]
    assert x1 - x0 < 29 and (p0, p1) == (10, 12)
    with opened(body) as out, fits.open(tmp_path / "d.fits") as src:
        assert np.array_equal(out[0].data, src[1].data[p0:p1 + 1, y0:y1 + 1, x0:x1 + 1])


def test_a_band_that_misses_the_cube_is_nothing(tmp_path):
    p = ts.linear_cube(tmp_path / "c.fits", start=1.0, step=0.01, n=20)
    with pytest.raises(cutout.Nothing):
        cutout.cut(reader(p), 1, None, "c.fits", band=(3e-6, 4e-6), spectral=kept(p))


def test_a_cube_by_lookup_table_keeps_its_wavelengths_in_the_cutout(tmp_path):
    waves = np.linspace(0.75, 1.10, 17)
    p = ts.tab_cube(tmp_path / "t.fits", waves, widths=waves / 40)
    comp = json.dumps({"flags": 2})
    body, about = cutout.cut(reader(p), 1, ("circle", (150.0, 2.0, 0.01)), "t.fits", band=(0.9e-6, 1.0e-6),
                             spectral=kept(p), companions=comp)
    assert "WCS-WAVE" in about["with"] and "FLAGS" in about["with"]
    p0, p1 = about["planes"]
    with opened(body) as out:
        assert out[0].data.shape[0] == p1 - p0 + 1 == out["FLAGS"].data.shape[0]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            got = WCS(out[0].header, fobj=out).sub([3]).pixel_to_world_values(np.arange(float(p1 - p0 + 1)))
    assert np.allclose(got, waves[p0:p1 + 1], rtol=1e-6)
    assert 0.9 - 0.03 <= got[0] and got[-1] <= 1.0 + 0.03


def spectral_image_with_planes(path, nx=64, ny=48):
    ts.spectral_image(path, nx, ny)
    with fits.open(path) as hdul:
        img = np.random.default_rng(7).normal(size=(ny, nx)).astype("float32")
        var = (img ** 2 + 1).astype("float32")
        flags = np.random.default_rng(8).integers(0, 2 ** 20, size=(ny, nx)).astype("int32")
        out = fits.HDUList([fits.PrimaryHDU(), fits.ImageHDU(img, hdul[1].header, name="IMAGE"),
                            fits.CompImageHDU(flags, name="FLAGS", compression_type="RICE_1", tile_shape=(1, nx)),
                            fits.ImageHDU(var, name="VARIANCE"), hdul["WCS-WAVE"].copy()])
    path.unlink()
    out.writeto(path)
    return img, var, flags


def test_a_spectral_image_s_cutout_carries_its_planes_and_wavelengths(tmp_path):
    p = tmp_path / "s.fits"
    img, var, flags = spectral_image_with_planes(p)
    comp = json.dumps({"flags": 2, "variance": 3})
    body, about = cutout.cut(reader(p), 1, ("circle", (150.0, 2.0, 0.02)), "s.fits", spectral=kept(p), companions=comp)
    x0, x1, y0, y1 = about["box"]
    assert about["with"] == ["VARIANCE", "FLAGS", "WCS-WAVE"]
    with opened(body) as out:
        assert np.array_equal(out[0].data, img[y0:y1 + 1, x0:x1 + 1])
        assert np.array_equal(out["VARIANCE"].data, var[y0:y1 + 1, x0:x1 + 1])
        assert np.array_equal(out["FLAGS"].data, flags[y0:y1 + 1, x0:x1 + 1])       # decompressed, only its rows read
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            cutw = WCS(out[0].header, fobj=out, key="W").pixel_to_world_values([0.0, 3.0], [0.0, 2.0])
        with fits.open(p) as src, warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ref = WCS(src[1].header, fobj=src, key="W").pixel_to_world_values([x0 + 0.0, x0 + 3.0], [y0 + 0.0, y0 + 2.0])
    assert np.allclose(cutw, ref)                 # the same pixel has the same wavelength in the cutout


def test_a_spectral_image_is_not_cut_by_band(tmp_path):
    p = tmp_path / "s.fits"
    spectral_image_with_planes(p)
    with pytest.raises(cutout.CutoutError, match="its own wavelength"):
        cutout.cut(reader(p), 1, ("circle", (150.0, 2.0, 0.02)), "s.fits", band=(0.8e-6, 0.9e-6), spectral=kept(p))


def test_a_plane_that_is_not_the_image_s_size_is_left_out(tmp_path):
    p = tmp_path / "s.fits"
    spectral_image_with_planes(p)
    with fits.open(p) as hdul:
        hdul.append(fits.ImageHDU(np.zeros((5, 5), "float32"), name="ZODI"))
        hdul.writeto(tmp_path / "z.fits")
    body, about = cutout.cut(reader(tmp_path / "z.fits"), 1, ("circle", (150.0, 2.0, 0.02)), "z.fits",
                             spectral=kept(tmp_path / "z.fits"), companions=json.dumps({"other": 5}))
    assert "ZODI" not in about["with"]


def test_a_cube_s_planes_are_read_a_few_at_once_and_kept_in_order(tmp_path):
    import threading
    import time as _time
    p = ts.linear_cube(tmp_path / "c.fits", start=1.0, step=0.01, n=20)
    with fits.open(p) as hdul:
        hdul[1].data = np.arange(20 * 20 * 30, dtype="float32").reshape(20, 20, 30)
        hdul.writeto(tmp_path / "d.fits")
    data = (tmp_path / "d.fits").read_bytes()
    at_once, most = [0], [0]
    lock = threading.Lock()

    def slow(a, b):
        with lock:
            at_once[0] += 1
            most[0] = max(most[0], at_once[0])
        _time.sleep(0.05)
        with lock:
            at_once[0] -= 1
        return data[a:b + 1]

    started = _time.monotonic()
    body, about = cutout.cut(slow, 1, None, "d.fits", band=(1.0e-6, 1.2e-6), spectral=kept(tmp_path / "d.fits"))
    took = _time.monotonic() - started
    assert about["planes"] == (0, 19)
    with opened(body) as out, fits.open(tmp_path / "d.fits") as src:
        assert np.array_equal(out[0].data, src[1].data[0:20])
    assert most[0] > 1 and most[0] <= cutout.PLANES_AT_ONCE
    assert took < 20 * 0.05 * 0.6                                  # not one plane after another
