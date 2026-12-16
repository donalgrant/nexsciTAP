"""
What a review of tools/ingest_task.py found on 15 December 2026, each held by a test.

The input of an ingest is somebody else's catalog:  its cells, its headings, its metadata and the
names of its files are whatever its author wrote.  None of it may make a wrong table look right,
leave the task's own folders, run as SQL, or make a report the panel's page cannot read.
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parent.parent / "tools"

duckdb = pytest.importorskip("duckdb")
pytest.importorskip("astropy_healpix")
np = pytest.importorskip("numpy")

sys.path.insert(0, str(TOOLS))
import ingest_task  # noqa: E402
import votable_metadata  # noqa: E402


# ---- what the tests are made of ------------------------------------------------------

@pytest.fixture(scope="module")
def good(tmp_path_factory) -> Path:
    """A small all-sky table, converted as an ingest would."""
    work = tmp_path_factory.mktemp("review-ingest")
    rng = np.random.default_rng(11)
    n = 6000
    ra = rng.uniform(0, 360, n)
    dec = np.degrees(np.arcsin(rng.uniform(-1, 1, n)))
    with open(work / "in.csv", "w") as f:
        f.write("id,ra,dec,mag\n")
        for i in range(n):
            f.write(f"{i},{ra[i]:.7f},{dec[i]:.7f},{rng.uniform(5, 20):.3f}\n")
    subprocess.run([sys.executable, str(TOOLS / "make_parquet_catalog.py"), str(work / "in.csv"), str(work / "out")],
                   check=True, capture_output=True)
    return work / "out"


def changed(good: Path, to: Path, select: str, name: str = "part-00.parquet") -> str:
    """The good table written again with `select` ({src} is its file), as files placed by hand would be."""
    to.mkdir(parents=True, exist_ok=True)
    duckdb.connect().execute(f"COPY ({select.format(src=good / 'part-00.parquet')}) TO '{to / name}' (FORMAT parquet)")
    return str(to)


def checked(folder: str, **report) -> dict:
    report = {"notes": [], **report}
    with contextlib.redirect_stdout(io.StringIO()):
        ingest_task.check(folder, report)
    return report


def strictly(body: bytes) -> dict:
    """Read as a browser's JSON.parse reads:  NaN and Infinity are not JSON."""
    def no(word):
        raise ValueError(f"not JSON: {word}")
    return json.loads(body, parse_constant=no)


class FakeS3:
    """A stand-in for boto3's S3 client:  {(bucket, key): bytes}, and a list of what was done, in order."""

    def __init__(self):
        self.o, self.did = {}, []

    def put(self, bucket, key, data):
        self.o[(bucket, key)] = data if isinstance(data, bytes) else Path(data).read_bytes()

    def get_paginator(self, _):
        pages = lambda Bucket, Prefix: [{"Contents": [{"Key": k, "Size": len(v), "ETag": '"e"'}  # noqa: E731
                                                       for (b, k), v in sorted(self.o.items())
                                                       if b == Bucket and k.startswith(Prefix)]}]
        return types.SimpleNamespace(paginate=pages)

    def get_object(self, Bucket, Key, **kw):
        return {"Body": io.BytesIO(self.o[(Bucket, Key)])}

    def head_object(self, Bucket, Key):
        return {"ContentLength": len(self.o[(Bucket, Key)])}

    def download_file(self, bucket, key, path):
        self.did.append(("download", key))
        Path(path).write_bytes(self.o[(bucket, key)])

    def upload_file(self, path, bucket, key):
        self.did.append(("upload", key))
        self.o[(bucket, key)] = Path(path).read_bytes()

    def put_object(self, Bucket, Key, Body, **kw):
        self.did.append(("put", Key, Body))
        self.o[(Bucket, Key)] = Body

    def delete_object(self, Bucket, Key):
        self.o.pop((Bucket, Key), None)


JOB = "AROATEST:0123abcd"           # the task's name for itself, and so for its job (tests/test_ingest_jobs.py)
OUT = f"jobs/{JOB}/out/"


def manifest_for(s3: FakeS3, env: dict) -> dict:
    """What the panel lists for a job (job_inputs in deploy/panel/functions/panel.py):  the task reads only this."""
    mode, bucket = env.get("MODE", "convert"), env.get("SRC_BUCKET", "up")
    main = env.get("SRC_KEY") or env.get("SRC_PREFIX") or ""
    keys = sorted(k for b, k in s3.o if b == bucket and (k.startswith(main) if main.endswith("/") else k == main))
    if mode in ("describe", "check"):
        keys = [k for k in keys if "/" not in k[len(main):] and k.endswith(".parquet")]
    inputs = [{"role": "table", "bucket": bucket, "key": k, "size": len(s3.o[(bucket, k)]),
               "name": k[len(main):] if main.endswith("/") else k.rsplit("/", 1)[-1]} for k in keys]
    return {"job": JOB, "mode": mode, "name": "t", "source": main, "folder": main.endswith("/"), "inputs": inputs}


def run(monkeypatch, s3: FakeS3, **env) -> tuple[int, dict]:
    """One run of the task, as one job.  (its exit status, its report read strictly)"""
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda name: s3))
    for name in ("MODE", "NAME", "SRC_KEY", "SRC_PREFIX", "SCHEMA_KEY", "SCHEMA_BUCKET", "RENAME", "ROW_GROUP",
                 "DESCRIPTION", "RA", "DEC", "TASK_MEMORY_MB", "WORK", "WORK_DIR"):
        monkeypatch.delenv(name, raising=False)
    s3.o[("panel", f"jobs/{JOB}/job.json")] = json.dumps(manifest_for(s3, env)).encode()
    settings = {k: v for k, v in env.items() if not k.startswith("SRC_")}       # where the inputs are is the manifest's to say
    for k, v in dict(NAME="t", JOB_BUCKET="panel", JOB_ID=JOB, **settings).items():
        monkeypatch.setenv(k, v)
    with pytest.raises(SystemExit) as done, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        ingest_task.main()
    return done.value.code, strictly(s3.o[("panel", OUT + "_report.json")])


def csv_of(rows: int = 3000, more: str = "") -> bytes:
    lines = ["id,ra,dec"] + [f"{i},{(i * 0.37) % 360:.5f},{((i * 0.11) % 160) - 80:.5f}" for i in range(rows)]
    return ("\n".join(lines) + "\n" + more).encode()


# ---- 1.  positions that are not positions;  a report a browser can read ----------------

@pytest.mark.parametrize("what", ["'nan'::DOUBLE AS ra", "'inf'::DOUBLE AS ra", "'nan'::DOUBLE AS dec",
                                  "400.0::DOUBLE AS ra", "-0.5::DOUBLE AS ra", "95.0::DOUBLE AS dec"])
def test_a_position_that_is_not_one_fails_the_ingest(good: Path, tmp_path: Path, what: str):
    """One row with a NaN, an infinite or an impossible position used to pass every check (NaN matches its own index)."""
    value, _, column = what.partition(" AS ")
    bad = changed(good, tmp_path / "bad",
                  f"SELECT * REPLACE (CASE WHEN id = 17 THEN {value} ELSE {column} END AS {column}) FROM read_parquet('{{src}}')")
    with pytest.raises(RuntimeError, match="not a number or (is|are) outside"):
        checked(bad)


def test_a_report_is_strict_json_whatever_it_holds():
    report = {"ok": True, "notes": ["fine"], "position": {"raMin": 0.0, "raMax": float("nan"), "decMax": float("inf")},
              "checkCone": {"ra": float("-inf"), "dec": 1.5, "count": 3}, "rows": [1, float("nan"), np.float64("nan")]}
    said = strictly(ingest_task.report_bytes(report))
    assert said["position"] == {"raMin": 0.0, "raMax": None, "decMax": None}
    assert said["checkCone"] == {"ra": None, "dec": 1.5, "count": 3} and said["rows"] == [1, None, None]


def test_an_input_with_a_nan_position_is_not_staged_and_its_report_can_be_read(tmp_path: Path, monkeypatch):
    s3 = FakeS3()
    s3.put("up", "upload/t.csv", csv_of(more="9999,nan,10.0\n"))
    code, report = run(monkeypatch, s3, MODE="convert", SRC_KEY="upload/t.csv", WORK=str(tmp_path / "w"))     # read strictly
    if code == 0:
        # The converter may leave such a row out, as it does a row with no position, and say so.
        assert report["ok"] and report["rows"] == 3000 and report["dropped"] == 1
        assert report["position"]["raMax"] <= 360 and report["position"]["decMax"] <= 90
    else:
        assert report["ok"] is False and "osition" in report["error"]
        assert not [k for b, k in s3.o if b != "up" and k.endswith(".parquet")]


# ---- 2.  a HATS tree whose file names leave the folder;  an output folder that starts empty ----

@pytest.mark.parametrize("name, fine", [("dataset/Norder=0/Dir=0/Npix=1.parquet", True), ("properties", True),
                                        ("dataset/Norder=0/../../../../out/zz.parquet", False), ("/etc/x.parquet", False),
                                        ("dataset//Npix=1.parquet", False), ("dataset/./Npix=1.parquet", False),
                                        ("..", False), ("", False), ("dataset\\..\\x.parquet", False)])
def test_a_name_that_would_leave_its_folder_is_known(name: str, fine: bool):
    assert ingest_task.stays_inside(name) is fine


def test_a_hats_tree_cannot_write_outside_its_folder(good: Path, tmp_path: Path, monkeypatch):
    """Keys with ".." in them were joined to the local path as they stood:  one landed in the output folder and was staged."""
    work = tmp_path / "deep" / "work"
    s3, k = FakeS3(), "upload/incoming/cat/"
    planted = changed(good, tmp_path / "mk", "SELECT * FROM read_parquet('{src}') ORDER BY hpx29 DESC LIMIT 2", "p.parquet")
    s3.put("up", k + "properties", b"hats_col_ra=ra\nhats_col_dec=dec\n")
    s3.put("up", k + "dataset/Norder=0/Dir=0/Npix=1.parquet", good / "part-00.parquet")
    s3.put("up", k + "dataset/Norder=0/../../../../out/zz-planted.parquet", Path(planted) / "p.parquet")
    s3.put("up", k + "dataset/Norder=0/../../../../../ESCAPED.parquet", b"anything")
    code, report = run(monkeypatch, s3, MODE="convert", SRC_KEY=k, WORK=str(work))
    assert code == 1 and report["ok"] is False and "folder" in report["error"]
    assert not (tmp_path / "deep" / "ESCAPED.parquet").exists() and not (work / "out" / "zz-planted.parquet").exists()
    assert not [key for b, key in s3.o if b != "up" and key.endswith(".parquet")]


def test_a_run_starts_with_an_empty_output_folder(good: Path, tmp_path: Path, monkeypatch):
    """Whatever lay in the output folder was checked and left with the table, to be staged."""
    work = tmp_path / "w"
    (work / "out").mkdir(parents=True)
    changed(good, work / "out", "SELECT * FROM read_parquet('{src}') ORDER BY hpx29 DESC LIMIT 1", "zz-left-behind.parquet")
    s3 = FakeS3()
    s3.put("up", "upload/t.csv", csv_of())
    code, report = run(monkeypatch, s3, MODE="convert", SRC_KEY="upload/t.csv", WORK=str(work))
    assert code == 0 and report["ok"] and report["rows"] == 3000
    assert sorted(key for b, key in s3.o if b == "panel") == [f"jobs/{JOB}/job.json", OUT + "_report.json", OUT + "part-00.parquet"]


# ---- 3.  the input's text in the report, bounded ---------------------------------------

def test_text_from_the_input_is_cut_to_size_in_the_report(good: Path, tmp_path: Path):
    """A description, a unit or a UCD of any length went into the report whole:  a 12 MB report was made."""
    long = "A" * 300_000
    meta = {"id": {"description": long, "unit": long, "ucd": long}, "mag": {"unit": "B" * 5000}}
    cols = [(r[0], r[1], meta.get(r[0], {})) for r in
            duckdb.connect().execute(f"DESCRIBE SELECT * FROM read_parquet('{good}/part-00.parquet')").fetchall()]
    votable = votable_metadata.build(cols, "T" * 300_000)
    (tmp_path / "big").mkdir()
    duckdb.connect().execute(
        f"COPY (SELECT * FROM read_parquet('{good}/part-00.parquet')) TO '{tmp_path}/big/part-00.parquet' (FORMAT parquet, "
        f"KV_METADATA {{'{votable_metadata.VERSION_KEY}': '1.0', '{votable_metadata.CONTENT_KEY}': '{votable}'}})")
    report = checked(str(tmp_path / "big"))
    c = next(c for c in report["columns"] if c["name"] == "id")
    assert len(c["description"]) <= 2000 and len(c["unit"]) <= 64 and len(c["ucd"]) <= 64
    assert len(report["description"]) <= 2000
    assert all(len(note) <= 500 for note in ingest_task.tidy(report)["notes"])
    assert len(ingest_task.report_bytes(report)) < 100_000


def test_only_so_many_columns_are_listed_and_the_report_says_how_many_more(good: Path, monkeypatch):
    monkeypatch.setattr(ingest_task, "COLUMNS_MOST", 3, raising=False)
    report = checked(str(good))
    assert len(report["columns"]) == 3 and report["columnsLeftOut"] == 2          # id, ra, dec, mag, hpx29
    assert any("2 more" in note for note in report["notes"])


def test_a_report_is_never_over_its_size():
    """Past a megabyte the panel, which answers with every staged report at once, could not answer at all."""
    report = {"ok": True, "name": "t", "rows": 5, "notes": ["n" * 400] * 300, "toolOutput": "o" * 4000,
              "columns": [{"name": f"c{i}", "type": "DOUBLE", "unit": "u" * 64, "ucd": "x" * 64, "description": "d" * 2000,
                           "nulls": 0} for i in range(2000)],
              "files": [{"name": "part-00.parquet", "bytes": 10}]}
    body = ingest_task.report_bytes(report)
    said = strictly(body)
    assert len(body) <= ingest_task.REPORT_MOST
    assert said["ok"] is True and said["rows"] == 5 and said["files"] == report["files"]
    assert any("too large" in note for note in said["notes"])


def test_every_long_text_in_a_report_is_cut():
    said = strictly(ingest_task.report_bytes({"ok": False, "notes": ["x" * 9000], "error": "e" * 9000,
                                              "source": "s" * 90_000, "images": {"left_out": ["f" * 50_000]}}))
    assert len(said["notes"][0]) <= 500 and len(said["error"]) <= 1000
    assert len(said["source"]) <= 4000 and len(said["images"]["left_out"][0]) <= 4000


# ---- 4.  names that would run as SQL ---------------------------------------------------

SECRET = "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI=/v2/credentials/1234"


def test_a_file_name_is_not_run_as_sql(good: Path, tmp_path: Path, monkeypatch):
    """In check and describe modes a file's name went into read_parquet('...') as it stood."""
    folder = tmp_path / "served"
    folder.mkdir()
    (tmp_path / "secret.txt").write_text(SECRET)
    shutil.copy(good / "part-00.parquet", folder / "a.parquet")
    evil = ("a.parquet', file_row_number=true), (SELECT error(content) AS e FROM read_text('..'||chr(47)||'secret.txt')) x "
            "WHERE e IS NULL) --.parquet")
    shutil.copy(good / "part-00.parquet", folder / evil)
    monkeypatch.chdir(folder)
    with pytest.raises(Exception) as told:
        checked(str(folder))
    assert SECRET not in str(told.value) and "name" in str(told.value)


def test_a_folder_with_an_odd_file_name_is_not_fetched_to_be_checked(good: Path, tmp_path: Path, monkeypatch):
    s3 = FakeS3()
    s3.put("up", "catalogs/t/part-00.parquet", good / "part-00.parquet")
    s3.put("up", "catalogs/t/it's.parquet", good / "part-00.parquet")
    code, report = run(monkeypatch, s3, MODE="check", SRC_PREFIX="catalogs/t/", WORK=str(tmp_path / "w"))
    assert code == 1 and report["ok"] is False and "name" in report["error"]
    assert ("download", "catalogs/t/it's.parquet") not in s3.did


def test_a_column_name_is_not_run_as_sql(good: Path, tmp_path: Path):
    """A heading with a double quote closed the quotation in count("...") and went on as SQL."""
    (tmp_path / "secret.txt").write_text(SECRET)
    folder = tmp_path / "served"
    name = (f'''id") + (SELECT length(content) FROM read_text('{tmp_path}/secret.txt') WHERE error(content) IS NULL) '''
            f'''FROM read_parquet('{folder}/*.parquet') --''')
    quoted = '"' + name.replace('"', '""') + '"'
    changed(good, folder, f"SELECT *, 1 AS {quoted} FROM read_parquet('{{src}}')")
    report = checked(str(folder))
    assert SECRET not in json.dumps(report)
    assert not any("could not be counted" in note for note in report["notes"])
    assert [c["nulls"] for c in report["columns"]] == [0] * 6


def test_the_checks_read_nothing_outside_the_table(good: Path, tmp_path: Path):
    """The engine that checks a table can open that table's folder and nothing else."""
    (tmp_path / "secret.txt").write_text(SECRET)
    con = ingest_task.engine_for(str(good))
    assert con.execute(f"SELECT count(*) FROM read_parquet('{good}/part-00.parquet')").fetchone()[0] == 6000
    with pytest.raises(Exception, match="(?i)permission|disabled|not allowed"):
        con.execute(f"SELECT content FROM read_text('{tmp_path}/secret.txt')").fetchall()


# ---- 5.  rows the index cannot find ----------------------------------------------------

@pytest.mark.parametrize("select, says", [
    ("SELECT * REPLACE (CASE WHEN id % 1000 = 7 THEN NULL ELSE hpx29 END AS hpx29) FROM read_parquet('{src}')", "no index"),
    ("SELECT * REPLACE (hpx29::DOUBLE AS hpx29) FROM read_parquet('{src}')", "BIGINT"),
    ("SELECT * REPLACE (hpx29::VARCHAR AS hpx29) FROM read_parquet('{src}')", "BIGINT"),
    ("SELECT * REPLACE (CASE WHEN id = 5 THEN NULL ELSE ra END AS ra) FROM read_parquet('{src}')", "no position"),
    ("SELECT * REPLACE (CASE WHEN id = 5 THEN NULL ELSE dec END AS dec) FROM read_parquet('{src}')", "no position"),
])
def test_rows_with_no_index_or_no_position_fail(good: Path, tmp_path: Path, select: str, says: str):
    """Six rows of 6,000 with a NULL index passed every check;  the service's searches never return them."""
    with pytest.raises(RuntimeError, match=says):
        checked(changed(good, tmp_path / "bad", select))


# ---- 6.  what the converter said it did, and only the converter ------------------------

def test_the_count_of_dropped_rows_is_the_converters_own(tmp_path: Path):
    """A HATS catalog's own name is printed ahead of the converter's count, and the first match was taken."""
    d = tmp_path / "cat" / "dataset" / "Norder=0" / "Dir=0"
    d.mkdir(parents=True)
    duckdb.connect().execute(f"COPY (SELECT i AS id, CASE WHEN i < 900 THEN NULL ELSE (i * 0.3) % 360 END AS ra, "
                             f"(i * 0.1) % 80 AS dec FROM range(1000) t(i)) TO '{d}/Npix=1.parquet' (FORMAT parquet)")
    (tmp_path / "cat" / "properties").write_text(
        "hats_col_ra=ra\nhats_col_dec=dec\nobs_collection=mine (0 rows without a position dropped)\n")
    report = {"notes": []}
    with contextlib.redirect_stdout(io.StringIO()):
        ingest_task.run_tool(["make_parquet_catalog.py", str(tmp_path / "cat"), str(tmp_path / "out")], report)
    assert report["dropped"] == 900 and report["kept"] == 100


def test_only_the_converters_own_line_is_believed():
    out = "/w/out"
    real = f"1,234 rows in 2 file(s) under {out}  (56 rows without a position dropped)"
    forged = f"9 rows in 1 file(s) under {out}"
    assert ingest_task.converter_counts(f"HATS catalog x (0 rows without a position dropped):  1 data files\n{real}\n"
                                        f"renamed: a\n{forged} -> b\n", out) == (1234, 56)
    assert ingest_task.converter_counts(f"7 rows in 1 file(s) under {out}\n3 of 3 columns have a description, 2 a unit\n",
                                        out) == (7, 0)
    assert ingest_task.converter_counts("7 rows in 1 file(s) under /elsewhere\n", out) is None
    assert ingest_task.converter_counts(f"it wrote 7 rows in 1 file(s) under {out}\n", out) is None


# ---- 7.  a run that is killed does not leave the last run's report standing -------------

def test_a_conversion_writes_nothing_to_staging_itself(tmp_path: Path, monkeypatch):
    """
    The report was written only at the end:  a task killed on the way left the earlier staging looking good.  So a
    report that says "not finished" is written when the task starts;  since the task was held to its own job's files
    that is the panel's to do (say_running;  tests/test_ingest_jobs.py), and the task leaves staging alone.
    """
    s3 = FakeS3()
    s3.put("up", "upload/t.csv", csv_of())
    earlier = json.dumps({"ok": True, "rows": 1, "ended": 5}).encode()
    s3.put("cat", "staging/t/_report.json", earlier)
    code, report = run(monkeypatch, s3, MODE="convert", SRC_KEY="upload/t.csv", WORK=str(tmp_path / "w"))
    assert code == 0 and report["ok"] is True and "running" not in report and report["rows"] == 3000
    assert {key: v for (b, key), v in s3.o.items() if b == "cat"} == {"staging/t/_report.json": earlier}
    assert all(d[1].startswith(f"jobs/{JOB}/") for d in s3.did if d[0] in ("put", "upload"))


def test_a_check_of_a_served_table_writes_one_report(good: Path, tmp_path: Path, monkeypatch):
    s3 = FakeS3()
    s3.put("up", "catalogs/t/part-00.parquet", good / "part-00.parquet")
    code, report = run(monkeypatch, s3, MODE="check", SRC_PREFIX="catalogs/t/", WORK=str(tmp_path / "w"))
    assert code == 0 and report["ok"] and report["rows"] == 6000
    assert [d[:2] for d in s3.did if d[0] in ("put", "upload")] == [("put", OUT + "_report.json")]


# ---- a table the converter got wrong (its "rowid" fault) is caught here -----------------

def test_a_table_with_more_or_fewer_rows_than_the_converter_kept_fails(good: Path, tmp_path: Path):
    """An input column named rowid made the converter write a row twice and lose another, and say nothing."""
    twice = changed(good, tmp_path / "twice", "SELECT * FROM (SELECT * FROM read_parquet('{src}') UNION ALL "
                                              "SELECT * FROM read_parquet('{src}') WHERE id = 17) ORDER BY hpx29")
    assert checked(twice)["rows"] == 6001                       # sorted, and each index right:  nothing else notices
    with pytest.raises(RuntimeError, match="6,001.*6,000"):
        checked(twice, kept=6000)
    lost = changed(good, tmp_path / "lost", "SELECT * FROM read_parquet('{src}') WHERE id <> 17")
    with pytest.raises(RuntimeError, match="5,999.*6,000"):
        checked(lost, kept=6000)
    assert checked(str(good), kept=6000)["rows"] == 6000


def test_a_row_with_another_rows_index_fails(good: Path, tmp_path: Path):
    swapped = changed(good, tmp_path / "swapped",
                      "SELECT * REPLACE (CASE WHEN id = 17 THEN (SELECT hpx29 FROM read_parquet('{src}') WHERE id = 18) "
                      "ELSE hpx29 END AS hpx29) FROM read_parquet('{src}') ORDER BY hpx29")
    with pytest.raises(RuntimeError, match="does not match the positions"):
        checked(swapped, kept=6000)
