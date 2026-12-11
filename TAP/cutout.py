# This code is released with a BSD 3-clause license. License information is at
#   https://github.com/Caltech-IPAC/nexsciTAP/blob/master/LICENSE

"""
Cutouts:  a piece of an image, cut by a region of the sky (IVOA SODA 1.0, sync).

    /soda/sync?ID=<obs_publisher_did>&CIRCLE=85.4 -2.3 0.05

ID names one row of ivoa.obscore, an image in a FITS file.  The answer is
a FITS file of the smallest rectangle of its pixels that holds the region,
with the header of the original, its reference pixel moved.  The pixels are
the original's bytes, not resampled and not rescaled.

Only what is needed is read.  The headers are read by byte range up to the
image's header-data unit, the region's bounding box in pixels is worked out
from the header's sky coordinates, and the rows of the image that the box
spans are read in one range;  the columns are then cut from them here.  A
file is read from this service's bucket if it is one of ours (its address
is under /data/), and otherwise from where the table says it is, over HTTP.

Not for a tile-compressed or gzipped image, which cannot be read in part.
"""

import math
import os
import re
import urllib.error
import urllib.request
import warnings
from urllib.parse import unquote, urlsplit

from TAP import datafiles, footprint

STANDARD_ID = 'ivo://ivoa.net/std/SODA#sync-1.0'
BLOCK = 2880
HEADER_MOST = 2 * 1024 * 1024
HDU_MOST = 500
TIMEOUT = 30                        # seconds for one read from another server


def most():
    """Bytes of an image that one cutout may read (the rows its box spans)."""
    try:
        return int(os.environ.get('CUTOUT_BYTES', '') or 256 * 1024 * 1024)
    except ValueError:
        return 256 * 1024 * 1024


class CutoutError(Exception):
    """A request that cannot be answered, with the HTTP status to say so."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class Nothing(Exception):
    """The region and the image have nothing in common (SODA:  204, no content)."""


# ---------------------------------------------------------------------------------------- the request

def _floats(text, name):
    try:
        values = [float(x) for x in text.split()]
    except ValueError:
        raise CutoutError(f'{name} takes numbers:  "{text}".')
    if not values or not all(math.isfinite(v) or name == 'POS' for v in values):
        raise CutoutError(f'{name} takes numbers:  "{text}".')
    return values


def _circle(values):
    if len(values) != 3:
        raise CutoutError('A circle is longitude, latitude and radius, in degrees.')
    lon, lat, radius = values
    if not (0 <= lon <= 360 and -90 <= lat <= 90):
        raise CutoutError('A circle is centered at a longitude of 0 to 360 and a latitude of -90 to 90.')
    if not 0 < radius <= footprint.MAX_RADIUS:
        raise CutoutError(f'The radius of a circle is more than 0 and at most {footprint.MAX_RADIUS:g} degrees.')
    return ('circle', (lon, lat, radius))


def request(pairs):
    """
    (ID, region) of a cutout request, from its parameters as (name, value).
    region is ('circle', (lon, lat, radius)), ('polygon', [lon1, lat1, ...]),
    ('range', (lon1, lon2, lat1, lat2)), or None for the whole image.
    """
    given = {}
    for name, value in pairs:
        if value is not None and value.strip() != '':
            given.setdefault(name.upper(), []).append(value.strip())

    ids = given.get('ID', [])
    if len(ids) != 1:
        raise CutoutError('A cutout is asked for with one ID, the obs_publisher_did of an image in ivoa.obscore.')
    if len(ids[0]) > 500:
        raise CutoutError('That is not an ID of this service.')

    regions = [(k, v) for k in ('CIRCLE', 'POLYGON', 'POS') for v in given.get(k, [])]
    if len(regions) > 1:
        raise CutoutError('One region for a cutout:  one of CIRCLE, POLYGON or POS, once.')
    if not regions:
        return ids[0], None

    kind, text = regions[0]
    if kind == 'POS':
        parts = text.split(None, 1)
        kind, text = (parts[0].upper(), parts[1] if len(parts) > 1 else '')
        if kind not in ('CIRCLE', 'POLYGON', 'RANGE'):
            raise CutoutError('POS is CIRCLE, RANGE or POLYGON, then its numbers.')
    try:
        if kind == 'CIRCLE':
            return ids[0], _circle(_floats(text, 'CIRCLE'))
        if kind == 'POLYGON':
            values = _floats(text, 'POLYGON')
            footprint.polygon_of(values)
            return ids[0], ('polygon', values)
        edges = (0.0, 360.0, -90.0, 90.0)
        values = _floats(text, 'POS')
        if len(values) != 4 or any(math.isnan(v) for v in values):
            raise CutoutError('A range is four numbers:  longitude from and to, latitude from and to.')
        values = [edge if math.isinf(v) else v for v, edge in zip(values, edges)]
        return ids[0], ('range', footprint.range_of(values))
    except footprint.FootprintError as e:
        raise CutoutError(str(e).replace(' for a search on s_region', '').replace(' on s_region', ''))


def meets(region, corners):
    """Has the region anything in common with a footprint of four corners?"""
    kind, numbers = region
    if kind == 'circle':
        return footprint.touches(corners, *numbers)
    if kind == 'polygon':
        return footprint.meets_polygon(corners, numbers)
    return footprint.meets_range(corners, *numbers)


def outline(region, steps=48):
    """Positions (lon, lat) round the edge of a region, close enough together to bound it in pixels."""
    kind, numbers = region
    points = []
    if kind == 'circle':
        lon, lat, radius = numbers
        c = footprint._vec(lon, lat)
        east = (-math.sin(math.radians(lon)), math.cos(math.radians(lon)), 0.0)
        north = footprint._cross(c, east)
        r = math.radians(radius)
        for i in range(2 * steps):
            a = math.pi * i / steps
            p = tuple(math.cos(r) * c[k] + math.sin(r) * (math.cos(a) * north[k] + math.sin(a) * east[k]) for k in range(3))
            points.append((math.degrees(math.atan2(p[1], p[0])) % 360, math.degrees(math.asin(max(-1.0, min(1.0, p[2]))))))
        points.append((lon, lat))
    elif kind == 'polygon':
        v = [footprint._vec(a, b) for a, b in zip(numbers[::2], numbers[1::2])]
        for i in range(len(v)):
            a, b = v[i], v[(i + 1) % len(v)]
            for j in range(steps):
                p = tuple(a[k] * (1 - j / steps) + b[k] * j / steps for k in range(3))
                size = math.sqrt(footprint._dot(p, p))
                points.append((math.degrees(math.atan2(p[1], p[0])) % 360, math.degrees(math.asin(p[2] / size))))
    else:
        l1, l2, b1, b2 = numbers
        for j in range(steps + 1):
            lon, lat = l1 + (l2 - l1) * j / steps, b1 + (b2 - b1) * j / steps
            points += [(lon, b1), (lon, b2), (l1, lat), (l2, lat)]
    return points


# ---------------------------------------------------------------------------------------- reading a file

def _opener():
    # HTTP and HTTPS and nothing else, redirects included.
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.HTTPHandler, urllib.request.HTTPSHandler, urllib.request.HTTPRedirectHandler,
                    urllib.request.HTTPDefaultErrorHandler, urllib.request.HTTPErrorProcessor):
        opener.add_handler(handler())
    return opener


def reader(access_url, own_hosts=(), s3=None):
    """
    read(first, last) -> bytes for the file at access_url, and whether it is one of ours.
    A file of this service (its address is /data/... on one of own_hosts) is
    read from the bucket;  any other from its address.
    """
    parts = urlsplit(access_url)
    if parts.scheme not in ('http', 'https') or not parts.netloc:
        raise CutoutError('The image has no address this service can read.', 404)

    if parts.path.startswith('/data/') and parts.hostname in own_hosts and datafiles.configured():
        try:
            _, key = datafiles.key_of(unquote(parts.path[len('/data/'):]))
        except ValueError:
            raise CutoutError('The image has no address this service can read.', 404)
        bucket, prefix = datafiles.configured()
        client = s3 or datafiles.client()

        def read(first, last):
            try:
                return client.get_object(Bucket=bucket, Key=prefix + key, Range=f'bytes={first}-{last}')['Body'].read()
            except Exception as e:
                code = getattr(e, 'response', {}).get('Error', {}).get('Code', '')
                if code == 'InvalidRange':
                    return b''
                raise CutoutError('The image file could not be read.', 502 if code not in ('NoSuchKey', '404') else 404)
        return read, True

    opener = _opener()

    def read(first, last):
        ask = urllib.request.Request(access_url, headers={'Range': f'bytes={first}-{last}', 'User-Agent': 'archive-in-a-box-cutout'})
        try:
            with opener.open(ask, timeout=TIMEOUT) as answer:
                if answer.status == 200 and first > 0:
                    raise CutoutError('The archive that holds this image does not give parts of a file, so no cutout can be made of it.', 502)
                want = last - first + 1
                got = answer.read(want + 1)
                return got[:want]
        except urllib.error.HTTPError as e:
            if e.code == 416:
                return b''
            raise CutoutError(f'The archive that holds this image answered {e.code}.', 502)
        except CutoutError:
            raise
        except Exception:
            raise CutoutError('The archive that holds this image did not answer.', 502)
    return read, False


def _header_at(read, offset):
    """(header, its length) for the header that starts at offset."""
    from astropy.io import fits
    buf = b''
    while len(buf) <= HEADER_MOST:
        part = read(offset + len(buf), offset + len(buf) + 8 * BLOCK - 1)
        if not part:
            break
        buf += part
        if offset == 0 and not buf.startswith(b'SIMPLE  ='):
            break
        for i in range(0, len(buf) - BLOCK + 1, BLOCK):
            if any(buf[i + j:i + j + 8] == b'END     ' for j in range(0, BLOCK, 80)):
                with warnings.catch_warnings():
                    warnings.simplefilter('ignore')
                    return fits.Header.fromstring(buf[:i + BLOCK].decode('ascii', 'replace')), i + BLOCK
    raise CutoutError('The image file is not as its table describes it (no FITS header where one should be).', 502)


def _data_bytes(h):
    naxis = int(h.get('NAXIS', 0))
    n = 0
    if naxis:
        n = 1
        for i in range(1, naxis + 1):
            n *= int(h[f'NAXIS{i}'])
    n = abs(int(h.get('BITPIX', 8))) // 8 * int(h.get('GCOUNT', 1)) * (int(h.get('PCOUNT', 0)) + n)
    return -(-n // BLOCK) * BLOCK


def find_hdu(read, hdu):
    """(header, where its data start) of header-data unit number hdu, counted from 0."""
    if not 0 <= hdu < HDU_MOST:
        raise CutoutError('The image file is not as its table describes it.', 502)
    offset = 0
    for i in range(hdu + 1):
        try:
            h, length = _header_at(read, offset)
            if i == hdu:
                return h, offset + length
            offset += length + _data_bytes(h)
        except (KeyError, ValueError, TypeError):
            raise CutoutError('The image file is not as its table describes it.', 502)


# ---------------------------------------------------------------------------------------- the cut

def _sky(h):
    """The header's sky coordinates as the ingest reads them (tools/make_image_table.py), and their frame."""
    from astropy.wcs import WCS
    from astropy.wcs.utils import wcs_to_celestial_frame
    h = h.copy()
    sip = [k for k in h if re.match(r'(A|B|AP|BP)_(\d+_\d+|ORDER|DMAX)$', k)]
    if sip and '-SIP' not in str(h.get('CTYPE1', '')):
        for k in sip:                   # distortion terms not meant for this image:  see the ingest
            del h[k]
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        w = WCS(h, naxis=2) if int(h.get('NAXIS', 2)) > 2 else WCS(h)
        w = w.celestial
        if w.naxis != 2 or not w.has_celestial:
            raise ValueError('no celestial axes')
        return w, wcs_to_celestial_frame(w)


def box(h, region):
    """
    (x0, x1, y0, y1), the pixels of the image (from 0, both ends included)
    that bound the region.  Raises Nothing if no pixel is in it.
    """
    import numpy as np
    from astropy.coordinates import SkyCoord
    nx, ny = int(h['NAXIS1']), int(h['NAXIS2'])
    try:
        w, frame = _sky(h)
        points = outline(region)
        there = SkyCoord([p[0] for p in points], [p[1] for p in points], unit='deg', frame='icrs').transform_to(frame)
        lon, lat = there.spherical.lon.deg, there.spherical.lat.deg
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            try:
                x, y = w.all_world2pix(lon, lat, 0, quiet=True)
            except Exception:
                x, y = w.wcs_world2pix(lon, lat, 0)
    except Exception:
        raise CutoutError('The sky coordinates in the image\'s header could not be used.', 502)
    ok = np.isfinite(x) & np.isfinite(y)
    if not ok.any():
        raise Nothing()
    x0, x1 = max(0, int(math.floor(float(x[ok].min()) + 0.5))), min(nx - 1, int(math.floor(float(x[ok].max()) + 0.5)))
    y0, y1 = max(0, int(math.floor(float(y[ok].min()) + 0.5))), min(ny - 1, int(math.floor(float(y[ok].max()) + 0.5)))
    if x0 > x1 or y0 > y1:
        raise Nothing()
    return x0, x1, y0, y1


_STRUCTURE = re.compile(r'(SIMPLE|XTENSION|BITPIX|NAXIS\d*|PCOUNT|GCOUNT|EXTEND|CHECKSUM|DATASUM|END)$')
_REFERENCE = re.compile(r'CRPIX([12])([A-Z]?)$')


def header_for(h, x0, x1, y0, y1, source):
    """The header of the cutout:  the original's, as a primary header, for these pixels."""
    from astropy.io import fits
    naxis = int(h['NAXIS'])
    out = fits.Header()
    out['SIMPLE'] = (True, 'a cutout:  see HISTORY')
    out['BITPIX'] = int(h['BITPIX'])
    out['NAXIS'] = naxis
    out['NAXIS1'] = x1 - x0 + 1
    out['NAXIS2'] = y1 - y0 + 1
    for i in range(3, naxis + 1):
        out[f'NAXIS{i}'] = 1
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        for card in h.cards:
            if _STRUCTURE.match(card.keyword):
                continue
            m = _REFERENCE.match(card.keyword)
            if m:
                out[card.keyword] = (float(card.value) - (x0 if m.group(1) == '1' else y0), card.comment)
            else:
                out.append(card, end=True)
        out['HISTORY'] = 'Cut by Archive in a Box from'
        for i in range(0, len(source), 60):
            out['HISTORY'] = '  ' + source[i:i + 60]
        out['HISTORY'] = f'  pixels {x0 + 1}:{x1 + 1}, {y0 + 1}:{y1 + 1} (first pixel 1).'
        return out.tostring(sep='', endcard=True, padding=True).encode('ascii', 'replace')


def cut(read, hdu, region, source=''):
    """
    The cutout as the bytes of a FITS file, and what was read to make it:
    (bytes, {'box': (x0, x1, y0, y1), 'read': bytes of the image read}).
    """
    import numpy as np
    h, start = find_hdu(read, hdu)
    try:
        if h.get('ZIMAGE') or str(h.get('XTENSION', 'IMAGE')).strip() != 'IMAGE':
            raise CutoutError('This image is stored compressed, and a cutout cannot be made of it.  Fetch the file by its access_url.')
        naxis, bitpix = int(h['NAXIS']), int(h['BITPIX'])
        dims = [int(h[f'NAXIS{i}']) for i in range(1, naxis + 1)]
        if naxis < 2 or any(d != 1 for d in dims[2:]) or bitpix not in (8, 16, 32, 64, -32, -64):
            raise CutoutError('A cutout is made of a two-dimensional image, and this is not one.')
    except (KeyError, ValueError, TypeError):
        raise CutoutError('The image file is not as its table describes it.', 502)
    nx, ny = dims[0], dims[1]
    x0, x1, y0, y1 = (0, nx - 1, 0, ny - 1) if region is None else box(h, region)

    step = abs(bitpix) // 8
    rows = y1 - y0 + 1
    want = rows * nx * step
    if want > most():
        raise CutoutError(f'This cutout spans {rows:,} rows of an image {nx:,} pixels wide, {want / 1e6:,.0f} MB to read, '
                          f'and this service reads at most {most() / 1e6:,.0f} MB for one.  Ask for a smaller region.', 413)
    first = start + y0 * nx * step
    got = read(first, first + want - 1)
    if len(got) != want:
        raise CutoutError('The image file is shorter than its header says.', 502)
    pixels = np.frombuffer(got, dtype=np.dtype(f'V{step}')).reshape(rows, nx)[:, x0:x1 + 1].tobytes()
    out = header_for(h, x0, x1, y0, y1, source) + pixels
    out += b'\0' * (-len(out) % BLOCK)
    return out, {'box': (x0, x1, y0, y1), 'read': want}


def capability(base):
    """This endpoint's entry in the capabilities document."""
    return ('  <!-- Cutouts of images (IVOA SODA 1.0), by the obs_publisher_did of ivoa.obscore -->\n'
            f'  <capability standardID="{STANDARD_ID}">\n'
            '    <interface xsi:type="vod:ParamHTTP" role="std" version="1.0">\n'
            f'      <accessURL use="base">{base}/soda/sync</accessURL>\n'
            '    </interface>\n'
            '  </capability>\n')
