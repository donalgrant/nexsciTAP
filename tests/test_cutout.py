"""Cutouts of images (TAP/cutout.py, /soda/sync)."""
from __future__ import annotations

import http.server
import io
import os
import re
import subprocess
import sys
import threading
import time
import warnings
from pathlib import Path

import pytest
import requests
from conftest import STUBS, TESTS_DIR, _free_port

from TAP import cutout

np = pytest.importorskip('numpy')
fits = pytest.importorskip('astropy.io.fits')

REPO = Path(__file__).resolve().parent.parent


def _wcs_cards(nx, ny, lon=150.0, lat=20.0, scale=0.001):
    return {'CTYPE1': 'RA---TAN', 'CTYPE2': 'DEC--TAN', 'CRVAL1': lon, 'CRVAL2': lat, 'CRPIX1': (nx + 1) / 2, 'CRPIX2': (ny + 1) / 2,
            'CDELT1': -scale, 'CDELT2': scale, 'RADESYS': 'ICRS'}


def _image(nx=400, ny=300, dtype='>f4', **more):
    """A FITS file:  a primary image, and the same sky as an extension of another kind of number."""
    rng = np.random.default_rng(3)
    first = fits.PrimaryHDU(rng.normal(size=(ny, nx)).astype(dtype))
    first.header.update(_wcs_cards(nx, ny))
    first.header['OBJECT'] = 'a field'
    first.header.update(more)
    second = fits.ImageHDU(rng.integers(-3000, 3000, size=(ny, nx)).astype('>i2'), name='COUNTS')
    second.header.update(_wcs_cards(nx, ny))
    second.header['BSCALE'], second.header['BZERO'] = 0.5, 10.0
    out = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        fits.HDUList([first, second]).writeto(out)
    return out.getvalue()


def _reader(data, seen=None):
    def read(first, last):
        if seen is not None:
            seen.append(last - first + 1)
        return data[first:last + 1]
    return read


def _open(data):
    return fits.open(io.BytesIO(data), do_not_scale_image_data=True)


def test_a_cutout_is_the_originals_pixels_on_the_same_sky():
    from astropy.wcs import WCS
    data = _image()
    seen = []
    out, about = cutout.cut(_reader(data, seen), 0, ('circle', (150.05, 20.03, 0.02)), 'http://h/a.fits')
    x0, x1, y0, y1 = about['box']
    assert (x1 - x0 + 1, y1 - y0 + 1) in ((41, 41), (42, 41), (41, 42), (42, 42)) and len(out) % 2880 == 0     # 0.04 degrees at 0.001 a pixel
    whole, part = _open(data), _open(out)
    part.verify('exception')
    assert part[0].data.tobytes() == whole[0].data[y0:y1 + 1, x0:x1 + 1].tobytes()
    # The same pixel is the same place in both.
    here, there = WCS(part[0].header).all_pix2world([[5, 7]], 0), WCS(whole[0].header).all_pix2world([[5 + x0, 7 + y0]], 0)
    assert np.allclose(here, there, atol=1e-10)
    # The circle's center is in the middle of the cutout.
    cx, cy = WCS(part[0].header).all_world2pix([[150.05, 20.03]], 0)[0]
    assert abs(cx - (x1 - x0) / 2) < 1 and abs(cy - (y1 - y0) / 2) < 1
    assert part[0].header['OBJECT'] == 'a field' and 'http://h/a.fits' in ''.join(str(c) for c in part[0].header['HISTORY'])
    # Only the header and the rows of the box were read, not the file.
    assert sum(seen) < len(data) / 3 and about['read'] == (y1 - y0 + 1) * 400 * 4


def test_an_extension_becomes_a_file_of_its_own_with_its_numbers_as_they_were():
    data = _image()
    out, about = cutout.cut(_reader(data), 1, ('polygon', [149.98, 19.99, 150.02, 19.99, 150.02, 20.01, 149.98, 20.01]))
    x0, x1, y0, y1 = about['box']
    whole, part = _open(data), _open(out)
    assert part[0].header['SIMPLE'] is True and 'XTENSION' not in part[0].header and part[0].header['EXTNAME'] == 'COUNTS'
    assert part[0].header['BITPIX'] == 16 and part[0].header['BSCALE'] == 0.5 and part[0].header['BZERO'] == 10.0
    assert part[0].data.tobytes() == whole[1].data[y0:y1 + 1, x0:x1 + 1].tobytes()
    assert np.array_equal(fits.open(io.BytesIO(out))[0].data, fits.open(io.BytesIO(data))[1].data[y0:y1 + 1, x0:x1 + 1])     # and scaled, the same


def test_a_region_is_cut_at_the_images_edge_and_a_range_works():
    data = _image()
    # A circle over the lower left corner (larger RA is to the left).
    out, about = cutout.cut(_reader(data), 0, ('circle', (150.2128, 19.85, 0.01)))
    x0, x1, y0, y1 = about['box']
    assert x0 == 0 and y0 == 0 and 5 < x1 < 15 and 5 < y1 < 15
    # A range wider than the image:  all of it.
    assert cutout.cut(_reader(data), 0, ('range', (140.0, 160.0, 10.0, 30.0)))[1]['box'] == (0, 399, 0, 299)
    box = cutout.cut(_reader(data), 0, ('range', (149.99, 150.01, 19.98, 20.02)))[1]['box']
    assert 38 <= box[3] - box[2] <= 42 and 19 <= box[1] - box[0] <= 23


def test_a_region_elsewhere_is_nothing():
    data = _image()
    for region in (('circle', (10.0, -40.0, 0.5)), ('circle', (150.0, 20.5, 0.1)), ('circle', (330.0, -20.0, 1.0))):
        with pytest.raises(cutout.Nothing):
            cutout.cut(_reader(data), 0, region)


def test_distortion_terms_not_meant_for_the_image_are_set_aside_as_at_ingest():
    """Terms left from a mosaic's frames, without the label that says to use them, would move the box."""
    data = _image(A_ORDER=2, B_ORDER=2, A_2_0=1e-3, B_0_2=1e-3, A_1_1=5e-4, B_1_1=5e-4)
    assert cutout.cut(_reader(data), 0, ('circle', (150.05, 20.03, 0.02)))[1]['box'] == \
        cutout.cut(_reader(_image()), 0, ('circle', (150.05, 20.03, 0.02)))[1]['box']


def test_what_cannot_be_cut_is_refused(monkeypatch):
    data = _image()
    monkeypatch.setenv('CUTOUT_BYTES', '20000')
    with pytest.raises(cutout.CutoutError) as e:
        cutout.cut(_reader(data), 0, ('circle', (150.0, 20.0, 0.05)))
    assert e.value.status == 413 and 'smaller region' in str(e.value)
    monkeypatch.delenv('CUTOUT_BYTES')
    with pytest.raises(cutout.CutoutError) as e:
        cutout.cut(_reader(data), 2, ('circle', (150.0, 20.0, 0.05)))       # no such header-data unit
    assert e.value.status == 502
    with pytest.raises(cutout.CutoutError) as e:
        cutout.cut(_reader(data[:40000]), 0, ('circle', (150.0, 20.0, 0.05)))      # a file cut short
    assert e.value.status == 502 and 'shorter' in str(e.value)
    with pytest.raises(cutout.CutoutError):
        cutout.cut(_reader(b'not a FITS file at all' * 400), 0, None)
    table = io.BytesIO()
    fits.HDUList([fits.PrimaryHDU(), fits.BinTableHDU.from_columns([fits.Column(name='a', format='J', array=[1, 2])])]).writeto(table)
    with pytest.raises(cutout.CutoutError) as e:
        cutout.cut(_reader(table.getvalue()), 1, None)
    assert 'compressed' in str(e.value)


def test_the_request_is_read_and_held_to_its_forms():
    assert cutout.request([('ID', 'ivo://x/a'), ('circle', '10 20 0.5')]) == ('ivo://x/a', ('circle', (10.0, 20.0, 0.5)))
    assert cutout.request([('id', 'a'), ('POS', 'CIRCLE 10 20 0.5')])[1] == ('circle', (10.0, 20.0, 0.5))
    assert cutout.request([('ID', 'a'), ('POS', 'RANGE 10 11 -Inf 5')])[1] == ('range', (10.0, 11.0, -90.0, 5.0))
    assert cutout.request([('ID', 'a'), ('POLYGON', '10 10 11 10 10.5 11')])[1] == ('polygon', [10.0, 10.0, 11.0, 10.0, 10.5, 11.0])
    assert cutout.request([('ID', 'a'), ('BAND', '1 2')]) == ('a', None)
    for pairs, says in (([('CIRCLE', '1 2 3')], 'one ID'), ([('ID', 'a'), ('ID', 'b')], 'one ID'),
                        ([('ID', 'a'), ('CIRCLE', '1 2')], 'longitude, latitude and radius'),
                        ([('ID', 'a'), ('CIRCLE', '1 2 0')], 'radius'), ([('ID', 'a'), ('CIRCLE', '1 2 x')], 'numbers'),
                        ([('ID', 'a'), ('CIRCLE', '1 2 3'), ('POLYGON', '1 2 3 4 5 6')], 'One region'),
                        ([('ID', 'a'), ('POS', 'BOX 1 2 3 4')], 'CIRCLE, RANGE or POLYGON'),
                        ([('ID', 'a'), ('POLYGON', '0 0 2 0 1 0.5 2 2 0 2')], 'convex'),
                        ([('ID', 'a'), ('POS', 'RANGE 5 1 0 1')], 'smaller first')):
        with pytest.raises(cutout.CutoutError) as e:
            cutout.request(pairs)
        assert says in str(e.value), pairs


def test_an_address_is_read_over_http_only_and_ours_from_the_bucket(monkeypatch):
    for bad in ('file:///etc/passwd', 'ftp://h/a.fits', 's3://b/k', ''):
        with pytest.raises(cutout.CutoutError):
            cutout.reader(bad)

    class Bucket:
        def get_object(self, Bucket, Key, Range):
            self.asked = (Bucket, Key, Range)
            return {'Body': io.BytesIO(b'0123456789')}
    monkeypatch.setenv('DATA_FILES', 's3://files/images/')
    s3 = Bucket()
    read, ours = cutout.reader('https://aiab.example/data/tbl/20261210T000000Z/a.fits', ('aiab.example',), s3=s3)
    assert ours and read(5, 14) == b'0123456789' and s3.asked == ('files', 'images/tbl/20261210T000000Z/a.fits', 'bytes=5-14')
    # The same path on another host is that host's file, not ours.
    assert cutout.reader('https://elsewhere.example/data/tbl/x/a.fits', ('aiab.example',), s3=s3)[1] is False


# ---------------------------------------------------------------- through the service

class _Files(http.server.BaseHTTPRequestHandler):
    """A file server that gives parts of a file, as an archive's does."""
    files: dict = {}
    asked: list = []

    def do_GET(self):
        data = self.files.get(self.path)
        if data is None:
            return self.send_error(404)
        m = re.fullmatch(r'bytes=(\d+)-(\d+)', self.headers.get('Range', ''))
        if m and self.path != '/whole.fits':
            a, b = int(m.group(1)), min(int(m.group(2)), len(data) - 1)
            if a >= len(data):
                return self.send_error(416)
            part = data[a:b + 1]
            self.send_response(206)
            self.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
        else:
            part = data
            self.send_response(200)
        type(self).asked.append((self.path, len(part)))
        self.send_header('Content-Length', str(len(part)))
        self.end_headers()
        self.wfile.write(part)

    def log_message(self, *args):
        pass


@pytest.fixture(scope='module')
def service(tmp_path_factory):
    duckdb = pytest.importorskip('duckdb')
    tmp = tmp_path_factory.mktemp('cutouts')
    data = _image()
    _Files.files = {'/a.fits': data, '/whole.fits': data}
    files = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Files)
    threading.Thread(target=files.serve_forever, daemon=True).start()
    there = f'http://127.0.0.1:{files.server_address[1]}'

    region = 'POLYGON ICRS 150.2128 19.85 150.2128 20.15 149.7872 20.15 149.7872 19.85'
    con = duckdb.connect()
    con.execute("""CREATE TABLE imgs(obs_publisher_did VARCHAR, obs_collection VARCHAR, obs_id VARCHAR, dataproduct_type VARCHAR,
                   calib_level BIGINT, access_url VARCHAR, access_format VARCHAR, ra DOUBLE, dec DOUBLE, s_ra DOUBLE, s_dec DOUBLE,
                   s_fov DOUBLE, s_region VARCHAR, hdu BIGINT)""")
    for did, url, hdu in (('ivo://t/a#0', there + '/a.fits', 0), ('ivo://t/a#1', there + '/a.fits', 1),
                          ('ivo://t/whole#0', there + '/whole.fits', 0), ('ivo://t/gone#0', there + '/gone.fits', 0)):
        con.execute("INSERT INTO imgs VALUES (?, 'T', ?, 'image', 2, ?, 'image/fits', 150, 20, 150, 20, 0.52, ?, ?)", [did, did, url, region, hdu])
    con.execute(f"COPY imgs TO '{tmp}/imgs.parquet' (FORMAT parquet)")
    con.close()
    db = tmp / 'catalog.duckdb'
    subprocess.run([sys.executable, str(REPO / 'tools' / 'make_duckdb_catalog.py'), '--db', str(db), '--table', f'imgs={tmp}/imgs.parquet'],
                   check=True, capture_output=True)

    port = _free_port()
    (tmp / 'work' / 'TAP').mkdir(parents=True)
    conf = tmp / 'TAP.conf'
    conf.write_text(f"""
[WEB]
    TAP_WORKDIR={tmp}/work
    TAP_WORKURL=/workspace
    HTTP_URL=http://127.0.0.1
    HTTP_PORT={port}
    CGI_PGM=TAP
    CLIENT_LIMIT=4
    VOLUME_LIMIT=1MB
    CLIENT_HEADER=X-Client
    SHARED_CLIENTS=portal
[DBMS]
    DBMS=duckdb
    DB={db}
    ALLOWED_DIRECTORIES={tmp}/
[SPTIND]
    MODE=HPX
    LEVEL=14
    XCOL=aiab_x
    YCOL=aiab_y
    ZCOL=aiab_z
    COLNAME=hpx14
    ENCODING=BASE10
""")
    env = os.environ.copy()
    env['FETCH_PRIVATE_FOR_TESTS'] = '1'               # the archive of these tests is a server on this machine
    env['PYTHONPATH'] = os.pathsep.join([str(TESTS_DIR.parent), str(STUBS)] + ([env['PYTHONPATH']] if env.get('PYTHONPATH') else []))
    log = open(tmp / 'server.log', 'w')
    proc = subprocess.Popen([sys.executable, '-m', 'TAP.forkserver', '--conf', str(conf), '--port', str(port)], env=env, cwd=str(tmp),
                            stderr=log)
    base = f'http://127.0.0.1:{port}'
    for _ in range(100):
        try:
            requests.get(base + '/nothing', timeout=1)
            break
        except requests.ConnectionError:
            assert proc.poll() is None, 'fork server exited during start-up'
            time.sleep(0.1)
    yield base, data, tmp / 'server.log'
    proc.terminate()
    proc.wait(timeout=10)
    files.shutdown()


def test_a_cutout_through_the_service(service):
    base, data, log = service
    _Files.asked.clear()
    r = requests.get(base + '/soda/sync', params={'ID': 'ivo://t/a#1', 'CIRCLE': '150.05 20.03 0.02'}, timeout=30)
    assert r.status_code == 200 and r.headers['Content-Type'] == 'application/fits'
    assert r.headers['Content-Disposition'] == 'attachment; filename="a_cutout.fits"'
    part, whole = _open(r.content), _open(data)
    x0, y0 = [int(v) for v in re.search(r'pixels (\d+):\d+, (\d+):\d+', ''.join(str(c) for c in part[0].header['HISTORY'])).groups()]
    ny, nx = part[0].data.shape
    assert 40 < nx < 44 and part[0].data.tobytes() == whole[1].data[y0 - 1:y0 - 1 + ny, x0 - 1:x0 - 1 + nx].tobytes()
    assert sum(n for _, n in _Files.asked) < len(data) / 3                     # the archive was asked for a part of the file
    # As a form, and with POS.
    again = requests.post(base + '/soda/sync', data={'ID': 'ivo://t/a#1', 'POS': 'CIRCLE 150.05 20.03 0.02'}, timeout=30)
    assert again.content == r.content
    # It is in the record, with what was asked and what was read and sent.
    time.sleep(0.3)
    lines = [line for line in log.read_text().splitlines() if 'TAPQ' in line and '/soda/sync' in line]
    assert lines and f'"bytes":{len(r.content)}' in lines[0] and 'ivo://t/a#1' in lines[0] and '"read":' in lines[0]


def test_what_the_service_answers_when_there_is_no_cutout(service):
    base, data, _ = service

    def ask(**params):
        return requests.get(base + '/soda/sync', params=params, timeout=30, allow_redirects=False)
    assert ask(ID='ivo://t/a#0', CIRCLE='10 10 1').status_code == 204                       # elsewhere on the sky
    r = ask(ID='ivo://t/nothing', CIRCLE='150 20 0.01')
    assert r.status_code == 404 and 'value="ERROR"' in r.text and 'has that ID' in r.text
    r = ask(ID='ivo://t/a#0', CIRCLE='150 20')
    assert r.status_code == 400 and 'longitude, latitude and radius' in r.text
    assert ask(CIRCLE='150 20 1').status_code == 400
    r = ask(ID='ivo://t/a#0')                                                               # the whole image:  where it is
    assert r.status_code == 303 and r.headers['Location'].endswith('/a.fits')
    r = ask(ID='ivo://t/gone#0', CIRCLE='150 20 0.01')                                      # the archive has no such file
    assert r.status_code == 502 and 'did not give the file' in r.text
    r = ask(ID='ivo://t/whole#0', CIRCLE='150 20 0.01')                                     # an archive that gives no parts of a file
    assert r.status_code == 502 and 'does not give parts' in r.text
    assert requests.delete(base + '/soda/sync', timeout=30).status_code == 404


def test_cutouts_count_against_the_days_volume(service):
    base, data, _ = service
    who = {'X-Client': 'greedy'}
    sent = 0
    for _ in range(12):
        r = requests.get(base + '/soda/sync', params={'ID': 'ivo://t/a#0', 'POS': 'RANGE 140 160 10 30'}, headers=who, timeout=30)
        if r.status_code != 200:
            break
        sent += len(r.content)
    # What the service read to make each cutout counts as well as what it sent, so the megabyte is spent sooner.
    assert r.status_code == 429 and 'at most 1 MB in a day' in r.text and 0 < sent < 1_000_000
    assert requests.get(base + '/soda/sync', params={'ID': 'ivo://t/a#0', 'CIRCLE': '150 20 0.01'}, timeout=30).status_code == 200   # another client


def test_capabilities_name_the_cutout_endpoint(service):
    base, _, _ = service
    text = requests.get(base + '/soda/capabilities', timeout=30).text
    assert 'standardID="ivo://ivoa.net/std/SODA#sync-1.0"' in text and '/soda/sync</accessURL>' in text
    assert 'available>true' in requests.get(base + '/soda/availability', timeout=30).text


# ---------------------------------------------------------------- what is read from elsewhere (security review, 11 December 2026)

@pytest.mark.parametrize('address', ['http://127.0.0.1:8081/TAP/sync?QUERY=x', 'http://169.254.170.2/v2/metadata', 'http://10.0.0.5/a.fits',
                                     'http://[::1]/a.fits', 'http://localhost/a.fits', 'https://user:pw@irsa.ipac.caltech.edu/a.fits'])
def test_an_inside_address_is_never_read(address, monkeypatch):
    monkeypatch.delenv('FETCH_PRIVATE_FOR_TESTS', raising=False)
    read, ours = cutout.reader(address)
    with pytest.raises(cutout.CutoutError):
        read(0, 99)


@pytest.mark.parametrize('address', ['https://a.example/x.fits\r\nSet-Cookie: a=b', 'https://a.example/x y.fits', 'https://a.example/x\\y'])
def test_an_address_with_white_space_or_control_characters_is_refused(address):
    with pytest.raises(cutout.CutoutError):
        cutout.reader(address)


class _Archive(http.server.BaseHTTPRequestHandler):
    """An archive that misbehaves as told:  mode is 'redirect' (to an inside address), 'whole' (200 for a range),
    'other' (a part that is not the one asked for), or 'slow' (a byte at a time)."""
    mode = ''
    seen: list = []

    def do_GET(self):
        type(self).seen.append((self.path, self.headers.get('Range')))
        if self.path == '/inside':
            body = b'{"secret": "of the inside"}' * 10
            self.send_response(206)
            self.send_header('Content-Range', f'bytes 0-{len(body) - 1}/{len(body)}')
        elif self.mode == 'redirect':
            self.send_response(302)
            self.send_header('Location', 'http://127.0.0.1:%d/inside' % self.server.server_address[1])
            body = b''
        elif self.mode == 'whole':
            body = b'x' * 500
            self.send_response(200)
        elif self.mode == 'other':
            body = b'y' * 100
            self.send_response(206)
            self.send_header('Content-Range', 'bytes 0-99/500')
        else:
            self.send_response(206)
            self.send_header('Content-Range', 'bytes 100-199/500')
            self.send_header('Content-Length', '100')
            self.end_headers()
            for _ in range(100):
                self.wfile.write(b'z')
                self.wfile.flush()
                time.sleep(0.2)
            return
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def archive(monkeypatch):
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Archive)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _Archive.seen = []
    yield f'http://localhost:{server.server_address[1]}'
    server.shutdown()


def test_a_redirect_to_an_inside_address_is_not_followed(archive, monkeypatch):
    # The archive itself is let in (as a public one would be), and what it redirects to is checked again.
    from TAP import tapupload
    real = tapupload._public_addresses
    monkeypatch.setattr(tapupload, '_public_addresses', lambda host, port: ['127.0.0.1'] if host == 'localhost' else real(host, port))
    monkeypatch.delenv('FETCH_PRIVATE_FOR_TESTS', raising=False)
    _Archive.mode = 'redirect'
    read, _ = cutout.reader(archive + '/image.fits')
    with pytest.raises(cutout.CutoutError) as e:
        read(100, 199)
    assert 'not a public one' in str(e.value) and not any(path == '/inside' for path, _ in _Archive.seen)


@pytest.mark.parametrize('mode', ['whole', 'other'])
def test_only_the_part_asked_for_is_taken(mode, archive, monkeypatch):
    monkeypatch.setenv('FETCH_PRIVATE_FOR_TESTS', '1')
    _Archive.mode = mode
    read, _ = cutout.reader(archive + '/image.fits')
    with pytest.raises(cutout.CutoutError):
        read(0 if mode == 'whole' else 100, 199)


def test_a_slow_archive_is_given_up_on_at_the_deadline(archive, monkeypatch):
    monkeypatch.setenv('FETCH_PRIVATE_FOR_TESTS', '1')
    _Archive.mode = 'slow'
    read, _ = cutout.reader(archive + '/image.fits', deadline=time.monotonic() + 1.0)
    began = time.monotonic()
    with pytest.raises(cutout.CutoutError) as e:
        read(100, 199)
    assert e.value.status == 504 and time.monotonic() - began < 5


@pytest.mark.parametrize('card', ['NAXIS1  =                -5760', 'PCOUNT  =                -2880', 'GCOUNT  =                   -1'])
def test_a_size_below_zero_is_no_fits_file(card):
    from astropy.io import fits
    h = fits.Header.fromstring('SIMPLE  =                    T' + ' ' * 50 + 'BITPIX  =                    8' + ' ' * 50
                               + 'NAXIS   =                    1' + ' ' * 50 + 'NAXIS1  =                 2880' + ' ' * 50)
    h[card.split('=')[0].strip()] = int(card.split('=')[1])
    with pytest.raises(ValueError):
        cutout._data_bytes(h)


def test_the_deployment_never_sets_the_tests_switch():
    root = Path(__file__).resolve().parent.parent
    for path in list((root / 'deploy').rglob('*')) + list((root / 'tools').rglob('*')):
        if path.is_file() and path.suffix in ('.yaml', '.yml', '.sh', '.py', '.template', '.json', ''):
            assert 'FETCH_PRIVATE_FOR_TESTS' not in path.read_text(errors='replace'), path


def test_a_file_compressed_whole_is_refused_with_the_reason():
    for address in ('https://irsa.example/obs1/acis_img.fits.gz', 'https://irsa.example/a.fits.fz'):
        with pytest.raises(cutout.CutoutError, match='compressed') as e:
            cutout.reader(address)
        assert e.value.status == 400
    assert cutout.packed('https://x.example/a.fits', 'application/gzip') and not cutout.packed('https://x.example/a.fits', 'image/fits')


def test_the_size_limits_are_written_as_a_number_or_like_256MB(monkeypatch):
    from TAP import preview
    for text, n in (('', 256 * 1024 ** 2), ('1000', 1000), ('512MB', cutout._size('512MB', 1)), ('junk', 256 * 1024 ** 2), ('0', 256 * 1024 ** 2)):
        monkeypatch.setenv('CUTOUT_BYTES', text)
        assert cutout.most() == n, text
    assert cutout._size('512MB', 1) in (512 * 1000 ** 2, 512 * 1024 ** 2)
    monkeypatch.setenv('PREVIEW_BYTES', '1GB')
    assert preview.most() == cutout._size('1GB', 1) > 900_000_000


def test_few_cutouts_and_previews_are_made_at_once(tmp_path, monkeypatch):
    from TAP import forkserver

    class Request:
        rundir = str(tmp_path / 'clients')
    places = tmp_path / 'clients-images'
    places.mkdir()
    monkeypatch.setenv('IMAGE_LIMIT', '2')
    # One being made by a process that lives:  a child of this one.  (Not this process's parent, which, when the
    # tests are started in the background, may be the system's first process, which no user may signal.)
    import subprocess
    living = subprocess.Popen(['sleep', '60'])
    (places / str(living.pid)).write_text('')
    (places / '999999999').write_text('')                # and one left by a process that is gone
    first = Request()
    assert forkserver.Handler._admit_image(first) and not (places / '999999999').exists()
    # This process holds the second place;  a third asker (the same process number here) is over the limit of one more.
    monkeypatch.setenv('IMAGE_LIMIT', '1')
    assert not forkserver.Handler._admit_image(Request())
    monkeypatch.setenv('IMAGE_LIMIT', '0')
    assert forkserver.Handler._admit_image(Request())    # no limit
    living.kill()
    living.wait()
