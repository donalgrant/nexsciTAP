"""
A spectrum at a position (TAP/spectrum.py, /spectrum in TAP/forkserver.py), from spectral images in a
stand-in bucket:  each image covering the position gives one point, at the wavelength its pixel there
records;  a private collection's points only to its group.
"""
import io
import json
import sys
import warnings
from pathlib import Path

import pytest
import requests

np = pytest.importorskip('numpy')
fits = pytest.importorskip('astropy.io.fits')
pq = pytest.importorskip('pyarrow.parquet')
pa = pytest.importorskip('pyarrow')
pytest.importorskip('duckdb')
pytest.importorskip('boto3')

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO), str(REPO / 'tools'), str(REPO / 'tests')]
import make_image_table as mit  # noqa: E402
from TAP import spectral as sp, spectrum as spm  # noqa: E402
from tests import test_private_pictures as tpp  # noqa: E402

RA, DEC = 150.0, 2.0
STAR = 50.0                     # MJy/sr in the star's one pixel
NX, NY = 64, 48


def image_file(path, shift, hot=False):
    """A spectral image centered `shift` pixels from the star, so that the star falls on a different wavelength."""
    h = fits.Header()
    h.update({'CTYPE1': 'RA---TAN', 'CTYPE2': 'DEC--TAN', 'CRVAL1': RA, 'CRVAL2': DEC + shift * 6.0 / 3600,
              'CRPIX1': (NX + 1) / 2, 'CRPIX2': (NY + 1) / 2, 'CDELT1': -6.0 / 3600, 'CDELT2': 6.0 / 3600,
              'CUNIT1': 'deg', 'CUNIT2': 'deg', 'BUNIT': 'MJy/sr', 'MJD-OBS': 60800.0 + shift,
              'WCSAXESW': 2, 'CTYPE1W': 'WAVE-TAB', 'CTYPE2W': 'WAVE-TAB', 'CUNIT1W': 'um', 'CUNIT2W': 'um',
              'CRPIX1W': 1, 'CRPIX2W': 1, 'CDELT1W': 1, 'CDELT2W': 1, 'CRVAL1W': 1, 'CRVAL2W': 1,
              'PV1_3W': 1, 'PV2_3W': 2, 'PS1_0W': 'WCS-WAVE', 'PS2_0W': 'WCS-WAVE',
              'PS1_1W': 'VALUES', 'PS2_1W': 'VALUES', 'PS1_2W': 'X', 'PS2_2W': 'Y'})
    xs, ys = np.array([1, NX], 'int32'), np.array([1, NY], 'int32')
    gy, gx = np.meshgrid(ys, xs, indexing='ij')
    wave = 0.75 + 0.35 * (gy - 1) / (NY - 1)
    values = np.stack([wave, wave / 40.0], axis=-1).astype('float32')
    table = fits.BinTableHDU.from_columns([fits.Column('X', '2J', array=xs[None]), fits.Column('Y', '2J', array=ys[None]),
                                           fits.Column('VALUES', f'{values.size}E', dim=f'(2,2,2)', array=values[None])], name='WCS-WAVE')
    img = np.zeros((NY, NX), 'float32')
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        from astropy.wcs import WCS
        x, y = WCS(h).all_world2pix([[RA, DEC]], 0)[0]
    px, py = int(round(x)), int(round(y))
    img[py, px] = STAR
    flags = np.zeros((NY, NX), 'int32')
    if hot:
        flags[py, px] = 1024
    fh = fits.Header({'MSKN0010': 'HOT', 'MSKM0010': 1024, 'MSKN0012': 'FULLSAMPLE', 'MSKM0012': 4096})
    hdul = fits.HDUList([fits.PrimaryHDU(), fits.ImageHDU(img, h, name='IMAGE'),
                         fits.CompImageHDU(flags, fh, name='FLAGS', compression_type='RICE_1', tile_shape=(1, NX)),
                         fits.ImageHDU(np.ones((NY, NX), 'float32'), name='VARIANCE'), table])
    b = io.BytesIO()
    hdul.writeto(b)
    path.write_bytes(b.getvalue())
    return px, py


SHIFTS = (-12, -6, 0, 6, 12, 18)


@pytest.fixture(scope='module')
def service(tmp_path_factory):
    import duckdb
    root = tmp_path_factory.mktemp('spectrum')
    src = root / 'files'
    src.mkdir()
    where = {}
    for i, s in enumerate(SHIFTS):
        where[f'f{i}.fits'] = image_file(src / f'f{i}.fits', s, hot=(i == 5))
    rows, report = mit.describe(mit.LocalSource(str(src)), mit.settings_from('SPEC'), workers=1, log=lambda *a, **k: None)
    assert report['ok'], report
    files = {}
    there = root / 'cat'
    for table, label in (('spec', None), ('secret', ['g'])):
        (there / table).mkdir(parents=True)
        mine = []
        for r in rows:
            r = dict(r)
            r['access_url'] = f"https://127.0.0.1/data/{table}/t/{r['file']}"
            r['obs_publisher_did'] = f"ivo://t/{table}?{r['file']}#1"
            r['obs_collection'] = table.upper()
            files[f"images/{table}/t/{r['file']}"] = (src / r['file']).read_bytes()
            mine.append({k: r.get(k) for k, *_ in mit.COLUMNS})
        schema = pa.schema([(k, pa.float64() if k in ('ra', 'dec', 's_ra', 's_dec', 's_fov', 'em_min', 'em_max', 'em_res_power',
                                                     't_min', 't_max', 's_pixel_scale', 't_exptime', 's_resolution', 't_resolution')
                             else pa.int64() if k in ('hdu', 'calib_level', 'em_xel', 's_xel1', 's_xel2', 't_xel', 'pol_xel',
                                                      'access_estsize', 'distortion_dropped')
                             else pa.string()) for k, *_ in mit.COLUMNS])
        pq.write_table(pa.Table.from_pylist(mine, schema=schema), there / table / 'p.parquet')
        if label:
            (there / table / '_access.json').write_text(json.dumps({'groups': label}))
    import subprocess
    subprocess.run([sys.executable, str(REPO / 'tools' / 'make_duckdb_catalog.py'), '--db', str(there / 'catalog.duckdb'),
                    '--table', f'spec={there}/spec/*.parquet', '--table', f'secret={there}/secret/*.parquet'], check=True, capture_output=True)
    s3 = tpp.fake_s3({'spec', 'secret'}, files)
    proc, base, _ = tpp.serve(root, 'spectrum', there, s3)
    yield base, rows, where
    proc.terminate()
    proc.wait(10)
    s3.shutdown()


def votable(r):
    from astropy.io.votable import parse
    assert r.status_code == 200, r.text[:500]
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        v = parse(io.BytesIO(r.content))
    t = v.get_first_table()
    return t.to_table(), [i.value for i in v.resources[0].infos if i.name == 'WARNING'], t


def test_each_image_is_one_point_at_its_pixel_s_wavelength(service):
    base, rows, where = service
    r = requests.get(base + '/spectrum', params={'POS': f'{RA} {DEC}', 'COLLECTION': 'SPEC', 'PARTIAL': 'keep'}, headers=tpp.ANON, timeout=60)
    t, said, raw = votable(r)
    assert len(t) == len(SHIFTS) and said == []
    assert raw.utype == 'spec:Spectrum' and {f.utype for f in raw.fields} >= {'spec:Data.SpectralAxis.Value', 'spec:Data.FluxAxis.Value'}
    by_row = {row['file']: row for row in rows}
    # at the position's own pixel in each image (not the star's pixel, rounded)
    want = sorted(sp.at_pixels(by_row[f]['spectral'], *[[c] for c in spm.pixel(by_row[f]['sky_wcs'], RA, DEC)])[0][0] * 1e6 for f in where)
    assert np.allclose(sorted(t['wavelength']), want, rtol=1e-6)
    assert np.all(np.diff(t['wavelength']) > 0)                                  # sorted by wavelength
    # the star's flux:  its pixel's surface brightness times the pixel's solid angle, in microjansky
    omega = (6.0 / 3600 * np.pi / 180) ** 2
    good = t[~t['partial']]
    assert len(good) == len(SHIFTS) - 1
    assert np.allclose(good['flux'], STAR * omega * 1e12, rtol=0.01)
    assert np.all(good['flux_err'] > 0) and str(t['flux'].unit) in ('uJy', 'microJy')


def test_a_flagged_pixel_is_left_out_and_the_point_marked(service):
    base, rows, where = service
    t, _, _ = votable(requests.get(base + '/spectrum', params={'POS': f'{RA} {DEC}', 'COLLECTION': 'SPEC', 'PARTIAL': 'keep'}, headers=tpp.ANON, timeout=60))
    hot = t[t['partial']]
    assert len(hot) == 1 and abs(hot['flux'][0]) < 1e-6 and int(hot['flags'][0]) & 1024
    plain, said, _ = votable(requests.get(base + '/spectrum', params={'POS': f'{RA} {DEC}', 'COLLECTION': 'SPEC'}, headers=tpp.ANON, timeout=60))
    assert len(plain) == len(SHIFTS) - 1 and not plain['partial'].any() and any('1 point(s)' in s for s in said)


def test_band_narrows_the_points(service):
    base, rows, where = service
    full, _, _ = votable(requests.get(base + '/spectrum', params={'POS': f'{RA} {DEC}', 'COLLECTION': 'SPEC'}, headers=tpp.ANON, timeout=60))
    mid = float(np.median(full['wavelength'])) * 1e-6
    t, _, _ = votable(requests.get(base + '/spectrum', params={'POS': f'{RA} {DEC}', 'COLLECTION': 'SPEC', 'BAND': f'0 {mid}'},
                                   headers=tpp.ANON, timeout=60))
    assert 0 < len(t) < len(full) and t['wavelength'].max() <= mid * 1e6


def test_a_private_collection_s_points_go_to_its_group_only(service):
    base, rows, where = service
    for who, n in ((tpp.MEMBER, 2 * len(SHIFTS)), (tpp.OUTSIDER, len(SHIFTS)), (tpp.ANON, len(SHIFTS)), (tpp.PORTAL_NOBODY, len(SHIFTS))):
        t, _, _ = votable(requests.get(base + '/spectrum', params={'POS': f'{RA} {DEC}', 'PARTIAL': 'keep'}, headers=who, timeout=60))
        assert len(t) == n, who
        if n == len(SHIFTS):
            assert not any('secret' in str(i) for i in t['image'])


def test_off_every_image_is_an_empty_spectrum_that_says_so(service):
    base, *_ = service
    t, said, _ = votable(requests.get(base + '/spectrum', params={'POS': '10 -40'}, headers=tpp.ANON, timeout=60))
    assert len(t) == 0 and any('covers this position' in s for s in said)


def test_a_bad_request_is_refused_with_its_reason(service):
    base, *_ = service
    for params, words in (({}, 'POS=ra dec'), ({'POS': '150 95'}, 'POS=ra dec'), ({'POS': '150 2', 'RADIUS': '0'}, 'RADIUS'),
                          ({'POS': '150 2', 'MAXREC': '99999999x'}, 'MAXREC'), ({'POS': '150 2', 'BAND': '2e-6 1e-6'}, 'BAND')):
        r = requests.get(base + '/spectrum', params=params, headers=tpp.ANON, timeout=30)
        assert r.status_code == 400 and words in r.text, (params, r.text[:300])


def test_the_aperture_is_given_in_arcseconds(service):
    base, *_ = service
    t, _, _ = votable(requests.get(base + '/spectrum', params={'POS': f'{RA} {DEC}', 'COLLECTION': 'SPEC', 'RADIUS': '3'},
                                   headers=tpp.ANON, timeout=60))
    assert set(t['npix']) <= {1, 2, 3, 4, 5}                                          # 3 arcsec is half a pixel


def test_the_links_of_a_spectral_image_offer_a_spectrum_at_a_position(service):
    base, rows, where = service
    ident = 'ivo://t/spec?f0.fits#1'
    text = requests.get(base + '/datalink/links', params={'ID': ident}, headers=tpp.ANON, timeout=30).text
    assert '#auxiliary' in text and 'name="spectrum"' in text and '/spectrum' in text
    assert 'name="COLLECTION"' in text and 'value="SPEC"' in text and 'name="POS"' in text
    secret = 'ivo://t/secret?f0.fits#1'
    assert '#auxiliary' in requests.get(base + '/datalink/links', params={'ID': secret}, headers=tpp.MEMBER, timeout=30).text
    outsider = requests.get(base + '/datalink/links', params={'ID': secret}, headers=tpp.OUTSIDER, timeout=30).text
    assert 'NotFoundFault' in outsider and 'spectrum' not in outsider.split('NotFoundFault', 1)[1]
