"""The checks an ingest makes on a converted table before it may be published (tools/ingest_task.py)."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parent.parent / "tools"

duckdb = pytest.importorskip("duckdb")
pytest.importorskip("astropy_healpix")
np = pytest.importorskip("numpy")

sys.path.insert(0, str(TOOLS))
import ingest_task  # noqa: E402


@pytest.fixture(scope="module")
def converted(tmp_path_factory) -> Path:
    """A small all-sky table, converted as an ingest would."""
    work = tmp_path_factory.mktemp("ingest")
    rng = np.random.default_rng(7)
    n = 40000
    ra = rng.uniform(0, 360, n)
    dec = np.degrees(np.arcsin(rng.uniform(-1, 1, n)))
    with open(work / "in.csv", "w") as f:
        f.write("id,ra,dec,mag\n")
        for i in range(n):
            f.write(f"{i},{ra[i]:.7f},{dec[i]:.7f},{rng.uniform(5, 20):.3f}\n")
        f.write(",,,\n")                                   # a row with no position
    subprocess.run([sys.executable, str(TOOLS / "make_parquet_catalog.py"), str(work / "in.csv"), str(work / "out"),
                    "--rows-per-file", "15000"], check=True, capture_output=True)
    return work / "out"


def test_a_good_table_passes_and_names_a_cone_to_check_later(converted: Path):
    report = {"notes": []}
    ingest_task.check(str(converted), report)
    test = report["searchTest"]
    assert report["rows"] == 40000 and len(report["files"]) == 3
    assert test["sorted"] and test["indexWrong"] == 0 and test["cones"] == 25
    assert test["rowsFound"] >= 25                          # each cone is centred on a row
    assert report["checkCone"]["count"] >= 1


def damaged(converted: Path, tmp_path: Path, select: str) -> str:
    con = duckdb.connect()
    for f in sorted(converted.glob("*.parquet")):
        con.execute(f"COPY ({select.format(src=f)}) TO '{tmp_path / f.name}' (FORMAT parquet)")
    return str(tmp_path)


@pytest.mark.parametrize("select, says", [
    ("SELECT * FROM read_parquet('{src}') ORDER BY mag", "not in index order"),
    ("SELECT * REPLACE (CASE WHEN id % 50 = 0 THEN hpx29 + 4096 ELSE hpx29 END AS hpx29) "
     "FROM read_parquet('{src}') ORDER BY hpx29", "does not match the positions"),
    ("SELECT * REPLACE (CASE WHEN id % 50 = 0 THEN (ra + 40) % 360 ELSE ra END AS ra) "
     "FROM read_parquet('{src}')", "does not match the positions"),
])
def test_a_table_that_would_search_wrongly_is_refused(converted: Path, tmp_path: Path, select: str, says: str):
    with pytest.raises(RuntimeError, match=says):
        ingest_task.check(damaged(converted, tmp_path, select), {"notes": []})


def test_cone_search_through_the_index_is_compared_with_every_row(converted: Path, tmp_path: Path, monkeypatch):
    """With the sample check out of the way, a wrong index still shows as a cone that comes up short."""
    bad = damaged(converted, tmp_path,
                  "SELECT * REPLACE (hpx29 + (1::BIGINT << 52) AS hpx29) FROM read_parquet('{src}')")
    import astropy_healpix
    real = astropy_healpix.lonlat_to_healpix
    monkeypatch.setattr(astropy_healpix, "lonlat_to_healpix",
                        lambda *a, **k: real(*a, **k) + (1 << 52) if a[2] == 2 ** 29 else real(*a, **k))
    with pytest.raises(RuntimeError, match="through the index"):
        ingest_task.check(bad, {"notes": []})


def test_the_cover_of_a_cone_holds_every_point_in_it():
    from astropy import units as u
    from astropy_healpix import lonlat_to_healpix
    rng = np.random.default_rng(3)
    for lon, lat in [(10.0, 89.95), (200.0, -89.9), (0.001, 0.0), (45.0, 41.8), (123.4, -41.8), (359.999, 20.0)]:
        for radius in (5 / 3600, 0.05, 1.0, 4.0):
            order, cells = ingest_task.cone_cover(lon, lat, radius)
            bearing, dist = rng.uniform(0, 2 * np.pi, 400), np.radians(radius * np.sqrt(rng.uniform(0, 1, 400)))
            a0, b0 = np.radians(lon), np.radians(lat)
            b1 = np.arcsin(np.sin(b0) * np.cos(dist) + np.cos(b0) * np.sin(dist) * np.cos(bearing))
            a1 = a0 + np.arctan2(np.sin(bearing) * np.sin(dist) * np.cos(b0), np.cos(dist) - np.sin(b0) * np.sin(b1))
            inside = lonlat_to_healpix((np.degrees(a1) % 360) * u.deg, np.degrees(b1) * u.deg, 2 ** order, order="nested")
            assert set(inside.tolist()) <= set(cells), (lon, lat, radius)


def discover(root: Path, db: Path):
    done = subprocess.run([sys.executable, str(TOOLS / "make_duckdb_catalog.py"), "--db", str(db),
                           "--discover", str(root), "--require-column", "hpx29"], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    import json
    said = [json.loads(line.split(" ", 1)[1]) for line in done.stderr.splitlines() if line.startswith("TAPC ")]
    return {s["table"]: s for s in said}


def test_the_service_refuses_files_whose_index_is_wrong_and_warns_of_slow_ones(converted: Path, tmp_path: Path):
    """Files can reach the bucket without passing through an ingest; the service looks before it serves."""
    import shutil
    root = tmp_path / "catalogs"
    shutil.copytree(converted, root / "good")
    (root / "wrong").mkdir()
    (root / "unsorted").mkdir()
    damaged(converted, root / "wrong",
            "SELECT * REPLACE (CASE WHEN id % 50 = 0 THEN hpx29 + 4096 ELSE hpx29 END AS hpx29) "
            "FROM read_parquet('{src}') ORDER BY hpx29")
    con = duckdb.connect()
    con.execute(f"COPY (SELECT * FROM read_parquet('{converted}/*.parquet') ORDER BY mag) "
                f"TO '{root}/unsorted/part-00.parquet' (FORMAT parquet, ROW_GROUP_SIZE 5000)")

    said = discover(root, tmp_path / "catalog.duckdb")
    assert said["good"]["served"] and not said["good"]["warnings"]
    assert not said["wrong"]["served"] and "does not match the positions" in said["wrong"]["why"]
    assert said["unsorted"]["served"] and "will be slow" in said["unsorted"]["warnings"][0]

    served = duckdb.connect(str(tmp_path / "catalog.duckdb"), read_only=True)
    names = {r[0] for r in served.execute("SELECT table_name FROM tap_schema.tables").fetchall()}
    assert {"good", "unsorted"} <= names and "wrong" not in names


@pytest.mark.parametrize("unit, fine", [("mag", True), ("deg", True), ("mas / yr", True), ("Jy/beam", True), ("", True),
                                        ("micron", False), ("DN", False), ("---", False), ("log(cm.s**-2)", False)])
def test_units_are_held_to_the_ivoa_standard(unit, fine):
    assert (ingest_task.unit_problem(unit) is None) == fine


@pytest.mark.parametrize("ucd, fine", [("pos.eq.ra;meta.main", True), ("phot.mag;em.IR.J", True), ("", True),
                                       ("POS_EQ_RA_MAIN", False), ("phot.mag;em.opt.banana", False),
                                       ("meta.main;pos.eq.ra", False)])
def test_ucds_are_held_to_the_ivoa_list(ucd, fine):
    assert (ingest_task.ucd_problem(ucd) is None) == fine


def test_a_report_names_units_and_ucds_that_are_not_standard(tmp_path: Path):
    (tmp_path / "in.csv").write_text("id,ra,dec,flux,size\n1,10.0,20.0,1.5,3\n2,11.0,21.0,2.5,4\n")
    (tmp_path / "schema.csv").write_text("column_name,datatype,unit,ucd,description\n"
                                         "ra,double,deg,pos.eq.ra;meta.main,Right ascension\n"
                                         "flux,double,micron,phot.flux;em.banana,Flux\n"
                                         "size,double,arcsec,phys.angSize,Size\n")
    subprocess.run([sys.executable, str(TOOLS / "make_parquet_catalog.py"), str(tmp_path / "in.csv"), str(tmp_path / "out"),
                    "--schema", str(tmp_path / "schema.csv")], check=True, capture_output=True)
    report = {"notes": []}
    ingest_task.check(str(tmp_path / "out"), report)
    flux = next(c for c in report["columns"] if c["name"] == "flux")
    assert "unitProblem" in flux and "ucdProblem" in flux
    assert report["badUnits"] == 1 and report["badUcds"] == 1
    assert not any("Problem" in k for c in report["columns"] if c["name"] != "flux" for k in c)


def test_a_served_table_can_be_checked_again_without_storing_anything(converted: Path, tmp_path: Path, monkeypatch):
    """MODE=check fetches the served files its job lists, runs the checks, and leaves the report and nothing else."""
    import io
    import json
    import shutil
    import types

    put, deleted = {}, []
    job = "AROATEST:0123"
    files = sorted(converted.glob("*.parquet"))
    manifest = {"job": job, "mode": "check", "name": "t", "source": "catalogs/t/", "folder": True, "inputs": [
        {"role": "table", "bucket": "cat", "key": f"catalogs/t/{p.name}", "size": p.stat().st_size, "name": p.name} for p in files]}

    class S3:
        def get_paginator(self, _):
            raise AssertionError("the task lists no bucket")

        def get_object(self, Bucket, Key, **kw):
            assert (Bucket, Key) == ("panel", f"jobs/{job}/job.json")
            return {"Body": io.BytesIO(json.dumps(manifest).encode())}

        def download_file(self, bucket, key, to):
            shutil.copy(converted / key.split("/")[-1], to)

        def put_object(self, Bucket, Key, Body, **kw):
            put[(Bucket, Key)] = Body

        def upload_file(self, *a):
            raise AssertionError("a check stores no table")

        def delete_object(self, **kw):
            deleted.append(kw)

    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda name: S3()))
    for k, v in dict(MODE="check", NAME="t", JOB_BUCKET="panel", JOB_ID=job, WORK=str(tmp_path / "work")).items():
        monkeypatch.setenv(k, v)
    with pytest.raises(SystemExit) as done:
        ingest_task.main()
    assert done.value.code == 0 and not deleted
    assert list(put) == [("panel", f"jobs/{job}/out/_report.json")]
    report = json.loads(put[("panel", f"jobs/{job}/out/_report.json")])
    assert report["ok"] and report["mode"] == "check" and report["rows"] == 40000 and report["source"] == "catalogs/t/"
    assert report["searchTest"]["cones"] == 25 and "sample" not in report and "dropped" not in report


# ---- a HATS catalog in the incoming area ------------------------------------------

def _ingest():
    import importlib.util
    import os
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'tools', 'ingest_task.py')
    spec = importlib.util.spec_from_file_location('ingest_task_for_hats', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_hats_tree_is_recognized_and_fetched_whole():
    names = ['properties', 'hats.properties', 'partition_info.csv', 'skymap.fits', 'dataset/_metadata',
             'dataset/_common_metadata', 'dataset/Norder=0/Dir=0/Npix=1.parquet', 'dataset/Norder=1/Dir=0/Npix=16.parquet']
    root, wanted = _ingest().hats_tree(names, lambda n: '')
    assert root == ''
    assert wanted == ['properties', 'hats.properties', 'dataset/_common_metadata',
                      'dataset/Norder=0/Dir=0/Npix=1.parquet', 'dataset/Norder=1/Dir=0/Npix=16.parquet']


def test_irsas_layout_and_a_collection():
    names = ['collection.properties', 'README.txt', 'cat-hats/hats.properties', 'cat-hats/partition_info.csv',
             'cat-hats/dataset/Norder=0/Dir=0/Npix=2/part0.snappy.parquet', 'cat-hats_margin/hats.properties',
             'cat-hats_margin/dataset/Norder=0/Dir=0/Npix=2/part0.snappy.parquet']
    text = '# a collection\nhats_primary_table_url=cat-hats\nall_margins=cat-hats_margin\n'
    root, wanted = _ingest().hats_tree(names, lambda n: text)
    assert root == 'cat-hats/'
    assert wanted == ['cat-hats/hats.properties', 'cat-hats/dataset/Norder=0/Dir=0/Npix=2/part0.snappy.parquet']


def test_an_ordinary_folder_is_not_hats():
    ingest = _ingest()
    assert ingest.hats_tree(['a.csv', 'b.csv'], lambda n: '') is None
    assert ingest.hats_tree(['part-00.parquet', 'part-01.parquet'], lambda n: '') is None
    assert ingest.hats_tree(['properties', 'notes.txt'], lambda n: '') is None
    assert ingest.hats_tree(['collection.properties', 'x/properties', 'x/dataset/Norder=0/Dir=0/Npix=1.parquet'],
                            lambda n: 'hats_primary_table_url=../elsewhere\n') is None


def test_an_image_ingest_names_one_file_to_fetch_after_publishing():
    """The smallest file of the collection, by the address the table gives, with the checksum of what was read of it."""
    import hashlib
    import ingest_task

    class Source:
        data = {'big.fits': b'b' * 9000, 'small.fits': bytes(range(250)) * 23}       # 5,750 bytes

        def files(self):
            return [{'name': n, 'size': len(d)} for n, d in sorted(self.data.items())]

        def read(self, f, a, b):
            return self.data[f['name']][a:b + 1]

    rows = [{'file': 'big.fits', 'access_url': 'https://x/data/t/s/big.fits', 'access_estsize': 9},
            {'file': 'small.fits', 'access_url': 'https://x/data/t/s/small.fits', 'access_estsize': 6},
            {'file': 'small.fits', 'access_url': 'https://x/data/t/s/small.fits', 'access_estsize': 6}]
    got = ingest_task.check_file(Source(), rows)
    small = Source.data['small.fits']
    assert got == {'url': 'https://x/data/t/s/small.fits', 'file': 'small.fits', 'size': 5750, 'bytes': 5750,
                   'sha256': hashlib.sha256(small).hexdigest(), 'head': hashlib.sha256(small[:2880]).hexdigest()}

    # Of a large file only the start is read, and the checksum is of that.
    ingest_task.CHECK_BYTES, before = 4000, ingest_task.CHECK_BYTES
    try:
        got = ingest_task.check_file(Source(), rows)
        assert got['size'] == 5750 and got['bytes'] == 4000 and got['sha256'] == hashlib.sha256(small[:4000]).hexdigest()
    finally:
        ingest_task.CHECK_BYTES = before

    # A file that reads short of its size is not offered as the one to compare with.
    Source.data['small.fits'] = small[:100]
    Source.files = lambda self: [{'name': 'small.fits', 'size': 5750}, {'name': 'big.fits', 'size': 9000}]
    with pytest.raises(RuntimeError):
        ingest_task.check_file(Source(), rows)
