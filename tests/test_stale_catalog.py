"""A table whose files have gone from under the catalog (TAP/duckdbsupport.py):  the catalog is asked for again, and the query runs on the new one."""
from __future__ import annotations

import os
import shutil
import threading
import time

import pytest

from TAP import duckdbsupport

duckdb = pytest.importorskip('duckdb')


def _catalog(path, folders):
    """A catalog whose view `everything` is all the folders at once, as ivoa.obscore is all the image tables."""
    tmp = str(path) + '.new'
    con = duckdb.connect(tmp)
    for i, folder in enumerate(folders):
        con.execute(f"CREATE VIEW t{i} AS SELECT * FROM read_parquet('{folder}/*.parquet')")
    con.execute('CREATE VIEW everything AS ' + ' UNION ALL '.join(f'SELECT * FROM t{i}' for i in range(len(folders))))
    con.close()
    os.replace(tmp, path)


@pytest.fixture
def stale(tmp_path):
    folders = []
    for name, n in (('a', 3), ('b', 4)):
        folder = tmp_path / name
        folder.mkdir()
        duckdb.connect().execute(f"COPY (SELECT range AS n FROM range({n})) TO '{folder}/p.parquet' (FORMAT parquet)")
        folders.append(str(folder))
    db = str(tmp_path / 'catalog.duckdb')
    _catalog(db, folders)
    shutil.rmtree(folders[1])                           # a table is removed;  the catalog still names it
    return db, folders, {'db': db, 'allowed_directories': [str(tmp_path) + '/']}


def test_a_query_that_meets_missing_files_runs_on_a_catalog_made_again(stale):
    db, folders, info = stale
    made = []

    def entry_point():                                  # what the container's loop does when it sees the flag
        for _ in range(200):
            if os.path.exists(db + duckdbsupport.REFRESH_FLAG):
                os.remove(db + duckdbsupport.REFRESH_FLAG)
                time.sleep(0.3)
                _catalog(db, folders[:1])
                made.append(1)
                return
            time.sleep(0.05)
    threading.Thread(target=entry_point, daemon=True).start()
    conn = duckdbsupport.connect(info)
    cursor = conn.cursor()
    cursor.execute('SELECT count(*) FROM everything')
    assert cursor.fetchone()[0] == 3 and made == [1]
    cursor.execute('SELECT count(*) FROM t0 WHERE n > ?', [0])      # and the connection goes on working, on the new catalog
    assert cursor.fetchone()[0] == 2
    assert conn.cursor().execute('SELECT count(*) FROM everything').fetchone()[0] == 3
    conn.close()


def test_with_no_new_catalog_the_error_is_the_querys_and_other_errors_are_untouched(stale, monkeypatch):
    db, folders, info = stale
    monkeypatch.setattr(duckdbsupport, 'REFRESH_WAIT', 0.6)
    conn = duckdbsupport.connect(info)
    began = time.time()
    # In the service's own words, which name no table and no file (13 December 2026:  the engine's named the folder).
    with pytest.raises(duckdbsupport.BeingChanged, match='is being changed') as said:
        conn.cursor().execute('SELECT count(*) FROM everything')
    assert 'parquet' not in str(said.value) and str(folders) not in str(said.value)
    assert 0.5 < time.time() - began < 5 and os.path.exists(db + duckdbsupport.REFRESH_FLAG)     # it asked, and waited
    began = time.time()
    with pytest.raises(duckdbsupport.BeingChanged):
        conn.cursor().execute('SELECT count(*) FROM everything')
    assert time.time() - began < 0.4                                                             # once for a connection
    os.remove(db + duckdbsupport.REFRESH_FLAG)
    conn.close()
    conn = duckdbsupport.connect(info)
    with pytest.raises(Exception, match='nothing_like_this'):
        conn.cursor().execute('SELECT nothing_like_this FROM t0')
    assert not os.path.exists(db + duckdbsupport.REFRESH_FLAG)                                   # another error asks for nothing
    assert conn.cursor().execute('SELECT count(*) FROM t0').fetchone()[0] == 3


def test_only_the_engines_own_message_asks_for_a_new_catalog():
    from TAP import duckdbsupport
    assert duckdbsupport._files_gone('IO Error: No files found that match the pattern "s3://b/catalogs/t/*.parquet"')
    assert duckdbsupport._files_gone('No files found that match the pattern "/x/*.parquet"')
    # The same words in a name or a string, which the engine quotes in another error:
    assert not duckdbsupport._files_gone('Binder Error: Referenced column "No files found that match the pattern" not found')
    assert not duckdbsupport._files_gone("Conversion Error: Could not convert string 'No files found that match the pattern \"x' to DOUBLE")
