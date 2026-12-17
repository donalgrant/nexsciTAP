"""
Whether a result was cut off is said truly, however large it is.

The mark was written in the header, with the first batch of 10,000 rows, before anyone could know that
there would be more than the limit:  a result cut off above that said OK.  (Found 16 December 2026, after
a tester got 50,000 of many more sources in Firefly and no word of it.)  And an empty result said
OVERFLOW, as did one of exactly the limit's size.
"""
import re
import warnings

import pytest

from tests.test_forkserver import _serve
import requests

BATCH = 10000


@pytest.fixture(scope='module')
def big(tmp_path_factory):
    duckdb = pytest.importorskip('duckdb')
    import subprocess
    import sys
    from pathlib import Path
    root = tmp_path_factory.mktemp('overflow')
    con = duckdb.connect()
    con.execute(f"COPY (SELECT range::BIGINT AS n, (range % 360)::DOUBLE AS ra, 0.0::DOUBLE AS dec FROM range(25000)) TO '{root}/t.parquet' (FORMAT parquet)")
    subprocess.run([sys.executable, str(Path(__file__).resolve().parent.parent / 'tools' / 'make_duckdb_catalog.py'), '--db', f'{root}/c.duckdb',
                    '--table', f't={root}/t.parquet'], check=True, capture_output=True)
    proc, base, _ = _serve(root, 'overflow', web_extra='MAXREC_LIMIT=24000\n',
                           dbms=f'[DBMS]\n    DBMS=duckdb\n    DB={root}/c.duckdb\n    ALLOWED_DIRECTORIES={root}/\n'
                                '[SPTIND]\n    MODE=HPX\n    LEVEL=14\n    XCOL=aiab_x\n    YCOL=aiab_y\n    ZCOL=aiab_z\n    COLNAME=hpx14\n    ENCODING=BASE10\n')
    yield base
    proc.terminate()
    proc.wait(timeout=10)


def _ask(base, query, maxrec=None, fmt='votable'):
    r = requests.post(base + '/TAP/sync', data={'QUERY': query, 'FORMAT': fmt, 'LANG': 'ADQL', **({'MAXREC': str(maxrec)} if maxrec is not None else {})}, timeout=60)
    assert r.status_code == 200, r.text[:300]
    return r.text


@pytest.mark.parametrize('there, maxrec, rows, cut', [
    (25000, 20, 20, True),
    (25000, BATCH - 1, BATCH - 1, True), (25000, BATCH, BATCH, True), (25000, BATCH + 1, BATCH + 1, True),
    (25000, 20000, 20000, True), (25000, 23999, 23999, True),
    (25000, None, 24000, True),                     # the service's own limit
    (25000, 50000, 24000, True),
    (23999, None, 23999, False), (24000, None, 24000, False),
    (589, 589, 589, False), (589, 588, 588, True), (589, 1000, 589, False),
    (BATCH, BATCH, BATCH, False), (20000, 20000, 20000, False), (20001, 20000, 20000, True),
    (0, None, 0, False), (0, 10, 0, False),
])
def test_a_result_says_truly_whether_it_was_cut_off(big, there, maxrec, rows, cut):
    text = _ask(big, f'SELECT n FROM t WHERE n < {there}', maxrec)
    assert text.count('<TR>') == rows
    marks = re.findall(r'<INFO name="QUERY_STATUS" value="(\w+)"', text)
    # As DALI 1.1 has it:  OK before the table, and OVERFLOW after it if rows were left out.
    assert marks == (['OK', 'OVERFLOW'] if cut else ['OK'])
    if cut:
        assert text.index('</TABLE>') < text.index('OVERFLOW') < text.index('</RESOURCE>')


def test_a_request_for_no_rows_is_cut_off(big):
    text = _ask(big, 'SELECT n FROM t', 0)
    assert text.count('<TR>') == 0 and re.findall(r'QUERY_STATUS" value="(\w+)"', text) == ['OK', 'OVERFLOW']


def test_the_clients_library_warns(big):
    pyvo = pytest.importorskip('pyvo')
    tap = pyvo.dal.TAPService(big + '/TAP')
    with pytest.warns(pyvo.dal.exceptions.DALOverflowWarning):
        assert len(tap.run_sync('SELECT n FROM t')) == 24000
    with warnings.catch_warnings():
        warnings.simplefilter('error', pyvo.dal.exceptions.DALOverflowWarning)
        assert len(tap.run_sync('SELECT n FROM t WHERE n < 20000')) == 20000


@pytest.mark.parametrize('fmt', ['csv', 'tsv', 'ipac', 'json'])
def test_the_other_formats_are_whole_at_the_limit(big, fmt):
    text = _ask(big, 'SELECT n FROM t', 20000, fmt)
    if fmt == 'json':
        import json
        assert len(json.loads(text)) in (20000, 1)
    else:
        assert '19999' in text and not re.search(r'(?m)^\s*20000\b', text)
