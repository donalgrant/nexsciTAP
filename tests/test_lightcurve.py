"""
Stored light curves (tools/make_image_table.py with a mapping's "timeseries";  /lightcurve?ID=;
TIMESERIES-DESIGN.md, phase 2):  files laid out as TESS's are, each light curve a row of ivoa.obscore
found by position, and given as a VOTable with TIMESYS, its times MJD in the file's own system.
"""
import io
import json
import subprocess
import sys
import warnings
from pathlib import Path

import pytest
import requests

np = pytest.importorskip('numpy')
fits = pytest.importorskip('astropy.io.fits')
pa = pytest.importorskip('pyarrow')
pq = pytest.importorskip('pyarrow.parquet')
pytest.importorskip('duckdb')
pytest.importorskip('boto3')

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO), str(REPO / 'tools'), str(REPO / 'tests')]
import make_image_table as mit  # noqa: E402
from tests import test_private_pictures as tpp  # noqa: E402

MAPPING = {'timeseries': {'hdu': '^LIGHTCURVE$', 'time': 'TIME', 'flux': 'PDCSAP_FLUX', 'error': 'PDCSAP_FLUX_ERR',
                          'mask': 'QUALITY', 'band': 'TESS', 'band_id': 'TESS/TESS.Red', 'wavelength': 0.786,
                          'em_min': 0.6, 'em_max': 1.0},
           'keywords': {'target_name': ['OBJECT']}, 'constants': {'facility_name': 'TESS', 'instrument_name': 'Photometer'}}
STARS = [(219098548, 269.98127, 66.66263), (219098477, 270.05317, 66.44208)]
N = 200


def tess_like(path, tic, ra, dec):
    primary = fits.PrimaryHDU(header=fits.Header({'TELESCOP': 'TESS', 'OBJECT': f'TIC {tic}', 'TICID': tic,
                                                  'RA_OBJ': ra, 'DEC_OBJ': dec, 'SECTOR': 58}))
    t = 1880.0 + np.arange(N) / 720.0                       # BTJD, every two minutes
    flux = 1000.0 + 10 * np.sin(t * 6) + (tic % 7)
    quality = np.zeros(N, 'int32')
    quality[:3] = 4096                                       # a bit of the quality mask:  not to use
    lc = fits.BinTableHDU.from_columns([
        fits.Column('TIME', 'D', unit='BJD - 2457000, days', array=t),
        fits.Column('PDCSAP_FLUX', 'E', unit='e-/s', array=flux.astype('float32')),
        fits.Column('PDCSAP_FLUX_ERR', 'E', unit='e-/s', array=np.full(N, 2.0, 'float32')),
        fits.Column('QUALITY', 'J', array=quality)], name='LIGHTCURVE')
    lc.data['PDCSAP_FLUX'][10] = np.nan                     # a gap
    lc.header.update({'BJDREFI': 2457000, 'BJDREFF': 0.0, 'TIMESYS': 'TDB', 'TIMEREF': 'SOLARSYSTEM', 'TIMEUNIT': 'd'})
    ap = fits.ImageHDU(np.ones((11, 11), 'int32'), name='APERTURE')
    fits.HDUList([primary, lc, ap]).writeto(path)


@pytest.fixture(scope='module')
def service(tmp_path_factory):
    root = tmp_path_factory.mktemp('lc')
    src = root / 'files'
    src.mkdir()
    for tic, ra, dec in STARS:
        tess_like(src / f'tess-{tic}_lc.fits', tic, ra, dec)
    there, files, rows_by = root / 'cat', {}, {}
    for table, label in (('lcs', None), ('secretlc', ['g'])):
        settings = mit.settings_from(table.upper(), 3, MAPPING, base_url=f'https://127.0.0.1/data/{table}/t', service_url='https://127.0.0.1')
        rows, report = mit.describe(mit.LocalSource(str(src)), settings, workers=1, log=lambda *a, **k: None)
        assert report['ok'], report
        rows_by[table] = rows
        for tic, _, _ in STARS:
            files[f'images/{table}/t/tess-{tic}_lc.fits'] = (src / f'tess-{tic}_lc.fits').read_bytes()
        (there / table).mkdir(parents=True)
        schema = pa.schema([(k, pa.float64() if k in ('ra', 'dec', 's_ra', 's_dec', 's_fov', 'em_min', 'em_max', 'em_res_power',
                                                     't_min', 't_max', 's_pixel_scale', 't_exptime', 's_resolution', 't_resolution')
                             else pa.int64() if k in ('hdu', 'calib_level', 'em_xel', 's_xel1', 's_xel2', 't_xel', 'pol_xel',
                                                      'access_estsize', 'distortion_dropped')
                             else pa.string()) for k, *_ in mit.COLUMNS])
        pq.write_table(pa.Table.from_pylist([{k: r.get(k) for k, *_ in mit.COLUMNS} for r in rows], schema=schema), there / table / 'p.parquet')
        if label:
            (there / table / '_access.json').write_text(json.dumps({'groups': label}))
    subprocess.run([sys.executable, str(REPO / 'tools' / 'make_duckdb_catalog.py'), '--db', str(there / 'catalog.duckdb'),
                    '--table', f'lcs={there}/lcs/*.parquet', '--table', f'secretlc={there}/secretlc/*.parquet'], check=True, capture_output=True)
    s3 = tpp.fake_s3({'lcs', 'secretlc'}, files)
    proc, base, _ = tpp.serve(root, 'lc', there, s3)
    yield base, rows_by, src
    proc.terminate()
    proc.wait(10)
    s3.shutdown()


def votable(r):
    from astropy.io.votable import parse
    assert r.status_code == 200, r.text[:500]
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        v = parse(io.BytesIO(r.content))
    return v, v.get_first_table().to_table(), [i.value for i in v.resources[0].infos if i.name == 'WARNING']


def test_each_light_curve_is_a_row_and_its_aperture_image_is_not(service):
    base, rows_by, _ = service
    rows = rows_by['lcs']
    assert [r['dataproduct_type'] for r in rows] == ['timeseries'] * 2
    r = next(r for r in rows if 'tess-219098548' in r['file'])
    assert (round(r['s_ra'], 5), round(r['s_dec'], 5)) == (269.98127, 66.66263) and r['target_name'] == 'TIC 219098548'
    assert r['t_xel'] == N - 4                                      # three flagged and one gap
    assert r['t_min'] == pytest.approx(1880.0 + 3 / 720 + 2457000 - 2400000.5)
    assert r['em_min'] == pytest.approx(0.6e-6) and r['o_ucd'] == 'phot.flux' and r['filter'] == 'TESS'
    assert r['access_url'].startswith('https://127.0.0.1/lightcurve?ID=') and r['hdu'] == 1
    assert json.loads(r['spectral'])['timesys'] == {'timescale': 'TDB', 'refposition': 'BARYCENTER', 'timeorigin': 'MJD-origin'}


def test_a_light_curve_is_given_in_its_own_time_system(service):
    base, rows_by, src = service
    r = rows_by['lcs'][0]
    v, t, said = votable(requests.get(base + '/lightcurve', params={'ID': r['obs_publisher_did']}, headers=tpp.ANON, timeout=30))
    assert len(t) == N - 4 and any('4 point(s)' in s for s in said)
    whole = fits.getdata(src / r['file'], 'LIGHTCURVE')
    good = (whole['QUALITY'] == 0) & np.isfinite(whole['PDCSAP_FLUX'])
    assert np.allclose(t['mjd'], whole['TIME'][good] + 2457000 - 2400000.5, atol=1e-9, rtol=0)
    assert np.allclose(t['flux'], whole['PDCSAP_FLUX'][good]) and np.allclose(t['flux_err'], 2.0)
    assert set(t['band']) == {'TESS'}
    s = v.time_systems[0]
    assert (s.timescale, s.refposition) == ('TDB', 'BARYCENTER')
    infos = {i.name: i.value for i in v.get_first_table().infos}
    assert infos['ts_fluxCName'] == 'flux' and 'reversed' not in infos['defaultChartDef']
    k = votable(requests.get(base + '/lightcurve', params={'ID': r['obs_publisher_did'], 'BAD': 'keep'}, headers=tpp.ANON, timeout=30))[1]
    assert len(k) == N and int(k['bad'].sum()) == 4 and k['flux'].mask.sum() == 1      # the gap too, marked, with no value


def test_a_time_window_cuts_a_light_curve(service):
    base, rows_by, _ = service
    r = rows_by['lcs'][0]
    lo = 1880.1 + 2457000 - 2400000.5
    t = votable(requests.get(base + '/lightcurve', params={'ID': r['obs_publisher_did'], 'TIME': f'{lo} {lo + 0.05}'},
                             headers=tpp.ANON, timeout=30))[1]
    assert 0 < len(t) < 40 and t['mjd'].min() >= lo
    bad = requests.get(base + '/lightcurve', params={'ID': r['obs_publisher_did'], 'TIME': '5 4'}, headers=tpp.ANON, timeout=30)
    assert bad.status_code == 400 and 'TIME' in bad.text


def test_light_curves_are_found_by_position_in_ivoa_obscore(service):
    base, _, _ = service
    q = "SELECT obs_publisher_did, t_xel FROM ivoa.obscore WHERE dataproduct_type = 'timeseries' AND CONTAINS(POINT('ICRS', 270.05317, 66.44208), s_region) = 1"
    text = requests.post(base + '/TAP/sync', data={'QUERY': q, 'FORMAT': 'csv', 'LANG': 'ADQL'}, headers=tpp.ANON, timeout=30).text
    assert text.count('ivo://') == 1 and '219098477' in text


def test_a_private_light_curve_is_nobody_else_s(service):
    base, rows_by, _ = service
    did = rows_by['secretlc'][0]['obs_publisher_did']
    assert requests.get(base + '/lightcurve', params={'ID': did}, headers=tpp.MEMBER, timeout=30).status_code == 200
    for who in (tpp.OUTSIDER, tpp.ANON, tpp.PORTAL_NOBODY):
        r = requests.get(base + '/lightcurve', params={'ID': did}, headers=who, timeout=30)
        assert r.status_code == 404 and 'secret' not in r.text.lower(), who


def test_an_image_is_not_a_light_curve(service):
    base, _, _ = service
    r = requests.get(base + '/lightcurve', params={'ID': 'ivo://aiab/NONE?x.fits#0'}, headers=tpp.ANON, timeout=30)
    assert r.status_code == 404
    assert requests.get(base + '/lightcurve', headers=tpp.ANON, timeout=30).status_code == 400


def test_a_light_curve_s_links_are_itself_and_nothing_made_from_it(service):
    base, rows_by, _ = service
    did = rows_by['lcs'][0]['obs_publisher_did']
    text = requests.get(base + '/datalink/links', params={'ID': did}, headers=tpp.ANON, timeout=30).text
    assert '#this' in text and '/lightcurve?ID=' in text and '#preview' not in text and '#cutout' not in text
    assert 'ts.html' not in text                                 # (Firefly 2026.4.1's tool does not load an address)


@pytest.mark.parametrize('bad', [{'hdu': 'X', 'time': 'T'}, {'hdu': 'X', 'time': 'T', 'flux': 'F', 'value': 'counts'},
                                 {'hdu': 'X', 'time': 'T', 'flux': 'F', 'timesys': 'martian'},
                                 {'hdu': 'X', 'time': 'T', 'flux': 'F', 'time_ref': 'BJDREFI'},
                                 {'hdu': '(', 'time': 'T', 'flux': 'F'}, {'hdu': 'X', 'time': 'T', 'flux': 'F', 'other': 1}])
def test_a_mapping_s_timeseries_is_checked(bad):
    with pytest.raises(SystemExit):
        mit.settings_from('C', 2, {'timeseries': bad})


def test_the_search_of_every_catalog_counts_stored_light_curves_and_no_spectrum(service):
    base, _, _ = service
    got = requests.get(base + '/TAP/search-all', params={'TARGET': '270.05317 66.44208', 'RADIUS': '1'}, headers=tpp.ANON, timeout=60).json()
    lcs = next(t for t in got['tables'] if t['table'] == 'lcs')
    assert lcs['n'] == 1 and lcs.get('lightcurves') == 1 and lcs.get('spectra') is False
