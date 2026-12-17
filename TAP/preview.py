"""
A picture of an image:  a PNG a browser shows, for choosing among images
without fetching any.

    /preview/image?ID=<obs_publisher_did>[&SIZE=512]

SIZE is the longer side in pixels, 32 to 1024.  The picture is the whole
image, each of its pixels the mean of a block of the image's, north as
the image has it (the first row of the FITS image at the bottom), in
shades of gray between the image's 0.5th and 99.5th percentiles on a
curve that lifts the faint end.  Pixels with no value are transparent.

A preview is made when it is first asked for and kept in the work area,
so the second asking costs nothing.  Making one reads the image's pixels
once, in pieces, from where the table says the file is (the bucket, or
another archive).  An image over 64 MB is pictured from a sample of its
rows, so that a large mosaic takes seconds and not minutes.  Nothing is added
to the ingest and no table changes:  a collection already served has
previews at once.

The links of an image (TAP/datalink.py) name its preview and a smaller
thumbnail, so a client finds them as it finds the cutout.
"""
import hashlib
import os
import struct
import time
import warnings
import zlib

from TAP import cutout

SIZES = (32, 1024)
DEFAULT_SIZE = 512
MADE = (64, 128, 256, 512, 1024)    # the sizes made:  a SIZE between two of them gets the larger
ROW_MOST = 64 * 1024 * 1024         # bytes of one row of an image that is sampled by rows
THUMBNAIL_SIZE = 128
PIECE = 16 * 1024 * 1024            # bytes of the image read at a time
SAMPLE_OVER = 64 * 1024 * 1024     # a larger image is pictured from one row in each block
SAMPLE_READERS = 8
KEEP_DAYS = 30                      # a kept preview older than this is made again


def most():
    """The most bytes of an image read for one preview (PREVIEW_BYTES, a number or like 2GB;  default 2 GB)."""
    return cutout._size(os.environ.get('PREVIEW_BYTES', ''), 2 * 1024 ** 3)


def request(pairs):
    """(ID, size) from a request's parameters;  CutoutError(400) if it cannot be answered."""
    ids, size = [], DEFAULT_SIZE
    for name, value in pairs:
        name = name.upper()
        if name == 'ID':
            ids.append(value.strip())
        elif name == 'SIZE':
            try:
                size = int(value)
            except ValueError:
                size = -1
            if not SIZES[0] <= size <= SIZES[1]:
                raise cutout.CutoutError(f'SIZE is the longer side of the picture in pixels, {SIZES[0]} to {SIZES[1]}.')
            size = next(made for made in MADE if made >= size)      # a few sizes are made and kept, not every one
        elif name == 'RESPONSEFORMAT':
            if value.split(';')[0].strip().lower() not in ('', 'png', 'image/png'):
                raise cutout.CutoutError('A preview is a PNG picture (image/png).')
    if len(ids) != 1 or not ids[0]:
        raise cutout.CutoutError('Give one ID:  the obs_publisher_did of the image.')
    return ids[0], size


def png(gray, alpha):
    """A PNG file of 8-bit gray with transparency:  two arrays of the same shape, rows from the top."""
    import numpy as np
    ny, nx = gray.shape
    rows = np.empty((ny, 1 + 2 * nx), dtype=np.uint8)
    rows[:, 0] = 0                                  # each row unfiltered
    rows[:, 1::2] = gray
    rows[:, 2::2] = alpha

    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff)

    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', nx, ny, 8, 4, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows.tobytes(), 6)) + chunk(b'IEND', b''))


def shades(values):
    """(gray, alpha) for an array of values, NaN where there is none:  rows from the top."""
    import numpy as np
    have = np.isfinite(values)
    out = np.zeros(values.shape, dtype=np.float64)
    if have.any():
        lo, hi = np.percentile(values[have], (0.5, 99.5))
        if hi > lo:
            x = np.clip((values[have] - lo) / (hi - lo), 0.0, 1.0)
            out[have] = np.arcsinh(10.0 * x) / np.arcsinh(10.0)
        else:
            out[have] = 0.5                         # every pixel the same
    gray = np.round(out * 255).astype(np.uint8)
    return gray[::-1], np.where(have, 255, 0).astype(np.uint8)[::-1]


CUBE_PLANES = 9                     # planes of a cube whose median is its picture


def render(read, hdu, size=DEFAULT_SIZE):
    """
    The preview of header-data unit `hdu` of the file `read` reads, as
    (PNG bytes, {'read': bytes of the image read, 'shape': (nx, ny) of the picture}).
    """
    import numpy as np
    h, start = cutout.find_hdu(read, hdu)
    try:
        if h.get('ZIMAGE') or str(h.get('XTENSION', 'IMAGE')).strip() != 'IMAGE':
            raise cutout.CutoutError('This image is stored compressed, and no preview is made of it.')
        naxis, bitpix = int(h['NAXIS']), int(h['BITPIX'])
        dims = [int(h[f'NAXIS{i}']) for i in range(1, naxis + 1)]
        if naxis < 2 or any(d != 1 for d in dims[3:]) or bitpix not in (8, 16, 32, 64, -32, -64) or min(dims[:2]) < 1:
            raise cutout.CutoutError('A preview is made of a two-dimensional image or a cube, and this is neither.')
        blank = h.get('BLANK') if bitpix > 0 else None
    except (KeyError, ValueError, TypeError):
        raise cutout.CutoutError('The image file is not as its table describes it.', 502)
    nx, ny = dims[0], dims[1]
    step = abs(bitpix) // 8
    kind = np.dtype({8: 'u1', 16: '>i2', 32: '>i4', 64: '>i8', -32: '>f4', -64: '>f8'}[bitpix])
    depth = dims[2] if naxis >= 3 else 1
    if depth > 1:
        # A cube:  the median of a few planes spread over its spectrum, each pictured as an image is.  A
        # SPHEREx tile of 102 planes is then about 9 MB read, not 107.
        planes = sorted({int(round(i)) for i in np.linspace(0, depth - 1, min(depth, CUBE_PLANES))})
        means, info = [], {'read': 0}
        for p in planes:
            m, i = _mean(read, start + p * nx * ny * step, nx, ny, step, kind, bitpix, blank, size)
            means.append(m)
            info['read'] += i['read']
            info['shape'] = i['shape']
            if i.get('sampled'):
                info['sampled'] = True
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')                 # (a place empty in every plane:  all-NaN)
            mean = np.nanmedian(np.stack(means), axis=0)
        info['planes'] = len(planes)
        return png(*shades(mean)), info
    mean, info = _mean(read, start, nx, ny, step, kind, bitpix, blank, size)
    return png(*shades(mean)), info


def _mean(read, start, nx, ny, step, kind, bitpix, blank, size):
    """The image's pixels averaged in blocks to the picture's size:  (array, {'read', 'shape'[, 'sampled']})."""
    import numpy as np

    k = max(1, -(-max(nx, ny) // size))             # image pixels to a side of one of the picture's
    px, py = -(-nx // k), -(-ny // k)
    total = np.zeros((py, px), dtype=np.float64)
    count = np.zeros((py, px), dtype=np.int64)
    # The limit is on what is read:  the whole image, or for a large one a row of each block (py rows).
    sampled = nx * ny * step > SAMPLE_OVER and k > 1
    reads = py * nx * step if sampled else nx * ny * step
    if reads > most() or (sampled and nx * step > ROW_MOST):
        raise cutout.CutoutError(f'A preview of this image would read {reads / 1e6:,.0f} MB of it, and at most '
                                 f'{most() / 1e6:,.0f} MB is read for one.', 413)
    if nx * ny * step > SAMPLE_OVER and k > 1:
        return _sampled(read, start, nx, ny, step, kind, bitpix, blank, k, px, py)
    rows_at_once = max(k, (PIECE // (nx * step)) // k * k)
    got_bytes = 0
    for y in range(0, ny, rows_at_once):
        rows = min(rows_at_once, ny - y)
        first = start + y * nx * step
        got = read(first, first + rows * nx * step - 1)
        if len(got) != rows * nx * step:
            raise cutout.CutoutError('The image file is shorter than its header says.', 502)
        got_bytes += len(got)
        part = np.frombuffer(got, dtype=kind).reshape(rows, nx)
        good = np.isfinite(part) if bitpix < 0 else (part != blank if blank is not None else np.ones(part.shape, dtype=bool))
        values = np.where(good, part, 0).astype(np.float64)
        # Blocks of k by k are summed where they stand, the short ones at the edges as they are.  (They used
        # to be padded out to whole blocks first, which for a long thin image made an array thousands of
        # times the image's size:  1 by 1,048,576 pixels became 128 GB.  Found by a reviewer that was not
        # Claude, 14 December 2026.)
        ys, xs = np.arange(0, rows, k), np.arange(0, nx, k)
        by = len(ys)
        at = y // k
        total[at:at + by] += np.add.reduceat(np.add.reduceat(values, ys, axis=0), xs, axis=1)
        count[at:at + by] += np.add.reduceat(np.add.reduceat(good.astype(np.int64), ys, axis=0), xs, axis=1)
    with np.errstate(invalid='ignore', divide='ignore'):
        mean = np.where(count > 0, total / count, np.nan)
    return mean, {'read': got_bytes, 'shape': (px, py)}


def _sampled(read, start, nx, ny, step, kind, bitpix, blank, k, px, py):
    """
    The preview of a large image from a part of it:  of each block of k
    rows the middle one is read, several at a time, and averaged along
    its length.  A 400 MB mosaic then costs some 20 MB to read, where
    reading all of it from another archive took two minutes (seen 11
    December 2026).  The picture is a little noisier than the mean of
    every pixel would be.
    """
    import concurrent.futures as cf

    import numpy as np

    def one(b):
        y = min(ny - 1, b * k + k // 2)
        first = start + y * nx * step
        got = read(first, first + nx * step - 1)
        if len(got) != nx * step:
            raise cutout.CutoutError('The image file is shorter than its header says.', 502)
        row = np.frombuffer(got, dtype=kind)
        good = np.isfinite(row) if bitpix < 0 else (row != blank if blank is not None else np.ones(nx, dtype=bool))
        values = np.where(good, row, 0).astype(np.float64)
        xs = np.arange(0, nx, k)                    # (summed where they stand, not padded out:  see render)
        return np.add.reduceat(values, xs), np.add.reduceat(good.astype(np.int64), xs)

    total = np.zeros((py, px), dtype=np.float64)
    count = np.zeros((py, px), dtype=np.int64)
    with cf.ThreadPoolExecutor(SAMPLE_READERS) as pool:
        for b, (t, c) in enumerate(pool.map(one, range(py))):
            total[b], count[b] = t, c
    with np.errstate(invalid='ignore', divide='ignore'):
        mean = np.where(count > 0, total / count, np.nan)
    return mean, {'read': py * nx * step, 'shape': (px, py), 'sampled': True}


# ------------------------------------------------------------------------------- kept previews

def kept_path(workdir, ident, address, hdu, size):
    """Where the preview of this image at this size is kept.  The file's address is part of the name:  a table ingested again
    with other files gets new previews."""
    name = hashlib.sha256('\n'.join((ident, address or '', str(hdu), str(size))).encode('utf-8', 'replace')).hexdigest()
    return os.path.join(workdir, 'TAP', '.previews', name[:2], name + '.png')


def kept(path):
    """The kept preview, or None if there is none or it is old."""
    try:
        if time.time() - os.path.getmtime(path) > KEEP_DAYS * 86400:
            return None
        with open(path, 'rb') as f:
            body = f.read()
        return body if body.startswith(b'\x89PNG') else None
    except OSError:
        return None


def keep(path, body):
    """Keep a preview, whole or not at all.  A preview that cannot be kept is only made again next time."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        other = f'{path}.{os.uname().nodename}.{os.getpid()}'       # tasks share the work area, and their process numbers
        with open(other, 'wb') as f:
            f.write(body)
        os.replace(other, path)
    except OSError:
        pass


def file_name(address, hdu, size):
    """
    The picture's file name, for a client that saves it (Firefly's "Prepare Download" names it by
    this, and without one took the address's last part, "image", with no extension;  13 December
    2026):  the image file's name, its HDU if not the first, and what the picture is.
    """
    import re
    name = re.sub(r'[^A-Za-z0-9._-]', '_', (address or '').rsplit('/', 1)[-1])[:80]
    name = re.sub(r'\.(fits|fit|fts)(\.(gz|fz))?$', '', name, flags=re.I) or 'image'
    if hdu:
        name += f'_hdu{int(hdu)}'
    kind = 'thumbnail' if size == THUMBNAIL_SIZE else 'preview' if size == DEFAULT_SIZE else f'preview{int(size)}'
    return f'{name}_{kind}.png'


def address(base, ident, size=None):
    from urllib.parse import quote
    return f'{base}/preview/image?ID={quote(ident, safe="")}' + (f'&SIZE={size}' if size else '')
