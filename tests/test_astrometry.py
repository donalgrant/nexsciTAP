"""The astrometry descriptor (TAP/astrometry.py, XMATCH-DESIGN.md)."""
import math

import pytest

from TAP import astrometry as am

COLS = {'ra', 'dec', 'sigra', 'sigdec', 'pmra', 'pmdec', 'sigpmra', 'sigpmdec', 'designation', 'jdate',
        'r0', 'r1', 'pa', 'err'}

ALLWISE = {'kind': 'objects', 'error': {'ra': 'sigra', 'dec': 'sigdec', 'unit': 'arcsec'}, 'floor': 0.1,
           'epoch': {'year': 2010.5}, 'pm': {'ra': 'pmra', 'dec': 'pmdec', 'unit': 'mas/yr',
                                              'ra_error': 'sigpmra', 'dec_error': 'sigpmdec'},
           'id': 'designation'}


def test_a_good_descriptor_is_put_in_order():
    d = am.check_descriptor(ALLWISE, COLS)
    assert d['error'] == {'ra': 'sigra', 'dec': 'sigdec', 'unit': 'arcsec', 'level': 'sigma'}
    assert d['prior'] == am.DEFAULT_PRIOR and d['floor'] == 0.1 and d['id'] == 'designation'


@pytest.mark.parametrize('bad, says', [
    ({'error': {'fixed': 0.4}, 'nonsense': 1}, 'keys it may not'),
    ({'error': {'ra': 'nope', 'dec': 'sigdec'}}, 'not a column'),
    ({'error': {'fixed': -1}}, 'number from'),
    ({'error': {'fixed': 0.4}, 'kind': 'galaxies'}, 'objects or detections'),
    ({'error': {'ra': 'sigra', 'dec': 'sigdec', 'unit': 'furlong'}}, 'unit'),
    ({'error': {'major': 'r0', 'minor': 'r1', 'level': 2}}, 'level'),
    ({'error': {'fixed': 0.4}, 'pm': {'ra': 'pmra', 'dec': 'pmdec'}}, 'epoch'),
    ({'error': {'fixed': 0.4}, 'epoch': {'column': 'jdate', 'form': 'bc', 'year': 2000}}, 'form'),
    ({'error': {'fixed': 0.4}, 'prior': 1.5}, 'prior'),
    ({'error': {'fixed': 0.4}, 'id': 'x"; drop'}, 'not a column'),
    ('not a dict', 'JSON object'),
])
def test_a_wrong_descriptor_is_refused_with_its_reason(bad, says):
    with pytest.raises(am.AstrometryError, match=says):
        am.check_descriptor(bad, COLS)


def test_a_descriptor_follows_a_rename():
    d = am.check_descriptor(ALLWISE, COLS)
    r = am.renamed(d, {'sigra': 'ra_err', 'pmra': 'pm_ra', 'designation': 'name'})
    assert r['error']['ra'] == 'ra_err' and r['pm']['ra'] == 'pm_ra' and r['id'] == 'name'
    am.check_descriptor(r, (COLS - {'sigra', 'pmra', 'designation'}) | {'ra_err', 'pm_ra', 'name'})


def test_a_confidence_radius_becomes_one_sigma():
    d = am.check_descriptor({'error': {'major': 'r0', 'minor': 'r1', 'angle': 'pa', 'level': 0.95}}, COLS)
    a, b, pa = am.ellipse(d, {'r0': 2.448, 'r1': 1.224, 'pa': 30})
    assert a == pytest.approx(1.0, rel=1e-3) and b == pytest.approx(0.5, rel=1e-3) and pa == 30


def test_the_floor_is_added_and_a_missing_error_falls_back():
    d = am.check_descriptor(dict(ALLWISE), COLS)
    a, b, pa = am.ellipse(d, {'sigra': 0.3, 'sigdec': 0.4})
    assert a == pytest.approx(math.hypot(0.3, 0.1)) and b == pytest.approx(math.hypot(0.4, 0.1)) and pa == 90
    assert am.ellipse(d, {'sigra': None, 'sigdec': 0.4})[:2] == (0.1, 0.1)
    assert am.ellipse(None, {}) == (am.UNDESCRIBED_ERROR, am.UNDESCRIBED_ERROR, 0.0)


def test_the_covariance_turns_with_the_angle():
    # An ellipse of 2 by 1, its long axis east (90 degrees):  2 squared east, 1 squared north.
    C = am.covariance(2, 1, 90)
    assert C[0][0] == pytest.approx(4) and C[1][1] == pytest.approx(1) and C[0][1] == pytest.approx(0, abs=1e-12)
    # Long axis north-east:  equal variances, a positive covariance.
    C = am.covariance(2, 1, 45)
    assert C[0][0] == pytest.approx(2.5) and C[1][1] == pytest.approx(2.5) and C[0][1] == pytest.approx(1.5)


def test_epochs_from_a_column():
    d = am.check_descriptor({'error': {'fixed': 0.5}, 'epoch': {'column': 'jdate', 'form': 'jd', 'year': 1999.0}}, COLS)
    assert am.year_of(d, {'jdate': 2451545.0}) == pytest.approx(2000.0)
    assert am.year_of(d, {'jdate': None}) == 1999.0
    d = am.check_descriptor({'error': {'fixed': 0.5}, 'epoch': {'column': 'jdate', 'form': 'mjd', 'year': 2010}}, COLS)
    assert am.year_of(d, {'jdate': 51544.5 + 365.25 * 10}) == pytest.approx(2010.0)


def test_the_tools_carry_a_descriptor_through_conversion_rewrite_and_catalog(tmp_path):
    """The converter writes it, the describe tool replaces it alone and keeps it through a rename, and
    the catalog tool lists it in aiab.astrometry (found live, 18 December 2026:  the describe tool
    refused a rewrite that only gave a descriptor)."""
    import json, subprocess, sys
    from pathlib import Path
    import duckdb
    repo = Path(__file__).resolve().parent.parent
    csv = tmp_path / 't.csv'
    csv.write_text('ra,dec,sigra,sigdec,designation\n10.0,-20.0,0.2,0.3,a\n10.1,-20.1,0.2,0.3,b\n')
    first = tmp_path / 'first.json'
    first.write_text(json.dumps({'error': {'fixed': 0.4}}))
    run = lambda *a: subprocess.run([sys.executable, *map(str, a)], capture_output=True, text=True)
    r = run(repo / 'tools' / 'make_parquet_catalog.py', csv, tmp_path / 'conv', '--astrometry', first)
    assert r.returncode == 0, r.stderr
    second = tmp_path / 'second.json'
    second.write_text(json.dumps({'error': {'ra': 'sigra', 'dec': 'sigdec'}, 'id': 'designation'}))
    r = run(repo / 'tools' / 'describe_parquet_catalog.py', tmp_path / 'conv', tmp_path / 'desc', '--astrometry', second)
    assert r.returncode == 0, r.stderr + r.stdout
    r = run(repo / 'tools' / 'describe_parquet_catalog.py', tmp_path / 'desc', tmp_path / 'renamed', '--rename', 'designation=name')
    assert r.returncode == 0, r.stderr + r.stdout
    r = run(repo / 'tools' / 'make_duckdb_catalog.py', '--db', tmp_path / 'c.duckdb', '--table', f'tab={tmp_path}/renamed/*.parquet')
    assert r.returncode == 0, r.stderr
    con = duckdb.connect(str(tmp_path / 'c.duckdb'), read_only=True)
    (name, d), = con.execute('SELECT table_name, descriptor FROM aiab.astrometry').fetchall()
    d = json.loads(d)
    assert name == 'tab' and d['error']['ra'] == 'sigra' and d['id'] == 'name'
