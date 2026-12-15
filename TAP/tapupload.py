# Copyright (c) 2020, Caltech IPAC.
# This code is released with a BSD 3-clause license. License information is at
#   https://github.com/Caltech-IPAC/nexsciTAP/blob/master/LICENSE

"""
TAP table upload and positional cross-match (DuckDB backend).

A client sends  UPLOAD=<name>,param:<label>  with the table as a multipart
file part (or  UPLOAD=<name>,<http url>) and refers to it in ADQL as
TAP_UPLOAD.<name>.  The uploaded VOTable is kept in the job's work area and
loaded into a DuckDB temporary table when the query runs.

A positional join between a catalog and an uploaded table,

    CONTAINS(POINT('ICRS', t.ra, t.dec), CIRCLE('ICRS', ut.ra, ut.dec, r)) = 1

cannot be planned by the ADQL translator, which only handles cones around
constant positions, and would be a nested-loop join if passed through.  It
is rewritten here as an equality join on HEALPix cells:

  - a cell order k is chosen so cells are several times wider than r;
  - every uploaded row is repeated for its own cell and its 8 neighbors;
  - the catalog side joins on  (index >> shift) = cell , a hash join, and
    an exact great-circle test removes the candidates outside r.

Each catalog row lies in exactly one cell, so a pair can match only once.
Where the uploaded positions cover a small part of the sky, ranges on the
catalog's index column are added so sorted Parquet files (or a B-tree) can
skip everything else.
"""

import math
import os
import re

PLACEHOLDER = '(987654321 = 987654321)'
PLACEHOLDER_RE = re.compile(r'\(\s*987654321\s*=\s*987654321\s*\)')

# A table to match against is a list of positions:  50 MB is a million or two of
# them, and is read into about 1 GB.  (500 MB until 23 November 2026;  reading one that size took minutes of
# processor time and gigabytes of memory, with nothing to time it out.)
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_UPLOAD_ROWS = 2000000
MAX_UPLOAD_TABLES = 8           # tables one request may upload
MAX_ROW_BYTES = 65536           # the declared width of one row, as the reader will hold it
MAX_TABLE_BYTES = 1 << 30       # rows times that width
MAX_XMATCH_ORDER = 14          # cells about 13 arcsec across
MAX_PRUNE_RANGES = 300
PRUNE_ORDER = 8

_NAME = r'[A-Za-z_][A-Za-z0-9_]*'
_COL = r'(?:' + _NAME + r'\.)*"?' + _NAME + r'"?'
_NUM = r'[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?'

_GEOM = (r'CONTAINS\s*\(\s*POINT\s*\(\s*(?:\'[^\']*\'\s*,\s*)?(' + _COL + r')\s*,\s*(' + _COL + r')\s*\)\s*,'
         r'\s*CIRCLE\s*\(\s*(?:\'[^\']*\'\s*,\s*)?(' + _COL + r')\s*,\s*(' + _COL + r')\s*,\s*(' + _NUM + r')\s*\)\s*\)')

XMATCH_RE = re.compile(r'(?:' + _GEOM + r'\s*=\s*1|1\s*=\s*' + _GEOM + r')', re.IGNORECASE)

UPLOAD_REF_RE = re.compile(r'\bTAP_UPLOAD\.(' + _NAME + r')(?:\s+(?:AS\s+)?(' + _NAME + r'))?', re.IGNORECASE)

_NOT_ALIAS = {'where', 'on', 'join', 'inner', 'left', 'right', 'full', 'cross', 'natural',
              'group', 'order', 'having', 'union', 'limit', 'as', 'using'}


class UploadError(Exception):
    pass


# ---------------------------------------------------------------------------
# Receiving uploads
# ---------------------------------------------------------------------------

def upload_path(workdir, name):
    return os.path.join(workdir, 'upload_' + name.lower() + '.vot')


def save_uploads(form, workdir, allow_url=False):
    """
    Store the tables named by a request's UPLOAD parameter in `workdir`.

    `allow_url`: False or empty, no URL is fetched; True, any public URL;
    a list of hosts, those only (see host_allowed).

    `form` is the cgi.FieldStorage of the request.  Returns the list of
    upload table names saved (empty if the request has no UPLOAD).
    """

    spec = None
    files = {}

    for key in form.keys():
        if key.lower() == 'upload':
            spec = form[key].value
        files[key.lower()] = key

    if not spec:
        return []

    if isinstance(spec, bytes):
        spec = spec.decode()

    names = []

    # Each table has its limit;  so has their number, and a request over it leaves nothing behind
    # (found by a reviewer that was not Claude, 14 December 2026).
    if sum(1 for item in spec.split(';') if item.strip()) > MAX_UPLOAD_TABLES:
        raise UploadError(f'A request may upload at most {MAX_UPLOAD_TABLES} tables.')

    for item in spec.split(';'):

        item = item.strip()
        if not item:
            continue

        if ',' not in item:
            raise UploadError('UPLOAD must have the form <table name>,<uri>.')

        name, uri = [s.strip() for s in item.split(',', 1)]

        if not re.fullmatch(_NAME, name):
            raise UploadError('Invalid upload table name: ' + name)

        if uri.lower().startswith('param:'):

            label = uri[len('param:'):].strip().lower()

            if label not in files:
                raise UploadError('UPLOAD refers to a missing request part: ' + uri)

            part = form[files[label]]
            # (No more of it than may be kept, and one byte to know that there is more:  the whole of a
            # file far over the limit used to be read into memory to be measured.)
            data = part.file.read(MAX_UPLOAD_BYTES + 1) if getattr(part, 'file', None) else part.value

            if isinstance(data, str):
                data = data.encode()

        elif uri.lower().startswith(('http://', 'https://')):

            if not allow_url:
                raise UploadError('This service accepts inline uploads only (UPLOAD=<name>,param:<part>).')

            data = fetch_public_url(uri, hosts=None if allow_url is True else allow_url)

        else:
            raise UploadError('Unsupported UPLOAD uri: ' + uri)

        if len(data) > MAX_UPLOAD_BYTES:
            raise UploadError('Uploaded table is larger than the service allows.')

        with open(upload_path(workdir, name), 'wb') as f:
            f.write(data)

        names.append(name.lower())

    return names


# ---------------------------------------------------------------------------
# Fetching an upload by URL
# ---------------------------------------------------------------------------
#
# UPLOAD=<name>,<url> makes the server fetch something a client chose.  Left
# unchecked, a client could aim that at the server's own network: other
# hosts behind the firewall, services on localhost, or a cloud provider's
# instance metadata address (169.254.169.254 on AWS), which can hand out the
# service's credentials.  So:
#
#   - only http and https, and no user:password@ in the URL;
#   - the host is resolved once and every address must be publicly routable;
#   - the connection is made to that resolved address, not to the name, so a
#     second DNS answer cannot redirect it after the check ("DNS rebinding");
#   - redirects are followed by hand, each target checked the same way.

MAX_URL_REDIRECTS = 3
URL_TIMEOUT = 60


def _public_addresses(host, port):
    """
    Resolve host and return its addresses, all of which must be public.
    Raises UploadError if any is private, loopback, link-local or reserved.
    """

    import ipaddress
    import socket

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except Exception:
        raise UploadError('Cannot resolve upload host: ' + host)

    addresses = []

    for info in infos:

        text = info[4][0].split('%')[0]              # drop an IPv6 zone id
        ip = ipaddress.ip_address(text)

        if getattr(ip, 'ipv4_mapped', None) is not None:
            ip = ip.ipv4_mapped

        if not ip.is_global:
            raise UploadError('Upload URLs must point to a public address.')

        addresses.append(str(ip))

    if not addresses:
        raise UploadError('Cannot resolve upload host: ' + host)

    return addresses


def host_allowed(host, hosts):
    """
    Is host on the list?  hosts None or containing "any": every host is.
    An entry that starts with a dot allows every host under it.
    """

    if hosts is None or 'any' in hosts:
        return True

    host = (host or '').lower().rstrip('.')

    for entry in hosts:
        entry = entry.lower().rstrip('.')
        if entry.startswith('.'):
            if host.endswith(entry) or host == entry[1:]:
                return True
        elif host == entry:
            return True

    return False


def fetch_public_url(url, max_bytes=MAX_UPLOAD_BYTES, hosts=None):
    """
    Fetch url, refusing anything that is not on the public Internet and,
    when hosts is given, any host that is not on that list (see host_allowed).
    """

    import http.client
    import socket
    import ssl
    from urllib.parse import urljoin, urlsplit

    import threading
    import time

    # One time for the whole fetch, redirects and all.  URL_TIMEOUT was the wait for each read, and a
    # host that sent a byte a minute could hold a request for as long as it liked (found by a reviewer
    # that was not Claude, 14 December 2026).
    deadline = time.monotonic() + URL_TIMEOUT

    def left():
        if deadline - time.monotonic() <= 0:
            raise UploadError('The upload URL was too slow to answer.')
        return deadline - time.monotonic()

    for _ in range(MAX_URL_REDIRECTS + 1):

        parts = urlsplit(url)
        scheme = parts.scheme.lower()

        if scheme not in ('http', 'https'):
            raise UploadError('Upload URLs must be http or https.')

        if parts.username is not None or parts.password is not None:
            raise UploadError('Upload URLs must not contain credentials.')

        host = parts.hostname

        if not host:
            raise UploadError('Upload URL has no host.')

        if not host_allowed(host, hosts):
            raise UploadError('This service does not fetch uploads from ' + host
                              + '.  Send the table with the request (UPLOAD=<name>,param:<part>).')

        try:
            port = parts.port or (443 if scheme == 'https' else 80)
        except ValueError:
            raise UploadError('Upload URL has an invalid port.')

        address = _public_addresses(host, port)[0]

        # Connect to the address that was checked, keeping the original name
        # for the Host header and for TLS certificate verification.
        sock = socket.create_connection((address, port), timeout=left())

        if scheme == 'https':
            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2      # Python's default since 3.10, said outright
            sock = context.wrap_socket(sock, server_hostname=host)
            conn = http.client.HTTPSConnection(host, port, timeout=URL_TIMEOUT)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=URL_TIMEOUT)

        conn.sock = sock

        def shut(sock=sock):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        watchdog = threading.Timer(left(), shut)        # the socket is shut at the deadline, whatever is being read
        watchdog.daemon = True
        watchdog.start()

        try:
            path = parts.path or '/'
            if parts.query:
                path += '?' + parts.query

            conn.request('GET', path, headers={'User-Agent': 'nexsciTAP-upload', 'Accept': '*/*'})
            resp = conn.getresponse()

            if resp.status in (301, 302, 303, 307, 308):
                location = resp.getheader('Location')
                if not location:
                    raise UploadError('Upload URL redirected without a location.')
                url = urljoin(url, location)
                continue

            if resp.status != 200:
                raise UploadError('Upload URL returned HTTP status ' + str(resp.status) + '.')

            data = resp.read(max_bytes + 1)
            left()                                      # (a read cut off at the deadline ends as a short one)

            if len(data) > max_bytes:
                raise UploadError('Uploaded table is larger than the service allows.')

            return data

        except UploadError:
            raise
        except Exception:
            left()                                      # past the deadline, that is what went wrong
            raise

        finally:
            watchdog.cancel()
            conn.close()

    raise UploadError('Upload URL redirected too many times.')


def find_uploads(workdir):
    """{table name: file path} for the uploads stored in a job's work area."""

    found = {}

    if workdir and os.path.isdir(workdir):
        for fn in os.listdir(workdir):
            m = re.fullmatch(r'upload_(' + _NAME + r')\.vot', fn)
            if m:
                found[m.group(1)] = os.path.join(workdir, fn)

    return found


# ---------------------------------------------------------------------------
# Loading uploads
# ---------------------------------------------------------------------------

class _NoFetch:
    """Stands where the VOTable reader keeps urllib, so that it can open nothing."""

    class request:
        @staticmethod
        def urlopen(*args, **kwargs):
            raise UploadError('An uploaded table must hold its own data;  this one points elsewhere for it.')


def check_votable(path):
    """
    Refuse an uploaded VOTable that sends its reader elsewhere for the data.

    A VOTable may give its rows as <STREAM href="...">, and the reader then
    opens that address:  file://, http:// or ftp://, whatever the client
    wrote.  That is the server reading a file or fetching a URL of a
    stranger's choosing (its own configuration and keys, the task's
    metadata address, the other containers), whatever UPLOAD_URLS says.
    Found in review on 23 November 2026.  The FITS and PARQUET forms exist
    only with such an address, so they are refused too.  An upload that is
    not well-formed XML is refused here, with expat's reason.
    """
    from xml.parsers import expat

    rows = [0]
    # What the reader will make room for, known before it reads a row:  the rows a table says it has,
    # and the width of a row from its columns' types and sizes.  Neither was looked at, and a table
    # of a few bytes could declare a billion rows or a column a billion characters wide (found by a
    # reviewer that was not Claude, 14 December 2026).
    table = {'width': 0, 'packed': 0, 'fields': 0, 'binary': None, 'stream': 0, 'in_stream': False}

    def too_many():
        raise UploadError(f'An uploaded table may have at most {MAX_UPLOAD_ROWS:,} rows.')

    def too_big():
        raise UploadError(f'An uploaded table is too wide for its rows:  at most {MAX_TABLE_BYTES >> 20:,} MB '
                          'of rows times their declared width.')

    def start(name, attrs):
        local = name.rsplit(':', 1)[-1].upper()
        attrs = {k.rsplit(':', 1)[-1].lower(): v for k, v in attrs.items()}
        if local == 'TABLE':
            table.update(width=0, packed=0, fields=0, binary=None, stream=0, in_stream=False)
            rows[0] = 0
            said = (attrs.get('nrows') or '').strip()
            if said:
                if not said.isdigit() or int(said) > MAX_UPLOAD_ROWS:
                    too_many()
                table['declared'] = int(said)
            else:
                table['declared'] = 0
        if local == 'FIELD':
            held, packed_ = _field_bytes(attrs.get('datatype', ''), attrs.get('arraysize', ''))
            table['width'] += held
            table['packed'] += packed_
            table['fields'] += 1
            if table['width'] > MAX_ROW_BYTES:
                raise UploadError(f'An uploaded table is too wide:  its columns declare more than {MAX_ROW_BYTES:,} bytes a row.')
            if table.get('declared', 0) * table['width'] > MAX_TABLE_BYTES:
                too_big()
        if local in ('BINARY', 'BINARY2'):
            table['binary'] = local
        if local == 'STREAM' and table['binary']:
            table['in_stream'] = True
        if local == 'TR':
            rows[0] += 1
            if rows[0] > MAX_UPLOAD_ROWS:
                # Before the reader builds the table:  it needs some twenty
                # times the file's size in memory to do so.
                too_many()
            if rows[0] % 4096 == 0 and rows[0] * table['width'] > MAX_TABLE_BYTES:
                too_big()
        if local in ('FITS', 'PARQUET'):
            raise UploadError('An uploaded table must hold its rows as TABLEDATA or BINARY, not ' + local + '.')
        if local == 'STREAM' and any(k.rsplit(':', 1)[-1].lower() == 'href' for k in attrs):
            raise UploadError('An uploaded table must hold its own data;  this one points elsewhere for it (STREAM href).')

    def text(data):
        if table['in_stream']:
            table['stream'] += len(data)

    def end(name):
        local = name.rsplit(':', 1)[-1].upper()
        if local == 'STREAM' and table['in_stream']:
            # Rows packed as binary have no TR to count.  Their number is at most the bytes of the stream
            # over the fewest bytes a row can take (in BINARY2 each row begins with a bit for each column).
            table['in_stream'] = False
            least = max(1, table['packed'] + (-(-table['fields'] // 8) if table['binary'] == 'BINARY2' else 0))
            packed_rows = (table['stream'] * 3 // 4) // least
            if packed_rows > MAX_UPLOAD_ROWS:
                too_many()
            if packed_rows * table['width'] > MAX_TABLE_BYTES:
                too_big()

    parser = expat.ParserCreate()
    parser.StartElementHandler = start
    parser.CharacterDataHandler = text
    parser.EndElementHandler = end
    try:
        with open(path, 'rb') as f:
            parser.ParseFile(f)
    except expat.ExpatError as e:
        raise UploadError(f'The uploaded table is not a readable VOTable: {e}')


_TYPE_BYTES = {'boolean': 1, 'bit': 1, 'unsignedbyte': 1, 'short': 2, 'int': 4, 'long': 8, 'char': 1, 'unicodechar': 4,
               'float': 4, 'double': 8, 'floatcomplex': 8, 'doublecomplex': 16}


def _field_bytes(datatype, arraysize):
    """
    (bytes the reader holds for one value of a column, the fewest bytes one takes packed as binary).
    A size left open ("*", "10*") is held as a reference, and packed begins with a count of four bytes.
    """
    one = _TYPE_BYTES.get((datatype or '').strip().lower(), 8)
    packed_one = 2 if (datatype or '').strip().lower() == 'unicodechar' else one
    size = (arraysize or '').strip()
    if not size:
        return one, packed_one
    if size.endswith('*'):
        return 16, 4
    n = 1
    for part in size.lower().split('x'):
        part = part.strip()
        if not part.isdigit():
            return 16, 4
        n *= int(part)
        if n > MAX_ROW_BYTES:
            break
    return one * n, packed_one * n


def read_votable(path):
    """Read an uploaded VOTable into a dict of numpy columns."""

    import numpy as np
    from astropy.io.votable import tree as _votable_tree
    from astropy.table import Table

    check_votable(path)
    # And should a form of address ever get past that check, the reader has
    # nothing to open it with.
    _votable_tree.urllib = _NoFetch

    t = Table.read(path, format='votable')

    if len(t) > MAX_UPLOAD_ROWS:
        raise UploadError(f'An uploaded table may have at most {MAX_UPLOAD_ROWS:,} rows;  this one has {len(t):,}.')

    cols = {}

    for cname in t.colnames:

        col = t[cname]
        data = np.asarray(col.filled() if hasattr(col, 'filled') and col.dtype.kind in 'SUO' else col)
        mask = np.asarray(col.mask) if hasattr(col, 'mask') else None

        if data.dtype.kind in 'SUO':
            data = np.array([v.decode() if isinstance(v, bytes) else str(v) for v in data], dtype=object)
        elif data.dtype.byteorder not in ('=', '|'):
            data = data.astype(data.dtype.newbyteorder('='))

        if data.ndim != 1:
            continue                      # array-valued columns are not uploaded

        cols[cname] = (data, mask if mask is not None and np.ndim(mask) == 1 and mask.any() else None)

    return cols


def to_arrow(cols, take=None, extra=None):

    import pyarrow as pa

    arrays, names = [], []

    for cname, (data, mask) in cols.items():
        if take is not None:
            data = data[take]
            mask = mask[take] if mask is not None else None
        arrays.append(pa.array(data, mask=mask))
        names.append(cname)

    for cname, data in (extra or {}).items():
        arrays.append(pa.array(data))
        names.append(cname)

    return pa.table(arrays, names=names)


# ---------------------------------------------------------------------------
# Query rewriting
# ---------------------------------------------------------------------------

def _qualifier(col):
    col = col.replace('"', '')
    return col.rsplit('.', 1)[0].lower() if '.' in col else ''


def _bare(col):
    return col.replace('"', '').rsplit('.', 1)[-1]


def _merge(values):
    """Sorted unique integers -> list of inclusive (lo, hi) runs."""

    runs = []

    for v in values:
        v = int(v)
        if runs and v == runs[-1][1] + 1:
            runs[-1][1] = v
        else:
            runs.append([v, v])

    return runs


def _distance_sql(lon1, lat1, lon2, lat2):
    # operands parenthesized: a negative literal after "-" would read as a comment
    return ('(2*asin(sqrt(pow(sin(radians((' + lat2 + ')-(' + lat1 + '))/2),2) + '
            'cos(radians((' + lat1 + ')))*cos(radians((' + lat2 + ')))*'
            'pow(sin(radians((' + lon2 + ')-(' + lon1 + '))/2),2))))')


def prepare(adql, uploads, adqlparam):
    """
    Rewrite an ADQL query that uses uploaded tables, before translation.

    uploads    {name: VOTable path}
    adqlparam  the spatial index configuration (mode, level, colname,
               stored_level)

    Returns (adql, context).  Run the returned ADQL through the translator,
    then call finish(sql, context); context['tables'] holds the DuckDB
    temporary tables to create ({name: pyarrow table}).
    """

    context = {'tables': {}, 'xmatch_sql': None}

    aliases = {}                                     # alias (lower) -> upload name

    for m in UPLOAD_REF_RE.finditer(adql):

        name = m.group(1).lower()

        if name not in uploads:
            raise UploadError('Query refers to TAP_UPLOAD.' + m.group(1) + ' but no such table was uploaded.')

        alias = m.group(2)
        if alias and alias.lower() not in _NOT_ALIAS:
            aliases[alias.lower()] = name

        aliases['tap_upload.' + name] = name

    if not aliases:
        return adql, context

    used = set(aliases.values())
    data = {name: read_votable(uploads[name]) for name in used}
    target = {name: 'tap_upload__' + name for name in used}       # temp table per upload

    matches = list(XMATCH_RE.finditer(adql))

    if len(matches) > 1:
        raise UploadError('Only one positional cross-match condition per query is supported.')

    if matches:

        m = matches[0]
        g = [x for x in m.groups() if x is not None]
        plon, plat, clon, clat, radius = g[0], g[1], g[2], g[3], float(g[4])

        point_up = aliases.get(_qualifier(plon))
        circle_up = aliases.get(_qualifier(clon))

        if bool(point_up) == bool(circle_up):
            raise UploadError('A positional cross-match must compare one catalog table with one uploaded table.')

        if radius <= 0:
            raise UploadError('Cross-match radius must be positive.')

        if circle_up:
            upname, ulon, ulat, catlon, catlat = circle_up, clon, clat, plon, plat
        else:
            upname, ulon, ulat, catlon, catlat = point_up, plon, plat, clon, clat

        if str(adqlparam.get('mode', '')).upper() != 'HPX':
            raise UploadError('Cross-match needs a HEALPix (HPX) spatial index configuration.')

        stored = int(adqlparam.get('stored_level') or adqlparam['level'])
        order = int(max(0, min(MAX_XMATCH_ORDER, stored,
                               math.floor(math.log2(58.6 / (4.0 * radius))))))

        cols = data[upname]
        lookup = {c.lower(): c for c in cols}

        try:
            lon = cols[lookup[_bare(ulon).lower()]][0].astype(float)
            lat = cols[lookup[_bare(ulat).lower()]][0].astype(float)
        except KeyError:
            raise UploadError('Uploaded table has no column ' + _bare(ulon) + ' or ' + _bare(ulat) + '.')

        import astropy.units as u
        import numpy as np
        from astropy_healpix import lonlat_to_healpix, neighbours

        nside = 2 ** order
        good = np.flatnonzero(np.isfinite(lon) & np.isfinite(lat) & (np.abs(lat) <= 90))

        cell = np.asarray(lonlat_to_healpix(lon[good] * u.deg, lat[good] * u.deg, nside, order='nested'),
                          dtype=np.int64)
        near = np.asarray(neighbours(cell, nside, order='nested'), dtype=np.int64)      # (8, n)

        cells = np.vstack([cell[None, :], near]).ravel()
        rows = np.tile(good, 9)
        keep = cells >= 0
        cells, rows = cells[keep], rows[keep]

        cellcol = '_xm_cell'
        target[upname] = 'tap_upload__' + upname + '__cells'
        context['tables'][target[upname]] = to_arrow(cols, take=rows, extra={cellcol: cells})

        catq = catlon.replace('"', '').rsplit('.', 1)[0] + '.' if '.' in catlon else ''
        upq = ulon.replace('"', '').rsplit('.', 1)[0]
        if upq.lower().startswith('tap_upload.'):
            upq = target[upname]

        index = catq + adqlparam['colname']
        shift = 2 * (stored - order)

        cond = ('(' + index + ' >> ' + str(shift) + ') = ' + upq + '.' + cellcol + ' AND '
                + _distance_sql(catlon, catlat, upq + '.' + _bare(ulon), upq + '.' + _bare(ulat))
                + ' <= radians(' + repr(radius) + ')')

        porder = min(order, PRUNE_ORDER)
        runs = _merge(np.unique(cells >> (2 * (order - porder))))

        if 0 < len(runs) <= MAX_PRUNE_RANGES:
            s = 2 * (stored - porder)
            cond += ' AND (' + ' OR '.join(
                '(' + index + ' BETWEEN ' + str(lo << s) + ' AND ' + str(((hi + 1) << s) - 1) + ')'
                for lo, hi in runs) + ')'

        context['xmatch_sql'] = '(' + cond + ')'
        context['xmatch'] = {'upload': upname, 'order': order, 'radius': radius,
                             'rows': int(len(good)), 'prune_ranges': len(runs)}

        adql = adql[:m.start()] + PLACEHOLDER + adql[m.end():]

    for name in used:
        if target[name] not in context['tables']:
            context['tables'][target[name]] = to_arrow(data[name])

    adql = re.sub(r'\bTAP_UPLOAD\.(' + _NAME + r')',
                  lambda mm: target.get(mm.group(1).lower(), mm.group(0)), adql, flags=re.IGNORECASE)

    return adql, context


def finish(sql, context):
    """Put the cross-match join condition into the translated SQL."""

    if context.get('xmatch_sql'):

        if not PLACEHOLDER_RE.search(sql):
            raise UploadError('Internal error: cross-match condition was lost in translation.')

        sql = PLACEHOLDER_RE.sub(lambda m: context['xmatch_sql'], sql, count=1)

    return sql
