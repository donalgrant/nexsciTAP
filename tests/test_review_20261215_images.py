"""
What a hostile archive, a hostile FITS file or a careless mapping could do to the image ingest
(tools/make_image_table.py), as an independent Claude review of 15 December 2026 found it:  an answer read
whole whatever was asked, a gzipped file opened without limit, a header asking the coordinate library for
tables by the square of a number, no end to a trickled answer or to one-byte answers, two IPv6 forms of an
inside address taken for public, a mapping that rewrites the columns the checks made, and text and numbers
passed on as they came.  Each test failed on the code before its fix, but for those marked "a guard".
"""
import gzip
import http.server
import math
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
fits = pytest.importorskip("astropy.io.fits")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import make_image_table as mit  # noqa: E402

QUIET = dict(workers=1, log=lambda *a, **k: None)


def header(nx=60, ny=50, **more):
    h = fits.Header()
    h["CTYPE1"], h["CTYPE2"] = "RA---TAN", "DEC--TAN"
    h["CRVAL1"], h["CRVAL2"] = 84.0, -5.0
    h["CRPIX1"], h["CRPIX2"] = (nx + 1) / 2, (ny + 1) / 2
    h["CDELT1"], h["CDELT2"] = -2.0 / 3600, 2.0 / 3600
    for k, v in more.items():
        h[k.replace("_", "-") if k.startswith("DATE") else k] = v
    return h


def image_bytes(nx=60, ny=50, extensions=0, **more):
    import io
    hdus = [fits.PrimaryHDU(np.zeros((ny, nx), "float32"), header(nx, ny, **more))]
    hdus += [fits.ImageHDU(np.zeros((ny, nx), "float32"), header(nx, ny)) for _ in range(extensions)]
    out = io.BytesIO()
    fits.HDUList(hdus).writeto(out)
    return out.getvalue()


# --- a stand-in archive on 127.0.0.1 ------------------------------------------------------------------

class _Archive(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def do_GET(self):
        s = self.server
        s.requests += 1
        rng = self.headers.get('Range') or 'bytes=0-'
        a, b = rng.split('=')[1].split('-')
        a, b = int(a), int(b) if b else None
        try:
            s.answer(self, a, b)
        except OSError:
            pass                                    # the reader went away, as it should

    def part(self, a, b, body=None, total=None):
        """An honest 206."""
        data = self.server.data if body is None else body
        piece = data[a:(b + 1 if b is not None else None)] if body is None else body
        self.send_response(206)
        self.send_header('Content-Range', f'bytes {a}-{a + len(piece) - 1}/{len(data) if total is None else total}')
        self.send_header('Content-Length', str(len(piece)))
        self.end_headers()
        self.wfile.write(piece)
        self.server.sent += len(piece)

    def log_message(self, *a):
        pass


@pytest.fixture
def archive(monkeypatch):
    """(server, address of a file on it).  server.answer(handler, a, b) says how it answers;  IMAGE_HOSTS_PRIVATE lets the tool reach it."""
    monkeypatch.setenv('IMAGE_HOSTS_PRIVATE', '1')
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Archive)
    server.daemon_threads = True
    server.requests = server.sent = 0
    server.data = image_bytes()
    server.answer = lambda h, a, b: h.part(a, b)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server, f'http://127.0.0.1:{server.server_port}/survey/a.fits'
    server.shutdown()
    server.server_close()


def one_file(url):
    source = mit.UrlSource([url])
    return source, source.files()[0]


# --- 1.  no more is read than was asked ---------------------------------------------------------------

def test_an_archive_read_by_ranges_still_gives_its_image(archive):
    """A guard:  the ordinary case goes on working."""
    server, url = archive
    rows, report = mit.describe(mit.UrlSource([url]), mit.settings_from('TEST'), **QUIET)
    assert report['ok'] and len(rows) == 1 and rows[0]['access_url'] == url
    assert rows[0]['access_estsize'] == round(len(server.data) / 1000)


@pytest.mark.parametrize('says_its_length', [True, False])
def test_an_answer_with_the_whole_of_a_large_file_is_refused_not_read(archive, says_its_length):
    server, url = archive
    big = 40 * 1024 * 1024

    def whole(h, a, b):
        h.send_response(200)
        if says_its_length:
            h.send_header('Content-Length', str(big))
        else:
            h.send_header('Connection', 'close')
            h.close_connection = True
        h.end_headers()
        for _ in range(big // 65536):
            h.wfile.write(b'SIMPLE  =' + b' ' * 65527)
            server.sent += 65536
    server.answer = whole
    source, f = one_file(url)
    with pytest.raises(mit.Problem, match='whole file'):
        source.read(f, 0, 8 * mit.BLOCK - 1)
    time.sleep(0.2)
    assert server.sent < 8 * 1024 * 1024, 'the tool stopped reading'


def test_a_small_file_answered_whole_is_still_read(archive):
    """An archive that does not send parts of files:  a small file from it is described all the same."""
    server, url = archive

    def whole(h, a, b):
        h.send_response(200)
        h.send_header('Content-Length', str(len(server.data)))
        h.end_headers()
        h.wfile.write(server.data)
    server.answer = whole
    rows, report = mit.describe(mit.UrlSource([url]), mit.settings_from('TEST'), **QUIET)
    assert report['ok'] and len(rows) == 1 and rows[0]['s_ra'] == pytest.approx(84.0, abs=1e-6)


def test_a_part_longer_than_asked_is_cut_to_what_was_asked(archive):
    server, url = archive
    server.answer = lambda h, a, b: h.part(a, b, body=b'x' * 5_000_000, total=5_000_000)
    source, f = one_file(url)
    assert len(source.read(f, 0, 99)) == 100


# --- 2.  a gzipped file is opened only so far ---------------------------------------------------------

def test_a_gzipped_file_that_opens_to_more_than_the_limit_is_refused(tmp_path, monkeypatch):
    plain = image_bytes(nx=800, ny=700)                                  # 2.2 MB, which packs to a few kilobytes
    (tmp_path / 'big.fits.gz').write_bytes(gzip.compress(plain))
    (tmp_path / 'small.fits.gz').write_bytes(gzip.compress(image_bytes()))
    monkeypatch.setattr(mit, 'GZIP_LIMIT', 1024 * 1024)
    rows, report = mit.describe(mit.LocalSource(str(tmp_path)), mit.settings_from('TEST'), **QUIET)
    c = {c['key']: c for c in report['checks']}['fits']
    assert [r['file'] for r in rows] == ['small.fits.gz'] and report['left_out'] == ['big.fits.gz']
    assert c['failed'] == 1 and 'opens to more than' in c['examples'][0] and 'uncompressed' in c['examples'][0]


def test_opening_a_gzipped_file_stops_at_the_limit():
    packed = gzip.compress(b'\0' * (64 * 1024 * 1024))
    with pytest.raises(mit.Problem, match='opens to more than'):
        mit._gunzip(packed, 1024 * 1024)
    assert mit._gunzip(gzip.compress(b'abc') + gzip.compress(b'def'), 100) == b'abcdef'      # two members, as gzip allows
    with pytest.raises(mit.Problem):
        mit._gunzip(gzip.compress(b'abc' * 1000)[:-12], 10_000)                              # cut short
    with pytest.raises(mit.Problem):
        mit._gunzip(b'this is not gzip at all', 10_000)


# --- 3.  a header cannot ask the coordinate library for enormous tables --------------------------------

@pytest.mark.parametrize('change', [
    {'WCSAXES': 3000}, {'WCSAXESA': 3000}, {'WCSAXES': 'many'}, {'CTYPE900': 'FREQ'}, {'PC1_900': 1.0}, {'PV900_1': 1.0}])
def test_a_header_that_names_hundreds_of_axes_is_refused_before_the_library_sees_it(change, monkeypatch):
    import astropy.wcs
    monkeypatch.setattr(astropy.wcs, 'WCS', lambda *a, **k: pytest.fail('the library was given the header'))
    h = fits.PrimaryHDU(np.zeros((50, 60), 'float32'), header()).header
    for k, v in change.items():
        h[k] = v
    with pytest.raises(mit.Problem, match='axes') as e:
        mit.geometry(h, (60, 50))
    assert e.value.check == 'wcs'


def test_an_image_with_thousands_of_empty_axes_is_refused(monkeypatch):
    import astropy.wcs
    monkeypatch.setattr(astropy.wcs, 'WCS', lambda *a, **k: pytest.fail('the library was given the header'))
    h = header()
    h.insert(0, ('NAXIS', 3000))
    h.insert(1, ('NAXIS1', 60))
    h.insert(2, ('NAXIS2', 50))
    with pytest.raises(mit.Problem, match='axes'):
        mit.geometry(h, (60, 50))


def test_a_radio_map_of_four_axes_is_still_described(tmp_path):
    """A guard:  the VLA maps of COSMOS have frequency and Stokes axes of one element each."""
    h = header()
    h['CTYPE3'], h['CRVAL3'], h['CRPIX3'], h['CDELT3'] = 'FREQ', 1.4e9, 1.0, 1e6
    h['CTYPE4'], h['CRVAL4'], h['CRPIX4'], h['CDELT4'] = 'STOKES', 1.0, 1.0, 1.0
    h['WCSAXES'] = 4
    fits.PrimaryHDU(np.zeros((1, 1, 50, 60), 'float32'), h).writeto(tmp_path / 'vla.fits')
    rows, report = mit.describe(mit.LocalSource(str(tmp_path)), mit.settings_from('TEST'), **QUIET)
    assert report['ok'] and (rows[0]['s_xel1'], rows[0]['s_xel2']) == (60, 50)


# --- 4.  an end to waiting, and to asking --------------------------------------------------------------

def test_a_trickled_answer_is_given_up_on_at_the_deadline(archive):
    server, url = archive

    def trickle(h, a, b):
        h.send_response(206)
        h.send_header('Content-Range', f'bytes {a}-{b}/1000000')
        h.send_header('Content-Length', str(b - a + 1))
        h.end_headers()
        for _ in range(60):                       # a byte every quarter second:  no single wait is long
            h.wfile.write(b'S')
            h.wfile.flush()
            time.sleep(0.25)
    server.answer = trickle
    began = time.monotonic()
    with pytest.raises(mit.Problem, match='too long'):
        mit.get_public(url, {'Range': 'bytes=0-999'}, most=1000, seconds=1.5)
    assert time.monotonic() - began < 6


def test_headers_that_never_come_are_given_up_on_at_the_deadline(monkeypatch):
    monkeypatch.setenv('IMAGE_HOSTS_PRIVATE', '1')
    quiet = socket.socket()
    quiet.bind(('127.0.0.1', 0))
    quiet.listen(1)                               # takes the connection and says nothing
    began = time.monotonic()
    try:
        with pytest.raises(mit.Problem, match='too long'):
            mit.get_public(f'http://127.0.0.1:{quiet.getsockname()[1]}/a.fits', {}, most=100, seconds=1.0)
    finally:
        quiet.close()
    assert time.monotonic() - began < 6


def test_a_part_shorter_than_asked_is_a_failure_not_a_reason_to_ask_again(archive):
    """Nine bytes, then a byte for each request:  the loop that gathers a header used to go on for two million requests."""
    server, url = archive

    def crumbs(h, a, b):
        if server.requests > 40:
            h.send_response(500)
            h.send_header('Content-Length', '0')
            return h.end_headers()
        h.part(a, b, body=server.data[a:a + (9 if a == 0 else 1)], total=len(server.data))
    server.answer = crumbs
    source, f = one_file(url)
    with pytest.raises(mit.Problem, match='fewer bytes'):
        mit.headers_of(source, f)
    assert server.requests <= 2


def test_the_last_part_of_a_file_may_be_short(archive):
    """A guard:  a range that runs past the end of the file is answered with what there is."""
    server, url = archive
    source, f = one_file(url)
    n = len(server.data)
    assert source.read(f, n - 100, n + 5000) == server.data[-100:]


def test_one_file_has_a_budget_of_requests_and_of_bytes(archive, monkeypatch):
    server, url = archive
    server.data = image_bytes(extensions=12)
    monkeypatch.setattr(mit, 'FILE_REQUESTS', 6)
    source, f = one_file(url)
    with pytest.raises(mit.Problem, match='requests'):
        mit.headers_of(source, f)
    assert server.requests <= 6
    monkeypatch.setattr(mit, 'FILE_REQUESTS', 1000)
    monkeypatch.setattr(mit, 'FILE_BYTES', 60_000)
    source, f = one_file(url)
    before = server.sent
    with pytest.raises(mit.Problem, match='more than 60,000 bytes'):
        mit.headers_of(source, f)
    assert server.sent - before <= 60_000 + 8 * mit.BLOCK


# --- 5.  IPv6 forms of an inside address ---------------------------------------------------------------

def _answers(monkeypatch, *addresses):
    def lookup(host, port, *a, **k):
        return [(socket.AF_INET6 if ':' in ip else socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, port or 0)) for ip in addresses]
    monkeypatch.setattr(socket, 'getaddrinfo', lookup)
    monkeypatch.setattr(mit, '_checked_hosts', {})
    monkeypatch.delenv('IMAGE_HOSTS_PRIVATE', raising=False)


@pytest.mark.parametrize('address', [
    '64:ff9b::a9fe:a9fe',            # NAT64 of 169.254.169.254
    '64:ff9b::a9fe:aa02',            # NAT64 of 169.254.170.2
    '::a9fe:a9fe',                   # "IPv4-compatible" 169.254.169.254
    '::7f00:1',                      # "IPv4-compatible" 127.0.0.1
    '2002:a9fe:a9fe::1',             # 6to4 of the same            (a guard:  refused before too)
    '2001:0:a9fe:a9fe::1',           # Teredo                      (a guard)
    '::ffff:169.254.170.2',          # IPv4-mapped                 (a guard)
])
def test_an_ipv6_form_of_an_inside_address_is_not_public(address, monkeypatch):
    _answers(monkeypatch, address)
    assert mit._public_addresses('archive.example', 80) == []
    assert not mit.public_host('http://archive.example/a.fits')
    _answers(monkeypatch, '8.8.8.8', address)                # nor beside a public one
    assert mit._public_addresses('archive.example', 80) == []


def test_public_addresses_are_still_public(monkeypatch):
    """A guard."""
    _answers(monkeypatch, '8.8.8.8', '2606:4700:4700::1111')
    assert mit._public_addresses('archive.example', 443) == ['8.8.8.8', '2606:4700:4700::1111']
    assert mit.public_host('https://archive.example/a.fits')


# --- 6.  a mapping names and fills;  it does not rewrite what was checked ---------------------------------

@pytest.mark.parametrize('column', ['access_url', 'file', 'hdu', 's_region', 'ra', 'dec', 's_ra', 's_dec', 's_fov', 'file_etag',
                                    'obs_publisher_did', 'access_estsize', 'access_format'])
def test_a_mapping_may_not_set_a_column_the_tool_works_out(column):
    with pytest.raises(SystemExit, match=column):
        mit.settings_from('TEST', mapping={'constants': {column: 'http://169.254.170.2/v2/credentials'}})


@pytest.mark.parametrize('mapping', [
    {'constants': {'facility_name': {'a': 1}}},
    {'constants': {'facility_name': ['Herschel']}},
    {'constants': {'em_min': float('nan')}},
    {'constants': {'em_min': float('inf')}},
    {'constants': {'facility_name': True}},
    {'constants': {'facility_name': 'x' * 5000}},
    {'constants': {'facility_name': 'Hers\x00chel\n'}},
    {'constants': ['facility_name']},
    {'bands': [{'match': 'a', 'em_min': {'x': 1}}]},
    {'bands': [{'match': 'a', 'em_min': float('inf')}]},
    {'bands': [{'match': 'a', 'access_url': 'http://10.0.0.1/'}]},
    {'bands': [{'match': ['a'], 'em_min': 1e-6}]},
    {'bands': ['PACS70']},
    {'bands': {'match': 'a'}},
    {'keywords': {'t_min': 'DATE-OBS'}},
    {'keywords': {'t_min': [7]}},
    {'keywords': {'access_url': ['URL']}},
    ['not', 'a', 'mapping'],
])
def test_a_mapping_of_the_wrong_shape_is_refused_with_the_reason(mapping):
    with pytest.raises(SystemExit) as e:
        mit.settings_from('TEST', mapping=mapping)
    assert 'mapping' in str(e.value).lower()


def test_the_mappings_in_use_still_load(tmp_path):
    """A guard:  the shape of the COSMOS mapping (bands that also name the telescope) and of the tests' own."""
    cosmos = {'bands': [
        {'match': '-fd-', 'em_min': 1.34e-7, 'em_max': 1.81e-7, 'facility_name': 'GALEX', 'instrument_name': 'GALEX', 'filter': 'FUV'},
        {'match': 'xmm/', 'em_min': 1.24e-10, 'em_max': 2.48e-9},
        {'match': 'vla_20cm', 'em_min': 0.20, 'em_max': 0.22},
        {'match': 'PACS70', 'em_min': 6e-5, 'em_max': 8.5e-5, 's_resolution': 5.6, 'em_res_power': 3, 'bunit': 'Jy/pixel'}]}
    assert len(mit.settings_from('COSMOS', mapping=cosmos)['bands']) == 4
    s = mit.settings_from('TEST', mapping={'keywords': {'t_min': ['MYDATE']}, 'bands': [],
                                           'constants': {'facility_name': 'Herschel', 'target_name': 'Orion', 'em_min': 6e-5, 'em_xel': 1,
                                                         'obs_id': 'run-7', 'o_ucd': 'phot.flux.density', 'pol_states': '/I/'}})
    assert s['constants']['facility_name'] == 'Herschel' and s['keywords']['t_min'][0] == 'MYDATE'
    assert mit.settings_from('TEST')['constants'] == {} and mit.settings_from('TEST', mapping={})['bands'] == []


# --- 7.  numbers and text are passed on only if they are sound ------------------------------------------

@pytest.mark.parametrize('more', [
    {'EXPTIME': 'inf'}, {'EXPTIME': 'nan'}, {'EXPTIME': -5.0}, {'EXPTIME': 1e30}, {'EXPTIME': '-inf'},
    {'DATE_OBS': '2011-04-18T05:01:09', 'EXPTIME': 'inf'},
    {'DATE_OBS': '0001-01-01T00:00:00'}, {'DATE_OBS': '9999-12-31T00:00:00'}, {'DATE_END': '0001-01-01T00:00:00'},
])
def test_a_time_or_an_exposure_that_cannot_be_is_left_empty_and_the_file_is_still_good(tmp_path, more):
    fits.PrimaryHDU(np.zeros((50, 60), 'float32'), header(**more)).writeto(tmp_path / 'a.fits')
    rows, report = mit.describe(mit.LocalSource(str(tmp_path)), mit.settings_from('TEST'), **QUIET)
    assert report['ok'] and len(rows) == 1
    r = rows[0]
    for k in ('t_min', 't_max', 't_exptime'):
        assert r[k] is None or (math.isfinite(r[k]) and 0 <= r[k] < 1e9), (k, r[k])
    assert r['t_exptime'] is None
    if 'T05' in str(more.get('DATE_OBS')):
        assert r['t_min'] == pytest.approx(55669.209, abs=1e-3) and r['t_max'] == r['t_min']
    else:
        assert r['t_min'] is None and r['t_max'] is None


def test_an_ordinary_time_and_exposure_are_kept(tmp_path):
    """A guard."""
    fits.PrimaryHDU(np.zeros((50, 60), 'float32'), header(MJD_OBS=59000.5, EXPTIME='120.0')).writeto(tmp_path / 'a.fits')
    rows, _ = mit.describe(mit.LocalSource(str(tmp_path)), mit.settings_from('TEST'), **QUIET)
    assert rows[0]['t_min'] == 59000.5 and rows[0]['t_exptime'] == 120.0 and rows[0]['t_max'] == pytest.approx(59000.5 + 120 / 86400)


def test_text_for_the_report_is_printable_and_of_a_fixed_length():
    class Source:
        def files(self):
            return [{'name': 'a\x07\x1b[31m‮b' + 'x' * 2000 + '.fits', 'size': 10, 'etag': ''},
                    {'name': 'b.fits', 'size': 10, 'etag': ''}]

        def read(self, f, a, b):
            raise mit.Problem('fits', 'bad\x00\r\n\x1b]0;title\x07 <b>' + 'y' * 5000) if f['name'] == 'b.fits' else OSError('z\n' * 3000)

    rows, report = mit.describe(Source(), mit.settings_from('TEST'), **QUIET)
    texts = [t for c in report['checks'] for t in c['examples']] + report['left_out']
    assert len(texts) == 4
    for t in texts:
        assert t.isprintable() and len(t) <= mit.REPORT_TEXT, repr(t[:80])
    assert any(t.startswith('b.fits: bad') for t in texts)


def test_a_status_line_from_an_archive_reaches_the_report_plain_and_short(archive):
    server, url = archive

    def rude(h, a, b):
        h.wfile.write(b'HTTP/1.1 404 ' + b'\x1b[2J<script>' + b'A' * 3000 + b'\r\nContent-Length: 0\r\n\r\n')
    server.answer = rude
    rows, report = mit.describe(mit.UrlSource([url]), mit.settings_from('TEST'), **QUIET)
    text = {c['key']: c for c in report['checks']}['fits']['examples'][0]
    assert not rows and text.isprintable() and len(text) <= mit.REPORT_TEXT and '404' in text
