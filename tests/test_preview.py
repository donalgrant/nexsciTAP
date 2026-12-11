"""Pictures of images (TAP/preview.py, /preview/image)."""
from __future__ import annotations

import io
import os
import struct
import time
import warnings
import zlib

import pytest
import requests
from test_cutout import _image, _open, _reader, service  # noqa: F401

from TAP import cutout, preview

np = pytest.importorskip('numpy')
fits = pytest.importorskip('astropy.io.fits')


def _decode(body):
    """(gray, alpha) of a PNG as this service writes them."""
    assert body.startswith(b'\x89PNG\r\n\x1a\n')
    at, chunks = 8, {}
    while at < len(body):
        n, kind = struct.unpack('>I4s', body[at:at + 8])
        data = body[at + 8:at + 8 + n]
        assert struct.unpack('>I', body[at + 8 + n:at + 12 + n])[0] == zlib.crc32(kind + data) & 0xffffffff
        chunks[kind] = chunks.get(kind, b'') + data
        at += 12 + n
    nx, ny, depth, color = struct.unpack('>IIBB', chunks[b'IHDR'][:10])
    assert (depth, color) == (8, 4) and b'IEND' in chunks
    rows = np.frombuffer(zlib.decompress(chunks[b'IDAT']), dtype=np.uint8).reshape(ny, 1 + 2 * nx)
    assert not rows[:, 0].any()
    return rows[:, 1::2], rows[:, 2::2]


def _file(data, header=None):
    hdu = fits.PrimaryHDU(data)
    for k, v in (header or {}).items():
        hdu.header[k] = v
    out = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        hdu.writeto(out)
    return out.getvalue()


def test_a_preview_is_the_image_in_blocks_the_right_way_up():
    data = np.zeros((90, 130), dtype='>f4')
    data[:30, :50] = 100.0                              # bright at the bottom left of the image (its first rows)
    data[80:, 120:] = np.nan                            # nothing at the top right
    seen = []
    body, about = preview.render(_reader(_file(data), seen), 0, size=64)
    gray, alpha = _decode(body)
    assert about['shape'] == (44, 30) and gray.shape == (30, 44)         # 3 by 3 blocks, the last column and row partial
    assert about['read'] == 90 * 130 * 4
    assert gray[-1, 0] == 255 and gray[0, 0] == 0                        # the first row of the image is the picture's last
    assert alpha[0, -1] == 0 and alpha[-1, 0] == 255 and alpha[0, 0] == 255      # no value:  transparent
    # A block that is half bright is in between;  one with a single pixel of value takes that value.
    mixed = np.zeros((4, 4), dtype='>f4')
    mixed[:2, :2] = [[np.nan, np.nan], [np.nan, 8.0]]
    mixed[2:, 2:] = 8.0
    g, a = _decode(preview.render(_reader(_file(mixed)), 0, size=2)[0])
    assert g.shape == (2, 2) and a.all() and g[1, 0] == 255 and g[0, 1] == 255 and g[0, 0] == 0


def test_a_large_image_is_read_in_pieces_and_whole_numbers_with_blanks_work(monkeypatch):
    monkeypatch.setattr(preview, 'PIECE', 4000)
    rng = np.random.default_rng(5)
    data = rng.normal(size=(301, 257)).astype('>f4')
    seen = []
    body, about = preview.render(_reader(_file(data), seen), 0, size=128)
    whole = preview.render(_reader(_file(data)), 0, size=128)[0] if monkeypatch.setattr(preview, 'PIECE', 1 << 30) is None else None
    assert body == whole and len([n for n in seen if n > 3000]) > 50     # many reads, the same picture as from one
    counts = np.full((40, 40), 7, dtype='>i2')
    counts[:10] = -32768
    counts[30:, :] = 900
    g, a = _decode(preview.render(_reader(_file(counts, {'BLANK': -32768})), 0, size=40)[0])
    assert not a[-10:].any() and a[:-10].all() and g[0, 0] == 255 and g[15, 0] == 0
    flat = _decode(preview.render(_reader(_file(np.full((8, 8), 3.0, dtype='>f8'))), 0)[0])
    assert (flat[0] == 128).all() and flat[1].all()
    # The extension of a file, by its number.
    both = _image()
    g, _ = _decode(preview.render(_reader(both), 1, size=100)[0])
    assert g.shape == (75, 100)


def test_what_cannot_be_pictured_is_refused(monkeypatch):
    cube = _file(np.zeros((3, 8, 8), dtype='>f4'))
    with pytest.raises(cutout.CutoutError, match='two-dimensional'):
        preview.render(_reader(cube), 0)
    data = _file(np.zeros((64, 64), dtype='>f4'))
    monkeypatch.setenv('PREVIEW_BYTES', '1000')
    with pytest.raises(cutout.CutoutError, match='at most') as e:
        preview.render(_reader(data), 0)
    assert e.value.status == 413
    monkeypatch.delenv('PREVIEW_BYTES')
    with pytest.raises(cutout.CutoutError, match='shorter') as e:
        preview.render(_reader(data[:-2880 * 4]), 0)
    assert e.value.status == 502
    assert preview.request([('id', 'x'), ('size', '64'), ('RESPONSEFORMAT', 'image/png')]) == ('x', 64)
    assert preview.request([('ID', 'x')]) == ('x', 512)
    for bad in ([], [('ID', 'a'), ('ID', 'b')], [('ID', 'a'), ('SIZE', '5000')], [('ID', 'a'), ('SIZE', 'big')],
                [('ID', 'a'), ('RESPONSEFORMAT', 'image/jpeg')]):
        with pytest.raises(cutout.CutoutError):
            preview.request(bad)


def test_a_preview_is_kept_and_an_old_or_broken_one_is_not_used(tmp_path):
    path = preview.kept_path(str(tmp_path), 'ivo://a', 'http://x/a.fits', 1, 512)
    assert path != preview.kept_path(str(tmp_path), 'ivo://a', 'http://x/b.fits', 1, 512)       # other files, other pictures
    assert path != preview.kept_path(str(tmp_path), 'ivo://a', 'http://x/a.fits', 1, 128)
    assert preview.kept(path) is None
    preview.keep(path, b'\x89PNG and the rest')
    assert preview.kept(path) == b'\x89PNG and the rest' and len(os.listdir(os.path.dirname(path))) == 1
    old = time.time() - 40 * 86400
    os.utime(path, (old, old))
    assert preview.kept(path) is None
    preview.keep(path, b'not a picture')
    assert preview.kept(path) is None
    preview.keep('/nowhere/at/all/x.png', b'\x89PNG')                                           # cannot be kept:  no error


def test_previews_through_the_service(service):  # noqa: F811
    base, data, log = service
    r = requests.get(base + '/preview/image', params={'ID': 'ivo://t/a#1', 'SIZE': '100'}, timeout=30)
    assert r.status_code == 200 and r.headers['Content-Type'] == 'image/png'
    gray, alpha = _decode(r.content)
    assert gray.shape == (75, 100) and alpha.all() and gray.std() > 10
    assert r.content == preview.render(_reader(data), 1, size=100)[0]
    again = requests.post(base + '/preview/image', data={'ID': 'ivo://t/a#1', 'SIZE': '100'}, timeout=30)
    assert again.content == r.content
    time.sleep(0.3)
    lines = [line for line in log.read_text().splitlines() if 'TAPQ' in line and '/preview/image' in line]
    assert len(lines) == 2 and '"read":' in lines[0] and '"read":' not in lines[1]              # the second was the kept one
    assert f'"bytes":{len(r.content)}' in lines[1]
    assert _decode(requests.get(base + '/preview/image', params={'ID': 'ivo://t/a#0'}, timeout=30).content)[0].shape == (300, 400)

    def ask(**params):
        return requests.get(base + '/preview/image', params=params, timeout=30)
    r = ask(ID='ivo://t/nothing')
    assert r.status_code == 404 and 'has that ID' in r.text
    assert ask(ID='ivo://t/a#0', SIZE='9').status_code == 400 and ask().status_code == 400
    r = ask(ID='ivo://t/gone#0')
    assert r.status_code == 502 and 'answered 404' in r.text
    assert requests.get(base + '/preview/other', timeout=30).status_code == 404


def test_the_links_of_an_image_name_its_pictures(service):  # noqa: F811
    votable = pytest.importorskip('astropy.io.votable')
    base, _, _ = service
    r = requests.get(base + '/datalink/links', params={'ID': 'ivo://t/a#1'}, timeout=30)
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        rows = votable.parse(io.BytesIO(r.content)).get_first_table().to_table()
    by = {row['semantics']: row for row in rows}
    assert set(by) == {'#this', '#preview', '#thumbnail', '#cutout'}
    assert by['#preview']['content_type'] == 'image/png' and by['#thumbnail']['access_url'].endswith('&SIZE=128')
    small = requests.get(by['#thumbnail']['access_url'], timeout=30)
    assert small.status_code == 200 and _decode(small.content)[0].shape == (75, 100)
