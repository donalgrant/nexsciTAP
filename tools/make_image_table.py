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
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))      # (TAP/spectral.py)
import warnings
import zlib

BLOCK = 2880
MAX_HDUS = 500
WHOLE_HDUS = 50000                  # units of a file read whole (for 1-D spectra:  Euclid's hold thousands)
# A gzipped file cannot be read in part:  it is fetched whole and opened in memory, and neither its
# packed size nor what it opens to may pass this.  (The gzipped images of COSMOS are a few megabytes.)
GZIP_LIMIT = 256 * 1024 ** 2
# What is asked of an archive for one listed file, and how long one answer may take.  The files and
# the hosts that serve them are somebody else's:  an answer is read only as far as was asked, a
# server that sends a byte now and then is given up on, and one file cannot keep the task asking.
WHOLE_ALLOWANCE = 1024 ** 2         # an archive that sends the whole file for a part:  taken if the file is no more than this beyond the part
FETCH_SECONDS = 120                 # one answer, redirects and all;  a second more for each megabyte asked
FILE_REQUESTS = 1500                # requests for one file (500 header-data units need about 1,000)
FILE_BYTES = 64 * 1024 ** 2         # bytes fetched for one file's headers (a gzipped file, fetched whole, has GZIP_LIMIT more)
AXES_MOST = 7                       # NAXIS of an image:  a radio map has 4;  the coordinate library allots by the square
WCS_AXES_MOST = 9                   # the highest axis number a coordinate keyword may name
EXPTIME_MOST = 1e9                  # seconds;  thirty years
MJD_RANGE = (10000, 100000)         # 1886 to 2132
REPORT_TEXT = 300                   # characters of one line of the report that came from a file or a server

CHECKS = [
    ('fits', 'Each file is FITS', 'Every file opens as FITS and its headers end properly.'),
    ('image', 'Each file holds an image', 'At least one header-data unit is a two-dimensional image, or a cube whose third axis '
     'is spectral.  Any other cube is refused.'),
    ('spectral', 'Each spectral axis can be read', 'A cube\'s planes, or a spectral image\'s pixels, give wavelengths that are '
     'positive numbers, from the header or the lookup table it names.'),
    ('timeseries', 'Each light curve can be read', 'A light curve\'s table has the columns the mapping names, a position, '
     'a time system and times that are numbers.'),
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
    ('spectral', '', 'meta.code', 'The spectral axis as this service keeps it (JSON):  a cube\'s planes, or a spectral image\'s wavelength table'),
    ('sky_wcs', '', 'meta.code', 'The image\'s celestial coordinates, as FITS header cards'),
    ('companions', '', 'meta.code', 'The planes beside the image in its file (JSON):  variance, error, flags, and which flags mark a bad pixel'),
]
# Extensions named for a role beside the image (when a file has one named SCI or IMAGE):  not rows of
# their own, but recorded in the image's row, so that a cutout or a spectrum can use them.
SCIENCE_NAMES = ('SCI', 'IMAGE')
COMPANION_NAMES = {'variance': ('VARIANCE', 'VAR'), 'error': ('ERR', 'ERROR', 'UNC', 'SIGMA'),
                   'flags': ('FLAGS', 'DQ', 'MASK', 'BPM'), 'weight': ('WHT', 'WEIGHT', 'NHITS', 'EXPMAP'),
                   'other': ('ZODI', 'CON', 'CONTEXT', 'BKG', 'PSF', 'EPSF')}
# Flags (by the names a file gives its bits, MSKNnnnn and MSKMnnnn) that make a pixel unusable for a
# measurement.  SPHEREx's names;  a file that names none has no bits marked bad.
BAD_FLAGS = ('TRANSIENT', 'OVERFLOW', 'SUR_ERROR', 'NONFUNC', 'MISSING_DATA', 'HOT', 'COLD', 'NONLINEAR',
             'PERSIST', 'OUTLIER', 'GHOST', 'GHOST_FPA', 'GHOST_EXT', 'STREAK', 'BLOOM', 'SNOWBALL', 'HALO')
TABLE_BYTES = 1024 ** 2             # bytes of a lookup table's extension read
# What a mapping's "constants" may set:  what describes the observations.  Never a column this tool
# works out from the file (where it is, what it is called, its footprint), which the checks rest on.
CONSTANT_SETS = ('obs_id', 'target_name', 's_resolution', 't_min', 't_max', 't_exptime', 't_resolution', 't_xel',
                 'em_min', 'em_max', 'em_res_power', 'em_xel', 'o_ucd', 'pol_states', 'pol_xel',
                 'facility_name', 'instrument_name', 'filter', 'bunit')
MAPPING_TEXT = 200                  # characters of one value of a mapping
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


def _plain(text, most=None):
    """Text from a file or a server, for the report:  printable characters only, and no longer than a line."""
    most = most or REPORT_TEXT
    text = ''.join(c if c.isprintable() else ' ' for c in str(text))
    return text if len(text) <= most else text[:most - 3] + '...'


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
# IPv6 forms that carry an IPv4 address inside them, which the library's "is it global" does not all
# refuse:  NAT64, the old "IPv4-compatible" form, 6to4 and Teredo.  Whatever the address inside, none is read.
_IPV4_INSIDE = ('64:ff9b::/96', '::/96', '2002::/16', '2001::/32')


def _is_public(ip):
    """Is this address (an ipaddress object) one on the public Internet?"""
    import ipaddress
    ip = getattr(ip, 'ipv4_mapped', None) or ip
    if ip.version == 6 and any(ip in ipaddress.ip_network(n) for n in _IPV4_INSIDE):
        return False
    return bool(ip.is_global)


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
            _checked_hosts[host] = bool(found) and all(_is_public(ip) for ip in found)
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
    return [str(ip) for ip in found] if found and all(_is_public(ip) for ip in found) else []


def get_public(url, headers, timeout=30, hops=5, most=None, first=0, seconds=None):
    """
    (status, headers, body, the address that answered) for a listed file, redirects followed by hand.
    At each address the host is resolved once, every answer must be a public address, and the
    connection is made to the address that was looked at.  public_host() looks first and keeps its
    answer;  the library then resolved the name again to connect, so a name could answer one way for
    the look and another for the call, and reach an address inside the deployment (found by a
    reviewer that was not Claude, 14 December 2026).

    No more than 'most' bytes of a part are read (everything, if None).  An archive that answers with
    the whole file (200) is read as far as the part asked for, which starts at 'first', and refused if
    the file is more than WHOLE_ALLOWANCE longer than that.  The whole call, redirects and all, has
    'seconds' (FETCH_SECONDS):  at the deadline the connection is shut, whatever it was waiting for.
    """
    import http.client
    import socket
    import ssl
    import threading
    from urllib.parse import urljoin, urlsplit
    seconds = seconds or FETCH_SECONDS
    until = time.monotonic() + seconds
    late = Problem('fits', f'Its archive took too long to answer (over {seconds:.0f} seconds), and was given up on.')
    for _ in range(hops + 1):
        parts = urlsplit(url)
        scheme, host = parts.scheme.lower(), parts.hostname
        if scheme not in ('http', 'https') or not host or parts.username is not None:
            raise Problem('fits', 'Its address is not a plain http or https one, and is not read.')
        port = parts.port or (443 if scheme == 'https' else 80)
        found = _public_addresses(host, port)
        if not found:
            raise Problem('fits', 'Its address, or one it redirects to, is not on the public Internet, and is not read.')
        left = until - time.monotonic()
        if left <= 0:
            raise late
        held, conn = [], None

        def shut():                                 # the deadline:  whatever the connection waits for, it ends
            for sock in held:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        clock = threading.Timer(left, shut)
        clock.daemon = True
        try:
            sock = socket.create_connection((found[0], port), timeout=min(timeout, left))
            held.append(sock)
            clock.start()
            if scheme == 'https':
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host, do_handshake_on_connect=False)
                held[:] = [sock]
                sock.do_handshake()
                conn = http.client.HTTPSConnection(host, port, timeout=timeout)
            else:
                conn = http.client.HTTPConnection(host, port, timeout=timeout)
            conn.sock = sock
            conn.request('GET', (parts.path or '/') + ('?' + parts.query if parts.query else ''), headers=headers)
            r = conn.getresponse()
            if r.status in (301, 302, 303, 307, 308) and r.headers.get('Location'):
                url = urljoin(url, r.headers['Location'])
                continue
            if r.status not in (200, 206):
                raise urllib.error.HTTPError(url, r.status, r.reason, r.headers, None)
            want = most
            if r.status == 200 and most is not None:
                # The range was not honored and the whole file is coming.  A small file is taken;  a large
                # one is not read through for the sake of a part of it.
                want = first + most + WHOLE_ALLOWANCE
                said = r.headers.get('Content-Length') or ''
                if said.isdigit() and int(said) > want:
                    raise Problem('fits', f'Its archive answered with the whole file ({int(said):,} bytes) where a part was asked for.  '
                                          'This tool reads headers by parts;  the archive must serve byte ranges.')
            got, n = [], 0
            while want is None or n < want + (1 if r.status == 200 else 0):
                piece = r.read1(65536 if want is None else min(65536, want + 1 - n))
                if not piece:
                    break
                got.append(piece)
                n += len(piece)
            if time.monotonic() >= until:
                raise late
            if r.status == 200 and want is not None and n > want:
                raise Problem('fits', 'Its archive answered with the whole file where a part was asked for, and the file is large.  '
                                      'This tool reads headers by parts;  the archive must serve byte ranges.')
            body = b''.join(got)
            return r.status, r.headers, (body if want is None or r.status == 200 else body[:want]), url
        except Problem:
            raise
        except (OSError, http.client.HTTPException) as e:
            if time.monotonic() >= until and not isinstance(e, urllib.error.HTTPError):
                raise late
            raise
        finally:
            clock.cancel()
            if conn is not None:
                conn.close()
            for sock in held:
                try:
                    sock.close()
                except OSError:
                    pass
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
        asked = b - a + 1
        # One file's share of the task:  so many requests and so many bytes, and then it has failed.
        budget = FILE_BYTES + (GZIP_LIMIT if f['name'].lower().endswith('.gz') else 0)
        f['requests'] = f.get('requests', 0) + 1
        if f['requests'] > FILE_REQUESTS:
            raise Problem('fits', f'Reading its headers took more than {FILE_REQUESTS:,} requests to its archive.  It was given up on.')
        if f.get('fetched', 0) + asked > budget:
            raise Problem('fits', f'Reading its headers took more than {budget:,} bytes from its archive.  It was given up on.')
        status, said, body, _ = get_public(f['address'], {'Range': f'bytes={a}-{b}', 'User-Agent': 'aiab-image-ingest'},
                                           most=asked, first=a, seconds=FETCH_SECONDS + asked / 1e6)
        f['fetched'] = f.get('fetched', 0) + len(body)
        total = (said.get('Content-Range') or '').rsplit('/', 1)[-1]
        if total.isascii() and total.isdigit():
            f['size'] = int(total)
        elif status == 200 and (said.get('Content-Length') or '').isdigit():
            f['size'] = int(said['Content-Length'])      # the server ignored the range
        f['etag'] = (said.get('ETag') or '').strip('"')
        if status == 200:
            return body[a:b + 1]
        if len(body) < asked and not (f.get('size') is not None and a + len(body) >= f['size']):
            # A part shorter than asked is the end of the file or it is a fault.  Asking again for the
            # rest, a byte at a time if the archive likes, has no end.
            raise Problem('fits', f'Its archive sent fewer bytes than were asked for ({len(body):,} of {asked:,}) and not because the file ends there.')
        return body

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


def _gunzip(packed, most):
    """A gzipped file opened, but not beyond 'most' bytes:  a few kilobytes can be made to open to gigabytes."""
    out, n, rest = [], 0, packed
    try:
        while rest:
            d = zlib.decompressobj(31)
            while rest and not d.eof:
                piece = d.decompress(rest, most + 1 - n)
                n += len(piece)
                out.append(piece)
                if n > most:
                    raise Problem('fits', f'It is gzipped and opens to more than {most // 1024 ** 2:,} MB, the most this tool opens.  Give it uncompressed.')
                rest = d.unconsumed_tail
            if not d.eof:
                raise Problem('fits', 'It is gzipped and ends before its data do.  It is cut short.')
            rest = d.unused_data.lstrip(b'\0')       # another member may follow;  padding may
    except zlib.error as e:
        raise Problem('fits', f'It is named as gzipped and cannot be opened as gzip: {e}')
    return b''.join(out)


def headers_of(source, f, whole=False):
    """
    [(hdu index, header, where its data start, bytes of data)] for every header-data unit of one file.
    With `whole`, a file of at most FILE_BYTES is read in one request and walked in memory, which allows
    many more units (WHOLE_HDUS):  a file of 1-D spectra holds thousands, each a request otherwise.
    """
    most_units = MAX_HDUS
    if whole and not f['name'].lower().endswith('.gz'):
        got = source.read(f, 0, FILE_BYTES - 1)
        if len(got) < FILE_BYTES:
            read, size, most_units = (lambda a, b: got[a:b + 1]), len(got), WHOLE_HDUS
            return _walk(read, size, most_units, f)
    if f['name'].lower().endswith('.gz'):
        over = Problem('fits', f'A gzipped file can only be read whole, and this one is over {GZIP_LIMIT // 1024 ** 2:,} MB.  Give it uncompressed.')
        if f['size'] and f['size'] > GZIP_LIMIT:
            raise over
        packed = source.read(f, 0, (f['size'] or GZIP_LIMIT) - 1)
        if f['size'] and f['size'] > GZIP_LIMIT:        # a listed file's size is learned on reading it
            raise over
        whole = _gunzip(packed, GZIP_LIMIT)
        read, size = (lambda a, b: whole[a:b + 1]), len(whole)
    else:
        read, size = (lambda a, b: source.read(f, a, b)), None
    return _walk(read, size, most_units, f)


def _walk(read, size, most_units, f):
    out, offset = [], 0
    while len(out) < most_units:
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
    return _Units(out, read)


class _Units(list):
    """The header-data units of a file, and a way to read its bytes (for a small table among them)."""
    def __init__(self, units, read):
        super().__init__(units)
        self.read = read


def _tables(units, names):
    """{EXTNAME: {column: the first row's value}} of the named binary tables of a file, each at most TABLE_BYTES."""
    from astropy.io import fits
    out = {}
    for _, h, offset, nbytes in units:
        name = str(h.get('EXTNAME', '')).strip()
        if name not in names or str(h.get('XTENSION', '')).strip() != 'BINTABLE' or name in out:
            continue
        if nbytes > TABLE_BYTES or int(h.get('PCOUNT', 0) or 0):
            raise Problem('spectral', f'Its table {name} is over {TABLE_BYTES // 1024:,} KB, or has data of variable length;  it is not read.')
        raw = units.read(offset, offset + nbytes - 1) if nbytes else b''
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('ignore')
                pad = b'\0' * ((BLOCK - len(raw) % BLOCK) % BLOCK)
                t = fits.BinTableHDU.fromstring(h.tostring().encode('ascii') + raw + pad).data
            out[name] = {c: t[c][0] for c in t.columns.names} if len(t) else {}
        except Exception as e:
            raise Problem('spectral', f'Its table {name} cannot be read: {str(e)[:200]}')
    return out


def _layout(unit):
    """Where a header-data unit's data are, and how they are written:  for reading a few of its rows later."""
    _, h, start, nbytes = unit
    out = {'start': start, 'bytes': nbytes}
    if h.get('ZIMAGE'):
        out['packed'] = {'rowbytes': int(h.get('NAXIS1', 0)), 'rows': int(h.get('NAXIS2', 0)),
                         'theap': int(h.get('THEAP', int(h.get('NAXIS1', 0)) * int(h.get('NAXIS2', 0)))),
                         'form': str(h.get('TFORM1', '')).strip(), 'type': str(h.get('ZCMPTYPE', '')).strip(),
                         'zbitpix': int(h.get('ZBITPIX', 0)), 'tile': [int(h.get('ZTILE1', 0)), int(h.get('ZTILE2', 1))],
                         'z': {str(h.get(f'ZNAME{i}', '')).strip().upper(): h.get(f'ZVAL{i}') for i in range(1, 10) if h.get(f'ZNAME{i}')}}
        out['dims'] = [int(h.get(f'ZNAXIS{i}', 0)) for i in range(1, int(h.get('ZNAXIS', 0)) + 1)]
    else:
        out['bitpix'] = int(h.get('BITPIX', 0))
        out['dims'] = [int(h.get(f'NAXIS{i}', 0)) for i in range(1, int(h.get('NAXIS', 0)) + 1)]
        for k in ('BSCALE', 'BZERO', 'BLANK'):
            if k in h:
                out[k.lower()] = h[k]
    return out


def _bad_mask(h):
    """The bits of a flag plane, by the names its header gives them, that mark a pixel unusable."""
    mask = 0
    for k in h:
        m = re.fullmatch(r'MSKN(\d{4})', k)
        if m and str(h[k]).strip().upper() in BAD_FLAGS:
            bit = h.get(f'MSKM{m.group(1)}')
            if isinstance(bit, int) and 0 < bit < 2 ** 62:
                mask |= bit
    return mask


# --- one image -----------------------------------------------------------------------------------------

def _dims(h):
    """The lengths of a header-data unit's axes, first axis first (of the image itself, if it is tile-compressed)."""
    packed = h.get('XTENSION', '').strip() == 'BINTABLE' and h.get('ZIMAGE')
    pre = 'ZNAXIS' if packed else 'NAXIS'
    return [int(h[f'{pre}{i}']) for i in range(1, int(h.get(pre, 0)) + 1)]


def _image_shape(h):
    """
    (nx, ny) if this header-data unit is an image of two sky axes (with perhaps a third, spectral, which
    the caller checks), None if it is not an image at all.
    """
    packed = h.get('XTENSION', '').strip() == 'BINTABLE' and h.get('ZIMAGE')        # tile-compressed (.fz)
    if 'XTENSION' in h and h['XTENSION'].strip() != 'IMAGE' and not packed:
        return None
    pre = 'ZNAXIS' if packed else 'NAXIS'
    dims = [int(h[f'{pre}{i}']) for i in range(1, int(h.get(pre, 0)) + 1)]
    if len(dims) < 2 or 0 in dims:
        return None
    if any(d > 1 for d in dims[3:]):
        raise Problem('image', f'It has axes of {" x ".join(map(str, dims))}.  This service takes two-dimensional images, '
                               'and cubes of two sky axes and a spectral third.')
    if dims[0] < 2 or dims[1] < 2:
        return None
    return dims[0], dims[1]


# Keywords that tell the coordinate library how many axes there are:  the count itself, and any keyword numbered by axis.
_AXIS_KEY = re.compile(r'(?:WCSAXES|C(?:TYPE|UNIT|RVAL|DELT|RPIX|ROTA|NAME|RDER|SYER)(\d+)|(?:PC|CD)(\d+)_(\d+)|P[VS](\d+)_\d+)[A-Z]?$')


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
    # The library allots tables by the square of the number of axes a header names, before it looks at
    # anything else:  3,000 axes in a header of one block are gigabytes.  So the header is held to a
    # few axes first.  (As the order of a distortion is, below.)
    for k in ('NAXIS', 'ZNAXIS'):
        if k in h and not (isinstance(h[k], int) and 0 <= h[k] <= AXES_MOST):
            raise Problem('wcs', f'Its header gives {h[k]!r} axes ({k});  this tool takes images of at most {AXES_MOST} axes.')
    for k in h:
        m = _AXIS_KEY.match(k)
        if m and k.startswith('WCSAXES'):
            if not (isinstance(h[k], int) and 0 <= h[k] <= WCS_AXES_MOST):
                raise Problem('wcs', f'Its header gives coordinates of {h[k]!r} axes ({k});  this tool takes at most {WCS_AXES_MOST} axes.')
        elif m and max(int(g) for g in m.groups() if g) > WCS_AXES_MOST:
            raise Problem('wcs', f'Its header has a coordinate keyword for axis {max(int(g) for g in m.groups() if g)} ({k});  this tool takes at most {WCS_AXES_MOST} axes.')
    if int(h.get('NAXIS', h.get('ZNAXIS', 2)) or 2) > 2 or int(h.get('WCSAXES', 2) or 2) > 2:
        # Only the sky's two axes:  a third (a cube's spectral axis) can name a lookup table that the
        # library would want the whole file for, and is no part of where the image is.
        for k in list(h):
            m = _AXIS_KEY.match(k)
            if m and not k.startswith('WCSAXES') and max(int(g) for g in m.groups() if g) > 2:
                del h[k]
        for k in [k for k in h if k.startswith('WCSAXES')]:
            h[k] = 2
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
    # A HEALPix tile in its own projection (HPX:  SPHEREx's all-sky cube) is a rhombus that the projection
    # stretches away from the equator:  its corners span up to a third more than its center's scale says.
    lo, hi = (0.6, 1.6) if str(h.get('CTYPE1', ''))[-3:].upper() in ('HPX', 'XPH') else (0.8, 1.25)
    if not lo < fov / want < hi:
        raise Problem('geometry', f'Its corners span {fov:.4g} degrees, where {nx} by {ny} pixels of {scale:.4g} arcsec span {want:.4g}.')
    try:
        cards = w.to_header(relax=True)
        for k in ('DATE-OBS', 'DATE-BEG', 'DATE-AVG', 'DATE-END', 'MJD-OBS', 'MJD-BEG', 'MJD-AVG', 'MJD-END', 'MJDREF', 'TIMESYS'):
            cards.remove(k, ignore_missing=True, remove_all=True)
        sky = cards.tostring()
    except Exception:
        sky = None
    return {'center': center, 'corners': corners, 'fov': fov, 'scale': scale, 'dropped': dropped, 'sky': sky}


def _mjd(text):
    """A date or a number from a header as MJD, or None if it is neither, or is no date an image was taken on."""
    from astropy.time import Time
    lo, hi = MJD_RANGE
    if isinstance(text, (int, float)):
        return float(text) if lo < float(text) < hi else None
    text = str(text).strip()
    if not text:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            v = float(Time(text, scale='utc').mjd)
    except Exception:
        try:
            v = float(text)
        except ValueError:
            return None
    return v if lo < v < hi else None             # (a comparison with "not a number" is false)


def _first(keys, *headers):
    for k in keys:
        for h in headers:
            v = h.get(k)
            if v is not None and str(v).strip() not in ('', 'UNKNOWN', 'N/A'):
                return v
    return None


def rows_of(source, f, settings):
    """The rows of one file (one for each image in it), and its warnings."""
    from TAP import spectral as sp
    units = headers_of(source, f, whole=bool(settings.get('spectrum') or settings.get('timeseries')))
    primary = units[0][1]
    kw = settings['keywords']
    rows, notes, cube, bare = [], [], None, None
    names = {str(h.get('EXTNAME', '')).strip().upper(): i for i, h, _, _ in units if h.get('EXTNAME')}
    science = any(n in names for n in SCIENCE_NAMES)
    roles = {}
    if science:
        for role, which in COMPANION_NAMES.items():
            for n in which:
                if n in names:
                    roles.setdefault(role, names[n])
    beside = set(roles.values())
    for index, h, _, _ in units:
        if index in beside or settings.get('timeseries'):
            continue                            # a plane beside the image:  recorded in its row;  or a light curve's file
        try:
            shape = _image_shape(h)
        except Problem as e:
            cube = e
            continue
        if not shape:
            continue
        dims = _dims(h)
        try:
            spec = sp.describe(h, dims, _tables(units, sp.tables_needed(h)) if sp.tables_needed(h) else {})
        except sp.NotSpectral as e:
            raise Problem('spectral', str(e))
        if len(dims) > 2 and dims[2] > 1 and not (spec and spec['kind'] == 'cube' and spec['axis'] == 3):
            cube = Problem('image', f'It is a cube ({" x ".join(map(str, dims))}) whose third axis is not spectral '
                                    f'(CTYPE3 = {str(h.get("CTYPE3", "none"))[:20]!r}).  This service takes cubes of two sky axes and a spectral third.')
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
        if exptime is not None and not 0 <= exptime <= EXPTIME_MOST:      # negative, absurd, infinite or not a number
            exptime = None
        t1 = _mjd(_first(kw['t_max'], h, primary))
        if t1 is None and t0 is not None:
            t1 = t0 + (exptime or 0) / 86400
        filt = _first(kw['filter'], h, primary)
        stem = re.sub(FITS_NAME, '', f['name'])       # with its folders, which tell like-named files apart
        row = {
            'obs_collection': settings['collection'], 'obs_id': str(_first(kw['obs_id'], primary, h) or stem),
            'dataproduct_type': 'cube' if spec and spec['kind'] == 'cube' else 'image', 'calib_level': settings['calib_level'],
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
            'distortion_dropped': g['dropped'], 'sky_wcs': g['sky'],
            'spectral': sp.compact(spec) if spec else None, 'companions': None,
        }
        if spec:
            row.update(em_min=spec['em_min'], em_max=spec['em_max'], em_res_power=spec['em_res_power'],
                       em_xel=spec['n'] if spec['kind'] == 'cube' else None)
        with_roles = {}
        if roles and h.get('EXTNAME', '').strip().upper() in SCIENCE_NAMES:
            with_roles = dict(roles)
            if 'flags' in roles:
                with_roles['flag_bad'] = _bad_mask(units[roles['flags']][1])
        if with_roles or spec:
            # Where each plane's data are in the file, so that a spectrum read from hundreds of images
            # walks no headers:  a few rows of each, by byte range (TAP/spectrum.py).
            with_roles['layout'] = {str(i): _layout(units[i]) for i in [index] + [v for k, v in with_roles.items() if k in COMPANION_NAMES]}
            row['companions'] = json.dumps(with_roles, separators=(',', ':'))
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
    if settings.get('spectrum'):
        rows += _spectra_of(source, f, units, settings)
    if not settings.get('timeseries'):
        rows += _image_spectra_of(source, f, units, settings)
    if settings.get('timeseries'):
        rows += _timeseries_of(source, f, units, settings)
        if not rows:
            raise Problem('timeseries', 'It holds no light curve the mapping names, or none with a good point.')
    if not rows:
        raise cube or bare or Problem('image', 'It holds no two-dimensional image' + (' and no spectrum the mapping names.' if settings.get('spectrum') else '.'))
    for r in rows:
        if r['dataproduct_type'] not in ('spectrum', 'timeseries'):     # (theirs is their own table's, not their file's)
            r['access_estsize'] = round(f['size'] / 1000) if f.get('size') else None
        r['file_etag'] = f.get('etag') or None
    return rows, notes


# --- one-dimensional spectra -----------------------------------------------------------------------------

def _position(h, units, primary):
    """(ra, dec) of a spectrum:  from its own header, a sibling's whose EXTNAME has the same first part ("46_META"
    for "46_COMBINED1D_SIGNAL", as Euclid's files have them), or the primary header."""
    prefix = str(h.get('EXTNAME', '')).split('_', 1)[0]
    siblings = [u[1] for u in units if prefix and str(u[1].get('EXTNAME', '')).split('_', 1)[0] == prefix and u[1] is not h]
    for hh in [h] + siblings + [primary]:
        for a, d in POSITION_KEYS:
            try:
                ra, dec = float(hh[a]), float(hh[d])
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(ra) and math.isfinite(dec) and -90 <= dec <= 90:
                return ra % 360, dec
    return None


def _square(ra, dec, r):
    """A square about a position, its half-side r degrees:  a spectrum's aperture as a four-corner footprint."""
    c = max(math.cos(math.radians(dec)), 1e-6)
    return [((ra + dx * r / c) % 360, max(-90.0, min(90.0, dec + dy * r))) for dx, dy in ((-1, -1), (-1, 1), (1, 1), (1, -1))]


def _spectra_of(source, f, units, settings):
    """The rows of the 1-D spectra of a file:  binary tables whose EXTNAME the mapping's "spectrum" names."""
    import numpy as np
    from astropy import units as u
    spec = settings['spectrum']
    kw = settings['keywords']
    primary = units[0][1]
    rows = []
    # Where each unit's header starts:  so that a spectrum is read later with no walk over the units before it.
    heads = {u[0]: (0 if i == 0 else units[i - 1][2] + units[i - 1][3]) for i, u in enumerate(units)}
    for index, h, start, nbytes in units:
        name = str(h.get('EXTNAME', '')).strip()
        if str(h.get('XTENSION', '')).strip() != 'BINTABLE' or not spec['hdu_re'].search(name):
            continue
        if nbytes > TABLE_BYTES * 8 or int(h.get('PCOUNT', 0) or 0):
            raise Problem('spectral', f'The spectrum {name} is over {TABLE_BYTES * 8 // 1024 ** 2} MB, or has data of variable length.')
        cols = {str(h.get(f'TTYPE{i}', '')).strip(): i for i in range(1, int(h.get('TFIELDS', 0)) + 1)}
        for role in ('wave', 'flux', 'error', 'mask'):
            if spec.get(role) and spec[role] not in cols:
                raise Problem('spectral', f'The spectrum {name} has no column {spec[role]} ({role});  it has ' + ', '.join(list(cols)[:20]))
        t = _tables(_Units([(index, h, start, nbytes)], units.read), {name}).get(name)
        raw = units.read(start, start + nbytes - 1) if nbytes else b''
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            from astropy.io import fits
            data = fits.BinTableHDU.fromstring(h.tostring().encode('ascii') + raw + b'\0' * (-len(raw) % BLOCK)).data
        wave = np.asarray(data[spec['wave']], dtype=float).ravel()
        wunit = str(h.get(f"TUNIT{cols[spec['wave']]}", '') or spec.get('wave_unit') or 'Angstrom').strip()
        from TAP import spectral as sp
        try:
            meters = sp._meters(wave, wunit)
        except sp.NotSpectral as e:
            raise Problem('spectral', f'The spectrum {name}:  {e}')
        good = np.isfinite(meters) & (meters > 0)
        if spec.get('mask'):
            m = np.asarray(data[spec['mask']]).ravel().astype(np.int64)
            good &= (m & spec['mask_bad']) == 0 if spec.get('mask_bad') else m == 0
        if not good.any():
            continue                                    # a spectrum with no good point:  left out, as Euclid's empty ones
        where = _position(h, units, primary)
        if where is None:
            raise Problem('spectral', f'The spectrum {name} has no position in its header, its sibling\'s or the primary\'s '
                                      '(' + ', '.join(a + '/' + d for a, d in POSITION_KEYS) + ').')
        ra, dec = where
        r = spec.get('aperture', 1.0) / 3600
        corners = _square(ra, dec, r)
        stem = re.sub(FITS_NAME, '', f['name'])
        did = f"ivo://{settings['authority']}/{settings['collection']}?{f['name']}#{index}"
        lo, hi = float(meters[good].min()), float(meters[good].max())
        step = np.median(np.abs(np.diff(np.sort(meters[good])))) if good.sum() > 1 else None
        scale = spec.get('scale')
        if isinstance(scale, str):
            scale = h.get(scale, primary.get(scale))
        funit = str(h.get(f"TUNIT{cols[spec['flux']]}", '') or spec.get('flux_unit') or '').strip()
        kept = {'kind': 'spectrum', 'wave': spec['wave'], 'flux': spec['flux'], 'error': spec.get('error'),
                'error_is': spec.get('error_is', 'sigma'), 'mask': spec.get('mask'), 'mask_bad': spec.get('mask_bad'),
                'wave_unit': wunit, 'flux_unit': funit,
                'scale': float(scale) if isinstance(scale, (int, float)) and math.isfinite(float(scale)) else None,
                'source': source.url(f, settings.get('base_url'))}
        row = {
            'obs_collection': settings['collection'], 'obs_id': f"{_first(kw['obs_id'], primary) or stem}:{name}",
            'dataproduct_type': 'spectrum', 'calib_level': settings['calib_level'],
            'target_name': _first(kw['target_name'], h, primary) or name,
            'ra': ra, 'dec': dec, 's_ra': ra, 's_dec': dec, 's_fov': 2 * r * math.sqrt(2) * 1.001,      # (the circle about the square:  to its corners)
            's_region': 'POLYGON ICRS ' + ' '.join(f'{a:.7f} {b:.7f}' for a, b in corners),
            's_xel1': 1, 's_xel2': 1, 's_pixel_scale': None, 't_min': _mjd(_first(kw['t_min'], h, primary)),
            't_max': _mjd(_first(kw['t_max'], h, primary)), 't_exptime': None, 't_xel': None,
            'em_min': lo, 'em_max': hi, 'em_res_power': None, 'em_xel': int(good.sum()), 'pol_xel': 0,
            'o_ucd': 'phot.flux.density', 'facility_name': _first(kw['facility_name'], primary, h),
            'instrument_name': _first(kw['instrument_name'], primary, h), 'filter': None, 'bunit': funit or None,
            'access_url': (f"{settings['service_url']}/spectrum?ID={urllib.parse.quote(did, safe='')}" if settings.get('service_url')
                           else source.url(f, settings.get('base_url'))),
            'access_format': 'application/x-votable+xml' if settings.get('service_url') else 'application/fits',
            'access_estsize': max(1, round(nbytes / 1000)), 'hdu': index, 'file': f['name'], 'file_etag': f.get('etag') or None,
            'distortion_dropped': 0, 'sky_wcs': None, 'spectral': json.dumps(kept, separators=(',', ':')),
            'companions': json.dumps({'layout': {str(index): {'start': start, 'bytes': nbytes, 'rows': int(h.get('NAXIS2', 0)),
                                                              'head': heads[index],
                                                              'rowbytes': int(h.get('NAXIS1', 0))}}}, separators=(',', ':')),
            'obs_publisher_did': did,
        }
        try:
            exptime = float(_first(kw['t_exptime'], h, primary))
            row['t_exptime'] = exptime if 0 <= exptime <= EXPTIME_MOST else None
        except (TypeError, ValueError):
            pass
        for k, v in settings['constants'].items():
            row[k] = v
        _ = (t, step, u)
        rows.append(row)
    return rows


ERROR_NAMES = {'ERR': 'sigma', 'ERROR': 'sigma', 'SIGMA': 'sigma', 'STDDEV': 'sigma', 'NOISE': 'sigma',
               'VAR': 'variance', 'VARIANCE': 'variance', 'IVAR': 'ivar', 'INVVAR': 'ivar'}


def _image_spectra_of(source, f, units, settings):
    """
    The rows of spectra written as 1-D images (TAP/spectral.py, one_d):  one axis, and that axis spectral,
    as IRAF and others write them.  No mapping is needed.  An image of the same length beside it whose
    EXTNAME says it is an error (ERROR_NAMES) is its error.
    """
    import numpy as np
    from TAP import spectral as sp
    kw = settings['keywords']
    primary = units[0][1]
    heads = {u[0]: (0 if i == 0 else units[i - 1][2] + units[i - 1][3]) for i, u in enumerate(units)}
    rows = []
    for index, h, start, nbytes in units:
        if not sp.one_d(h) or not nbytes:
            continue
        name = str(h.get('EXTNAME', '')).strip()
        if name.upper() in ERROR_NAMES:
            continue                                        # an error, not a spectrum
        if nbytes > TABLE_BYTES * 8:
            raise Problem('spectral', f'The spectrum {name or index} is over {TABLE_BYTES * 8 // 1024 ** 2} MB.')
        try:
            meters = sp.wavelengths_1d(h)
        except sp.NotSpectral as e:
            raise Problem('spectral', f'The spectrum {name or index}:  {e}')
        raw = units.read(start, start + nbytes - 1)
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            from astropy.io import fits
            flux = np.asarray(fits.ImageHDU.fromstring(h.tostring().encode('ascii') + raw + b'\0' * (-len(raw) % BLOCK)).data,
                              dtype=float).ravel()
        good = np.isfinite(meters) & (meters > 0) & np.isfinite(flux)
        if not good.any():
            continue
        where = _position(h, units, primary)
        if where is None:
            raise Problem('spectral', f'The spectrum {name or index} has no position in its header or the primary\'s '
                                      '(' + ', '.join(a + '/' + d for a, d in POSITION_KEYS) + ').')
        ra, dec = where
        error = next(((i, ERROR_NAMES[str(eh.get('EXTNAME', '')).strip().upper()]) for i, eh, _, eb in units
                      if i != index and str(eh.get('EXTNAME', '')).strip().upper() in ERROR_NAMES
                      and str(eh.get('XTENSION', '')).strip() == 'IMAGE' and eh.get('NAXIS1') == h.get('NAXIS1') and eb), None)
        r = 1.0 / 3600
        corners = _square(ra, dec, r)
        stem = re.sub(FITS_NAME, '', f['name'])
        did = f"ivo://{settings['authority']}/{settings['collection']}?{f['name']}#{index}"
        funit = str(h.get('BUNIT', '') or '').strip()
        kept = {'kind': 'image1d', 'flux_unit': funit, 'error_hdu': error[0] if error else None,
                'error_is': error[1] if error else None, 'source': source.url(f, settings.get('base_url'))}
        layout = {str(index): {'start': start, 'bytes': nbytes, 'head': heads[index]}}
        if error:
            e = next(u for u in units if u[0] == error[0])
            layout[str(error[0])] = {'start': e[2], 'bytes': e[3], 'head': heads[error[0]]}
        row = {
            'obs_collection': settings['collection'], 'obs_id': f"{_first(kw['obs_id'], primary) or stem}" + (f':{name}' if name else ''),
            'dataproduct_type': 'spectrum', 'calib_level': settings['calib_level'],
            'target_name': _first(kw['target_name'], h, primary) or stem,
            'ra': ra, 'dec': dec, 's_ra': ra, 's_dec': dec, 's_fov': 2 * r * math.sqrt(2) * 1.001,
            's_region': 'POLYGON ICRS ' + ' '.join(f'{a:.7f} {b:.7f}' for a, b in corners),
            's_xel1': 1, 's_xel2': 1, 's_pixel_scale': None, 't_min': _mjd(_first(kw['t_min'], h, primary)),
            't_max': _mjd(_first(kw['t_max'], h, primary)), 't_exptime': None, 't_xel': None,
            'em_min': float(meters[good].min()), 'em_max': float(meters[good].max()), 'em_res_power': None,
            'em_xel': int(good.sum()), 'pol_xel': 0, 'o_ucd': 'phot.flux.density',
            'facility_name': _first(kw['facility_name'], primary, h), 'instrument_name': _first(kw['instrument_name'], primary, h),
            'filter': None, 'bunit': funit or None,
            'access_url': (f"{settings['service_url']}/spectrum?ID={urllib.parse.quote(did, safe='')}" if settings.get('service_url')
                           else source.url(f, settings.get('base_url'))),
            'access_format': 'application/x-votable+xml' if settings.get('service_url') else 'application/fits',
            'access_estsize': max(1, round(nbytes / 1000)), 'hdu': index, 'file': f['name'], 'file_etag': f.get('etag') or None,
            'distortion_dropped': 0, 'sky_wcs': None, 'spectral': json.dumps(kept, separators=(',', ':')),
            'companions': json.dumps({'layout': layout}, separators=(',', ':')), 'obs_publisher_did': did,
        }
        try:
            exptime = float(_first(kw['t_exptime'], h, primary))
            row['t_exptime'] = exptime if 0 <= exptime <= EXPTIME_MOST else None
        except (TypeError, ValueError):
            pass
        for k, v in settings['constants'].items():
            row[k] = v
        rows.append(row)
    return rows


# --- light curves -----------------------------------------------------------------------------------------

def _timeseries_of(source, f, units, settings):
    """
    The rows of the light curves of a file:  binary tables whose EXTNAME the mapping's "timeseries" names
    (TESS's and Kepler's LIGHTCURVE), one row each.  Its times are kept as the file gives them, with the
    Julian date they count from and their time system, so that /lightcurve gives MJD in that system
    (TAP/timeseries.py).  TIMESERIES-DESIGN.md, phase 2.
    """
    import numpy as np
    from TAP import timeseries as tsm
    spec = settings['timeseries']
    kw = settings['keywords']
    primary = units[0][1]
    rows = []
    heads = {u[0]: (0 if i == 0 else units[i - 1][2] + units[i - 1][3]) for i, u in enumerate(units)}
    for index, h, start, nbytes in units:
        name = str(h.get('EXTNAME', '')).strip()
        if str(h.get('XTENSION', '')).strip() != 'BINTABLE' or not spec['hdu_re'].search(name):
            continue
        if nbytes > TABLE_BYTES * 8 or int(h.get('PCOUNT', 0) or 0):
            raise Problem('timeseries', f'The light curve {name} is over {TABLE_BYTES * 8 // 1024 ** 2} MB, or has data of variable length.')
        cols = {str(h.get(f'TTYPE{i}', '')).strip(): i for i in range(1, int(h.get('TFIELDS', 0)) + 1)}
        for role in ('time', 'flux', 'error', 'mask'):
            if spec.get(role) and spec[role] not in cols:
                raise Problem('timeseries', f'The light curve {name} has no column {spec[role]} ({role});  it has ' + ', '.join(list(cols)[:20]))
        raw = units.read(start, start + nbytes - 1) if nbytes else b''
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            from astropy.io import fits
            data = fits.BinTableHDU.fromstring(h.tostring().encode('ascii') + raw + b'\0' * (-len(raw) % BLOCK)).data
        try:
            ref = tsm.jd_reference(h, spec.get('time_ref')) if spec.get('time_ref') else (
                tsm.jd_reference(h) if spec.get('time_origin') is None else None)
            if ref is None and spec.get('time_ref'):
                raise tsm.LightCurveError('its header has no ' + ' + '.join(spec['time_ref']))
            system = tsm.timesys_of_header(h if (h.get('TIMESYS') or h.get('TIMEREF')) else primary,
                                           spec.get('timesys'), spec.get('refposition'))
            times = tsm.to_mjd(np.asarray(data[spec['time']], dtype=float).ravel(), ref, spec.get('time_origin') or 'MJD')
        except tsm.LightCurveError as e:
            raise Problem('timeseries', f'The light curve {name}:  {e}')
        flux = np.asarray(data[spec['flux']], dtype=float).ravel()
        good = np.isfinite(times) & np.isfinite(flux)
        if spec.get('mask'):
            m = np.asarray(data[spec['mask']]).ravel().astype(np.int64)
            good &= (m & spec['mask_bad']) == 0 if spec.get('mask_bad') else m == 0
        if not good.any():
            continue                                    # a light curve with no good point:  left out
        where = _position(h, units, primary)
        if where is None:
            raise Problem('timeseries', f'The light curve {name} has no position in its header or the primary\'s '
                                        '(' + ', '.join(a + '/' + d for a, d in POSITION_KEYS) + ').')
        ra, dec = where
        r = spec.get('aperture', 21.0) / 3600
        corners = _square(ra, dec, r)
        stem = re.sub(FITS_NAME, '', f['name'])
        did = f"ivo://{settings['authority']}/{settings['collection']}?{f['name']}#{index}"
        unit = str(h.get(f"TUNIT{cols[spec['flux']]}", '') or spec.get('flux_unit') or '').strip()
        kept = {'kind': 'timeseries', 'time': spec['time'], 'reference_jd': ref, 'time_origin': spec.get('time_origin') or 'MJD',
                'timesys': system, 'flux': spec['flux'], 'error': spec.get('error'), 'error_is': spec.get('error_is', 'sigma'),
                'mask': spec.get('mask'), 'mask_bad': spec.get('mask_bad'), 'value': spec.get('value', 'flux'), 'unit': unit,
                'band': spec.get('band') or '', 'band_id': spec.get('band_id'), 'wavelength': spec.get('wavelength'),
                'source': source.url(f, settings.get('base_url'))}
        t = times[good]
        row = {
            'obs_collection': settings['collection'], 'obs_id': f"{_first(kw['obs_id'], primary) or stem}:{name}",
            'dataproduct_type': 'timeseries', 'calib_level': settings['calib_level'],
            'target_name': _first(kw['target_name'], primary, h) or stem,
            'ra': ra, 'dec': dec, 's_ra': ra, 's_dec': dec, 's_fov': 2 * r * math.sqrt(2) * 1.001,
            's_region': 'POLYGON ICRS ' + ' '.join(f'{a:.7f} {b:.7f}' for a, b in corners),
            's_xel1': 1, 's_xel2': 1, 's_pixel_scale': None, 't_min': float(t.min()), 't_max': float(t.max()),
            't_exptime': None, 't_xel': int(good.sum()),
            'em_min': spec['em_min'] * 1e-6 if spec.get('em_min') else None,
            'em_max': spec['em_max'] * 1e-6 if spec.get('em_max') else None, 'em_res_power': None, 'em_xel': 1, 'pol_xel': 0,
            'o_ucd': 'phot.mag' if spec.get('value') == 'mag' else 'phot.flux', 'facility_name': _first(kw['facility_name'], primary, h),
            'instrument_name': _first(kw['instrument_name'], primary, h), 'filter': spec.get('band'), 'bunit': unit or None,
            'access_url': (f"{settings['service_url']}/lightcurve?ID={urllib.parse.quote(did, safe='')}" if settings.get('service_url')
                           else source.url(f, settings.get('base_url'))),
            'access_format': 'application/x-votable+xml' if settings.get('service_url') else 'application/fits',
            'access_estsize': max(1, round(nbytes / 1000)), 'hdu': index, 'file': f['name'], 'file_etag': f.get('etag') or None,
            'distortion_dropped': 0, 'sky_wcs': None, 'spectral': json.dumps(kept, separators=(',', ':')),
            'companions': json.dumps({'layout': {str(index): {'start': start, 'bytes': nbytes, 'rows': int(h.get('NAXIS2', 0)),
                                                              'head': heads[index], 'rowbytes': int(h.get('NAXIS1', 0))}}},
                                     separators=(',', ':')),
            'obs_publisher_did': did,
        }
        try:
            exptime = float(_first(kw['t_exptime'], h, primary))
            row['t_exptime'] = exptime if 0 <= exptime <= EXPTIME_MOST else None
        except (TypeError, ValueError):
            pass
        for k, v in settings['constants'].items():
            row[k] = v
        rows.append(row)
    return rows


# What a mapping's "timeseries" may say:  which binary tables of a file are light curves, and their columns.
TIMESERIES_KEYS = {'hdu': 'a regular expression that the EXTNAME of a light curve\'s table matches',
                   'time': 'the time column', 'time_ref': 'the header keywords whose sum is the Julian date the times count from '
                   '(as ["BJDREFI", "BJDREFF"];  found by itself if not given)',
                   'time_origin': 'MJD or JD, when the times count from neither a reference date nor the usual origin',
                   'timesys': 'the time scale (TDB, UTC ...), if the header has no TIMESYS',
                   'refposition': 'where the times refer to (SOLARSYSTEM, TOPOCENTER ...), if the header has no TIMEREF',
                   'flux': 'the column of the value (a flux or a magnitude)', 'value': 'flux or mag:  what that column is',
                   'error': 'its error column', 'error_is': 'sigma, variance or ivar',
                   'mask': 'a quality column:  a row with a bit of mask_bad is left out',
                   'mask_bad': 'the bits that mark a point not to use (any bit, if not given)',
                   'flux_unit': 'the unit, if the column has none', 'band': 'the name of the band', 'band_id': 'the band\'s identifier (as SVO\'s)',
                   'wavelength': 'the band\'s effective wavelength, um', 'em_min': 'the band\'s shortest wavelength, um',
                   'em_max': 'the band\'s longest wavelength, um', 'aperture': 'the half-side of the footprint, arcseconds (21 if not given)'}


def _timeseries_settings(given):
    if given is None:
        return None
    if not isinstance(given, dict) or set(given) - set(TIMESERIES_KEYS) or not {'hdu', 'time', 'flux'} <= set(given):
        raise SystemExit('In the mapping, "timeseries" is an object with "hdu", "time" and "flux", and may have: '
                         + '; '.join(f'{k} ({v})' for k, v in TIMESERIES_KEYS.items()))
    out = {}
    for k, v in given.items():
        if k == 'mask_bad':
            if not (isinstance(v, int) and not isinstance(v, bool) and 0 < v < 2 ** 62):
                raise SystemExit('In the mapping\'s "timeseries", mask_bad is a positive whole number:  the bits that mark a point not to use.')
            out[k] = v
        elif k in ('aperture', 'wavelength', 'em_min', 'em_max'):
            if not (isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0):
                raise SystemExit(f'In the mapping\'s "timeseries", {k} is a positive number.')
            out[k] = float(v)
        elif k == 'time_ref':
            if not (isinstance(v, list) and 0 < len(v) <= 3 and all(isinstance(x, str) and re.fullmatch(r'[A-Z0-9_-]{1,8}', x) for x in v)):
                raise SystemExit('In the mapping\'s "timeseries", time_ref is a list of one to three header keywords.')
            out[k] = list(v)
        elif not isinstance(v, str) or not 0 < len(v) <= 120 or not v.isprintable():
            raise SystemExit(f'In the mapping\'s "timeseries", {k} is a piece of text of at most 120 characters.')
        else:
            out[k] = v
    try:
        out['hdu_re'] = re.compile(out['hdu'])
    except re.error:
        raise SystemExit('In the mapping\'s "timeseries", hdu is not a regular expression.')
    if out.get('error_is', 'sigma') not in ('sigma', 'variance', 'ivar'):
        raise SystemExit('In the mapping\'s "timeseries", error_is is sigma, variance or ivar.')
    if out.get('value', 'flux') not in ('flux', 'mag'):
        raise SystemExit('In the mapping\'s "timeseries", value is flux or mag.')
    if out.get('time_origin') not in (None, 'MJD', 'JD'):
        raise SystemExit('In the mapping\'s "timeseries", time_origin is MJD or JD.')
    from TAP import timeseries as tsm
    try:
        tsm.timesys(out.get('timesys') or 'UNKNOWN', out.get('refposition') or 'TOPOCENTER')
    except tsm.LightCurveError as e:
        raise SystemExit(f'In the mapping\'s "timeseries":  {e}')
    return out


# --- the collection ------------------------------------------------------------------------------------

def _mapping_value(what, v):
    """A value a mapping gives for a column:  a piece of printable text or a finite number, or the mapping is refused."""
    if isinstance(v, str) and v.isprintable() and len(v) <= MAPPING_TEXT:
        return
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
        return
    raise SystemExit(f'In the mapping, {what} must be a number or a piece of plain text of at most {MAPPING_TEXT} characters.')


def settings_from(collection, calib_level=2, mapping=None, base_url=None, authority='aiab', service_url=None):
    mapping = {} if mapping is None else mapping
    if not isinstance(mapping, dict):
        raise SystemExit('The mapping must be a JSON object with "keywords", "constants" and "bands".')
    given, constants, bands = mapping.get('keywords', {}), mapping.get('constants', {}), mapping.get('bands', [])
    if not isinstance(given, dict) or not isinstance(constants, dict) or not isinstance(bands, list):
        raise SystemExit('In the mapping, "keywords" and "constants" must be objects and "bands" a list.')
    for k, v in given.items():
        if k not in KEYWORDS:
            raise SystemExit(f'The mapping gives keywords for "{_plain(k, 60)}", which is not read from a keyword.  It may give them for: ' + ', '.join(KEYWORDS))
        if not isinstance(v, list) or not all(isinstance(x, str) and 0 < len(x) <= 80 for x in v):
            raise SystemExit(f'In the mapping, the keywords for {k} must be a list of header keyword names.')
    keywords = {k: list(given.get(k, [])) + v for k, v in KEYWORDS.items()}
    unknown = set(map(str, constants)) - {c[0] for c in COLUMNS}
    if unknown:
        raise SystemExit('The mapping gives constants for columns that do not exist: ' + ', '.join(_plain(u, 60) for u in sorted(unknown)))
    worked_out = set(constants) - set(CONSTANT_SETS)
    if worked_out:
        raise SystemExit('The mapping gives constants for columns this tool works out from each file, which a mapping may not set: '
                         + ', '.join(sorted(worked_out)) + '.  It may set: ' + ', '.join(CONSTANT_SETS))
    for k, v in constants.items():
        _mapping_value(f'the constant for {k}', v)
    for band in bands:
        if not isinstance(band, dict) or not isinstance(band.get('match', ''), str):
            raise SystemExit('In the mapping, each of "bands" must be an object, with "match" a piece of text.')
        extra = set(band) - set(BAND_SETS) - {'match'}
        if extra:
            raise SystemExit('In the mapping, a band may set only ' + ', '.join(BAND_SETS) + ';  not ' + ', '.join(_plain(e, 60) for e in sorted(map(str, extra))))
        for k in BAND_SETS:
            if band.get(k) is not None:
                _mapping_value(f'{k} of the band "{_plain(band.get("match", ""), 60)}"', band[k])
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.\-]{0,62}', collection or ''):
        raise SystemExit('The collection name must be 1 to 63 letters, digits, ".", "_" or "-".')
    if int(calib_level) not in (0, 1, 2, 3, 4):
        raise SystemExit('The calibration level is 0 to 4.')
    return {'collection': collection, 'calib_level': int(calib_level), 'keywords': keywords, 'bands': bands,
            'constants': constants, 'base_url': base_url, 'authority': authority,
            'spectrum': _spectrum_settings(mapping.get('spectrum')), 'timeseries': _timeseries_settings(mapping.get('timeseries')),
            'service_url': (service_url or '').rstrip('/') or None}


# What a mapping's "spectrum" may say:  which binary tables of a file are 1-D spectra (by EXTNAME), and
# their columns.  Without it no table is taken for a spectrum:  SPHEREx's own lookup tables and PSFs
# would be, by their columns.
SPECTRUM_KEYS = {'hdu': 'a regular expression that the EXTNAME of a spectrum\'s table matches',
                 'wave': 'the wavelength (or frequency) column', 'flux': 'the flux column',
                 'error': 'the error column', 'error_is': 'what the error column is:  sigma, variance or ivar',
                 'mask': 'a mask column:  a row whose mask has a bit of mask_bad is left out',
                 'mask_bad': 'the bits of the mask that mark a point not to use (any bit, if not given)', 'scale': 'a number, or a header keyword, the flux is multiplied by',
                 'flux_unit': 'the flux unit, if the column has none', 'wave_unit': 'the wavelength unit, if the column has none',
                 'aperture': 'the radius of the aperture or fiber, arcseconds (1 if not given)'}
POSITION_KEYS = (('RA_OBJ', 'DEC_OBJ'), ('RA_TARG', 'DEC_TARG'), ('OBJRA', 'OBJDEC'), ('PLUG_RA', 'PLUG_DEC'),
                 ('RA', 'DEC'), ('RA_TARGET', 'DEC_TARGET'))


def _spectrum_settings(given):
    if given is None:
        return None
    if not isinstance(given, dict) or set(given) - set(SPECTRUM_KEYS) or not {'hdu', 'wave', 'flux'} <= set(given):
        raise SystemExit('In the mapping, "spectrum" is an object with "hdu", "wave" and "flux", and may have: '
                         + '; '.join(f'{k} ({v})' for k, v in SPECTRUM_KEYS.items()))
    out = {}
    for k, v in given.items():
        if k == 'mask_bad':
            if not (isinstance(v, int) and 0 < v < 2 ** 62):
                raise SystemExit('In the mapping\'s "spectrum", mask_bad is a positive whole number:  the bits that mark a point not to use.')
            out[k] = v
            continue
        if k == 'aperture' or (k == 'scale' and isinstance(v, (int, float))):
            if not (isinstance(v, (int, float)) and math.isfinite(v) and v > 0):
                raise SystemExit(f'In the mapping\'s "spectrum", {k} is a positive number.')
            out[k] = float(v)
            continue
        if not isinstance(v, str) or not 0 < len(v) <= 120 or not v.isprintable():
            raise SystemExit(f'In the mapping\'s "spectrum", {k} is a piece of text of at most 120 characters.')
        out[k] = v
    try:
        out['hdu_re'] = re.compile(out['hdu'])
    except re.error:
        raise SystemExit('In the mapping\'s "spectrum", hdu is not a regular expression.')
    if out.get('error_is', 'sigma') not in ('sigma', 'variance', 'ivar'):
        raise SystemExit('In the mapping\'s "spectrum", error_is is sigma, variance or ivar.')
    return out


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
            return f, None, Problem('fits', f'{type(e).__name__}: {str(e)[:REPORT_TEXT]}')

    rows, companions = [], 0
    with cf.ThreadPoolExecutor(workers) as pool:
        for n, (f, got, bad) in enumerate(pool.map(one, files), 1):
            if bad:
                c = checks[bad.check]
                c['status'], c['failed'] = 'fail', c['failed'] + 1
                if len(c['examples']) < 10:
                    c['examples'].append(_plain(f"{_plain(f['name'], REPORT_TEXT // 3)}: {bad}"))
                report['left_out'].append(_plain(f['name']))
            else:
                rows += got[0]
                companions += len(got[1])
            if n % 500 == 0:
                log(f'{n:,} of {len(files):,} files read', flush=True)

    seen, twice = set(), []
    for r in rows:
        key = (r['file'], r['hdu'])
        if key in seen:
            twice.append(_plain(f"{r['file']}[{r['hdu']}]"))
        seen.add(key)
    if twice:
        checks['unique'].update(status='fail', failed=len(twice), examples=twice[:10])
    empty = [_plain(f"{r['file']}[{r['hdu']}]: no {k}") for r in rows for k in REQUIRED if r.get(k) in (None, '')]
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
