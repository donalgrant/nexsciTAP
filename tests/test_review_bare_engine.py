"""
The engine that reads a query's tables is gone before the query runs.

From 12 to 15 December 2026 it stayed open in each request's process:  about
170 MB of the process's 2 GB, with its own threads.  An uploaded cross-match
of scattered positions, which runs close to that limit, then failed with
"Out of Memory" on every large table (found on 15 December by the checks after
a rebuild;  the image before the engine was added answers the same uploads).
"""

import pytest

duckdb = pytest.importorskip('duckdb')

from TAP import duckdbsupport


@pytest.fixture
def made(monkeypatch):
    engines = []
    real = duckdbsupport._bare

    def bare():
        engines.append(real())
        return engines[-1]
    monkeypatch.setattr(duckdbsupport, '_bare', bare)
    return engines


def closed(duck):
    try:
        duck.execute('SELECT 1')
    except Exception:
        return True
    return False


def test_the_engine_that_reads_a_query_is_closed_when_it_has_read_it(made):
    assert duckdbsupport.query_tables(None, 'SELECT a FROM t, s.u WHERE a > 1') == ['t', 's.u']
    assert len(made) == 1 and closed(made[0])


def test_it_is_closed_when_the_query_is_refused(made):
    with pytest.raises(duckdbsupport.NotAllowed):
        duckdbsupport.query_tables(None, "SELECT * FROM read_parquet('x')")
    assert len(made) == 1 and closed(made[0])


def test_a_second_query_in_one_process_is_read_as_the_first(made):
    for _ in range(2):
        assert duckdbsupport.query_tables(None, 'SELECT 1 FROM allwise ORDER BY (SELECT max(x) FROM other)') == ['other', 'allwise']
        with pytest.raises(duckdbsupport.NotAllowed):
            duckdbsupport.query_tables(None, 'SELECT pg_get_viewdef(1) FROM allwise')
    assert len(made) == 4 and all(closed(duck) for duck in made)


def test_the_engine_is_made_small():
    duck = duckdbsupport._bare()
    try:
        assert duck.execute("SELECT current_setting('threads')").fetchone()[0] == 1
    finally:
        duck.close()
