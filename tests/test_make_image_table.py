"""Describing FITS images as a table (tools/make_image_table.py):  what is read from headers, and what is refused."""
from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
fits = pytest.importorskip("astropy.io.fits")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import make_image_table as mit  # noqa: E402


def header(nx=200, ny=100, ra=84.0, dec=-5.0, scale=2.0, ctype=("RA---TAN", "DEC--TAN"), **more):
    h = fits.Header()
    h["CTYPE1"], h["CTYPE2"] = ctype
    h["CRVAL1"], h["CRVAL2"] = ra, dec
    h["CRPIX1"], h["CRPIX2"] = (nx + 1) / 2, (ny + 1) / 2
    h["CDELT1"], h["CDELT2"] = -scale / 3600, scale / 3600
    for k, v in more.items():
        h[k.replace("_", "-") if k.startswith("DATE") else k] = v
    return h


def image(path, nx=200, ny=100, **kw):
    fits.PrimaryHDU(np.zeros((ny, nx), dtype="float32"), header(nx, ny, **kw)).writeto(path)
    return path


def run(folder, **kw):
    return mit.describe(mit.LocalSource(str(folder)), mit.settings_from("TEST", **kw), workers=2, log=lambda *a, **k: None)


def test_one_image_is_one_row_with_its_center_and_corners(tmp_path):
    image(tmp_path / "a.fits", DATE_OBS="2011-04-18T05:01:09", EXPTIME=120.0, TELESCOP="Herschel", INSTRUME="PACS", BUNIT="Jy/pixel")
    rows, report = run(tmp_path)
    assert report["ok"] and len(rows) == 1
    r = rows[0]
    assert r["s_ra"] == pytest.approx(84.0, abs=1e-6) and r["s_dec"] == pytest.approx(-5.0, abs=1e-6)
    assert r["s_pixel_scale"] == pytest.approx(2.0, rel=1e-6)
    # 200 by 100 pixels of 2 arcsec:  the bounding circle is the diagonal
    assert r["s_fov"] == pytest.approx(np.hypot(200, 100) * 2 / 3600, rel=1e-3)
    assert r["s_region"].startswith("POLYGON ICRS ") and len(r["s_region"].split()) == 10
    assert r["t_min"] == pytest.approx(55669.209, abs=1e-3) and r["t_max"] - r["t_min"] == pytest.approx(120 / 86400)
    assert (r["facility_name"], r["instrument_name"], r["hdu"], r["dataproduct_type"]) == ("Herschel", "PACS", 0, "image")
    assert r["access_estsize"] == round((tmp_path / "a.fits").stat().st_size / 1000)


def test_the_footprint_test_knows_inside_from_outside(tmp_path):
    image(tmp_path / "a.fits", nx=400, ny=400, scale=9.0)          # one degree across
    rows, _ = run(tmp_path)
    corners = [tuple(map(float, p)) for p in zip(*[iter(rows[0]["s_region"].split()[2:])] * 2)]
    assert mit.inside((84.0, -5.0), corners) and mit.inside((84.4, -4.6), corners)
    assert not mit.inside((84.6, -5.0), corners) and not mit.inside((84.0, -4.4), corners)


def test_an_image_in_an_extension_and_two_images_in_one_file(tmp_path):
    hdus = fits.HDUList([fits.PrimaryHDU(header=fits.Header({"TELESCOP": "Herschel", "OBS_ID": "1342"})),
                         fits.ImageHDU(np.zeros((50, 60), "float32"), header(60, 50, ra=10.0, dec=20.0), name="image"),
                         fits.ImageHDU(np.zeros((50, 60), "float32"), header(60, 50, ra=10.0, dec=20.0), name="other"),
                         fits.ImageHDU(np.zeros((50, 60), "float32"), name="error"),          # a plane with no coordinates of its own
                         fits.BinTableHDU.from_columns([fits.Column("x", "E", array=np.zeros(3))])])
    hdus.writeto(tmp_path / "multi.fits")
    rows, report = run(tmp_path)
    assert report["ok"] and [r["hdu"] for r in rows] == [1, 2]
    assert all(r["facility_name"] == "Herschel" and r["obs_id"] == "1342" for r in rows)     # from the primary header
    # The plane named "error" beside one named "image" is that image's companion, not a row and not a note.
    comp = json.loads(rows[0]["companions"])
    assert set(comp.pop("layout")) == {"1", "3"} and comp == {"error": 3} and rows[1]["companions"] is None
    assert not any("have no sky coordinates" in n for n in report["notes"])


def test_a_plane_without_coordinates_and_without_a_role_is_counted(tmp_path):
    hdus = fits.HDUList([fits.PrimaryHDU(),
                         fits.ImageHDU(np.zeros((50, 60), "float32"), header(60, 50, ra=10.0, dec=20.0), name="first"),
                         fits.ImageHDU(np.zeros((50, 60), "float32"), name="error")])
    hdus.writeto(tmp_path / "plain.fits")
    rows, report = run(tmp_path)
    assert report["ok"] and [r["hdu"] for r in rows] == [1] and rows[0]["companions"] is None
    assert any("1 image extensions have no sky coordinates" in n for n in report["notes"])


def test_distortion_terms_without_the_label_are_set_aside(tmp_path):
    """The Spitzer mosaics of HOPS:  SIP terms left from the input frames put a large mosaic degrees away."""
    h = header(4000, 9000, ra=84.64, dec=-7.37, scale=1.22)
    h["A_ORDER"], h["B_ORDER"], h["A_2_0"], h["B_0_2"], h["A_1_1"] = 3, 3, 2e-5, 3e-5, 1e-5
    h0 = fits.PrimaryHDU(np.zeros((2, 2), "uint8")).header
    h0["NAXIS1"], h0["NAXIS2"] = 4000, 9000
    h0.extend(h)
    (tmp_path / "mosaic.fits").write_bytes(h0.tostring(padding=True).encode() + b"\0" * (4000 * 9000 + 2880))
    rows, report = run(tmp_path)
    assert report["ok"], report
    assert rows[0]["distortion_dropped"] == 1
    assert rows[0]["s_ra"] == pytest.approx(84.64, abs=0.01) and rows[0]["s_dec"] == pytest.approx(-7.37, abs=0.01)
    assert any("-SIP" in n for n in report["notes"])


def test_a_file_cut_short_is_refused(tmp_path):
    p = image(tmp_path / "short.fits", nx=500, ny=500)
    p.write_bytes(p.read_bytes()[:200_000])
    rows, report = run(tmp_path)
    assert not report["ok"] and not rows
    whole = {c["key"]: c for c in report["checks"]}["whole"]
    assert whole["status"] == "fail" and "cut short" in whole["examples"][0]


@pytest.mark.parametrize("make, check, says", [
    (lambda p: fits.PrimaryHDU(np.zeros((4, 30, 30), "float32"), header(30, 30)).writeto(p), "image", "cube"),
    (lambda p: fits.PrimaryHDU(np.zeros((30, 30), "float32")).writeto(p), "wcs", "sky coordinates"),
    (lambda p: fits.HDUList([fits.PrimaryHDU(), fits.BinTableHDU.from_columns([fits.Column("x", "E", array=np.zeros(3))])]).writeto(p),
     "image", "no two-dimensional image"),
    (lambda p: p.write_bytes(b"this is not FITS at all" * 400), "fits", "SIMPLE"),
])
def test_what_is_not_a_sky_image_is_refused_with_the_reason(tmp_path, make, check, says):
    make(tmp_path / "x.fits")
    image(tmp_path / "good.fits")
    rows, report = run(tmp_path)
    c = {c["key"]: c for c in report["checks"]}[check]
    assert not report["ok"] and c["status"] == "fail" and c["failed"] == 1 and says in c["examples"][0]
    assert report["left_out"] == ["x.fits"]


def test_skip_bad_leaves_the_file_out_and_goes_on(tmp_path):
    (tmp_path / "x.fits").write_bytes(b"junk" * 1000)
    image(tmp_path / "good.fits")
    rows, report = mit.describe(mit.LocalSource(str(tmp_path)), mit.settings_from("TEST"), skip_bad=True, workers=1, log=lambda *a, **k: None)
    assert report["ok"] and [r["file"] for r in rows] == ["good.fits"]
    assert {c["key"]: c for c in report["checks"]}["fits"]["status"] == "warn"


def test_a_gzipped_file_and_a_galactic_one(tmp_path):
    image(tmp_path / "plain.fits", ra=30.0, dec=40.0)
    (tmp_path / "z.fits.gz").write_bytes(gzip.compress((tmp_path / "plain.fits").read_bytes()))
    image(tmp_path / "gal.fits", ra=0.0, dec=0.0, ctype=("GLON-TAN", "GLAT-TAN"))
    rows, report = run(tmp_path)
    assert report["ok"]
    by = {r["file"]: r for r in rows}
    assert by["z.fits.gz"]["s_ra"] == pytest.approx(30.0, abs=1e-6) and by["z.fits.gz"]["access_format"] == "application/gzip"
    # the galactic center, in ICRS
    assert by["gal.fits"]["s_ra"] == pytest.approx(266.405, abs=0.01) and by["gal.fits"]["s_dec"] == pytest.approx(-28.936, abs=0.01)


def test_the_mapping_fills_what_headers_lack(tmp_path):
    image(tmp_path / "Group_004_HPF_PACS70.fits", MYDATE="2011-04-18T05:01:09")
    mapping = {"keywords": {"t_min": ["MYDATE"]}, "constants": {"facility_name": "Herschel"},
               "bands": [{"match": "PACS160", "em_min": 1.25e-4, "em_max": 2.1e-4}, {"match": "PACS70", "em_min": 6e-5, "em_max": 8.5e-5, "s_resolution": 5.6}]}
    rows, report = run(tmp_path, mapping=mapping)
    r = rows[0]
    assert r["t_min"] is not None and r["facility_name"] == "Herschel"
    assert (r["em_min"], r["em_max"], r["s_resolution"]) == (6e-5, 8.5e-5, 5.6)
    with pytest.raises(SystemExit):
        mit.settings_from("TEST", mapping={"constants": {"no_such_column": 1}})


def test_the_table_converts_as_a_catalog(tmp_path):
    """The written table and its column list go through the ordinary converter."""
    import subprocess
    pytest.importorskip("duckdb")
    pytest.importorskip("astropy_healpix")
    for i in range(6):
        image(tmp_path / f"im{i}.fits", ra=80.0 + i, dec=-5.0 + i, TELESCOP="T")
    rows, report = run(tmp_path)
    mit.write(rows, tmp_path / "t.csv", tmp_path / "cols.csv")
    out = tmp_path / "out"
    tool = Path(mit.__file__).with_name("make_parquet_catalog.py")
    r = subprocess.run([sys.executable, str(tool), str(tmp_path / "t.csv"), str(out), "--schema", str(tmp_path / "cols.csv")],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-800:]
    import duckdb
    got = duckdb.connect().execute(f"SELECT count(*), min(s_ra), max(s_fov) FROM read_parquet('{out}/*.parquet')").fetchone()
    assert got[0] == 6 and got[1] == pytest.approx(80.0, abs=1e-6)


def test_search_by_footprint_is_tested_on_the_converted_table(tmp_path, monkeypatch):
    """The ingest searches the collection by position and by circle and compares with a measurement of every footprint."""
    import subprocess
    pytest.importorskip("duckdb")
    pytest.importorskip("astropy_healpix")
    sys.path.insert(0, str(Path(mit.__file__).parent))
    import ingest_task
    for i in range(8):
        image(tmp_path / f"im{i}.fits", ra=80.0 + 0.02 * i, dec=-5.0 + 0.015 * i, TELESCOP="T")
    rows, report = run(tmp_path)
    mit.write(rows, tmp_path / "t.csv", tmp_path / "cols.csv")
    out = tmp_path / "out"
    tool = Path(mit.__file__).with_name("make_parquet_catalog.py")
    r = subprocess.run([sys.executable, str(tool), str(tmp_path / "t.csv"), str(out), "--schema", str(tmp_path / "cols.csv")],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-800:]
    got = ingest_task.footprint_test(str(out))
    assert got["key"] == "img_search" and got["status"] == "pass" and "50 searches" in got["detail"]

    # If the service's search and the measurement ever differ, the collection fails, with the position.
    from TAP import footprint
    monkeypatch.setattr(footprint, "covers", lambda corners, lon, lat: False)
    with pytest.raises(RuntimeError) as e:
        ingest_task.footprint_test(str(out))
    assert "differs from a measurement of every row" in str(e.value)


def test_listed_files_of_one_name_in_two_folders_are_two_files():
    urls = ['https://archive.example/data/survey/obs1/acis_img.fits.gz',
            'https://archive.example/data/survey/obs2/acis_img.fits.gz',
            'https://archive.example/data/survey/mosaic.fits']
    names = [f['name'] for f in mit.UrlSource(urls).files()]
    assert names == ['obs1/acis_img.fits.gz', 'obs2/acis_img.fits.gz', 'mosaic.fits']
    assert [f['name'] for f in mit.UrlSource(urls[:1]).files()] == ['acis_img.fits.gz']
    # two hosts share nothing below the host, and neither name climbs out of its own
    two = [f['name'] for f in mit.UrlSource(['https://a.example/x/i.fits', 'https://b.example/x/i.fits']).files()]
    assert len(set(two)) == 2 and all('..' not in n for n in two)


@pytest.mark.parametrize('address', ['http://127.0.0.1:8080/firefly/a.fits', 'http://169.254.170.2/v2/a.fits', 'http://10.1.2.3/a.fits',
                                     'https://user:pw@irsa.ipac.caltech.edu/a.fits', 'ftp://irsa.ipac.caltech.edu/a.fits'])
def test_a_listed_address_inside_the_deployment_is_not_read(address, monkeypatch):
    monkeypatch.delenv('IMAGE_HOSTS_PRIVATE', raising=False)
    assert not mit.public_host(address)
    source = mit.UrlSource([address])
    with pytest.raises(mit.Problem):
        source.read({'address': address, 'name': 'a.fits'}, 0, 99)
