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
import time
import warnings
from urllib.parse import unquote, urlsplit

from TAP import datafiles, footprint

STANDARD_ID = 'ivo://ivoa.net/std/SODA#sync-1.0'
BLOCK = 2880
HEADER_MOST = 2 * 1024 * 1024
HEADERS_MOST = 16 * 1024 * 1024     # bytes of headers read on the way to one header-data unit, all of them together
SIP_ORDER_MOST = 9                  # the highest order the SIP convention has
HDU_MOST = 500
TIMEOUT = 30                        # seconds for one read from another server


def most():
    """Bytes of an image that one cutout may read (the rows its box spans)."""
    return _size(os.environ.get('CUTOUT_BYTES', ''), 256 * 1024 * 1024)


def _size(text, otherwise):
    """A number of bytes, written as a number or like 256MB;  otherwise if it is neither or is nothing."""
    from TAP import volume
    text = (text or '').strip()
    try:
        n = int(text) if text.isdigit() else volume.parse_size(text)
    except (ValueError, TypeError):
        n = 0
    return n if n and n > 0 else otherwise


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

# A file at another archive is read with the guards an upload by URL has (TAP/tapupload.py), because
# the address comes from a table and the answers from a server that is not ours:
#   - http or https, no user:password@, no white space or control characters;
#   - the host is resolved once, every address must be publicly routable, and the connection is made
#     to that address, so neither a name that resolves inside nor a second DNS answer gets in;
#   - a redirect is followed by hand, its target checked the same way, at most REDIRECTS times;
#   - a part of a file is taken only from an answer that says it is that part (206 and Content-Range);
#   - every read of one request shares one deadline and one count of bytes.

REDIRECTS = 3
_BAD_IN_URL = re.compile(r'[\x00-\x20\x7f\\]')


def seconds():
    """Seconds one request may spend reading from elsewhere (FETCH_SECONDS;  default 300)."""
    try:
        return max(5.0, float(os.environ.get('FETCH_SECONDS', '') or 300))
    except ValueError:
        return 300.0


def _target(url):
    """(scheme, host, port, path and query, checked address) of an address this service may read, or CutoutError."""
    from TAP import tapupload
    if _BAD_IN_URL.search(url or ''):
        raise CutoutError('The image has no address this service can read.', 404)
    parts = urlsplit(url)
    scheme = (parts.scheme or '').lower()
    try:
        host, port = parts.hostname, parts.port or (443 if scheme == 'https' else 80)
    except ValueError:
        host = None
    if scheme not in ('http', 'https') or not host or parts.username is not None or parts.password is not None:
        raise CutoutError('The image has no address this service can read.', 404)
    try:
        if os.environ.get('FETCH_PRIVATE_FOR_TESTS') == '1':     # the tests' archive is on this machine;  never set in a deployment
            import socket
            address = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]   # the tests' archive listens on 127.0.0.1;  localhost may be ::1 first
        else:
            address = tapupload._public_addresses(host, port)[0]
    except OSError:
        raise CutoutError('The archive that holds this image did not answer.', 502)
    except tapupload.UploadError as e:
        if 'resolve' in str(e):
            raise CutoutError('The archive that holds this image did not answer.', 502)
        raise CutoutError('The image is at an address this service does not read from (not a public one).', 502)
    return scheme, host, port, (parts.path or '/') + ('?' + parts.query if parts.query else ''), address


class _Remote:
    """Parts of one file at another archive.  One connection for each thread that reads, kept between reads."""

    def __init__(self, url, deadline=None):
        import threading
        self.url = url
        self.deadline = deadline if deadline is not None else time.monotonic() + seconds()
        self.count = 0
        self._local = threading.local()

    def _left(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise CutoutError('The archive that holds this image was too slow to answer.', 504)
        return left

    def _connect(self, scheme, host, port, address):
        import http.client
        import socket
        import ssl
        wait = min(TIMEOUT, self._left())
        sock = socket.create_connection((address, port), timeout=wait)
        if scheme == 'https':
            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2      # Python's default since 3.10, said outright
            sock = context.wrap_socket(sock, server_hostname=host)
            conn = http.client.HTTPSConnection(host, port, timeout=wait)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=wait)
        conn.sock = sock
        return conn

    def _watched(self, sock):
        """
        While this is entered, the socket is shut at the request's deadline.  The socket's own timeout
        is for one wait, and an archive that sends a byte now and then never meets it:  while the
        answer's first lines were read, and a redirect's body, nothing looked at the deadline, and a
        request was held for as long as the archive cared to dribble (found by a reviewer that was
        not Claude, 14 December 2026).
        """
        import contextlib
        import socket
        import threading

        def shut():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        @contextlib.contextmanager
        def watch():
            timer = threading.Timer(max(0.0, self.deadline - time.monotonic()), shut)
            timer.daemon = True
            timer.start()
            try:
                yield
            finally:
                timer.cancel()
        return watch()

    def _drop(self):
        conn = getattr(self._local, 'conn', None)
        self._local.conn = self._local.key = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _ask(self, url, first, last):
        """The answer to a request for bytes first to last of url, on this thread's connection if it has one there."""
        scheme, host, port, path, address = _target(url)
        key = (scheme, host, port)
        for fresh in (False, True):
            if fresh or getattr(self._local, 'key', None) != key:
                self._drop()
                self._local.conn, self._local.key = self._connect(scheme, host, port, address), key
            try:
                self._local.conn.sock.settimeout(min(TIMEOUT, self._left()))
                with self._watched(self._local.conn.sock):
                    self._local.conn.request('GET', path, headers={'Range': f'bytes={first}-{last}', 'Accept': '*/*',
                                                                   'User-Agent': 'archive-in-a-box-cutout'})
                    return self._local.conn.getresponse()
            except CutoutError:
                raise
            except Exception:
                self._left()                        # past the deadline, that is what went wrong
                if fresh:                           # a kept connection the other end has closed is tried once more
                    raise
        raise CutoutError('The archive that holds this image did not answer.', 502)

    def __call__(self, first, last):
        from urllib.parse import urljoin
        if first < 0 or last < first:
            raise CutoutError('The image file is not as its table describes it.', 502)
        want = last - first + 1
        url = self.url
        try:
            for _ in range(REDIRECTS + 1):
                answer = self._ask(url, first, last)
                if answer.status in (301, 302, 303, 307, 308):
                    where = answer.getheader('Location')
                    self._drop()                    # (its body is not read:  the connection is not used again)
                    if not where:
                        raise CutoutError('The archive that holds this image did not answer.', 502)
                    url = urljoin(url, where)
                    continue
                if answer.status == 416:
                    self._drop()
                    return b''
                if answer.status != 206:
                    self._drop()
                    if answer.status == 200:
                        raise CutoutError('The archive that holds this image does not give parts of a file, '
                                          'so neither a cutout nor a preview can be made of it.', 502)
                    raise CutoutError('The archive that holds this image did not give the file.', 502)
                m = re.match(r'bytes (\d+)-(\d+)/', answer.getheader('Content-Range') or '')
                if not m or int(m.group(1)) != first or int(m.group(2)) > last:
                    self._drop()
                    raise CutoutError('The archive that holds this image did not give the part asked for.', 502)
                there = int(m.group(2)) - first + 1
                parts, got = [], 0
                while got < there:
                    self._left()                    # one deadline for the whole request, however the bytes dribble in
                    piece = answer.read1(min(1024 * 1024, there - got))
                    if not piece:
                        break
                    parts.append(piece)
                    got += len(piece)
                if got < there or answer.will_close:
                    self._drop()                    # short, or the other end is closing:  the connection is not reused
                self.count += got
                return b''.join(parts)[:want]
            raise CutoutError('The archive that holds this image redirects too many times.', 502)
        except CutoutError:
            raise
        except Exception:
            self._drop()
            self._left()
            raise CutoutError('The archive that holds this image did not answer.', 502)


def packed(access_url, access_format=''):
    """Is the file compressed whole (gzip and the like), by its name or its format?  Such a file cannot be read in part."""
    path = urlsplit(access_url or '').path.lower()
    return path.endswith(('.gz', '.fz', '.bz2', '.z', '.zip')) or (access_format or '').lower() in ('application/gzip', 'application/x-gzip')


def reader(access_url, own_hosts=(), s3=None, served=None, deadline=None):
    """
    read(first, last) -> bytes for the file at access_url, and whether it is one of ours.
    A file of this service (its address is /data/... on one of own_hosts) is
    read from the bucket, if served(table) says its table is served (None:
    not asked);  any other from its address, as _Remote reads.  read.count
    is the bytes read so far.
    """
    if _BAD_IN_URL.search(access_url or ''):
        raise CutoutError('The image has no address this service can read.', 404)
    parts = urlsplit(access_url)
    if parts.scheme not in ('http', 'https') or not parts.netloc:
        raise CutoutError('The image has no address this service can read.', 404)
    if packed(access_url):
        raise CutoutError('This image file is stored compressed, which cannot be read in part, so neither a cutout nor a '
                          'preview is made of it.  Fetch the file by its access_url.')

    if parts.path.startswith('/data/') and parts.hostname in own_hosts and datafiles.configured():
        try:
            table, key = datafiles.key_of(unquote(parts.path[len('/data/'):]))
        except ValueError:
            raise CutoutError('The image has no address this service can read.', 404)
        if served is not None and not served(table):
            raise CutoutError('The image has no address this service can read.', 404)
        bucket, prefix = datafiles.configured()
        client = s3 or datafiles.client()

        def read(first, last):
            if first < 0 or last < first:
                raise CutoutError('The image file is not as its table describes it.', 502)
            try:
                got = client.get_object(Bucket=bucket, Key=prefix + key, Range=f'bytes={first}-{last}')['Body'].read()
            except Exception as e:
                code = getattr(e, 'response', {}).get('Error', {}).get('Code', '')
                if code == 'InvalidRange':
                    return b''
                raise CutoutError('The image file could not be read.', 502 if code not in ('NoSuchKey', '404') else 404)
            read.count += len(got)
            return got
        read.count = 0
        return read, True

    return _Remote(access_url, deadline), False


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
    """Bytes of data after this header, in whole blocks.  A size below zero is no FITS file's (ValueError)."""
    naxis = int(h.get('NAXIS', 0))
    sizes = [int(h[f'NAXIS{i}']) for i in range(1, naxis + 1)]
    bitpix, gcount, pcount = int(h.get('BITPIX', 8)), int(h.get('GCOUNT', 1)), int(h.get('PCOUNT', 0))
    if not 0 <= naxis <= 999 or min(sizes + [gcount, pcount]) < 0:
        raise ValueError('a size below zero')
    n = 0
    if naxis:
        n = 1
        for size in sizes:
            n *= size
    n = abs(bitpix) // 8 * gcount * (pcount + n)
    return -(-n // BLOCK) * BLOCK


def find_hdu(read, hdu):
    """(header, where its data start) of header-data unit number hdu, counted from 0."""
    if not 0 <= hdu < HDU_MOST:
        raise CutoutError('The image file is not as its table describes it.', 502)
    offset = headers = 0
    for i in range(hdu + 1):
        try:
            h, length = _header_at(read, offset)
            if i == hdu:
                return h, offset + length
            # One budget for the headers on the way, all together:  each had the limit to itself, and
            # a file of hundreds of units with long headers was a gigabyte read to make a small picture
            # (found by a reviewer that was not Claude, 14 December 2026).
            headers += length
            if headers > HEADERS_MOST:
                raise CutoutError('The image file has more header before this image than this service reads '
                                  f'({HEADERS_MOST // (1024 * 1024)} MB).', 413)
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
    # The library makes tables of the order squared, whatever the image's size, so the order is looked at
    # first:  the convention has none over 9 (found by a reviewer that was not Claude, 14 December 2026).
    for k in ('A_ORDER', 'B_ORDER', 'AP_ORDER', 'BP_ORDER'):
        if k in h and not (isinstance(h[k], int) and 0 <= h[k] <= SIP_ORDER_MOST):
            raise ValueError(f'a distortion of order {h[k]!r} ({k}), where the most is {SIP_ORDER_MOST}')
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
        if naxis < 2 or any(d != 1 for d in dims[2:]) or bitpix not in (8, 16, 32, 64, -32, -64) or min(dims[:2]) < 1:
            raise CutoutError('A cutout is made of a two-dimensional image, and this is not one.')
    except (KeyError, ValueError, TypeError):
        raise CutoutError('The image file is not as its table describes it.', 502)
    nx, ny = dims[0], dims[1]
    x0, x1, y0, y1 = (0, nx - 1, 0, ny - 1) if region is None else box(h, region)
    try:
        head = header_for(h, x0, x1, y0, y1, source)
    except CutoutError:
        raise
    except Exception:                               # a header value that is not what its keyword promises
        raise CutoutError('The image file\'s header could not be used.', 502)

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
    # The fewest copies:  a cutout near the size limit is otherwise held four times over.
    if x0 > 0 or x1 < nx - 1:
        got = np.frombuffer(got, dtype=np.dtype(f'V{step}')).reshape(rows, nx)[:, x0:x1 + 1].tobytes()
    out = b''.join((head, got, b'\0' * (-(len(head) + len(got)) % BLOCK)))
    return out, {'box': (x0, x1, y0, y1), 'read': want}


def capability(base):
    """This endpoint's entry in the capabilities document."""
    return ('  <!-- Cutouts of images (IVOA SODA 1.0), by the obs_publisher_did of ivoa.obscore -->\n'
            f'  <capability standardID="{STANDARD_ID}">\n'
            '    <interface xsi:type="vod:ParamHTTP" role="std" version="1.0">\n'
            f'      <accessURL use="base">{base}/soda/sync</accessURL>\n'
            '    </interface>\n'
            '  </capability>\n')
