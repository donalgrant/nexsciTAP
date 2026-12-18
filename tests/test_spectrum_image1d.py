"""
Spectra written as 1-D images (TAP/spectral.py one_d and wavelengths_1d;  make_image_table._image_spectra_of;
spectrum._from_image1d):  as IRAF writes them, a linear or log axis in Angstroms, with an error image beside.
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
from TAP import spectral as sp  # noqa: E402

N = 300


def linear(path):
    flux = (np.linspace(1.0, 2.0, N) * 1e-16).astype('float32')
    flux[7] = np.nan
    p = fits.PrimaryHDU(flux, header=fits.Header({'CTYPE1': 'LINEAR', 'CUNIT1': 'Angstroms', 'CRVAL1': 4000.0, 'CDELT1': 2.0,
                                                  'CRPIX1': 1.0, 'DC-FLAG': 0, 'BUNIT': 'erg/s/cm2/Angstrom',
                                                  'RA': 150.0, 'DEC': 2.0, 'OBJECT': 'star A', 'TELESCOP': 'KPNO'}))
    e = fits.ImageHDU(np.full(N, 1e-18, 'float32'), name='ERROR')
    fits.HDUList([p, e]).writeto(path)


def logwave(path):
    flux = np.ones(N, 'float32')
    p = fits.PrimaryHDU(flux, header=fits.Header({'CTYPE1': 'WAVE-LOG', 'CUNIT1': 'Angstrom', 'CRVAL1': 5000.0, 'CDELT1': 0.5,
                                                  'CRPIX1': 1.0, 'RA_OBJ': 150.01, 'DEC_OBJ': 2.0}))
    fits.HDUList([p]).writeto(path)


@pytest.fixture(scope='module')
def service(tmp_path_factory):
    root = tmp_path_factory.mktemp('img1d')
    src = root / 'files'
    src.mkdir()
    linear(src / 'a.fits')
    logwave(src / 'b.fits')
    there, files = root / 'cat', {}
    settings = mit.settings_from('ONED', 2, {}, base_url='https://127.0.0.1/data/oned/t', service_url='https://127.0.0.1')
    rows, report = mit.describe(mit.LocalSource(str(src)), settings, workers=1, log=lambda *a, **k: None)
    assert report['ok'], report
    for n in ('a.fits', 'b.fits'):
        files[f'images/oned/t/{n}'] = (src / n).read_bytes()
    (there / 'oned').mkdir(parents=True)
    schema = pa.schema([(k, pa.float64() if k in ('ra', 'dec', 's_ra', 's_dec', 's_fov', 'em_min', 'em_max', 'em_res_power',
                                                 't_min', 't_max', 's_pixel_scale', 't_exptime', 's_resolution', 't_resolution')
                         else pa.int64() if k in ('hdu', 'calib_level', 'em_xel', 's_xel1', 's_xel2', 't_xel', 'pol_xel',
                                                  'access_estsize', 'distortion_dropped')
                         else pa.string()) for k, *_ in mit.COLUMNS])
    pq.write_table(pa.Table.from_pylist([{k: r.get(k) for k, *_ in mit.COLUMNS} for r in rows], schema=schema), there / 'oned' / 'p.parquet')
    subprocess.run([sys.executable, str(REPO / 'tools' / 'make_duckdb_catalog.py'), '--db', str(there / 'catalog.duckdb'),
                    '--table', f'oned={there}/oned/*.parquet'], check=True, capture_output=True)
    s3 = tpp.fake_s3({'oned'}, files)
    proc, base, _ = tpp.serve(root, 'img1d', there, s3)
    yield base, rows, src
    proc.terminate()
    proc.wait(10)
    s3.shutdown()


def test_a_1d_image_is_a_spectrum_and_its_error_image_is_not():
    h = fits.Header({'NAXIS': 1, 'NAXIS1': 4, 'CTYPE1': 'RA---TAN'})
    assert not sp.one_d(h)
    assert sp.one_d(fits.Header({'NAXIS': 2, 'NAXIS1': 4, 'NAXIS2': 1, 'CTYPE1': 'WAVE', 'CRVAL1': 1.0, 'CDELT1': 1.0}))
    assert not sp.one_d(fits.Header({'NAXIS': 2, 'NAXIS1': 4, 'NAXIS2': 3, 'CTYPE1': 'WAVE'}))


def test_each_file_gives_one_spectrum_row(service):
    _, rows, _ = service
    assert sorted(r['file'] for r in rows) == ['a.fits', 'b.fits'] and {r['dataproduct_type'] for r in rows} == {'spectrum'}
    a = next(r for r in rows if r['file'] == 'a.fits')
    assert a['em_min'] == pytest.approx(4000e-10) and a['em_max'] == pytest.approx((4000 + 2 * (N - 1)) * 1e-10)
    assert a['em_xel'] == N - 1 and a['target_name'] == 'star A' and a['access_url'].startswith('https://127.0.0.1/spectrum?ID=')
    assert json.loads(a['spectral'])['error_hdu'] == 1


def votable(r):
    from astropy.io.votable import parse
    assert r.status_code == 200, r.text[:500]
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        v = parse(io.BytesIO(r.content))
    return v.get_first_table().to_table(), r.content


def test_a_linear_spectrum_is_given_with_its_error_and_unit(service):
    base, rows, src = service
    a = next(r for r in rows if r['file'] == 'a.fits')
    t, raw = votable(requests.get(base + '/spectrum', params={'ID': a['obs_publisher_did']}, headers=tpp.ANON, timeout=30))
    assert len(t) == N - 1
    assert t['wavelength'][0] == pytest.approx(0.4) and t['wavelength'][-1] == pytest.approx((4000 + 2 * (N - 1)) * 1e-4)
    good = np.isfinite(fits.getdata(src / 'a.fits', 0))
    assert np.allclose(t['flux'], fits.getdata(src / 'a.fits', 0)[good]) and np.allclose(t['flux_err'], 1e-18)
    assert b'unit="erg.Angstrom**-1.s**-1.cm**-2"' in raw


def test_a_log_spectrum_has_its_wavelengths_as_astropy_gives_them(service):
    from astropy.wcs import WCS
    base, rows, src = service
    b = next(r for r in rows if r['file'] == 'b.fits')
    t, _ = votable(requests.get(base + '/spectrum', params={'ID': b['obs_publisher_did']}, headers=tpp.ANON, timeout=30))
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        w = WCS(fits.getheader(src / 'b.fits', 0))
        want = w.wcs_pix2world(np.arange(N, dtype=float), 0)[0]          # meters, as wcslib gives them
    assert np.allclose(np.asarray(t['wavelength']) * 1e-6, want, rtol=1e-9) and 'flux_err' in t.colnames
