"""
Collections of 1-D spectra (tools/make_image_table.py with a mapping's "spectrum";  /spectrum?ID=):  a file
laid out as Euclid's are (positions in sibling headers, many spectra to a file), each spectrum a row of
ivoa.obscore found by position, and given as a Spectrum DM VOTable with its scale, error and mask applied.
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

MAPPING = {'spectrum': {'hdu': '_COMBINED1D_SIGNAL$', 'wave': 'WAVELENGTH', 'flux': 'SIGNAL', 'error': 'VAR', 'error_is': 'variance',
                        'mask': 'MASK', 'mask_bad': 1, 'scale': 'FSCALE', 'aperture': 0.5},
           'constants': {'facility_name': 'Euclid', 'instrument_name': 'NISP'}}
OBJECTS = [(10, 150.0, 2.0), (11, 150.01, 2.0), (12, 150.0, 2.01)]


def euclid_like(path):
    hdus = [fits.PrimaryHDU(header=fits.Header({'TELESCOP': 'EUCLID'}))]
    for n, ra, dec in OBJECTS:
        hdus.append(fits.ImageHDU(header=fits.Header({'RA_OBJ': ra, 'DEC_OBJ': dec, 'OBJ_ID': n}), name=f'{n}_META'))
    hdus.append(fits.ImageHDU(header=fits.Header({'RA_OBJ': 151.0, 'DEC_OBJ': 3.0}), name='99_META'))      # an object with no spectrum
    for n, ra, dec in OBJECTS:
        wave = np.arange(12000.0, 19000.0, 100.0, dtype='float32')                                       # Angstrom
        signal = (np.full(len(wave), 5.0) + n).astype('float32')
        mask = np.zeros(len(wave), 'int32')
        mask[:5] = 1                                                                                    # not to use
        mask[5:8] = 64                                                                                  # a bit that is not bad
        t = fits.BinTableHDU.from_columns([
            fits.Column('WAVELENGTH', 'E', unit='Angstrom', array=wave), fits.Column('SIGNAL', 'E', unit='erg/s/cm2/Angstrom', array=signal),
            fits.Column('MASK', 'J', array=mask), fits.Column('VAR', 'E', array=np.full(len(wave), 4.0, 'float32'))],
            name=f'{n}_COMBINED1D_SIGNAL')
        t.header['FSCALE'] = 1e-16
        hdus.append(t)
    fits.HDUList(hdus).writeto(path)


@pytest.fixture(scope='module')
def service(tmp_path_factory):
    root = tmp_path_factory.mktemp('stored')
    src = root / 'files'
    src.mkdir()
    euclid_like(src / 'f.fits')
    there, files, rows_by = root / 'cat', {}, {}
    for table, label in (('stor', None), ('secret', ['g'])):
        settings = mit.settings_from(table.upper(), 2, MAPPING, base_url=f'https://127.0.0.1/data/{table}/t', service_url='https://127.0.0.1')
        rows, report = mit.describe(mit.LocalSource(str(src)), settings, workers=1, log=lambda *a, **k: None)
        assert report['ok'], report
        rows_by[table] = rows
        files[f'images/{table}/t/f.fits'] = (src / 'f.fits').read_bytes()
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
                    '--table', f'stor={there}/stor/*.parquet', '--table', f'secret={there}/secret/*.parquet'], check=True, capture_output=True)
    s3 = tpp.fake_s3({'stor', 'secret'}, files)
    proc, base, _ = tpp.serve(root, 'stored', there, s3)
    yield base, rows_by
    proc.terminate()
    proc.wait(10)
    s3.shutdown()


def votable(r):
    from astropy.io.votable import parse
    assert r.status_code == 200, r.text[:500]
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        v = parse(io.BytesIO(r.content))
    return v.get_first_table().to_table(), [i.value for i in v.resources[0].infos if i.name == 'WARNING']


def test_each_spectrum_is_a_row_where_its_sibling_says(service):
    base, rows_by = service
    rows = rows_by['stor']
    assert [r['dataproduct_type'] for r in rows] == ['spectrum'] * 3
    assert sorted((round(r['s_ra'], 6), round(r['s_dec'], 6)) for r in rows) == sorted((ra, dec) for _, ra, dec in OBJECTS)
    r = rows[0]
    assert r['em_min'] == pytest.approx(12500e-10) and r['em_max'] == pytest.approx(18900e-10) and r['em_xel'] == 65
    assert r['access_url'].startswith('https://127.0.0.1/spectrum?ID=') and r['access_format'] == 'application/x-votable+xml'


def test_a_spectrum_is_given_with_its_scale_error_and_mask(service):
    base, rows_by = service
    r = rows_by['stor'][0]
    n = OBJECTS[0][0]
    t, said = votable(requests.get(base + '/spectrum', params={'ID': r['obs_publisher_did']}, headers=tpp.ANON, timeout=30))
    assert len(t) == 65 and any('5 point(s)' in s for s in said)               # the 5 marked not to use, and not the 3 of another bit
    assert t['wavelength'][0] == pytest.approx(1.25) and str(t['wavelength'].unit) in ('um', 'micron')
    assert np.allclose(t['flux'], (5.0 + n) * 1e-16) and np.allclose(t['flux_err'], 2.0 * 1e-16)
    r2 = requests.get(base + '/spectrum', params={'ID': r['obs_publisher_did']}, headers=tpp.ANON, timeout=30)
    assert b'unit="erg.Angstrom**-1.s**-1.cm**-2"' in r2.content          # Euclid's unit, as a VOUnit
    k, _ = votable(requests.get(base + '/spectrum', params={'ID': r['obs_publisher_did'], 'PARTIAL': 'keep'}, headers=tpp.ANON, timeout=30))
    assert len(k) == 70 and int(k['partial'].sum()) == 5


def test_a_band_cuts_a_spectrum(service):
    base, rows_by = service
    r = rows_by['stor'][0]
    t, _ = votable(requests.get(base + '/spectrum', params={'ID': r['obs_publisher_did'], 'BAND': '1.4999e-6 1.6001e-6'}, headers=tpp.ANON, timeout=30))
    assert len(t) == 11 and t['wavelength'].min() >= 1.4999 and t['wavelength'].max() <= 1.6001


def test_spectra_are_found_by_position_in_ivoa_obscore(service):
    base, rows_by = service
    q = "SELECT obs_publisher_did FROM ivoa.obscore WHERE dataproduct_type = 'spectrum' AND CONTAINS(POINT('ICRS', 150.0, 2.01), s_region) = 1"
    text = requests.post(base + '/TAP/sync', data={'QUERY': q, 'FORMAT': 'csv', 'LANG': 'ADQL'}, headers=tpp.ANON, timeout=30).text
    assert text.count('ivo://') == 1 and 'STOR' in text


def test_a_private_spectrum_is_nobody_else_s(service):
    base, rows_by = service
    did = rows_by['secret'][0]['obs_publisher_did']
    assert requests.get(base + '/spectrum', params={'ID': did}, headers=tpp.MEMBER, timeout=30).status_code == 200
    for who in (tpp.OUTSIDER, tpp.ANON, tpp.PORTAL_NOBODY):
        r = requests.get(base + '/spectrum', params={'ID': did}, headers=who, timeout=30)
        assert r.status_code == 404 and 'secret' not in r.text.lower().replace('no spectrum', ''), who


def test_a_spectrum_s_links_are_itself_and_no_picture(service):
    base, rows_by = service
    did = rows_by['stor'][0]['obs_publisher_did']
    text = requests.get(base + '/datalink/links', params={'ID': did}, headers=tpp.ANON, timeout=30).text
    assert '#this' in text and '/spectrum?ID=' in text and '#preview' not in text and '#cutout' not in text


def test_the_bounding_circle_reaches_the_corners_of_the_square():
    """A spectrum's footprint is a square, and s_fov the diameter of the circle that holds it (found by the ingest's own search test, 16 December 2026)."""
    from TAP import footprint
    corners = mit._square(57.7, -51.1, 0.5 / 3600)
    r = 0.5 / 3600 * np.sqrt(2) * 1.001
    for lon, lat in corners:
        d = np.degrees(np.arccos(np.clip(np.sin(np.radians(lat)) * np.sin(np.radians(-51.1)) + np.cos(np.radians(lat)) * np.cos(np.radians(-51.1))
                                         * np.cos(np.radians(lon - 57.7)), -1, 1)))
        assert d <= r
    assert footprint.covers(corners, 57.7, -51.1)
