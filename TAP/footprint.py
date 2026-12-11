# This code is released with a BSD 3-clause license. License information is at
#   https://github.com/Caltech-IPAC/nexsciTAP/blob/master/LICENSE

"""
Search by extent:  rows whose footprint covers a point or touches a circle.

A catalog row is a point.  A row of an image table (ObsCore) is an area,
its s_region column:  "POLYGON ICRS ra1 dec1 ra2 dec2 ra3 dec3 ra4 dec4",
the four corners of the image in order.  A search for the images at a
position must find the image that covers it, however far its center is.

Two ADQL conditions are recognized, with numbers for the position:

    CONTAINS(POINT('ICRS', lon, lat), s_region) = 1
    INTERSECTS(CIRCLE('ICRS', lon, lat, radius), s_region) = 1

(the coordinate system may be left out, the two arguments of INTERSECTS may
come in either order, "= 1" may be written "1 =" or left out, and the
column may carry a table name or alias).  The ADQL translator knows
neither, so each is taken out of the query before translation, a
placeholder left in its place, and put back afterward as SQL, as an
uploaded cross-match is (TAP/tapupload.py):

  1.  a cheap test on every row:  the row's center, which the service has
      as a unit vector, is within the search radius plus half the row's
      s_fov, the diameter of the circle that bounds the footprint;
  2.  the exact test on the rows that pass:  the position is on the inner
      side of the four great-circle edges of the footprint, or, for a
      circle, the circle reaches an edge or a corner.

The exact test is plain SQL, a subquery on the row's s_region (_exact below).
A row whose s_region is not four corners written as above is never
returned by these conditions.  The spatial index is not used:  an image
table has a row for each image, thousands or millions and not hundreds of
millions, and the first test on a million rows takes a fraction of a
second.

Footprints are taken as the convex region between their four corners,
with great-circle edges.  The tests are right for footprints up to about
60 degrees across;  an image is far smaller.
"""

import math
import re

_NAME = r'[A-Za-z_][A-Za-z0-9_]*'
_NUM = r'[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?'
_SYS = r"(?:'([^']*)'\s*,\s*)?"
_COLUMN = r'((?:' + _NAME + r'\.)*)"?s_region"?'
_POINT = r'POINT\s*\(\s*' + _SYS + '(' + _NUM + r')\s*,\s*(' + _NUM + r')\s*\)'
_CIRCLE = r'CIRCLE\s*\(\s*' + _SYS + '(' + _NUM + r')\s*,\s*(' + _NUM + r')\s*,\s*(' + _NUM + r')\s*\)'

_COVERS = r'CONTAINS\s*\(\s*' + _POINT + r'\s*,\s*' + _COLUMN + r'\s*\)'
_TOUCHES_A = r'INTERSECTS\s*\(\s*' + _CIRCLE + r'\s*,\s*' + _COLUMN + r'\s*\)'
_TOUCHES_B = r'INTERSECTS\s*\(\s*' + _COLUMN + r'\s*,\s*' + _CIRCLE + r'\s*\)'


def _either_way(geometry):
    return r'(?:1\s*=\s*' + geometry + r'|' + geometry + r'(?:\s*=\s*1)?)'


# Each alternative of each pattern has the same groups, in the same order.
_PATTERNS = (('covers', re.compile(_either_way(_COVERS), re.I)),
             ('touches', re.compile(_either_way(_TOUCHES_A), re.I)),
             ('touches_b', re.compile(_either_way(_TOUCHES_B), re.I)))

# What is left in the ADQL for the translator to carry through:  a comparison of two numbers.
_MARK = 975310000
_MARK_RE = re.compile(r'\(\s*(9753\d{5})\s*=\s*\1\s*\)')

# Any other use of s_region in a geometry function is one this service cannot answer.
_OTHER = re.compile(r'\b(CONTAINS|INTERSECTS)\s*\((?:[^()]|\([^()]*\))*\bs_region\b', re.I)

MAX_RADIUS = 60.0       # degrees:  a search circle larger than this is not a search


class FootprintError(Exception):
    pass


def _position(system, lon, lat):
    if system is not None and system.strip().upper() not in ('', 'ICRS'):
        raise FootprintError("A search on s_region takes ICRS positions, not '" + system.strip()[:20] + "'.")
    lon, lat = float(lon), float(lat)
    if not (math.isfinite(lon) and math.isfinite(lat) and abs(lat) <= 90):
        raise FootprintError('The position of a search on s_region is a longitude and a latitude between -90 and 90.')
    return lon % 360.0, lat


def _sql(kind, prefix, lon, lat, radius, xcol, ycol, zcol):
    """The condition in the engine's SQL:  the cheap test on the center, then the exact one on the footprint."""
    a, d = math.radians(lon), math.radians(lat)
    p = (math.cos(d) * math.cos(a), math.cos(d) * math.sin(a), math.sin(d))
    dot = ' + '.join(f'{prefix}{c} * {v!r}' for c, v in zip((xcol, ycol, zcol), p))
    # Half the bounding diameter, the radius, and a hair for rounding (0.04 arcsec).
    reach = f'cos(radians(least({prefix}s_fov / 2 + {radius + 1e-5!r}, 180)))'
    exact = _exact(kind, prefix + 's_region', lon, lat, radius)
    return f'(({dot}) >= {reach} AND {exact})'


# ObsCore's names for the center of an image.  The service indexes a table by
# its position columns (ra, dec), which an image table has beside these with
# the same values, so a cone search written the standard's way,
# POINT('ICRS', s_ra, s_dec), is one on the indexed columns.
_CENTER = re.compile(r'(POINT\s*\(\s*' + r"(?:'[^']*'\s*,\s*)?" + r')((?:' + _NAME + r'\.)*)"?s_ra"?(\s*,\s*)((?:'
                     + _NAME + r'\.)*)"?s_dec"?(\s*\))', re.I)


def centers(adql, adqlparam):
    """POINT(s_ra, s_dec) written as a point of the indexed position columns."""
    racol, deccol = (adqlparam.get(k) or d for k, d in (('racol', 'ra'), ('deccol', 'dec')))
    return _CENTER.sub(lambda m: m.group(1) + m.group(2) + racol + m.group(3) + m.group(4) + deccol + m.group(5), adql)


def prepare(adql, adqlparam):
    """
    Take the conditions on footprints out of an ADQL query, before it is
    translated.  Returns (adql, context);  after translation call
    finish(sql, context).
    """
    context = {'sql': {}}
    xcol, ycol, zcol = (adqlparam.get(k) or k[0] for k in ('xcol', 'ycol', 'zcol'))
    adql = centers(adql, adqlparam)

    for kind, pattern in _PATTERNS:
        while True:
            m = pattern.search(adql)
            if not m:
                break
            g = [x for x in m.groups()]
            half = len(g) // 2
            g = g[:half] if any(x is not None for x in g[:half]) else g[half:]       # "1 = f(...)" or "f(...) = 1"
            if kind == 'covers':
                system, lon, lat, prefix = g
                radius = 0.0
            elif kind == 'touches':
                system, lon, lat, radius, prefix = g
            else:
                prefix, system, lon, lat, radius = g
            lon, lat = _position(system, lon, lat)
            radius = float(radius)
            if not 0 <= radius <= MAX_RADIUS:
                raise FootprintError(f'The radius of a search on s_region is between 0 and {MAX_RADIUS:g} degrees.')
            mark = _MARK + len(context['sql'])
            context['sql'][str(mark)] = _sql('covers' if kind == 'covers' else 'touches', (prefix or '').replace('"', ''),
                                             lon, lat, radius, xcol, ycol, zcol)
            adql = adql[:m.start()] + f'({mark} = {mark})' + adql[m.end():]

    if _OTHER.search(adql):
        raise FootprintError(
            "On s_region this service answers CONTAINS(POINT('ICRS', lon, lat), s_region) = 1 and "
            "INTERSECTS(CIRCLE('ICRS', lon, lat, radius), s_region) = 1, with numbers for the position.")
    return adql, context


def finish(sql, context):
    """Put the conditions on footprints into the translated SQL."""
    held = context.get('sql') or {}
    if not held:
        return sql
    found = set()

    def put(m):
        if m.group(1) in held:
            found.add(m.group(1))
            return held[m.group(1)]
        return m.group(0)

    sql = _MARK_RE.sub(put, sql)
    if found != set(held):
        raise FootprintError('A condition on s_region could not be placed in the translated query.')
    return sql


# The exact tests.  Each reads the corners once, in a subquery on the row's s_region, as unit
# vectors (k1 to k4), with the position (p);  the test itself is then arithmetic on those columns.

def _d(u, v):
    return f'({u}x * {v}x + {u}y * {v}y + {u}z * {v}z)'


def _side(u, v):
    """Which side of the great circle through u and v the position is on:  (u cross v) dot p."""
    return (f'(({u}y * {v}z - {u}z * {v}y) * px + ({u}z * {v}x - {u}x * {v}z) * py + ({u}x * {v}y - {u}y * {v}x) * pz)')


_CORNERS = ('k1', 'k2', 'k3', 'k4')          # not a, b, c, d:  "by" is a word of SQL
_EDGES = tuple((_CORNERS[i], _CORNERS[(i + 1) % 4]) for i in range(4))
# On the inner side of all four edges, whichever way round the corners are given;  and on the
# footprint's side of the sky, since the point opposite it passes that test too.
_INSIDE = ('(((' + ' AND '.join(_side(u, v) + ' >= 0' for u, v in _EDGES) + ') OR ('
           + ' AND '.join(_side(u, v) + ' <= 0' for u, v in _EDGES) + ')) AND ('
           + ' + '.join(_d('p', u) for u in _CORNERS) + ') > 0)')
# Is the position within r of the arc from u to v?  Within r of its end u;  or within r of its
# great circle and beside the arc, not beyond an end.
_NEAR = ' OR '.join(
    f"({_d('p', u)} >= cos(radians(r)) OR ({_d('p', u)} + {_d('p', v)} > 0 AND {_d('p', v)} >= {_d('p', u)} * {_d(u, v)} AND {_d('p', u)} >= {_d('p', v)} * {_d(u, v)} "
    f"AND abs({_side(u, v)}) <= sin(radians(r)) * sqrt(greatest(1 - {_d(u, v)} * {_d(u, v)}, 0))))" for u, v in _EDGES)
_VECTORS = ', '.join(
    f'cos(radians(n[{2 * i + 2}])) * cos(radians(n[{2 * i + 1}])) AS {u}x, cos(radians(n[{2 * i + 2}])) * sin(radians(n[{2 * i + 1}])) AS {u}y, '
    f'sin(radians(n[{2 * i + 2}])) AS {u}z' for i, u in enumerate(_CORNERS))
_FROM = (f'FROM (SELECT {_VECTORS}, cos(radians(lat)) * cos(radians(lon)) AS px, cos(radians(lat)) * sin(radians(lon)) AS py, '
         "sin(radians(lat)) AS pz FROM (SELECT CASE WHEN regexp_full_match(trim(s), '(?i)POLYGON(\\s+ICRS)?(\\s+[-+0-9.eE]+){8}') "
         "THEN TRY_CAST(regexp_extract_all(regexp_replace(trim(s), '(?i)^POLYGON(\\s+ICRS)?', ''), '[-+0-9.eE]+') AS DOUBLE[]) END AS n))")



def _exact(kind, column, lon, lat, radius):
    """The exact test as a scalar subquery on one row's s_region."""
    source = _FROM.replace('trim(s)', f'trim({column})').replace('radians(lat)', f'radians({lat!r})').replace('radians(lon)', f'radians({lon!r})')
    if kind == 'covers':
        return f'(SELECT {_INSIDE} {source})'
    return f'(SELECT ({_INSIDE} OR {_NEAR}) {source})'.replace('radians(r)', f'radians({radius!r})')


# The same two tests in plain Python, for the ingest's search test and the unit tests to compare with.

def _vec(lon, lat):
    a, d = math.radians(lon), math.radians(lat)
    return (math.cos(d) * math.cos(a), math.cos(d) * math.sin(a), math.sin(d))


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def corners_of(s_region):
    """The four corners of an s_region as (lon, lat) pairs, or None."""
    m = re.fullmatch(r'(?i)POLYGON(?:\s+ICRS)?((?:\s+[-+0-9.eE]+){8})', (s_region or '').strip())
    if not m:
        return None
    try:
        n = [float(x) for x in m.group(1).split()]
    except ValueError:
        return None
    return [(n[i], n[i + 1]) for i in range(0, 8, 2)]


def covers(corners, lon, lat):
    v, p = [_vec(*c) for c in corners], _vec(lon, lat)
    sides = [_dot(_cross(v[i], v[(i + 1) % 4]), p) for i in range(4)]
    return (all(s >= 0 for s in sides) or all(s <= 0 for s in sides)) and sum(_dot(p, c) for c in v) > 0


def touches(corners, lon, lat, radius):
    if covers(corners, lon, lat):
        return True
    v, p = [_vec(*c) for c in corners], _vec(lon, lat)
    r = math.radians(radius)
    for i in range(4):
        a, b = v[i], v[(i + 1) % 4]
        pa, pb, ab = _dot(p, a), _dot(p, b), _dot(a, b)
        if pa >= math.cos(r):
            return True
        if pa + pb > 0 and pb >= pa * ab and pa >= pb * ab and abs(_dot(_cross(a, b), p)) <= math.sin(r) * math.sqrt(max(1 - ab * ab, 0)):
            return True
    return False
