# This code is released with a BSD 3-clause license. License information is at
#   https://github.com/Caltech-IPAC/nexsciTAP/blob/master/LICENSE

"""
The image protocol:  IVOA Simple Image Access 2.0, over ivoa.obscore.

A client that knows nothing of this service asks it for images with a few
parameters (POS, BAND, TIME, ...).  Each request is turned into one ADQL
query on ivoa.obscore (tools/make_duckdb_catalog.py), which the service
then answers as it answers any synchronous TAP query:  the same limits,
the same record, the same VOTable.  Nothing here touches the database.

    /sia/query?POS=CIRCLE 85.4 -2.3 0.1&BAND=1e-6 1e-5&COLLECTION=HOPS

Values of one parameter are alternatives;  different parameters must all
hold.  POS is answered by footprint (TAP/footprint.py):  an image is
returned when the circle touches it, wherever its center is.

POS may be a CIRCLE, a RANGE of longitude and latitude, or a convex POLYGON.
"""

import math
import os
import re
from decimal import Decimal

from TAP import footprint

STANDARD_ID = 'ivo://ivoa.net/std/SIA#query-2.0'
TABLE = 'ivoa.obscore'
MOST_VALUES = 20            # of one parameter
MOST_POS = 4                # of POS:  each becomes thousands of characters of SQL (TAP/footprint.py)
MOST_TEXT = 200             # characters of one value


class SiaError(Exception):
    pass


def served(connectInfo):
    """The image tables ivoa.obscore is made of;  empty if the service has none."""
    try:
        with open(str(connectInfo.get('db')) + '.obscore') as f:
            return [line.strip() for line in f if line.strip()]
    except (OSError, TypeError):
        return []


def public(connectInfo):
    """
    The public image tables of ivoa.obscore:  the capabilities name ObsCore
    only if there is one, so a service whose collections are all private does
    not say it has any (security review of 12 December 2026, item 5).  A
    catalog made before that keeps no such list:  then all of them.
    """
    try:
        with open(str(connectInfo.get('db')) + '.obscore.public') as f:
            return [line.strip() for line in f if line.strip()]
    except FileNotFoundError:
        return served(connectInfo)
    except (OSError, TypeError):
        return []


def columns():
    """ObsCore's columns, in its order:  what a query returns."""
    return ['dataproduct_type', 'calib_level', 'obs_collection', 'obs_id', 'obs_publisher_did',
            'access_url', 'access_format', 'access_estsize', 'target_name',
            's_ra', 's_dec', 's_fov', 's_region', 's_resolution', 's_xel1', 's_xel2',
            't_min', 't_max', 't_exptime', 't_resolution', 't_xel',
            'em_min', 'em_max', 'em_res_power', 'em_xel', 'o_ucd', 'pol_states', 'pol_xel',
            'facility_name', 'instrument_name']


def _number(text, name):
    try:
        value = float(text)
    except ValueError:
        raise SiaError(f'{name}:  "{text}" is not a number.')
    if math.isnan(value):
        raise SiaError(f'{name}:  "{text}" is not a number.')
    return value


def _literal(value):
    """A number as ADQL takes it:  plain digits, no exponent."""
    return format(Decimal(repr(float(value))), 'f')


def _interval(text, name):
    """'lo hi', or one value for both;  -Inf and +Inf leave a side open (None)."""
    parts = text.split()
    if len(parts) == 1:
        parts = parts * 2
    if len(parts) != 2:
        raise SiaError(f'{name} takes one value, or two for an interval:  "{text}".')
    lo, hi = (_number(p, name) for p in parts)
    if lo > hi:
        raise SiaError(f'{name}:  the first value of "{text}" is larger than the second.')
    return (None if math.isinf(lo) else lo), (None if math.isinf(hi) else hi)


def _overlaps(low_column, high_column, lo, hi):
    """The row's interval [low_column, high_column] has something in common with [lo, hi]."""
    tests = []
    if hi is not None:
        tests.append(f'{low_column} <= {_literal(hi)}')
    if lo is not None:
        tests.append(f'{high_column} >= {_literal(lo)}')
    return ' AND '.join(tests) or f'{low_column} IS NOT NULL'


def _within(column, lo, hi):
    return _overlaps(column, column, lo, hi)


def _text(value, name):
    if len(value) > MOST_TEXT or any(ord(c) < 32 for c in value):
        raise SiaError(f'{name}:  a value of at most {MOST_TEXT} printable characters.')
    return "'" + value.replace("'", "''") + "'"


def _pos(text):
    parts = text.split()
    shape = parts[0].upper() if parts else ''
    try:
        if shape == 'CIRCLE' and len(parts) == 4:
            lon, lat, radius = (_number(p, 'POS') for p in parts[1:])
            if not (0 <= lon <= 360 and -90 <= lat <= 90):
                raise SiaError(f'POS:  longitude is 0 to 360 and latitude -90 to 90:  "{text}".')
            if not 0 <= radius <= footprint.MAX_RADIUS:
                raise SiaError(f'POS:  the radius is between 0 and {footprint.MAX_RADIUS:g} degrees.')
            return f"INTERSECTS(CIRCLE('ICRS', {_literal(lon)}, {_literal(lat)}, {_literal(radius)}), s_region) = 1"
        if shape == 'RANGE' and len(parts) == 5:
            # An open side (-Inf, +Inf) is the edge of the sky.
            edges = (0.0, 360.0, -90.0, 90.0)
            values = [edge if math.isinf(v) else v for v, edge in zip((_number(p, 'POS') for p in parts[1:]), edges)]
            footprint.range_of(values)
            return 'INTERSECTS(RANGE(' + ', '.join(_literal(v) for v in values) + '), s_region) = 1'
        if shape == 'POLYGON' and len(parts) >= 7:
            values = [_number(p, 'POS') for p in parts[1:]]
            if not all(math.isfinite(v) for v in values):
                raise SiaError(f'POS:  a polygon is numbers:  "{text}".')
            footprint.polygon_of(values)
            return "INTERSECTS(POLYGON('ICRS', " + ', '.join(_literal(v) for v in values) + '), s_region) = 1'
    except footprint.FootprintError as e:
        raise SiaError('POS:  ' + str(e).replace(' for a search on s_region', '').replace(' on s_region', ''))
    raise SiaError('POS is CIRCLE longitude latitude radius, RANGE longitude1 longitude2 latitude1 latitude2, '
                   f'or POLYGON longitude1 latitude1 longitude2 latitude2 ..., in degrees:  "{text}".')


def _pol(value):
    if not value.replace('+', '').replace('-', '').isalnum() or len(value) > 8:
        raise SiaError(f'POL:  "{value}" is not a polarization state.')
    return f"pol_states LIKE '%/{value}/%'"


_INTERVALS = {      # parameter:  how a row's columns meet an interval
    'BAND': lambda lo, hi: _overlaps('em_min', 'em_max', lo, hi),
    'TIME': lambda lo, hi: _overlaps('t_min', 't_max', lo, hi),
    'FOV': lambda lo, hi: _within('s_fov', lo, hi),
    'SPATRES': lambda lo, hi: _within('s_resolution', lo, hi),
    'SPECRP': lambda lo, hi: _within('em_res_power', lo, hi),
    'EXPTIME': lambda lo, hi: _within('t_exptime', lo, hi),
    'TIMERES': lambda lo, hi: _within('t_resolution', lo, hi),
}
_TEXTS = {'ID': 'obs_publisher_did', 'COLLECTION': 'obs_collection', 'FACILITY': 'facility_name',
          'INSTRUMENT': 'instrument_name', 'DPTYPE': 'dataproduct_type', 'TARGET': 'target_name',
          'FORMAT': 'access_format'}
_VOTABLE = ('', 'votable', 'application/x-votable+xml', 'text/xml', 'votable/td', 'application/x-votable+xml;serialization=tabledata')


def request(pairs):
    """
    The TAP request that answers an image request.

    pairs:  the request's parameters as (name, value), in any case and
    order, repeated names allowed.  Returns the parameters of a synchronous
    TAP query, as a dict.  Raises SiaError with a message for the client.
    """
    given = {}
    for name, value in pairs:
        if value is not None and value.strip() != '':
            given.setdefault(name.upper(), []).append(value.strip())

    where, maxrec = [], None

    for name, values in given.items():

        most = MOST_POS if name == 'POS' else MOST_VALUES
        if len(values) > most:
            raise SiaError(f'{name}:  at most {most} values.')

        if name == 'POS':
            tests = [_pos(v) for v in values]
        elif name in _INTERVALS:
            tests = [_INTERVALS[name](*_interval(v, name)) for v in values]
        elif name in _TEXTS:
            tests = [f'{_TEXTS[name]} = {_text(v, name)}' for v in values]
        elif name == 'POL':
            tests = [_pol(v) for v in values]
        elif name == 'CALIB':
            for v in values:
                if v not in ('0', '1', '2', '3', '4'):
                    raise SiaError(f'CALIB is 0 to 4:  "{v}".')
            tests = [f'calib_level = {v}' for v in values]
        elif name == 'MAXREC':
            if len(values) != 1 or not (values[0].isascii() and values[0].isdigit()):
                raise SiaError('MAXREC is one whole number.')
            maxrec = int(values[0])
            continue
        elif name == 'RESPONSEFORMAT':
            if len(values) != 1 or values[0].lower() not in _VOTABLE:
                raise SiaError('This service answers an image request with a VOTable (RESPONSEFORMAT=votable).')
            continue
        else:
            continue                    # a parameter this service does not know is ignored, as the standard says

        where.append(tests[0] if len(tests) == 1 else '(' + ' OR '.join(f'({t})' for t in tests) + ')')

    adql = 'SELECT ' + ', '.join(columns()) + ' FROM ' + TABLE
    if where:
        adql += ' WHERE ' + ' AND '.join(where)

    out = {'REQUEST': 'doQuery', 'LANG': 'ADQL', 'FORMAT': 'votable', 'QUERY': adql}
    if maxrec is not None:
        out['MAXREC'] = str(maxrec)
    return out


# What a client may send, for the service's description of itself (DALI's "self-describing service"):
# (name, datatype, arraysize, xtype, unit, what it is, the column whose values are its choices).
_PARAMS = (
    ('POS', 'char', '*', None, None, 'A region the images must touch:  CIRCLE lon lat radius, RANGE lon1 lon2 lat1 lat2, '
     'or POLYGON lon1 lat1 lon2 lat2 ..., in degrees (ICRS)', None),
    ('BAND', 'double', '2', 'interval', 'm', 'Wavelengths the images must overlap', None),
    ('TIME', 'double', '2', 'interval', 'd', 'Times (MJD) the images must overlap', None),
    ('POL', 'char', '*', None, None, 'A polarization state the images must have', None),
    ('FOV', 'double', '2', 'interval', 'deg', 'The size of the field of view', None),
    ('SPATRES', 'double', '2', 'interval', 'arcsec', 'The spatial resolution', None),
    ('SPECRP', 'double', '2', 'interval', None, 'The spectral resolving power', None),
    ('EXPTIME', 'double', '2', 'interval', 's', 'The exposure time', None),
    ('TIMERES', 'double', '2', 'interval', 's', 'The time resolution', None),
    ('ID', 'char', '*', None, None, 'The identifier of an image (obs_publisher_did)', None),
    ('COLLECTION', 'char', '*', None, None, 'The collection', 'obs_collection'),
    ('FACILITY', 'char', '*', None, None, 'The telescope or facility', 'facility_name'),
    ('INSTRUMENT', 'char', '*', None, None, 'The instrument', 'instrument_name'),
    ('DPTYPE', 'char', '*', None, None, 'The kind of data product', 'dataproduct_type'),
    ('CALIB', 'int', '*', None, None, 'The calibration level, 0 to 4', 'calib_level'),
    ('TARGET', 'char', '*', None, None, 'The name of the target', None),
    ('FORMAT', 'char', '*', None, None, 'The format of the file', 'access_format'),
    ('MAXREC', 'int', None, None, None, 'The most rows to return', None),
    ('RESPONSEFORMAT', 'char', '*', None, None, 'The format of the answer:  votable', None),
)
CHOICE_COLUMNS = tuple(p[6] for p in _PARAMS if p[6])
MOST_CHOICES = 200


def self_description(base, choices=None):
    """
    The resource in which the service says what may be asked of it, for
    the end of an answer with no rows (MAXREC=0).  A portal builds its
    search form from it (Firefly's image-search panel).  `choices` is
    {column: [values]} for the parameters that have a list to choose from.
    """
    from xml.sax.saxutils import escape, quoteattr
    out = ['  <RESOURCE type="meta" utype="adhoc:this">',
           '    <DESCRIPTION>What may be asked of this image search (IVOA Simple Image Access 2.0)</DESCRIPTION>',
           f'    <PARAM name="standardID" datatype="char" arraysize="*" value={quoteattr(STANDARD_ID)}/>',
           f'    <PARAM name="accessURL" datatype="char" arraysize="*" value={quoteattr(base + "/sia/query")}/>',
           '    <GROUP name="inputParams">']
    for name, datatype, arraysize, xtype, unit, about, column in _PARAMS:
        attrs = f'name="{name}" datatype="{datatype}"' + (f' arraysize="{arraysize}"' if arraysize else '') \
            + (f' xtype="{xtype}"' if xtype else '') + (f' unit="{unit}"' if unit else '') + ' value=""'
        out.append(f'      <PARAM {attrs}>')
        out.append(f'        <DESCRIPTION>{escape(about)}</DESCRIPTION>')
        values = [str(v) for v in (choices or {}).get(column, []) if v is not None and not re.search(r'[\x00-\x1f]', str(v))]
        if values:
            out.append('        <VALUES type="actual">')
            out += [f'          <OPTION value={quoteattr(v)}/>' for v in values[:MOST_CHOICES]]
            out.append('        </VALUES>')
        out.append('      </PARAM>')
    out += ['    </GROUP>', '  </RESOURCE>', '']
    return '\n'.join(out)


def describe_self(path, base, choices=None):
    """Add the self-description to a finished VOTable answer.  True if it was added;  any other file is left as it is."""
    end = b'</VOTABLE>\n'
    try:
        with open(path, 'r+b') as f:
            size = f.seek(0, os.SEEK_END)
            if size < len(end) or size > 4 * 1024 * 1024:
                return False
            f.seek(0)
            body = f.read()
            if not body.endswith(end) or b'<VOTABLE' not in body[:2000]:
                return False
            # Before any other descriptor (the one that says where an image's links are had):  a portal
            # takes the first it finds for the description of the service (Firefly 2026.4.1, seen live).
            at = body.find(b'  <RESOURCE type="meta"')
            at = at if at >= 0 else size - len(end)
            f.seek(at)
            f.truncate()
            f.write(self_description(base, choices).encode('utf-8') + body[at:])
            return True
    except OSError:
        return False


def capability(base):
    """This endpoint's entry in the capabilities document."""
    return ('  <!-- Image search (IVOA Simple Image Access 2.0) over ivoa.obscore -->\n'
            f'  <capability standardID="{STANDARD_ID}">\n'
            '    <interface xsi:type="vod:ParamHTTP" role="std" version="2.0">\n'
            f'      <accessURL use="base">{base}/sia/query</accessURL>\n'
            '    </interface>\n'
            '  </capability>\n')


DATA_MODEL = '    <dataModel ivo-id="ivo://ivoa.net/std/ObsCore#core-1.1">ObsCore-1.1</dataModel>'
