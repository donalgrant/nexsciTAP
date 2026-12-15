"""
One request taking more of the task than it should, as GitHub Copilot's second round of reviews found
(donalgrant/nexsciTAP#6 and #7), taken up on the night of 14 December 2026.  Each test failed on the code
before its fix.  (The sizes here are small enough that the old code fails a test and not the machine.)
"""
import io
import socket
import sys
import threading
import time
import tracemalloc
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from TAP import cutout, preview, tapupload  # noqa: E402

BLOCK = 2880


def _cards(*cards):
    text = ''.join(c.ljust(80) for c in cards + ('END',))
    return text.ljust(-(-len(text) // BLOCK) * BLOCK).encode()


def _image(nx, ny):
    """read(first, last) of an 8-bit image of nx by ny whose pixels are never held all at once."""
    head = _cards('SIMPLE  =                    T', 'BITPIX  =                    8', 'NAXIS   =                    2',
                  f'NAXIS1  = {nx:20d}', f'NAXIS2  = {ny:20d}')

    def read(first, last):
        out = b''
        if first < len(head):
            out = head[first:last + 1]
            first = len(head)
        if last >= first:
            n = min(last, len(head) + nx * ny - 1) - first + 1
            out += bytes([7]) * max(0, n)
        return out
    return read


def _peak(fn):
    tracemalloc.start()
    try:
        out = fn()
        return out, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


# ---- previews -------------------------------------------------------------------

def test_a_long_thin_image_is_pictured_without_being_padded_out():
    """The short side was padded to the block's size:  a 1 by 65,536 image became 65,536 by 1,024 numbers (0.5 GB)."""
    (png, said), peak = _peak(lambda: preview.render(_image(1, 65536), 0, 64))
    assert png.startswith(b'\x89PNG') and said['shape'] == (1, 64)
    assert peak < 40e6, f'{peak / 1e6:.0f} MB'


def test_a_long_thin_image_that_is_sampled_is_not_padded_out_either():
    """Each sampled row of one pixel was padded to a block's width, 2 million numbers, in eight readers at once."""
    (png, said), peak = _peak(lambda: preview.render(_image(1, 1 << 27), 0, 64))
    assert png.startswith(b'\x89PNG') and said.get('sampled') and said['shape'] == (1, 64)
    assert peak < 20e6, f'{peak / 1e6:.0f} MB'


def test_a_picture_is_the_same_as_it_was():
    """Blocks summed without padding give the means that padding gave, ragged edges included."""
    nx, ny, k = 10, 7, 4                       # 10 by 7 at SIZE 3:  blocks of 4, the last ones short
    data = (np.arange(nx * ny) % 251).astype('u1').reshape(ny, nx)
    head = _cards('SIMPLE  =                    T', 'BITPIX  =                    8', 'NAXIS   =                    2',
                  f'NAXIS1  = {nx:20d}', f'NAXIS2  = {ny:20d}')
    blob = head + data.tobytes()
    seen = {}
    real = preview.shades

    def shades(mean):
        seen['mean'] = mean.copy()
        return real(mean)
    preview.shades = shades
    try:
        preview.render(lambda a, b: blob[a:b + 1], 0, 32)       # 32 is the smallest size;  k is 1 here
        assert np.allclose(seen['mean'], data)
        import unittest.mock as mock
        with mock.patch.object(preview, 'SIZES', (1, 1024)), mock.patch.object(preview, 'MADE', (3, 1024)):
            preview.render(lambda a, b: blob[a:b + 1], 0, 3)
    finally:
        preview.shades = real
    want = np.array([[data[y:y + k, x:x + k].mean() for x in range(0, nx, k)] for y in range(0, ny, k)])
    assert np.allclose(seen['mean'], want)


# ---- cutouts --------------------------------------------------------------------

def test_headers_have_one_budget_for_the_whole_file():
    """The limit on a header was each header's own:  five hundred units of 2 MB each were read to reach the last."""
    unit = _cards('SIMPLE  =                    T', 'BITPIX  =                    8', 'NAXIS   =                    0',
                  *(['COMMENT ' + 'x' * 60] * 20000))            # 1.6 MB of header, no data
    read_bytes = [0]

    def read(first, last):
        at, out = first % len(unit), b''
        while len(out) < last - first + 1:
            out += unit[at:at + (last - first + 1 - len(out))]
            at = 0
        read_bytes[0] += len(out)
        return out
    with pytest.raises(cutout.CutoutError):
        cutout.find_hdu(read, 200)
    assert read_bytes[0] <= cutout.HEADERS_MOST + 4 * cutout.HEADER_MOST, f'{read_bytes[0] / 1e6:.0f} MB read'


@pytest.mark.parametrize('key', ['A_ORDER', 'B_ORDER', 'AP_ORDER', 'BP_ORDER'])
def test_a_header_cannot_ask_for_enormous_distortion_tables(key):
    """The order of a SIP polynomial went to the library unlooked at, and its tables grow as the order squared."""
    from astropy.io import fits
    h = fits.Header()
    for k, v in (('NAXIS', 2), ('NAXIS1', 10), ('NAXIS2', 10), ('CTYPE1', 'RA---TAN-SIP'), ('CTYPE2', 'DEC--TAN-SIP'),
                 ('CRPIX1', 5.0), ('CRPIX2', 5.0), ('CRVAL1', 10.0), ('CRVAL2', 20.0), ('CDELT1', -0.001), ('CDELT2', 0.001),
                 ('A_ORDER', 2), ('B_ORDER', 2)):
        h[k] = v
    cutout._sky(h)                               # an ordinary one is read
    h[key] = 3000
    began = time.monotonic()
    with pytest.raises(ValueError, match='order'):
        cutout._sky(h)
    assert time.monotonic() - began < 1


class _Dripper(threading.Thread):
    """A server that answers every connection a byte at a time, for ever:  first of the status line, or of a redirect's body."""

    def __init__(self, mode):
        super().__init__(daemon=True)
        self.mode, self.sock = mode, socket.socket()
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(8)
        self.port, self.stop = self.sock.getsockname()[1], False

    def run(self):
        while not self.stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    def serve(self, conn):
        try:
            conn.recv(65536)
            if self.mode == 'redirect-body':
                conn.sendall(b'HTTP/1.1 302 Found\r\nLocation: /elsewhere\r\nContent-Length: 1000000\r\n\r\n')
            elif self.mode == 'body':
                conn.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n')
            else:
                conn.sendall(b'HTTP/1.1 100 Continue\r\n\r\n')
            while not self.stop:
                conn.sendall(b'H' if self.mode == 'status' else b'x')
                time.sleep(0.1)
        except OSError:
            pass
        finally:
            conn.close()


def _finishes(fn, within):
    """What fn raised or returned, if it ended in time;  'still going' if it did not."""
    box = {}

    def run():
        try:
            box['out'] = fn()
        except Exception as e:
            box['out'] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(within)
    return box.get('out', 'still going')


@pytest.mark.parametrize('mode', ['status', 'redirect-body'])
def test_an_archive_that_dribbles_its_answer_is_given_up_on_at_the_deadline(mode, monkeypatch):
    """The deadline was looked at between reads of the data, and not while the answer's first lines or a redirect's body came."""
    monkeypatch.setenv('FETCH_PRIVATE_FOR_TESTS', '1')
    server = _Dripper(mode)
    server.start()
    try:
        read, _ = cutout.reader(f'http://127.0.0.1:{server.port}/image.fits', deadline=time.monotonic() + 1.5)
        out = _finishes(lambda: read(0, 99), 6)
        assert isinstance(out, cutout.CutoutError), out
    finally:
        server.stop = True
        server.sock.close()


# ---- uploads --------------------------------------------------------------------

class _Part:
    def __init__(self, data):
        self.file, self.asked = self, []
        self._data = data

    def read(self, n=-1):
        self.asked.append(n)
        return self._data if n < 0 else self._data[:n]


class _Form(dict):
    def keys(self):
        return list(dict.keys(self))


def _value(text):
    return type('V', (), {'value': text, 'file': None})()


def test_an_uploaded_file_is_not_read_past_the_most_allowed(tmp_path):
    """The file was read whole into memory, and only then measured."""
    part = _Part(b'x' * 10)
    form = _Form(UPLOAD=_value('t,param:tab'), tab=part)
    try:
        tapupload.save_uploads(form, str(tmp_path))
    except tapupload.UploadError:
        pass
    assert part.asked and all(0 < n <= tapupload.MAX_UPLOAD_BYTES + 1 for n in part.asked), part.asked


def test_a_request_uploads_a_few_tables_and_no_more(tmp_path):
    """Each table had its limit and their number had none."""
    names = [f't{i}' for i in range(tapupload.MAX_UPLOAD_TABLES + 1)]
    form = _Form(UPLOAD=_value(';'.join(f'{n},param:{n}' for n in names)), **{n: _Part(b'<VOTABLE/>') for n in names})
    with pytest.raises(tapupload.UploadError, match='tables'):
        tapupload.save_uploads(form, str(tmp_path))
    assert not list(tmp_path.iterdir()), 'nothing is kept of a request that is refused'


def _vot(tmp_path, table_attrs='', field='<FIELD name="a" datatype="int"/>', data='<TABLEDATA><TR><TD>1</TD></TR></TABLEDATA>'):
    p = tmp_path / 'u.vot'
    p.write_text(f'<?xml version="1.0"?><VOTABLE version="1.3" xmlns="http://www.ivoa.net/xml/VOTable/v1.3"><RESOURCE>'
                 f'<TABLE {table_attrs}>{field}<DATA>{data}</DATA></TABLE></RESOURCE></VOTABLE>')
    return str(p)


def test_a_table_cannot_declare_a_billion_rows(tmp_path):
    """The reader makes room for the rows a table says it has, before it has read one."""
    with pytest.raises(tapupload.UploadError, match='rows'):
        tapupload.check_votable(_vot(tmp_path, 'nrows="1000000000"'))
    tapupload.check_votable(_vot(tmp_path, 'nrows="1"'))


@pytest.mark.parametrize('field', ['<FIELD name="a" datatype="char" arraysize="1000000000"/>',
                                   '<FIELD name="a" datatype="double" arraysize="4096x4096"/>',
                                   '<FIELD name="a" datatype="unicodeChar" arraysize="400000"/>'])
def test_a_column_cannot_declare_an_enormous_width(tmp_path, field):
    with pytest.raises(tapupload.UploadError, match='wide'):
        tapupload.check_votable(_vot(tmp_path, field=field))


def test_rows_packed_as_binary_are_counted_too(tmp_path):
    """Binary rows have no TR elements to count, so millions passed the check and went to the reader."""
    import base64
    rows = tapupload.MAX_UPLOAD_ROWS + 10
    stream = base64.b64encode(b'\x01' * rows).decode()
    path = _vot(tmp_path, field='<FIELD name="a" datatype="unsignedByte"/>',
                data=f'<BINARY><STREAM encoding="base64">{stream}</STREAM></BINARY>')
    with pytest.raises(tapupload.UploadError, match='rows'):
        tapupload.check_votable(path)


@pytest.mark.parametrize('form', ['tabledata', 'binary', 'binary2'])
def test_ordinary_tables_are_still_read(tmp_path, form):
    from astropy.table import Table
    t = Table({'ra': np.linspace(0, 10, 500), 'dec': np.linspace(-5, 5, 500), 'name': [f'src{i}' for i in range(500)]})
    path = tmp_path / 'ok.vot'
    t.write(str(path), format='votable', tabledata_format=form)
    cols = tapupload.read_votable(str(path))
    assert len(cols['ra'][0]) == 500 and cols['name'][0][3] == 'src3'


def test_a_url_that_dribbles_is_given_up_on(monkeypatch):
    """Sixty seconds was the wait for each byte, not for the table."""
    server = _Dripper('body')
    server.start()
    real = tapupload._public_addresses
    monkeypatch.setattr(tapupload, '_public_addresses', lambda host, p: ['127.0.0.1'] if p == server.port else real(host, p))
    monkeypatch.setattr(tapupload, 'URL_TIMEOUT', 1.5)
    try:
        out = _finishes(lambda: tapupload.fetch_public_url(f'http://127.0.0.1:{server.port}/t.vot'), 6)
        assert isinstance(out, tapupload.UploadError), out
    finally:
        server.stop = True
        server.sock.close()
