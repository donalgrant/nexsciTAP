"""The match of one object across catalogs (TAP/xmatch.py, XMATCH-DESIGN.md)."""
import json
import math
import random

import duckdb
import pytest

from TAP import astrometry as am
from TAP import xmatch as xm


# ------------------------------------------------------------------------------------------ the arithmetic

def test_one_counterpart_in_a_thin_field_is_near_certain():
    c = [{'chi2': 0.5, 'det': 0.01}]
    out = xm.chances(c, rho=1 / 3600 / 10, prior=0.5)       # one source in 10 square arcmin
    assert out[0]['p'] > 0.99


def test_two_equal_candidates_share_the_chance():
    c = [{'chi2': 1.0, 'det': 1.0}, {'chi2': 1.0, 'det': 1.0}]
    out = xm.chances(c, rho=1e-6, prior=0.5)
    assert out[0]['p'] == pytest.approx(out[1]['p']) and out[0]['p'] == pytest.approx(0.5, abs=0.01)


def test_a_crowded_field_lowers_the_chance():
    thin = xm.chances([{'chi2': 2.0, 'det': 1.0}], rho=1e-4, prior=0.5)[0]['p']
    thick = xm.chances([{'chi2': 2.0, 'det': 1.0}], rho=0.05, prior=0.5)[0]['p']
    assert thin > 0.9 > thick


def test_a_far_candidate_is_unlikely():
    out = xm.chances([{'chi2': 16.0, 'det': 1.0}], rho=0.01, prior=0.5)
    assert out[0]['p'] < xm.LIKELY


def test_offsets_and_separations_agree_with_astropy():
    from astropy.coordinates import SkyCoord
    import astropy.units as u
    rng = random.Random(3)
    for _ in range(200):
        lon, lat = rng.uniform(0, 360), rng.uniform(-89, 89)
        lon2, lat2 = lon + rng.uniform(-0.01, 0.01) / max(0.05, math.cos(math.radians(lat))), lat + rng.uniform(-0.01, 0.01)
        a, b = SkyCoord(lon * u.deg, lat * u.deg), SkyCoord(lon2 * u.deg, lat2 * u.deg)
        e, n = xm.offset(lon, lat, lon2, lat2)
        east, north = a.spherical_offsets_to(b)
        assert e == pytest.approx(east.arcsec, abs=1e-3) and n == pytest.approx(north.arcsec, abs=1e-3)
        assert xm.separation(lon, lat, lon2, lat2) == pytest.approx(a.separation(b).arcsec, abs=1e-6)


def test_a_motion_agrees_with_astropy():
    from astropy.coordinates import SkyCoord
    from astropy.time import Time
    import astropy.units as u
    rng = random.Random(4)
    for _ in range(100):
        lon, lat = rng.uniform(0, 360), rng.uniform(-85, 85)
        pmra, pmdec, years = rng.uniform(-5000, 5000), rng.uniform(-5000, 5000), rng.uniform(-30, 30)
        c = SkyCoord(lon * u.deg, lat * u.deg, pm_ra_cosdec=pmra * u.mas / u.yr, pm_dec=pmdec * u.mas / u.yr,
                     obstime=Time(2000.0, format='jyear'), frame='icrs')
        later = c.apply_space_motion(dt=years * u.yr)
        lon2, lat2 = xm.moved(lon, lat, pmra, pmdec, years)
        # Within 10 mas for motions of up to 5"/yr over 30 years (astropy follows the great circle;  a
        # catalog's own errors are tens of mas or more).
        assert xm.separation(lon2, lat2, later.ra.deg, later.dec.deg) < 0.01


# ------------------------------------------------------------------------------------------ a table

def _table(con, name, rows, extra=''):
    con.execute(f'CREATE TABLE "{name}" (ra DOUBLE, dec DOUBLE, aiab_x DOUBLE, aiab_y DOUBLE, aiab_z DOUBLE{extra})')
    for r in rows:
        p = xm.unit(r[0], r[1])
        con.execute(f'INSERT INTO "{name}" VALUES (?, ?, ?, ?, ?{", ?" * (len(r) - 2)})', [r[0], r[1], *p, *r[2:]])


VECTOR = ['aiab_x', 'aiab_y', 'aiab_z']


def _field(rng, lon, lat, n, radius_deg):
    out = []
    for _ in range(n):
        r, t = radius_deg * math.sqrt(rng.random()), rng.uniform(0, 2 * math.pi)
        out.append((lon + r * math.sin(t) / math.cos(math.radians(lat)), lat + r * math.cos(t)))
    return out


def test_the_object_is_found_among_its_neighbours():
    rng = random.Random(5)
    con = duckdb.connect()
    lon, lat = 53.1, -27.8
    rows = [(a, d, 0.3, 0.3, f'n{i}') for i, (a, d) in enumerate(_field(rng, lon, lat, 3000, 0.06))]
    # (3000 in a circle of 3.6 arcmin radius:  about 74 a square arcminute, a crowded field)
    true = (lon + 0.4 / 3600 / math.cos(math.radians(lat)), lat - 0.2 / 3600, 0.3, 0.3, 'it')
    rows = [r for r in rows if xm.separation(lon, lat, r[0], r[1]) > 2.5] + [true]
    _table(con, 'cat', rows, ', sigra DOUBLE, sigdec DOUBLE, name VARCHAR')
    desc = am.check_descriptor({'error': {'ra': 'sigra', 'dec': 'sigdec'}, 'id': 'name'},
                               ['ra', 'dec', 'sigra', 'sigdec', 'name'])
    seed = xm.seed_of(lon, lat, 0.3)
    e = xm.match_table(con.cursor(), 'cat', {'ra', 'dec', 'sigra', 'sigdec', 'name', *VECTOR}, VECTOR, seed, desc)
    assert e['best']['id'] == 'it' and e['best']['verdict'] == 'match', e
    assert 50 < e['density'] < 100
    assert e['adql'].startswith("SELECT * FROM cat WHERE name = 'it' AND CONTAINS(POINT('ICRS', ra, dec), CIRCLE('ICRS', ")


def test_nothing_near_says_so():
    con = duckdb.connect()
    _table(con, 'cat', [(10.0, 10.0), (10.0, 10.01)])
    e = xm.match_table(con.cursor(), 'cat', {'ra', 'dec', *VECTOR}, VECTOR, xm.seed_of(50.0, 50.0, 1.0), None)
    assert 'best' not in e and e['candidates'] == 0 and e['described'] is False


def test_a_fast_star_is_matched_only_with_its_motion():
    # A star of 2"/yr seen at 2000 (the seed) and in a catalog at 2016:  32" away.
    con = duckdb.connect()
    lon, lat = 100.0, 30.0
    there = xm.moved(lon, lat, 1500.0, -1300.0, 16.0)
    _table(con, 'cat', [(*there, 'star')], ', name VARCHAR')
    desc = am.check_descriptor({'error': {'fixed': 0.05}, 'epoch': {'year': 2016.0}, 'id': 'name'}, ['ra', 'dec', 'name'])
    cols = {'ra', 'dec', 'name', *VECTOR}
    still = xm.match_table(con.cursor(), 'cat', cols, VECTOR, xm.seed_of(lon, lat, 0.1), desc)
    assert 'best' not in still
    moving = xm.match_table(con.cursor(), 'cat', cols, VECTOR,
                            xm.seed_of(lon, lat, 0.1, 2000.0, (1500.0, -1300.0, 1.0, 1.0)), desc)
    assert moving['best']['id'] == 'star' and moving['best']['p'] > 0.99 and moving['moved_by'] > 30


def test_a_catalog_of_detections_counts_them():
    con = duckdb.connect()
    lon, lat = 270.0, 66.5
    _table(con, 'det', [(lon + 0.1 / 3600, lat, 1.0)] * 7 + [(lon + 0.02, lat, 1.0)], ', mjd DOUBLE')
    desc = am.check_descriptor({'kind': 'detections', 'error': {'fixed': 0.3}}, ['ra', 'dec', 'mjd'])
    e = xm.match_table(con.cursor(), 'det', {'ra', 'dec', 'mjd', *VECTOR}, VECTOR, xm.seed_of(lon, lat, 0.5), desc, series=True)
    assert e['detections'] == 7 and e['lightcurve'] is True
