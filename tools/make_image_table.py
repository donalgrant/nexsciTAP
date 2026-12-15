#!/usr/bin/env python
# This code is released with a BSD 3-clause license. License information is at
#   https://github.com/Caltech-IPAC/nexsciTAP/blob/master/LICENSE

"""
Describe a collection of FITS images as a table, one row per image, in the
IVOA's ObsCore columns.  The table is then an ordinary catalog to the
service:  make_parquet_catalog.py converts it and the service serves it.

Only the headers are read, a few kilobytes for each image, by byte ranges,
so that a collection of any size is described without fetching it.  (A
gzipped file cannot be read in part and is read whole.)

    make_image_table.py SOURCE OUT.csv --collection NAME [--columns OUT_columns.csv]
                        [--mapping MAPPING.json] [--calib-level 2] [--base-url URL]
                        [--report REPORT.json] [--skip-bad]

SOURCE is a directory of FITS files, or a text file of URLs, one a line.
(The ingest task also reads a folder of a bucket;  see S3Source.)

What is checked, and what a failure means, is the list CHECKS below.  A
file that fails a check stops the collection, unless --skip-bad, which
leaves the file out and says so.

MAPPING.json may give, all optional:

    {"keywords": {"t_min": ["DATE-OBS", "DATE_OBS"], ...},   header keywords to try, in order
     "constants": {"facility_name": "Herschel", ...},        a value for every row
     "bands": [{"match": "PACS70", "em_min": 6.0e-5, "em_max": 8.5e-5, "s_resolution": 5.6}, ...]}

"match" is looked for in the file's name (with its folders) and in its filter keyword;  the first
entry that matches is used.  An entry may also give facility_name, instrument_name, filter and bunit,
for a collection of several missions.
"""

import argparse
import csv
import gzip
import json
import math
import os
import re
import sys
import urllib.error
import urllib.request
import warnings

BLOCK = 2880
MAX_HDUS = 500
GZIP_LIMIT = 2 * 1024 ** 3          # a gzipped file is read whole;  not beyond this

CHECKS = [
    ('fits', 'Each file is FITS', 'Every file opens as FITS and its headers end properly.'),
    ('image', 'Each file holds an image', 'At least one header-data unit is a two-dimensional image.  A cube is refused.'),
    ('wcs', 'Each image has sky coordinates', 'A celestial coordinate system that gives four finite corners.'),
    ('geometry', 'Each image\'s geometry agrees with itself',
     'The footprint contains the center, and its area is that of the pixels at the pixel scale.'),
    ('whole', 'Each file is whole', 'The file is at least as long as its headers say its data are.'),
    ('obscore', 'The required columns are filled', 'ObsCore\'s required columns have a legal value in every row.'),
    ('unique', 'No image appears twice', 'No two rows name the same file and header-data unit.'),
]

# Header keywords tried, in order, for each column.  A mapping file adds to the front.
KEYWORDS = {
    't_min': ['DATE-OBS', 'DATE_OBS', 'DATE-BEG', 'MJD-OBS', 'MJD_OBS'],
    't_max': ['DATE-END', 'DATE_END', 'MJD-END'],
    't_exptime': ['EXPTIME', 'XPOSURE', 'TELAPSE', 'EXPOSURE'],
    'facility_name': ['TELESCOP'],
    'instrument_name': ['INSTRUME'],
    'target_name': ['OBJECT', 'TARGNAME', 'TARGET'],
    'filter': ['FILTER', 'FILTER1', 'BAND', 'WAVELNTH', 'CHNLNUM'],
    'bunit': ['BUNIT', 'QTTY____'],
    'obs_id': ['OBS_ID', 'OBSID', 'OBSID001'],
}

COLUMNS = [   # name, unit, ucd, description
    ('obs_publisher_did', '', 'meta.ref.ivoid', 'Identifier of this image in this service'),
    ('obs_collection', '', 'meta.id', 'Data collection'),
    ('obs_id', '', 'meta.id', 'Observation identifier:  from the header, or the file name'),
    ('dataproduct_type', '', 'meta.code.class', 'Type of product'),
    ('calib_level', '', 'meta.code;obs.calib', 'Calibration level, 0 to 4'),
    ('target_name', '', 'meta.id;src', 'Target or field name'),
    ('ra', 'deg', 'pos.eq.ra', 'Right ascension of the image center (ICRS), as the service indexes it'),
    ('dec', 'deg', 'pos.eq.dec', 'Declination of the image center (ICRS), as the service indexes it'),
    ('s_ra', 'deg', 'pos.eq.ra', 'Right ascension of the image center (ICRS)'),
    ('s_dec', 'deg', 'pos.eq.dec', 'Declination of the image center (ICRS)'),
    ('s_fov', 'deg', 'phys.angSize;instr.fov', 'Diameter of the circle that bounds the image'),
    ('s_region', '', 'pos.outline;obs.field', 'Footprint:  the four corners of the image (ICRS)'),
    ('s_resolution', 'arcsec', 'pos.angResolution', 'Angular resolution'),
    ('s_xel1', '', 'meta.number', 'Pixels along the first axis'),
    ('s_xel2', '', 'meta.number', 'Pixels along the second axis'),
    ('s_pixel_scale', 'arcsec', 'phys.angSize;instr.pixel', 'Pixel size'),
    ('t_min', 'd', 'time.start;obs.exposure', 'Start of the observation, MJD'),
    ('t_max', 'd', 'time.end;obs.exposure', 'End of the observation, MJD'),
    ('t_exptime', 's', 'time.duration;obs.exposure', 'Exposure time'),
    ('t_resolution', 's', 'time.resolution', 'Time resolution'),
    ('t_xel', '', 'meta.number', 'Elements along the time axis'),
    ('em_min', 'm', 'em.wl;stat.min', 'Shortest wavelength'),
    ('em_max', 'm', 'em.wl;stat.max', 'Longest wavelength'),
    ('em_res_power', '', 'spect.resolution', 'Spectral resolving power'),
    ('em_xel', '', 'meta.number', 'Elements along the spectral axis'),
    ('o_ucd', '', 'meta.ucd', 'What the pixel values measure'),
    ('pol_states', '', 'meta.code;phys.polarization', 'Polarization states'),
    ('pol_xel', '', 'meta.number', 'Elements along the polarization axis'),
    ('facility_name', '', 'meta.id;instr.tel', 'Telescope'),
    ('instrument_name', '', 'meta.id;instr', 'Instrument'),
    ('filter', '', 'meta.id;instr.filter', 'Filter or band, as the header gives it'),
    ('bunit', '', 'meta.unit', 'Unit of the pixel values, as the header gives it'),
    ('access_url', '', 'meta.ref.url', 'Address of the FITS file'),
    ('access_format', '', 'meta.code.mime', 'File format'),
    ('access_estsize', 'kbyte', 'phys.size;meta.file', 'File size'),
    ('hdu', '', 'meta.number', 'Which header-data unit of the file holds the image, counted from 0'),
    ('file', '', 'meta.id;meta.file', 'File name within the collection'),
    ('file_etag', '', 'meta.checksum', 'The stored file\'s tag, which changes if its bytes do'),
    ('distortion_dropped', '', 'meta.code', '1 if distortion terms in the header were set aside as not meant for this image'),
]
REQUIRED = ('obs_publisher_did', 'obs_collection', 'obs_id', 'dataproduct_type', 'calib_level',
            'access_url', 'access_format', 's_ra', 's_dec', 's_fov', 's_region')
# What an entry of a mapping's "bands" may set for the files it matches.  The wavelengths first, which no
# header gives reliably;  and the telescope and instrument, for a collection of several missions whose
# files do not all say (a mosaic made from many exposures often says neither).
BAND_SETS = ('em_min', 'em_max', 's_resolution', 'em_res_power', 'facility_name', 'instrument_name', 'filter', 'bunit')
FITS_NAME = re.compile(r'\.(fits|fit|fts)(\.gz|\.fz)?$', re.I)


class Problem(Exception):
    """A file fails a check.  .check is the key in CHECKS."""

    def __init__(self, check, text):
        super().__init__(text)
        self.check = check


# --- where the files are -------------------------------------------------------------------------------

class LocalSource:
    def __init__(self, root):
        self.root = root

    def files(self):
        out = []
        for d, _, names in os.walk(self.root):
            for n in sorted(names):
                if FITS_NAME.search(n):
                    p = os.path.join(d, n)
                    out.append({'name': os.path.relpath(p, self.root), 'size': os.path.getsize(p), 'etag': ''})
        return sorted(out, key=lambda f: f['name'])

    def read(self, f, a, b):
        with open(os.path.join(self.root, f['name']), 'rb') as h:
            h.seek(a)
            return h.read(b - a + 1)

    def url(self, f, base):
        return (base.rstrip('/') + '/' + f['name']) if base else 'file://' + os.path.abspath(os.path.join(self.root, f['name']))


_checked_hosts = {}


def public_host(url):
    """
    Is the address at a host on the public Internet?  A list of addresses is
    somebody's text, and this task runs inside the deployment:  it reads
    nothing from an inside address (the same rule as the service's reader,
    TAP/cutout.py).  IMAGE_HOSTS_PRIVATE=1 turns the test off, for the tests.
    """
    import ipaddress
    import socket
    from urllib.parse import urlsplit
    if os.environ.get('IMAGE_HOSTS_PRIVATE') == '1':
        return True
    parts = urlsplit(url)
    host = parts.hostname or ''
    if parts.scheme not in ('http', 'https') or not host or parts.username is not None:
        return False
    if host not in _checked_hosts:
        try:
            found = [ipaddress.ip_address(i[4][0].split('%')[0]) for i in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)]
            found = [getattr(ip, 'ipv4_mapped', None) or ip for ip in found]
            _checked_hosts[host] = bool(found) and all(ip.is_global for ip in found)
        except (OSError, ValueError):
            _checked_hosts[host] = False
    return _checked_hosts[host]


def _public_addresses(host, port):
    """The addresses a host name stands for, if every one is on the public Internet;  otherwise none."""
    import ipaddress
    import socket
    try:
        found = [ipaddress.ip_address(i[4][0].split('%')[0]) for i in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    except (OSError, ValueError):
        return []
    found = [getattr(ip, 'ipv4_mapped', None) or ip for ip in found]
    if os.environ.get('IMAGE_HOSTS_PRIVATE') == '1':
        return [str(ip) for ip in found]
    return [str(ip) for ip in found] if found and all(ip.is_global for ip in found) else []


def get_public(url, headers, timeout=120, hops=5):
    """
    (status, headers, body, the address that answered) for a listed file, redirects followed by hand.
    At each address the host is resolved once, every answer must be a public address, and the
    connection is made to the address that was looked at.  public_host() looks first and keeps its
    answer;  the library then resolved the name again to connect, so a name could answer one way for
    the look and another for the call, and reach an address inside the deployment (found by a
    reviewer that was not Claude, 14 December 2026).
    """
    import http.client
    import socket
    import ssl
    from urllib.parse import urljoin, urlsplit
    for _ in range(hops + 1):
        parts = urlsplit(url)
        scheme, host = parts.scheme.lower(), parts.hostname
        if scheme not in ('http', 'https') or not host or parts.username is not None:
            raise Problem('fits', 'Its address is not a plain http or https one, and is not read.')
        port = parts.port or (443 if scheme == 'https' else 80)
        found = _public_addresses(host, port)
        if not found:
            raise Problem('fits', 'Its address, or one it redirects to, is not on the public Internet, and is not read.')
        sock = socket.create_connection((found[0], port), timeout=timeout)
        if scheme == 'https':
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
            conn = http.client.HTTPSConnection(host, port, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.sock = sock
        try:
            conn.request('GET', (parts.path or '/') + ('?' + parts.query if parts.query else ''), headers=headers)
            r = conn.getresponse()
            if r.status in (301, 302, 303, 307, 308) and r.headers.get('Location'):
                url = urljoin(url, r.headers['Location'])
                continue
            if r.status not in (200, 206):
                raise urllib.error.HTTPError(url, r.status, r.reason, r.headers, None)
            return r.status, r.headers, r.read(), url
        finally:
            conn.close()
    raise Problem('fits', 'Its address redirects too many times.')


class UrlSource:
    """Files that stay where they are:  a list of http or https addresses."""

    def __init__(self, urls):
        self.urls = urls

    def files(self):
        for u in self.urls:
            if not re.match(r'https?://[^\s/]+/\S+$', u):
                raise SystemExit(f'Not an http or https address of a file: {u[:200]}')
        # A file's name is its address below the folder all the addresses share, so that two files of one
        # name in two folders are two files (acis_img.fits.gz in each of a survey's observations).
        folders = [u.rsplit('/', 1)[0].split('/') for u in self.urls]
        shared = 0
        while folders and all(len(f) > shared and f[shared] == folders[0][shared] for f in folders):
            shared += 1
        shared = max(shared, 2)                     # never into the scheme;  two hosts keep their host names
        return [{'name': '/'.join(u.split('/')[shared:]), 'size': None, 'etag': '', 'address': u} for u in self.urls]

    def read(self, f, a, b):
        if not public_host(f['address']):
            raise Problem('fits', 'Its address is not one on the public Internet, and is not read.')
        status, said, body, _ = get_public(f['address'], {'Range': f'bytes={a}-{b}', 'User-Agent': 'aiab-image-ingest'})
        total = (said.get('Content-Range') or '').rsplit('/', 1)[-1]
        if total.isdigit():
            f['size'] = int(total)
        elif status == 200 and (said.get('Content-Length') or '').isdigit():
            f['size'] = int(said['Content-Length'])      # the server ignored the range
        f['etag'] = (said.get('ETag') or '').strip('"')
        return body[a:b + 1] if status == 200 else body

    def url(self, f, base):
        return f['address']


class S3Source:
    """A folder of a bucket.  s3 is a boto3 client."""

    def __init__(self, s3, bucket, prefix):
        self.s3, self.bucket, self.prefix = s3, bucket, prefix

    def files(self):
        out = []
        for page in self.s3.get_paginator('list_objects_v2').paginate(Bucket=self.bucket, Prefix=self.prefix):
            for o in page.get('Contents', []):
                name = o['Key'][len(self.prefix):]
                if FITS_NAME.search(name):
                    out.append({'name': name, 'size': o['Size'], 'etag': o['ETag'].strip('"')})
        return sorted(out, key=lambda f: f['name'])

    def read(self, f, a, b):
        return self.s3.get_object(Bucket=self.bucket, Key=self.prefix + f['name'], Range=f'bytes={a}-{b}')['Body'].read()

    def url(self, f, base):
        return base.rstrip('/') + '/' + f['name']


# --- reading headers -----------------------------------------------------------------------------------

def _header_at(read, offset, limit):
    """The header that starts at offset, and its length in bytes."""
    from astropy.io import fits
    buf = b''
    while True:
        part = read(offset + len(buf), offset + len(buf) + 8 * BLOCK - 1)
        if not part:
            raise Problem('fits', 'The file ends inside a header.' if buf else 'Nothing to read where a header should start.')
        buf += part
        if offset == 0 and not buf.startswith(b'SIMPLE  ='):
            raise Problem('fits', 'It does not start as a FITS file does ("SIMPLE  =").')
        for i in range(0, len(buf) - BLOCK + 1, BLOCK):
            if any(buf[i + j:i + j + 8] == b'END     ' for j in range(0, BLOCK, 80)):
                try:
                    with warnings.catch_warnings():
                        warnings.simplefilter('ignore')
                        return fits.Header.fromstring(buf[:i + BLOCK].decode('ascii', 'replace')), i + BLOCK
                except Exception as e:
                    raise Problem('fits', f'A header cannot be read: {e}')
        if len(buf) > limit:
            raise Problem('fits', 'A header has no END within 2 MB.')


def _data_bytes(h):
    """Bytes of data after this header, padded to a FITS block."""
    try:
        naxis = int(h.get('NAXIS', 0))
        n = 0
        if naxis:
            n = 1
            for i in range(1, naxis + 1):
                n *= int(h[f'NAXIS{i}'])
        n = abs(int(h.get('BITPIX', 8))) // 8 * int(h.get('GCOUNT', 1)) * (int(h.get('PCOUNT', 0)) + n)
    except (KeyError, ValueError, TypeError) as e:
        raise Problem('fits', f'A header does not give the size of its data: {e}')
    return -(-n // BLOCK) * BLOCK


def headers_of(source, f):
    """[(hdu index, header, where its data start, bytes of data)] for every header-data unit of one file."""
    if f['name'].lower().endswith('.gz'):
        if f['size'] and f['size'] > GZIP_LIMIT:
            raise Problem('fits', 'A gzipped file can only be read whole, and this one is over 2 GB.  Give it uncompressed.')
        whole = gzip.decompress(source.read(f, 0, (f['size'] or GZIP_LIMIT) - 1))
        read, size = (lambda a, b: whole[a:b + 1]), len(whole)
    else:
        read, size = (lambda a, b: source.read(f, a, b)), None
    out, offset = [], 0
    while len(out) < MAX_HDUS:
        size = size if size is not None else f.get('size')
        if out and size is not None and offset >= size:
            break
        if out and read(offset, offset + 7) != b'XTENSION':
            break                                       # the end, or trailing bytes that are not an extension
        h, hlen = _header_at(read, offset, 2 * 1024 * 1024)
        nbytes = _data_bytes(h)
        out.append((len(out), h, offset + hlen, nbytes))
        offset += hlen + nbytes
    size = size if size is not None else f.get('size')
    if size is not None:
        last = out[-1]
        # The last block may be left unpadded by a careless writer;  the data themselves must be there.
        if last[2] + last[3] - (BLOCK - 1) > size:
            raise Problem('whole', f'The headers call for {last[2] + last[3]:,} bytes and the file has {size:,}.  It is cut short.')
    return out


# --- one image -----------------------------------------------------------------------------------------

def _image_shape(h):
    """(nx, ny) if this header-data unit is a two-dimensional image, None if it is not an image at all."""
    packed = h.get('XTENSION', '').strip() == 'BINTABLE' and h.get('ZIMAGE')        # tile-compressed (.fz)
    if 'XTENSION' in h and h['XTENSION'].strip() != 'IMAGE' and not packed:
        return None
    pre = 'ZNAXIS' if packed else 'NAXIS'
    dims = [int(h[f'{pre}{i}']) for i in range(1, int(h.get(pre, 0)) + 1)]
    if len(dims) < 2 or 0 in dims:
        return None
    if sum(1 for d in dims if d > 1) > 2:
        raise Problem('image', f'It is a cube ({" x ".join(map(str, dims))}).  This service takes two-dimensional images only, for now.')
    if dims[0] < 2 or dims[1] < 2:
        return None
    return dims[0], dims[1]


def _vec(ra, dec):
    ra, dec = math.radians(ra), math.radians(dec)
    return (math.cos(dec) * math.cos(ra), math.cos(dec) * math.sin(ra), math.sin(dec))


def inside(point, corners):
    """Is a point (ra, dec) inside the convex footprint whose corners are given in order?"""
    p, v = _vec(*point), [_vec(*c) for c in corners]
    sides = []
    for i in range(len(v)):
        a, b = v[i], v[(i + 1) % len(v)]
        n = (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])
        sides.append(n[0] * p[0] + n[1] * p[1] + n[2] * p[2])
    return all(s > 0 for s in sides) or all(s < 0 for s in sides)


def geometry(h, shape):
    """Center, corners, bounding diameter and pixel scale of one image, in ICRS degrees."""
    import numpy as np
    from astropy.coordinates import SkyCoord
    from astropy.wcs import WCS
    from astropy.wcs.utils import wcs_to_celestial_frame
    nx, ny = shape
    h = h.copy()
    sip = [k for k in h if re.match(r'(A|B|AP|BP)_(\d+_\d+|ORDER|DMAX)$', k)]
    # (The library makes tables of the order squared;  the convention has no order over 9.  As TAP/cutout.py.)
    for k in ('A_ORDER', 'B_ORDER', 'AP_ORDER', 'BP_ORDER'):
        if k in h and not (isinstance(h[k], int) and 0 <= h[k] <= 9):
            raise Problem('wcs', f'Its header asks for a distortion of order {h[k]!r} ({k});  the most there is is 9.')
    dropped = 0
    if sip and '-SIP' not in str(h.get('CTYPE1', '')):
        # Distortion terms carried over from the frames a mosaic was made of.  Without the label that
        # says to use them they are not meant for this image, and applied to a large one they move
        # it by degrees (found on the Spitzer mosaics of HOPS, 10 December 2026).
        for k in sip:
            del h[k]
        dropped = 1
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            w = WCS(h, naxis=2) if int(h.get('NAXIS', h.get('ZNAXIS', 2))) > 2 else WCS(h)
            w = w.celestial
            if w.naxis != 2 or not w.has_celestial:
                raise ValueError('no celestial axes')
            frame = wcs_to_celestial_frame(w)
            px = np.array([[-0.5, -0.5], [-0.5, ny - 0.5], [nx - 0.5, ny - 0.5], [nx - 0.5, -0.5], [(nx - 1) / 2, (ny - 1) / 2]])
            sky = w.all_pix2world(px, 0)
            scale = math.sqrt(abs(float(np.linalg.det(w.pixel_scale_matrix)))) * 3600
            icrs = SkyCoord(sky[:, 0], sky[:, 1], unit='deg', frame=frame).icrs
    except Problem:
        raise
    except Exception as e:
        raise Problem('wcs', f'No usable sky coordinates in its header: {str(e)[:200]}')
    pts = [(float(a), float(b)) for a, b in zip(icrs.ra.deg, icrs.dec.deg)]
    if not all(math.isfinite(x) for p in pts for x in p):
        raise Problem('wcs', 'Its sky coordinates do not give four finite corners.')
    corners, center = pts[:4], pts[4]
    fov = 2 * max(float(icrs[4].separation(icrs[i]).deg) for i in range(4))
    if not (scale > 0 and math.isfinite(scale)):
        raise Problem('geometry', 'Its pixel scale is not a positive number.')
    if not inside(center, corners):
        raise Problem('geometry', 'Its four corners do not enclose its center.')
    # The diagonal of nx by ny pixels at this scale against the diameter found from the corners.
    # Projection stretches a large image a little;  a wrong coordinate system misses by far more.
    want = math.hypot(nx, ny) * scale / 3600
    if not 0.8 < fov / want < 1.25:
        raise Problem('geometry', f'Its corners span {fov:.4g} degrees, where {nx} by {ny} pixels of {scale:.4g} arcsec span {want:.4g}.')
    return {'center': center, 'corners': corners, 'fov': fov, 'scale': scale, 'dropped': dropped}


def _mjd(text):
    from astropy.time import Time
    if isinstance(text, (int, float)):
        return float(text) if 10000 < float(text) < 100000 else None
    text = str(text).strip()
    if not text:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            return float(Time(text, scale='utc').mjd)
    except Exception:
        try:
            v = float(text)
            return v if 10000 < v < 100000 else None
        except ValueError:
            return None


def _first(keys, *headers):
    for k in keys:
        for h in headers:
            v = h.get(k)
            if v is not None and str(v).strip() not in ('', 'UNKNOWN', 'N/A'):
                return v
    return None


def rows_of(source, f, settings):
    """The rows of one file (one for each image in it), and its warnings."""
    units = headers_of(source, f)
    primary = units[0][1]
    kw = settings['keywords']
    rows, notes, cube, bare = [], [], None, None
    for index, h, _, _ in units:
        try:
            shape = _image_shape(h)
        except Problem as e:
            cube = e
            continue
        if not shape:
            continue
        try:
            g = geometry(h, shape)
        except Problem as e:
            if e.check != 'wcs':
                raise
            bare = bare or e                # an error or weight plane beside the image, with no coordinates of its own
            notes.append('companion')
            continue
        t0 = _mjd(_first(kw['t_min'], h, primary))
        exptime = _first(kw['t_exptime'], h, primary)
        try:
            exptime = float(exptime) if exptime is not None else None
        except (TypeError, ValueError):
            exptime = None
        t1 = _mjd(_first(kw['t_max'], h, primary))
        if t1 is None and t0 is not None:
            t1 = t0 + (exptime or 0) / 86400
        filt = _first(kw['filter'], h, primary)
        stem = re.sub(FITS_NAME, '', f['name'])       # with its folders, which tell like-named files apart
        row = {
            'obs_collection': settings['collection'], 'obs_id': str(_first(kw['obs_id'], primary, h) or stem),
            'dataproduct_type': 'image', 'calib_level': settings['calib_level'],
            'target_name': _first(kw['target_name'], h, primary),
            'ra': g['center'][0], 'dec': g['center'][1], 's_ra': g['center'][0], 's_dec': g['center'][1], 's_fov': g['fov'],
            's_region': 'POLYGON ICRS ' + ' '.join(f'{a:.7f} {b:.7f}' for a, b in g['corners']),
            's_xel1': shape[0], 's_xel2': shape[1], 's_pixel_scale': g['scale'],
            't_min': t0, 't_max': t1, 't_exptime': exptime, 't_xel': 1 if t0 is not None else None,
            'em_xel': 1, 'pol_xel': 0, 'o_ucd': 'phot.flux.density' if _first(kw['bunit'], h, primary) else None,
            'facility_name': _first(kw['facility_name'], primary, h), 'instrument_name': _first(kw['instrument_name'], primary, h),
            'filter': None if filt is None else str(filt), 'bunit': _first(kw['bunit'], h, primary),
            'access_url': source.url(f, settings.get('base_url')),
            'access_format': 'application/x-fits-fpack' if f['name'].lower().endswith('.fz') else
                             'application/gzip' if f['name'].lower().endswith('.gz') else 'image/fits',
            'access_estsize': None, 'hdu': index, 'file': f['name'], 'file_etag': f.get('etag') or None,
            'distortion_dropped': g['dropped'],
        }
        where = (f['name'] + ' ' + str(filt or '')).lower()
        for band in settings['bands']:
            if str(band.get('match', '')).lower() in where:
                for k in BAND_SETS:
                    if band.get(k) is not None:
                        row[k] = band[k]
                break
        for k, v in settings['constants'].items():
            row[k] = v
        row['obs_publisher_did'] = f"ivo://{settings['authority']}/{settings['collection']}?{f['name']}#{index}"
        rows.append(row)
    if not rows:
        raise cube or bare or Problem('image', 'It holds no two-dimensional image.')
    for r in rows:
        r['access_estsize'] = round(f['size'] / 1000) if f.get('size') else None
        r['file_etag'] = f.get('etag') or None
    return rows, notes


# --- the collection ------------------------------------------------------------------------------------

def settings_from(collection, calib_level=2, mapping=None, base_url=None, authority='aiab'):
    mapping = mapping or {}
    keywords = {k: list(mapping.get('keywords', {}).get(k, [])) + v for k, v in KEYWORDS.items()}
    unknown = set(mapping.get('constants', {})) - {c[0] for c in COLUMNS}
    if unknown:
        raise SystemExit('The mapping gives constants for columns that do not exist: ' + ', '.join(sorted(unknown)))
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.\-]{0,62}', collection or ''):
        raise SystemExit('The collection name must be 1 to 63 letters, digits, ".", "_" or "-".')
    if int(calib_level) not in (0, 1, 2, 3, 4):
        raise SystemExit('The calibration level is 0 to 4.')
    return {'collection': collection, 'calib_level': int(calib_level), 'keywords': keywords, 'bands': mapping.get('bands', []),
            'constants': mapping.get('constants', {}), 'base_url': base_url, 'authority': authority}


def describe(source, settings, skip_bad=False, workers=8, log=print):
    """Read every file.  Returns (rows, report);  report['ok'] says whether the collection may go on."""
    import concurrent.futures as cf
    files = source.files()
    checks = {k: {'key': k, 'name': n, 'what': w, 'status': 'pass', 'failed': 0, 'examples': []} for k, n, w in CHECKS}
    report = {'files': len(files), 'images': 0, 'left_out': [], 'notes': [], 'checks': list(checks.values()), 'ok': False}
    if not files:
        report['error'] = 'No FITS files were found (names ending .fits, .fit or .fts, optionally .gz or .fz).'
        return [], report

    def one(f):
        try:
            return f, rows_of(source, f, settings), None
        except Problem as e:
            return f, None, e
        except Exception as e:                      # a file this code did not foresee is that file's failure
            return f, None, Problem('fits', f'{type(e).__name__}: {str(e)[:200]}')

    rows, companions = [], 0
    with cf.ThreadPoolExecutor(workers) as pool:
        for n, (f, got, bad) in enumerate(pool.map(one, files), 1):
            if bad:
                c = checks[bad.check]
                c['status'], c['failed'] = 'fail', c['failed'] + 1
                if len(c['examples']) < 10:
                    c['examples'].append(f"{f['name']}: {bad}")
                report['left_out'].append(f['name'])
            else:
                rows += got[0]
                companions += len(got[1])
            if n % 500 == 0:
                log(f'{n:,} of {len(files):,} files read', flush=True)

    seen, twice = set(), []
    for r in rows:
        key = (r['file'], r['hdu'])
        if key in seen:
            twice.append(f"{r['file']}[{r['hdu']}]")
        seen.add(key)
    if twice:
        checks['unique'].update(status='fail', failed=len(twice), examples=twice[:10])
    empty = [f"{r['file']}[{r['hdu']}]: no {k}" for r in rows for k in REQUIRED if r.get(k) in (None, '')]
    if empty:
        checks['obscore'].update(status='fail', failed=len(empty), examples=empty[:10])

    report['images'] = len(rows)
    for what, key in (('no observation time', 't_min'), ('no wavelength', 'em_min'), ('no telescope', 'facility_name'),
                      ('no instrument', 'instrument_name'), ('no unit for the pixel values', 'bunit')):
        n = sum(1 for r in rows if r.get(key) in (None, ''))
        if n:
            report['notes'].append(f'{n:,} of {len(rows):,} images have {what}.')
    if companions:
        report['notes'].append(f'{companions:,} image extensions have no sky coordinates of their own (error or weight planes '
                               'beside an image) and were given no row.')
    dropped = sum(r['distortion_dropped'] for r in rows)
    if dropped:
        report['notes'].append(f'{dropped:,} images carry distortion terms without the -SIP label;  they were set aside.')
    file_failures = sum(checks[k]['failed'] for k in ('fits', 'image', 'wcs', 'geometry', 'whole'))
    if file_failures and skip_bad:
        report['notes'].append(f'{len(report["left_out"]):,} files failed a check and were left out.')
        for k in ('fits', 'image', 'wcs', 'geometry', 'whole'):
            if checks[k]['status'] == 'fail':
                checks[k]['status'] = 'warn'
    report['ok'] = bool(rows) and not any(c['status'] == 'fail' for c in checks.values())
    if not rows and 'error' not in report:
        report['error'] = 'No file gave an image.'
    return rows, report


def write(rows, table, columns=None):
    names = [c[0] for c in COLUMNS if c[0] != 'file_etag' or any(r.get('file_etag') for r in rows)]
    with open(table, 'w', newline='') as f:
        w = csv.DictWriter(f, names, extrasaction='ignore')
        w.writeheader()
        for r in rows:
            w.writerow({k: ('' if r.get(k) is None else r[k]) for k in names})
    if columns:
        with open(columns, 'w', newline='') as f:
            w = csv.writer(f)
            w.writerow(['name', 'unit', 'ucd', 'description'])
            w.writerows(c for c in COLUMNS if c[0] in names)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('source')
    p.add_argument('out')
    p.add_argument('--collection', required=True)
    p.add_argument('--columns')
    p.add_argument('--mapping')
    p.add_argument('--calib-level', type=int, default=2)
    p.add_argument('--base-url')
    p.add_argument('--report')
    p.add_argument('--skip-bad', action='store_true')
    a = p.parse_args()
    mapping = json.load(open(a.mapping)) if a.mapping else None
    if os.path.isdir(a.source):
        source = LocalSource(a.source)
    else:
        source = UrlSource([ln.strip() for ln in open(a.source) if ln.strip() and not ln.startswith('#')])
    rows, report = describe(source, settings_from(a.collection, a.calib_level, mapping, a.base_url), a.skip_bad)
    if a.report:
        json.dump(report, open(a.report, 'w'), indent=1)
    for c in report['checks']:
        print(f"{c['status']:5s} {c['name']}" + (f"  ({c['failed']:,}): {c['examples'][0]}" if c['failed'] else ''))
    for n in report['notes']:
        print('note:', n)
    if not report['ok']:
        sys.exit(report.get('error') or 'The collection fails a check.')
    write(rows, a.out, a.columns)
    print(f"{report['images']:,} images of {report['files']:,} files in {a.out}")


if __name__ == '__main__':
    main()
