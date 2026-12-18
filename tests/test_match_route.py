"""
/TAP/match through the server (TAP/xmatch.py, XMATCH-DESIGN.md):  the descriptor carried from the Parquet
files through the catalog tool to the answer, a private table kept from those who may not see it, and
the answer's two forms.
"""
import io
import json
import math
import random
import subprocess
import sys
from pathlib import Path

import pytest
import requests

from TAP import xmatch as xm
from tests.test_forkserver import _serve

REPO = Path(__file__).resolve().parent.parent
AT = (53.1, -27.8)
STAR = (AT[0] + 0.3 / 3600 / math.cos(math.radians(AT[1])), AT[1] + 0.2 / 3600)


def _write(duckdb, ah, u, root, name, rows, cols, descriptor=None):
    con = duckdb.connect()
    con.execute(f'CREATE TABLE t(ra DOUBLE, dec DOUBLE, hpx29 BIGINT{"".join(", " + c for c in cols)})')
    index = ah.lonlat_to_healpix([r[0] for r in rows] * u.deg, [r[1] for r in rows] * u.deg, 2 ** 29, order='nested')
    con.executemany(f'INSERT INTO t VALUES (?, ?, ?{", ?" * len(cols)})', [(r[0], r[1], int(i), *r[2:]) for r, i in zip(rows, index)])
    kv = ''
    if descriptor:
        kv = ", KV_METADATA {'aiab.astrometry': '" + json.dumps(descriptor).replace("'", "''") + "'}"
    con.execute(f"COPY (SELECT * FROM t ORDER BY hpx29) TO '{root}/{name}.parquet' (FORMAT parquet, ROW_GROUP_SIZE 2048{kv})")
    con.close()


@pytest.fixture(scope='module')
def service(tmp_path_factory):
    duckdb = pytest.importorskip('duckdb')
    ah, u = pytest.importorskip('astropy_healpix'), pytest.importorskip('astropy.units')
    root = tmp_path_factory.mktemp('match')
    rng = random.Random(11)

    def field(n):
        out = []
        for _ in range(n):
            r, t = 0.06 * math.sqrt(rng.random()), rng.uniform(0, 2 * math.pi)
            p = (AT[0] + r * math.sin(t) / math.cos(math.radians(AT[1])), AT[1] + r * math.cos(t))
            if xm.separation(*AT, *p) > 4:
                out.append(p)
        return out
    # "deep":  crowded, positions to 0.1";  "wise":  its own errors, sigra and sigdec;  "plain":  no descriptor.
    _write(duckdb, ah, u, root, 'deep', [(*p, f'd{i}') for i, p in enumerate(field(2000))] + [(*STAR, 'deep-star')],
           ['object_id VARCHAR'], {'error': {'fixed': 0.1}, 'epoch': {'year': 2024.4}, 'id': 'object_id'})
    _write(duckdb, ah, u, root, 'wise', [(*p, 0.2, 0.2, f'w{i}') for i, p in enumerate(field(150))] + [(*STAR, 0.15, 0.2, 'wise-star')],
           ['sigra DOUBLE', 'sigdec DOUBLE', 'designation VARCHAR'],
           {'error': {'ra': 'sigra', 'dec': 'sigdec'}, 'floor': 0.1, 'epoch': {'year': 2010.5}, 'id': 'designation'})
    _write(duckdb, ah, u, root, 'plain', [(*p,) for p in field(30)], [])
    _write(duckdb, ah, u, root, 'secret', [(*STAR, 'secret-star')], ['name VARCHAR'], {'error': {'fixed': 0.2}, 'id': 'name'})
    (root / 'secret_access.json').write_text('{"groups": ["club"]}')
    args = []
    for n in ('deep', 'wise', 'plain'):
        args += ['--table', f'{n}={root}/{n}.parquet']
    (root / 'secret').mkdir()
    (root / 'secret.parquet').rename(root / 'secret' / 'secret.parquet')
    (root / 'secret' / '_access.json').write_text('{"groups": ["club"]}')
    args += ['--table', f'secret={root}/secret/*.parquet']
    done = subprocess.run([sys.executable, str(REPO / 'tools' / 'make_duckdb_catalog.py'), '--db', f'{root}/c.duckdb', *args],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    proc, base, _ = _serve(root, 'match', web_extra='CLIENT_HEADER=X-Viewer-IP\nUSER_HEADER=X-User\n',
                           dbms=f'[DBMS]\n    DBMS=duckdb\n    DB={root}/c.duckdb\n    ALLOWED_DIRECTORIES={root}/\n'
                                '[SPTIND]\n    MODE=HPX\n    LEVEL=29\n    XCOL=aiab_x\n    YCOL=aiab_y\n    ZCOL=aiab_z\n'
                                '    COLNAME=hpx29\n    ENCODING=BASE10\n')
    yield base
    proc.terminate()
    proc.wait(timeout=10)


def ask(base, headers=None, **params):
    return requests.get(base + '/TAP/match', params=params, headers=headers or {}, timeout=60)


def test_the_object_is_found_in_each_catalog_with_its_chance(service):
    r = ask(service, TARGET=f'{AT[0]} {AT[1]}', ERROR='0.3')
    assert r.status_code == 200, r.text
    got = {t['table']: t for t in r.json()['tables']}
    assert got['deep']['best']['id'] == 'deep-star' and got['deep']['best']['verdict'] in ('match', 'likely')
    assert got['wise']['best']['id'] == 'wise-star' and got['wise']['best']['verdict'] == 'match'
    assert got['deep']['described'] and got['wise']['described'] and not got['plain']['described']
    assert 'best' not in got['plain']
    assert got['deep']['adql'].startswith("SELECT * FROM deep WHERE object_id = 'deep-star' AND CONTAINS(")
    assert 'secret' not in got, 'a private table is not named to someone outside its group'
    assert 'position alone' in r.json()['said']


def test_a_member_sees_the_private_table(service):
    member = {'X-User': 'a@example.edu', 'X-Groups': 'club', 'X-Viewer-IP': '10.0.0.1'}
    outsider = {'X-User': 'b@example.edu', 'X-Groups': 'other', 'X-Viewer-IP': '10.0.0.2'}
    got = {t['table']: t for t in ask(service, member, TARGET=f'{AT[0]} {AT[1]}').json()['tables']}
    assert got['secret']['best']['id'] == 'secret-star'
    r = ask(service, outsider, TARGET=f'{AT[0]} {AT[1]}')
    assert 'secret' not in r.text
    r = ask(service, outsider, TARGET=f'{AT[0]} {AT[1]}', TABLE='secret')
    assert r.status_code == 404 and 'secret-star' not in r.text


def test_one_table_and_the_votable(service):
    r = ask(service, TARGET=f'{AT[0]} {AT[1]}', TABLE='wise', FORMAT='votable')
    assert r.status_code == 200 and 'votable' in r.headers['Content-Type']
    from astropy.io.votable import parse_single_table
    t = parse_single_table(io.BytesIO(r.content)).to_table()
    assert list(t['table_name']) == ['wise'] and t['id'][0] == 'wise-star' and t['verdict'][0] == 'match'


@pytest.mark.parametrize('params, status, says', [
    ({}, 400, 'name of an object'),
    ({'TARGET': '53.1 -27.8', 'ERROR': '-1'}, 400, 'ERROR'),
    ({'TARGET': '53.1 -27.8', 'PMRA': '10'}, 400, 'PMDEC'),
    ({'TARGET': '53.1 -27.8', 'TABLE': 'nosuch'}, 404, 'no table'),
    ({'TARGET': '53.1 -27.8', 'TABLE': 'secret'}, 404, 'no table'),
])
def test_what_cannot_be_answered_says_why(service, params, status, says):
    r = ask(service, **params)
    assert r.status_code == status and says in r.json()['error'], r.text
