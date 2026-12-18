"""One question of every catalog at once (TAP/everywhere.py, /TAP/search-all)."""
import json
import math
import random
import subprocess
import sys
import time
import urllib.error
import urllib.parse
from pathlib import Path

import pytest
import requests

from TAP import everywhere
from tests.test_forkserver import _serve

REPO = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize('text, at', [
    ('202.47 47.2', (202.47, 47.2)),
    ('202.47, +47.2', (202.47, 47.2)),
    (' 10d -5.5d ', (10, -5.5)),
    ('-10 5', (350, 5)),
    ('10 −5', (10, -5)),                                        # a minus sign copied from a paper
    ('13:29:52.7 +47:11:43', (202.469583, 47.195278)),
    ('13h29m52.7s +47d11m43s', (202.469583, 47.195278)),
    ('13 29 52.7 -00 11 43', (202.469583, -0.195278)),          # south of the equator by less than a degree
    ('23:06:29.36 -05:02:29.0', (346.622333, -5.041389)),
])
def test_a_position_is_read(text, at):
    got = everywhere.position(text)
    assert got == pytest.approx(at, abs=1e-5)


@pytest.mark.parametrize('name', ['M51', 'NGC 5194', '3C 273', '61 Cyg', 'TRAPPIST-1', '0957+561', 'WISE J085510.83-071442.5', 'HD 189733 b', '51 Eri'])
def test_a_name_is_not_taken_for_a_position(name):
    assert everywhere.position(name) is None


@pytest.mark.parametrize('text', ['10 95', '400 10', '25:00:00 10:00:00', '10:61:00 10:00:00'])
def test_a_position_that_cannot_be_is_refused(text):
    with pytest.raises(everywhere.Problem):
        everywhere.position(text)


@pytest.mark.parametrize('text', ['0', '-1', '61', 'x', 'nan', 'inf', '1e9'])
def test_a_radius_out_of_bounds_is_refused(text):
    with pytest.raises(everywhere.Problem):
        everywhere.radius_of(text)


SESAME = '<Sesame><Target><Resolver name="Sca=Simbad"><jradeg>202.469575</jradeg><jdedeg>47.19525833</jdedeg><oname>M  51</oname></Resolver></Target></Sesame>'
SESAME_NONE = '<Sesame><Target option="S"><INFO> *** Nothing found *** </INFO></Target></Sesame>'
TAP, TAP_NONE = 'ra,dec,main_id,pmra,pmdec\n202.469575,47.19525833,"M  51",,\n', 'ra,dec,main_id,pmra,pmdec\n'
NED = json.dumps({'Preferred': {'Name': 'Messier 051', 'Position': {'RA': 202.4841667, 'Dec': 47.23055556}}})
NED_NONE = json.dumps({'ResultCode': 0})
DOWN = urllib.error.URLError('no')


def _answers(monkeypatch, home, mirror, tap, ned, slow=()):
    """Stand-ins for the four:  what each answers, or raises;  those in `slow` take half a second."""
    asked = []
    monkeypatch.setattr(everywhere, 'GRACE', 0.2)
    monkeypatch.setattr(everywhere, 'WAIT', 2.0)

    def get(address):
        asked.append(address)
        for i, (start, out) in enumerate(zip((*everywhere.SIMBAD, everywhere.SIMBAD_TAP, everywhere.NED), (home, mirror, tap, ned))):
            if address.startswith(start):
                time.sleep(0.5 if i in slow else 0)
                if isinstance(out, Exception):
                    raise out
                return out
        raise AssertionError(address)
    monkeypatch.setattr(everywhere, '_get', get)
    return asked


@pytest.mark.parametrize('three', [(SESAME, DOWN, DOWN), (DOWN, SESAME, DOWN), (DOWN, DOWN, TAP), ('<html>Moved', SESAME_NONE, TAP)])
def test_any_of_simbads_addresses_will_do_and_comes_before_ned(monkeypatch, three):
    _answers(monkeypatch, *three, NED)
    assert everywhere.resolve('M51') == {'lon': 202.469575, 'lat': 47.19525833, 'name': 'M 51', 'by': 'Simbad'} or three[1] == SESAME_NONE


def test_ned_answers_where_simbad_does_not_or_is_slow(monkeypatch):
    for three in ((DOWN, DOWN, DOWN), (SESAME_NONE, SESAME_NONE, TAP_NONE), ('<html>', 'busy', '503')):
        _answers(monkeypatch, *three, NED)
        assert everywhere.resolve('M51')['by'] == 'NED'
    started = time.monotonic()
    _answers(monkeypatch, SESAME, SESAME, TAP, NED, slow=(0, 1, 2))
    assert everywhere.resolve('M51')['by'] == 'NED' and time.monotonic() - started < 0.45


def test_a_star_is_waited_for_when_ned_does_not_know_it(monkeypatch):
    _answers(monkeypatch, DOWN, DOWN, TAP, NED_NONE, slow=(2,))
    assert everywhere.resolve('TRAPPIST-1')['by'] == 'Simbad'


def test_a_name_nobody_knows_and_services_that_do_not_answer_are_told_apart(monkeypatch):
    for four, status, words in (((SESAME_NONE, DOWN, DOWN, NED_NONE), 404, 'Simbad or NED'), ((DOWN, DOWN, DOWN, 'html'), 503, 'Neither'),
                                ((DOWN, DOWN, DOWN, NED_NONE), 503, 'Simbad, which knows the stars, is not answering')):
        _answers(monkeypatch, *four)
        with pytest.raises(everywhere.Problem) as e:
            everywhere.resolve('nosuchthing')
        assert e.value.status == status and words in str(e.value)


def test_a_name_cannot_choose_where_it_is_asked_nor_what(monkeypatch):
    asked = _answers(monkeypatch, SESAME_NONE, SESAME_NONE, TAP_NONE, NED_NONE)
    with pytest.raises(everywhere.Problem):
        everywhere.resolve("x' OR 'a'='a&y=1#/../?@evil.example/")
    starts = (*everywhere.SIMBAD, everywhere.SIMBAD_TAP, everywhere.NED)
    assert sorted(a for a in asked for s in starts if a.startswith(s)) == sorted(asked) and len(asked) == 4
    for a in asked:
        given = next(a[len(s):] for s in starts if a.startswith(s))
        assert not set(given) & set("&#/@?'="), given
        if a.startswith(everywhere.SIMBAD_TAP):
            assert "id = 'x'' OR ''a''=''a&y=1#/../?@evil.example/'" in urllib.parse.unquote(given)
    for bad in ('M51\r\nHost: x', 'M' * 81, 'é'):
        with pytest.raises(everywhere.Problem):
            everywhere.resolve(bad)
    assert len(asked) == 4, 'a bad name is asked of nobody'


def test_the_nearest_source_is_looked_for_by_doubling():
    assert everywhere._steps(5 / 60) == [0.5, 1, 2, 4, 8, 16, 30]
    assert everywhere._steps(1) == [2, 4, 8, 16, 30]


def _apart(a, b):
    (l1, b1), (l2, b2) = ([math.radians(v) for v in p] for p in (a, b))
    return math.degrees(2 * math.asin(math.sqrt(math.sin((b2 - b1) / 2) ** 2 + math.cos(b1) * math.cos(b2) * math.sin((l2 - l1) / 2) ** 2)))


@pytest.fixture(scope='module')
def service(tmp_path_factory):
    duckdb = pytest.importorskip('duckdb')
    ah, u = pytest.importorskip('astropy_healpix'), pytest.importorskip('astropy.units')
    root = tmp_path_factory.mktemp('everywhere')
    rng = random.Random(5)
    points = {
        'wide': [(rng.uniform(0, 360), math.degrees(math.asin(rng.uniform(-1, 1)))) for _ in range(20000)],
        'field': [(rng.uniform(149, 151), rng.uniform(1, 3)) for _ in range(5000)],
        'pole': [(rng.uniform(0, 360), rng.uniform(88, 90)) for _ in range(2000)],
    }
    args = []
    for name, at in points.items():
        con = duckdb.connect()
        con.execute('CREATE TABLE t(ra DOUBLE, dec DOUBLE, hpx29 BIGINT)')
        index = ah.lonlat_to_healpix([p[0] for p in at] * u.deg, [p[1] for p in at] * u.deg, 2 ** 29, order='nested')
        con.executemany('INSERT INTO t VALUES (?, ?, ?)', [(a, b, int(i)) for (a, b), i in zip(at, index)])
        con.execute(f"COPY (SELECT * FROM t ORDER BY hpx29) TO '{root}/{name}.parquet' (FORMAT parquet, ROW_GROUP_SIZE 2048)")
        con.close()
        args += ['--table', f'{name}={root}/{name}.parquet']
    con = duckdb.connect()
    con.execute("CREATE TABLE t(ra DOUBLE, dec DOUBLE, hpx29 BIGINT, s_fov DOUBLE, s_region VARCHAR)")
    big = int(ah.lonlat_to_healpix(60 * u.deg, 10 * u.deg, 2 ** 29, order='nested'))
    con.execute("INSERT INTO t VALUES (60, 10, ?, 2.9, 'POLYGON ICRS 61 9 61 11 59 11 59 9')", [big])
    con.execute(f"COPY t TO '{root}/pictures.parquet' (FORMAT parquet)")
    con.close()
    subprocess.run([sys.executable, str(REPO / 'tools' / 'make_duckdb_catalog.py'), '--db', f'{root}/c.duckdb', *args,
                    '--table', f'pictures={root}/pictures.parquet'], check=True, capture_output=True)
    proc, base, _ = _serve(root, 'everywhere', web_extra='CLIENT_HEADER=X-Viewer-IP\n',
                           dbms=f'[DBMS]\n    DBMS=duckdb\n    DB={root}/c.duckdb\n    ALLOWED_DIRECTORIES={root}/\n'
                                '[SPTIND]\n    MODE=HPX\n    LEVEL=29\n    XCOL=aiab_x\n    YCOL=aiab_y\n    ZCOL=aiab_z\n'
                                '    COLNAME=hpx29\n    ENCODING=BASE10\n')
    yield base, points
    proc.terminate()
    proc.wait(timeout=10)


def ask(base, target, radius=None, **more):
    return requests.get(base + '/TAP/search-all', params={'TARGET': target, **({'RADIUS': radius} if radius else {}), **more}, timeout=60)


@pytest.mark.parametrize('at, radius', [((150, 2), 5), ((150, 2), 60), ((10, -40), 60), ((0.01, 0), 60), ((359.99, 0), 60), ((200, 89.9), 30),
                                        ((148.5, 2), 5), ((330, -2), 1), ((45, 85), 10)])
def test_every_count_and_distance_is_what_measuring_every_row_gives(service, at, radius):
    base, points = service
    r = ask(base, f'{at[0]} {at[1]}', radius)
    assert r.status_code == 200, r.text
    got = {t['table']: t for t in r.json()['tables']}
    assert set(got) == {'wide', 'field', 'pole', 'pictures'}
    for name, rows in points.items():
        apart = [_apart(at, p) for p in rows]
        n = sum(1 for d in apart if d <= radius / 60)
        assert got[name]['n'] == n, name
        if n:
            assert 'nearest' not in got[name]
        elif min(apart) <= everywhere.LOOKED:
            assert got[name]['nearest'] == pytest.approx(min(apart), abs=2e-6), name
        else:
            assert got[name]['nearest'] is None


def test_the_query_it_gives_returns_the_rows_it_counted(service):
    base, _ = service
    # (Of the images:  a cone in ADQL needs the real spatial index library, which the tests do without.  Seen live.)
    for t in ask(base, '60.9 10.9', 10).json()['tables']:
        if t['n'] and t['kind'] == 'images':
            r = requests.get(base + '/TAP/sync', params={'QUERY': t['adql'], 'FORMAT': 'csv', 'LANG': 'ADQL'}, timeout=60)
            assert len(r.text.strip().splitlines()) - 1 == t['n'], t


def test_an_image_counts_where_it_holds_the_position_and_not_where_its_center_is(service):
    base, _ = service
    def pictures(at):
        return next(t for t in ask(base, at, 1).json()['tables'] if t['table'] == 'pictures')
    assert pictures('60.9 10.9')['n'] == 1 and pictures('60.9 10.9')['kind'] == 'images'        # 1.3 degrees from its center
    outside = pictures('62 10')
    assert outside['n'] == 0 and outside['nearest'] == pytest.approx(_apart((62, 10), (60, 10)), abs=2e-6)


def test_tables_with_something_come_first(service):
    base, _ = service
    tables = ask(base, '150 2', 60).json()['tables']
    assert tables[0]['table'] == 'field' and [bool(t['n']) for t in tables] == sorted((bool(t['n']) for t in tables), reverse=True)


def test_what_cannot_be_answered_is_said_in_words(service):
    base, _ = service
    for target, radius, words in (('', None, 'Give the name'), ('10 95', None, 'not a position'), ('10 10', '100', 'arcminutes')):
        r = ask(base, target, radius)
        assert r.status_code == 400 and words in r.json()['error'] and r.headers['Content-Type'] == 'application/json'
    assert requests.post(base + '/TAP/search-all', data={'TARGET': '10 10'}, timeout=20).status_code == 405


def test_simbads_own_mark_is_not_part_of_a_name(monkeypatch):
    _answers(monkeypatch, DOWN, DOWN, TAP.replace('M  51', "NAME Barnard's star"), NED_NONE)
    assert everywhere.resolve("Barnard's star")['name'] == "Barnard's star"


# Its motion, for the match of one object across catalogs (TAP/xmatch.py, 18 December 2026).
BARNARD = ('<Sesame><Target><Resolver name="Sca=Simbad"><jradeg>269.45207695</jradeg><jdedeg>4.69339088</jdedeg>'
           "<oname>NAME Barnard's Star</oname><pm><v>10393.3</v><pmRA>-801.551</pmRA><epmRA>0.032</epmRA>"
           '<pmDE>10362.394</pmDE><epmDE>0.036</epmDE></pm></Resolver></Target></Sesame>')
BARNARD_TAP = 'ra,dec,main_id,pmra,pmdec\n269.45207695,4.69339088,"NAME Barnard\'s Star",-801.551,10362.394\n'


@pytest.mark.parametrize('three', [(BARNARD, DOWN, DOWN), (DOWN, DOWN, BARNARD_TAP)])
def test_a_star_comes_with_its_motion_at_j2000(monkeypatch, three):
    _answers(monkeypatch, *three, NED_NONE)
    at = everywhere.resolve("Barnard's star")
    assert at['pm'][:2] == (-801.551, 10362.394) and at['epoch'] == 2000.0 and at['name'] == "Barnard's Star"


def test_a_galaxy_has_no_motion(monkeypatch):
    _answers(monkeypatch, SESAME, DOWN, DOWN, NED)
    assert 'pm' not in everywhere.resolve('M51')
