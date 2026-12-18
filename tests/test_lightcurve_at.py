"""
A light curve at a position, from a catalog of detections marked as time series at ingest
(make_parquet_catalog.py --timeseries;  aiab.timeseries;  /lightcurve?POS=&TABLE=;  TIMESERIES-DESIGN.md, phase 3).
"""
import io
import json
import math
import random
import subprocess
import sys
import warnings
from pathlib import Path

import pytest
import requests

duckdb = pytest.importorskip('duckdb')
pytest.importorskip('boto3')
pytest.importorskip('astropy_healpix')

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO), str(REPO / 'tests')]
from tests import test_private_pictures as tpp  # noqa: E402

STAR, NEIGHBOR = (270.0, 66.560708), (270.0 + 3 / 3600 / math.cos(math.radians(66.560708)), 66.560708)
DESCRIPTOR = {
    'time': 'mjd', 'timesys': 'UTC', 'refposition': 'TOPOCENTER', 'value': 'mag', 'unit': 'mag', 'id': 'source_id',
    'frame': ['scan_id', 'frame_num'],
    'good': [{'column': 'qual_frame', 'op': '>', 'value': 0}],
    'bands': [{'name': 'W1', 'value': 'w1mpro', 'error': 'w1sigmpro', 'id': 'WISE/WISE.W1', 'wavelength': 3.368, 'system': 'Vega',
               'good': [{'column': 'cc_flags', 'char': 0, 'op': '=', 'value': '0'}]},
              {'name': 'W2', 'value': 'w2mpro', 'error': 'w2sigmpro', 'id': 'WISE/WISE.W2', 'wavelength': 4.618, 'system': 'Vega',
               'good': [{'column': 'cc_flags', 'char': 1, 'op': '=', 'value': '0'}]}],
}


def _detections():
    rng = random.Random(7)
    rows, n = [], 0
    for epoch in range(60):
        mjd = 56700.0 + epoch * 3.7
        scan = f'{epoch:05d}a'
        for frame in range(2):
            for who, (ra, dec), mag in (('star', STAR, 9.0), ('neighbor', NEIGHBOR, 12.0)):
                if who == 'neighbor' and epoch % 3:
                    continue                            # the neighbor is found in a third of the exposures
                n += 1
                jitter = 0.3 / 3600
                rows.append({'source_id': f'{scan}{frame:03d}-{n:06d}', 'ra': ra + rng.gauss(0, jitter), 'dec': dec + rng.gauss(0, jitter),
                             'mjd': mjd + frame * 0.001, 'w1mpro': mag + 0.1 * math.sin(epoch) + rng.gauss(0, 0.01), 'w1sigmpro': 0.01,
                             'w2mpro': mag - 0.1 if epoch % 5 else None, 'w2sigmpro': 0.02,
                             'qual_frame': 0 if epoch == 7 else 10, 'cc_flags': 'd0' if epoch == 11 else '00',
                             'scan_id': scan, 'frame_num': frame})
    for i in range(3000):                               # the field about
        rows.append({'source_id': f'f{i}', 'ra': 270 + rng.uniform(-0.2, 0.2) / math.cos(math.radians(66.56)), 'dec': 66.56 + rng.uniform(-0.2, 0.2),
                     'mjd': 56700 + rng.uniform(0, 220), 'w1mpro': 15.0, 'w1sigmpro': 0.1, 'w2mpro': 15.0, 'w2sigmpro': 0.1,
                     'qual_frame': 10, 'cc_flags': '00', 'scan_id': 'x', 'frame_num': i})
    return rows


@pytest.fixture(scope='module')
def service(tmp_path_factory):
    root = tmp_path_factory.mktemp('lcat')
    rows = _detections()
    con = duckdb.connect()
    con.execute('CREATE TABLE t (source_id VARCHAR, ra DOUBLE, dec DOUBLE, mjd DOUBLE, w1mpro DOUBLE, w1sigmpro DOUBLE, w2mpro DOUBLE, '
                'w2sigmpro DOUBLE, qual_frame INTEGER, cc_flags VARCHAR, scan_id VARCHAR, frame_num INTEGER)')
    con.executemany('INSERT INTO t VALUES (' + ','.join('?' * 12) + ')', [list(r.values()) for r in rows])
    con.execute(f"COPY t TO '{root}/in.parquet' (FORMAT parquet)")
    con.close()
    (root / 'ts.json').write_text(json.dumps(DESCRIPTOR))
    there = root / 'cat'
    for table, label in (('nw', None), ('secretnw', ['g'])):
        done = subprocess.run([sys.executable, str(REPO / 'tools' / 'make_parquet_catalog.py'), str(root / 'in.parquet'), str(there / table),
                               '--timeseries', str(root / 'ts.json')], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        if label:
            (there / table / '_access.json').write_text(json.dumps({'groups': label}))
    subprocess.run([sys.executable, str(REPO / 'tools' / 'make_duckdb_catalog.py'), '--db', str(there / 'catalog.duckdb'),
                    '--table', f'nw={there}/nw/*.parquet', '--table', f'secretnw={there}/secretnw/*.parquet'], check=True, capture_output=True)
    s3 = tpp.fake_s3({'nw', 'secretnw'}, {})
    proc, base, _ = tpp.serve(root, 'lcat', there, s3)
    yield base, rows, root, there
    proc.terminate()
    proc.wait(10)
    s3.shutdown()


def lc(base, who=tpp.ANON, **params):
    params.setdefault('POS', f'{STAR[0]} {STAR[1]}')
    params.setdefault('TABLE', 'nw')
    return requests.get(base + '/lightcurve', params=params, headers=who, timeout=60)


def read(r):
    from astropy.io.votable import parse
    assert r.status_code == 200, r.text[:500]
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        v = parse(io.BytesIO(r.content))
    return v, v.get_first_table().to_table(), [i.value for i in v.resources[0].infos if i.name == 'WARNING']


def _sep(ra1, dec1, ra2, dec2):
    a = math.sin(math.radians(dec1)) * math.sin(math.radians(dec2)) + math.cos(math.radians(dec1)) * math.cos(math.radians(dec2)) * math.cos(math.radians(ra1 - ra2))
    return math.degrees(math.acos(min(1.0, a))) * 3600


def _good(r, band):
    return r['qual_frame'] > 0 and r['cc_flags'][0 if band == 'W1' else 1] == '0'


def test_the_points_are_what_measuring_every_row_gives(service):
    base, rows, _, _ = service
    v, t, said = read(lc(base, RADIUS='1.5'))
    want = sorted((r['mjd'], b, r[f'{b.lower()}mpro']) for r in rows for b in ('W1', 'W2')
                  if _sep(r['ra'], r['dec'], *STAR) <= 1.5 and r[f'{b.lower()}mpro'] is not None and _good(r, b))
    got = sorted(zip(t['mjd'], t['band'], t['mag']))
    assert len(got) == len(want) > 100
    assert all(abs(a[0] - b[0]) < 1e-9 and a[1] == b[1] and abs(a[2] - b[2]) < 1e-9 for a, b in zip(got, want))
    assert list(t['mjd']) == sorted(t['mjd']) and t['dist'].max() <= 1.5
    bad = sum(1 for r in rows for b in ('W1', 'W2') if _sep(r['ra'], r['dec'], *STAR) <= 1.5 and r[f'{b.lower()}mpro'] is not None and not _good(r, b))
    assert bad and any(f'{bad} detection(s)' in s for s in said)
    assert not any('more than one' in s for s in said)
    s = v.time_systems[0]
    assert (s.timescale, s.refposition) == ('UTC', 'TOPOCENTER')
    infos = {i.name: i.value for i in v.get_first_table().infos}
    assert json.loads(infos['defaultChartDef'])['layout']['yaxis']['autorange'] == 'reversed'
    assert b'WISE/WISE.W2' in lc(base, RADIUS='1.5').content


def test_two_sources_in_the_radius_are_said(service):
    base, _, _, _ = service
    _, t, said = read(lc(base, RADIUS='6'))
    assert any('more than one detection' in s for s in said)
    assert t['mag'].max() > 11                                       # the neighbor's points are in it


def test_a_band_a_time_and_bad_points_on_asking(service):
    base, rows, _, _ = service
    _, t, _ = read(lc(base, RADIUS='1.5', BANDNAME='W2'))
    assert set(t['band']) == {'W2'}
    _, t, _ = read(lc(base, RADIUS='1.5', TIME='56710 56720'))
    assert len(t) and t['mjd'].min() >= 56710 and t['mjd'].max() <= 56720
    _, t, said = read(lc(base, RADIUS='1.5', BAD='keep'))
    assert int(t['bad'].sum()) > 0 and any('marked bad' in s for s in said)
    assert lc(base, BANDNAME='W9').status_code == 400


@pytest.mark.parametrize('params', [{'RADIUS': '11'}, {'RADIUS': '0'}, {'POS': '270 95'}, {'POS': 'here'}, {'MAXREC': '0'},
                                    {'TIME': '2 1'}, {'TABLE': 'allwise'}])
def test_what_cannot_be_asked_is_refused(service, params):
    base, _, _, _ = service
    r = lc(base, **params)
    assert r.status_code in (400, 404), (params, r.status_code, r.text[:200])
    assert 'ERROR' in r.text


def test_a_private_catalog_is_nobody_else_s(service):
    base, _, _, _ = service
    assert lc(base, tpp.MEMBER, TABLE='secretnw').status_code == 200
    for who in (tpp.OUTSIDER, tpp.ANON, tpp.PORTAL_NOBODY):
        r = lc(base, who, TABLE='secretnw')
        assert r.status_code == 404 and 'secretnw' not in r.text.split('Those there are:')[-1], who
        r = lc(base, who, TABLE='')
        assert r.status_code == 200 or 'secretnw' not in r.text, who      # (with one catalog they may see, it is that one)


def test_the_descriptor_is_checked_at_conversion_and_kept_by_a_rewrite(service, tmp_path):
    base, _, root, there = service
    bad = dict(DESCRIPTOR, time='when')
    (tmp_path / 'bad.json').write_text(json.dumps(bad))
    done = subprocess.run([sys.executable, str(REPO / 'tools' / 'make_parquet_catalog.py'), str(root / 'in.parquet'), str(tmp_path / 'o'),
                           '--timeseries', str(tmp_path / 'bad.json')], capture_output=True, text=True)
    assert done.returncode != 0 and 'time' in done.stderr and not list((tmp_path / 'o').glob('*.parquet'))
    done = subprocess.run([sys.executable, str(REPO / 'tools' / 'describe_parquet_catalog.py'), str(there / 'nw'), str(tmp_path / 're'),
                           '--rename', 'w1mpro=w1'], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    con = duckdb.connect()
    d = json.loads(bytes(con.execute("SELECT value FROM parquet_kv_metadata(?) WHERE key = 'aiab.timeseries' LIMIT 1",
                                     [str(tmp_path / 're' / '*.parquet')]).fetchone()[0]))
    assert d['bands'][0]['value'] == 'w1' and d['time'] == 'mjd'


def test_the_search_of_every_catalog_offers_the_light_curve(service):
    base, _, _, _ = service
    got = requests.get(base + '/TAP/search-all', params={'TARGET': f'{STAR[0]} {STAR[1]}', 'RADIUS': '1'}, headers=tpp.ANON, timeout=60).json()
    nw = next(t for t in got['tables'] if t['table'] == 'nw')
    assert nw['n'] > 0 and nw.get('lightcurve') is True
    assert all(t['table'] != 'secretnw' for t in got['tables'])
