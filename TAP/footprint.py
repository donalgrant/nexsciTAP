# This code is released with a BSD 3-clause license. License information is at
#   https://github.com/Caltech-IPAC/nexsciTAP/blob/master/LICENSE

"""
Search by extent:  rows whose footprint covers a point or touches a circle.

A catalog row is a point.  A row of an image table (ObsCore) is an area,
its s_region column:  "POLYGON ICRS ra1 dec1 ra2 dec2 ra3 dec3 ra4 dec4",
the four corners of the image in order.  A search for the images at a
position must find the image that covers it, however far its center is.

These ADQL conditions are recognized, with numbers for the positions:

    CONTAINS(POINT('ICRS', lon, lat), s_region) = 1
    INTERSECTS(CIRCLE('ICRS', lon, lat, radius), s_region) = 1
    INTERSECTS(POLYGON('ICRS', lon1, lat1, lon2, lat2, ...), s_region) = 1      a convex polygon
    INTERSECTS(RANGE(lon1, lon2, lat1, lat2), s_region) = 1                     not ADQL:  this service's own,
                                                                                for the image protocol's POS=RANGE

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
# ("\d+\.?\d*" would do, and takes time that grows as the square of a long run of digits:  security review, 11 December 2026.)
_NUM = r'[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?'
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

# A region against the footprint:  INTERSECTS(POLYGON('ICRS', lon1, lat1, ...), s_region) and, this
# service's own, INTERSECTS(RANGE(lon1, lon2, lat1, lat2), s_region), either way round.
_SHAPE = r'(POLYGON|RANGE)\s*\(([^()]*)\)'
_REGION = re.compile(_either_way(r'INTERSECTS\s*\(\s*(?:' + _SHAPE + r'\s*,\s*' + _COLUMN + '|' + _COLUMN + r'\s*,\s*' + _SHAPE + r')\s*\)'), re.I)
MOST_VERTICES = 16
# One condition becomes 2 to 60 thousand characters of SQL, which the engine plans before any of its
# limits can act (60 polygons:  2.4 GB, seen 11 December 2026).  So a query has a few, not any number.
MOST_CONDITIONS = 6
_BEFORE = ('WHERE', 'AND', 'OR', 'NOT', 'ON', 'HAVING', 'WHEN', 'THEN', 'ELSE', 'SELECT', 'BY')
MOST_QUERY = 100_000                # characters of a query looked at here

# What is left in the ADQL for the translator to carry through:  a comparison of two numbers.
_MARK = 975310000
_NAME_CHARS = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_$')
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
    if len(adql) > MOST_QUERY:
        raise FootprintError(f'A query is at most {MOST_QUERY:,} characters.')
    if _MARK_RE.search(adql):                        # the stand-in this module leaves for a condition is its own to write
        raise FootprintError('This query cannot be answered as written (a comparison of two equal numbers beginning 9753).')
    adql = centers(adql, adqlparam)

    def room():
        if len(context['sql']) >= MOST_CONDITIONS:
            raise FootprintError(f'A query has at most {MOST_CONDITIONS} conditions on s_region.')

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
            room()
            lon, lat = _position(system, lon, lat)
            radius = float(radius)
            if not 0 <= radius <= MAX_RADIUS:
                raise FootprintError(f'The radius of a search on s_region is between 0 and {MAX_RADIUS:g} degrees.')
            mark = _MARK + len(context['sql'])
            context['sql'][str(mark)] = _sql('covers' if kind == 'covers' else 'touches', (prefix or '').replace('"', ''),
                                             lon, lat, radius, xcol, ycol, zcol)
            adql = adql[:m.start()] + f'({mark} = {mark})' + adql[m.end():]

    while True:
        m = _REGION.search(adql)
        if not m:
            break
        g = [x for x in m.groups()]
        half = len(g) // 2
        g = g[:half] if any(x is not None for x in g[:half]) else g[half:]           # "1 = f(...)" or "f(...) = 1"
        shape, inside, prefix = (g[0], g[1], g[2]) if g[0] else (g[4], g[5], g[3])    # the region first, or the column first
        room()
        mark = _MARK + len(context['sql'])
        context['sql'][str(mark)] = _region_sql(shape.upper(), inside, (prefix or '').replace('"', ''), xcol, ycol, zcol)
        adql = adql[:m.start()] + f'({mark} = {mark})' + adql[m.end():]

    # A condition written straight after a name ("glob CONTAINS(...)") would leave "glob (...)", a call the
    # check of the statement never saw:  the stand-in must follow something that is not a name.
    # (Read backward from the stand-in.  A pattern searched for from the front took time as the square
    # of a long run of letters anywhere before it:  two seconds for 16,000 of them, in a request anyone
    # may send.  Found by a reviewer that was not Claude, 14 December 2026.)
    for m in _MARK_RE.finditer(adql):
        end = m.start()
        while end > 0 and adql[end - 1].isspace():
            end -= 1
        start = end
        if end > 0 and adql[end - 1] == '"':
            start = end - 1
        else:
            while start > 0 and adql[start - 1] in _NAME_CHARS:
                start -= 1
        before = adql[start:end]
        if before and before.upper() not in _BEFORE:
            raise FootprintError('A condition on s_region stands where a condition belongs:  after WHERE, AND, OR, NOT or a parenthesis.')
    if _OTHER.search(adql):
        raise FootprintError(
            "On s_region this service answers CONTAINS(POINT('ICRS', lon, lat), s_region) = 1, "
            "INTERSECTS(CIRCLE('ICRS', lon, lat, radius), s_region) = 1 and "
            "INTERSECTS(POLYGON('ICRS', lon1, lat1, lon2, lat2, ...), s_region) = 1, with numbers for the positions.")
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
            return '(' + _OPEN + ' AND ' + held[m.group(1)] + ' AND ' + _CLOSE + ')'
        return m.group(0)

    sql = _MARK_RE.sub(put, sql)
    if found != set(held):
        raise FootprintError('A condition on s_region could not be placed in the translated query.')
    return sql


# A condition is placed between two comparisons no query can hold (prepare refuses them), so that it can
# be found again in the SQL by whoever reads the query for its table names, in this process or in the
# one that later runs an async job.
_OPEN, _CLOSE = '(975399998=975399998)', '(975399999=975399999)'
_PLACED = re.compile(re.escape('(' + _OPEN + ' AND ') + r'.*?' + re.escape(' AND ' + _CLOSE + ')'), re.S)


def plain(sql):
    """
    The query with each condition this module placed in it stood for by
    "(1 = 1)", for whoever reads the query for its table names.  A condition
    is thousands of characters that name columns and no table, and the SQL
    parser gives up on a query that holds five of them (seen live, 11
    December 2026:  "No table name found in ADQL query").
    """
    return _PLACED.sub('(1 = 1)', sql)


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
_PARSE = ("(SELECT CASE WHEN regexp_full_match(trim(s), '(?i)POLYGON(\\s+ICRS)?(\\s+[-+0-9.eE]+){8}') "
          "THEN TRY_CAST(regexp_extract_all(regexp_replace(trim(s), '(?i)^POLYGON(\\s+ICRS)?', ''), '[-+0-9.eE]+') AS DOUBLE[]) END AS n)")
_FROM = (f'FROM (SELECT {_VECTORS}, cos(radians(lat)) * cos(radians(lon)) AS px, cos(radians(lat)) * sin(radians(lon)) AS py, '
         f'sin(radians(lat)) AS pz FROM {_PARSE})')



def _exact(kind, column, lon, lat, radius):
    """The exact test as a scalar subquery on one row's s_region."""
    source = _FROM.replace('trim(s)', f'trim({column})').replace('radians(lat)', f'radians({lat!r})').replace('radians(lon)', f'radians({lon!r})')
    if kind == 'covers':
        return f'(SELECT {_INSIDE} {source})'
    return f'(SELECT ({_INSIDE} OR {_NEAR}) {source})'.replace('radians(r)', f'radians({radius!r})')


# A region against a footprint.  The two have something in common when a corner of the footprint is
# in the region, or a corner of the region is in the footprint, or an edge of one crosses an edge of
# the other.  The region is numbers, so everything about it is worked out here and written into the
# SQL as numbers;  only the footprint's corners are columns.

def _numbers(text, what):
    parts = [x.strip() for x in text.split(',')]
    if parts and re.fullmatch(r"'[^']*'", parts[0]):
        if parts[0].strip("'").strip().upper() not in ('', 'ICRS'):
            raise FootprintError('A search on s_region is in ICRS coordinates.')
        parts = parts[1:]
    try:
        values = [float(x) for x in parts]
    except ValueError:
        raise FootprintError(f'{what} on s_region takes numbers for its positions.')
    if not all(math.isfinite(v) for v in values):
        raise FootprintError(f'{what} on s_region takes numbers for its positions.')
    return values


def _unit(v):
    size = math.sqrt(_dot(v, v))
    return (v[0] / size, v[1] / size, v[2] / size)


def polygon_of(values):
    """
    The vertices of a search polygon as unit vectors, counter-clockwise seen from outside the
    sphere, with its bounding circle (center, radius in degrees).  It must be convex.
    """
    if len(values) < 6 or len(values) % 2 or len(values) > 2 * MOST_VERTICES:
        raise FootprintError(f'A polygon is 3 to {MOST_VERTICES} positions, a longitude and a latitude each.')
    if any(abs(lat) > 90 for lat in values[1::2]):
        raise FootprintError('A latitude is between -90 and 90.')
    q = [_vec(lon, lat) for lon, lat in zip(values[::2], values[1::2])]
    n = len(q)
    turns = [_dot(_cross(q[i], q[(i + 1) % n]), q[(i + 2) % n]) for i in range(n)]
    if any(abs(t) < 1e-13 for t in turns) or not (all(t > 0 for t in turns) or all(t < 0 for t in turns)):
        raise FootprintError('A polygon for a search on s_region is convex:  its corners in order round it, no three in a line.')
    if turns[0] < 0:
        q.reverse()
    center = _unit(tuple(sum(v[i] for v in q) for i in range(3)))
    radius = max(math.degrees(math.acos(max(-1.0, min(1.0, _dot(center, v))))) for v in q)
    if radius > MAX_RADIUS or any(_dot(_cross(q[i], q[(i + 1) % n]), center) <= 0 for i in range(n)):
        raise FootprintError(f'A polygon for a search on s_region fits in a circle of {MAX_RADIUS:g} degrees radius.')
    return q, center, radius


def range_of(values):
    """lon1, lon2, lat1, lat2 of a search range, checked."""
    if len(values) != 4:
        raise FootprintError('A range is four numbers:  longitude from and to, latitude from and to.')
    l1, l2, b1, b2 = values
    if not (0 <= l1 <= l2 <= 360 and -90 <= b1 <= b2 <= 90):
        raise FootprintError('A range has longitudes from 0 to 360 and latitudes from -90 to 90, each the smaller first.')
    return l1, l2, b1, b2


def _arc(c, d, normal=None, guard=None):
    """What is needed of the arc from c to d to tell whether another arc crosses it."""
    n = normal or _unit(_cross(c, d))
    return {'n': n, 'a': _cross(n, c), 'b': _cross(d, n), 'g': guard or (c[0] + d[0], c[1] + d[1], c[2] + d[2])}


def _range_arcs(l1, l2, b1, b2):
    """The two meridian sides of a range (none if it goes all the way round)."""
    if l2 - l1 >= 360:
        return []
    arcs = []
    for lon in (l1, l2):
        a = math.radians(lon)
        arcs.append(_arc(_vec(lon, b1), _vec(lon, b2), normal=(math.sin(a), -math.cos(a), 0.0), guard=(math.cos(a), math.sin(a), 0.0)))
    return arcs


def _k(corner, w):
    return f'({corner}x * {w[0]!r} + {corner}y * {w[1]!r} + {corner}z * {w[2]!r})'


def _inside_footprint(point):
    """_INSIDE for a position that is numbers."""
    return _INSIDE.replace('px', f'({point[0]!r})').replace('py', f'({point[1]!r})').replace('pz', f'({point[2]!r})')


def _crossings(arcs):
    """(columns to work out first, the test):  does an edge of the footprint cross one of these arcs?"""
    columns, tests = [], []
    for j, arc in enumerate(arcs):
        for i, corner in enumerate(_CORNERS):
            columns += [f'{_k(corner, arc[w])} AS {w}{j}_{i}' for w in 'nabg']
        for i in range(4):
            u, v = i, (i + 1) % 4
            # Where the edge passes through the arc's plane:  the corner on each side, weighted by the other's distance from it.
            x = {w: f'(abs(n{j}_{v}) * {w}{j}_{u} + abs(n{j}_{u}) * {w}{j}_{v})' for w in 'abg'}
            tests.append(f"(n{j}_{u} * n{j}_{v} <= 0 AND {x['a']} >= 0 AND {x['b']} >= 0 AND {x['g']} > 0)")
    return columns, tests


_TWO_PI = repr(2 * math.pi)


def _parallels(l1, l2, b1, b2):
    """Does an edge of the footprint cross the range's upper or lower side, a circle of latitude?"""
    sides = [repr(math.sin(math.radians(b))) for b in (b1, b2) if abs(b) < 90]
    if not sides:
        return None
    edges = ', '.join("{'ux': %sx, 'uy': %sy, 'uz': %sz, 'vx': %sx, 'vy': %sy, 'vz': %sz}" % (u, u, u, v, v, v) for u, v in _EDGES)
    along = 'TRUE' if l2 - l1 >= 360 else f'(lon BETWEEN {l1!r} AND {l2!r} OR lon + 360 <= {l2!r})'
    # The edge is u cos(t) + w sin(t), t from 0 to the angle between its ends, w at right angles to u
    # toward v.  Its height is uz cos(t) + wz sin(t), which equals the side's at no, one or two t.
    return (f'COALESCE((SELECT bool_or({along}) FROM ('
            '  SELECT ((degrees(atan2(uy * cos(t) + wy * sin(t), ux * cos(t) + wx * sin(t))) + 360) % 360) AS lon FROM ('
            f'   SELECT *, t0 - {_TWO_PI} * floor(t0 / {_TWO_PI}) AS t FROM ('
            '     SELECT *, atan2(wz, uz) + sg * acos(least(greatest(h / rr, -1), 1)) AS t0 FROM ('
            '       SELECT *, sqrt(uz * uz + wz * wz) AS rr FROM ('
            '         SELECT *, (vx - ux * c) / q AS wx, (vy - uy * c) / q AS wy, (vz - uz * c) / q AS wz, acos(least(greatest(c, -1), 1)) AS th FROM ('
            '           SELECT *, sqrt(greatest(1 - c * c, 1e-300)) AS q FROM ('
            f'             SELECT *, ux * vx + uy * vy + uz * vz AS c FROM (SELECT unnest([{edges}], recursive := true))))),'
            f"       (SELECT unnest([{', '.join(sides)}]) AS h), (SELECT unnest([1.0, -1.0]) AS sg)"
            '     ) WHERE rr > 0 AND abs(h) <= rr'
            '   )) WHERE t <= th + 1e-12)), FALSE)')


def _region_sql(shape, inside, prefix, xcol, ycol, zcol):
    """The condition for a polygon or a range, in the engine's SQL."""
    column = prefix + 's_region'
    tests = []

    if shape == 'POLYGON':
        q, center, radius = polygon_of(_numbers(inside, 'A polygon'))
        n = len(q)
        arcs = [_arc(q[j], q[(j + 1) % n]) for j in range(n)]
        whole = tuple(sum(v[i] for v in q) for i in range(3))
        # A corner of the footprint in the polygon:  on the inner side of every edge.
        tests += ['(' + ' AND '.join(f'n{j}_{i} >= 0' for j in range(n)) + f' AND {_k(corner, whole)} > 0)'
                  for i, corner in enumerate(_CORNERS)]
        points = q
    else:
        l1, l2, b1, b2 = range_of(_numbers(inside, 'A range'))
        arcs = _range_arcs(l1, l2, b1, b2)
        if l2 - l1 < 180:
            center = _vec((l1 + l2) / 2, (b1 + b2) / 2)
            points = [_vec(lon, lat) for lon in (l1, l2) for lat in (b1, b2)]
            radius = max(math.degrees(math.acos(max(-1.0, min(1.0, _dot(center, v))))) for v in points)
        else:
            center, radius = (1.0, 0.0, 0.0), 180.0                 # too wide for a first test:  every row gets the exact one
            points = [_vec(lon, lat) for lon in (l1, (l1 + l2) / 2, l2) for lat in (b1, b2)]
        within = 'TRUE' if l2 - l1 >= 360 else '(lon BETWEEN {0!r} AND {1!r} OR lon + 360 <= {1!r})'.format(l1, l2)
        # A corner of the footprint in the range, by its own longitude and latitude.
        tests += [f'(n[{2 * i + 2}] BETWEEN {b1!r} AND {b2!r} AND ' + within.replace('lon', f'(((n[{2 * i + 1}] % 360) + 360) % 360)') + ')'
                  for i in range(4)]
        level = _parallels(l1, l2, b1, b2)
        if level:
            tests.append(level)

    tests += [_inside_footprint(v) for v in points]
    columns, crossing = _crossings(arcs)
    tests += crossing

    source = f'FROM (SELECT * {"".join(", " + c for c in columns)} FROM (SELECT {_VECTORS}, n FROM {_PARSE}))'.replace('trim(s)', f'trim({column})')
    exact = '(SELECT (' + ' OR '.join(tests) + f') {source})'
    dot = ' + '.join(f'{prefix}{c} * {v!r}' for c, v in zip((xcol, ycol, zcol), center))
    reach = f'cos(radians(least({prefix}s_fov / 2 + {radius + 1e-5!r}, 180)))'
    return f'(({dot}) >= {reach} AND {exact})'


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


def _crosses(u, v, arc):
    su, sv = _dot(arc['n'], u), _dot(arc['n'], v)
    if su * sv > 0:
        return False
    x = tuple(abs(sv) * u[i] + abs(su) * v[i] for i in range(3))
    return _dot(x, arc['a']) >= 0 and _dot(x, arc['b']) >= 0 and _dot(x, arc['g']) > 0


def meets_polygon(corners, values):
    """Has the footprint anything in common with the polygon (lon1, lat1, lon2, lat2, ...)?"""
    q, center, radius = polygon_of(list(values))
    n, v = len(q), [_vec(*c) for c in corners]
    arcs = [_arc(q[j], q[(j + 1) % n]) for j in range(n)]
    whole = tuple(sum(p[i] for p in q) for i in range(3))
    if any(all(_dot(a['n'], k) >= 0 for a in arcs) and _dot(k, whole) > 0 for k in v):
        return True
    if any(covers(corners, math.degrees(math.atan2(p[1], p[0])), math.degrees(math.asin(max(-1.0, min(1.0, p[2]))))) for p in q):
        return True
    return any(_crosses(v[i], v[(i + 1) % 4], a) for i in range(4) for a in arcs)


def meets_range(corners, l1, l2, b1, b2):
    """Has the footprint anything in common with the range of longitude l1 to l2 and latitude b1 to b2?"""
    l1, l2, b1, b2 = range_of([l1, l2, b1, b2])
    full = l2 - l1 >= 360

    def along(lon):
        lon %= 360.0
        return full or l1 <= lon <= l2 or lon + 360 <= l2

    if any(b1 <= lat <= b2 and along(lon) for lon, lat in corners):
        return True
    lons = (l1, l2) if l2 - l1 < 180 else (l1, (l1 + l2) / 2, l2)
    if any(covers(corners, lon, lat) for lon in lons for lat in (b1, b2)):
        return True
    v = [_vec(*c) for c in corners]
    if any(_crosses(v[i], v[(i + 1) % 4], a) for i in range(4) for a in _range_arcs(l1, l2, b1, b2)):
        return True
    for i in range(4):
        u, w2 = v[i], v[(i + 1) % 4]
        c = _dot(u, w2)
        q = math.sqrt(max(1 - c * c, 1e-300))
        w = tuple((w2[j] - u[j] * c) / q for j in range(3))
        th, rr = math.acos(max(-1.0, min(1.0, c))), math.hypot(u[2], w[2])
        for b in (b1, b2):
            h = math.sin(math.radians(b))
            if abs(b) >= 90 or rr <= 0 or abs(h) > rr:
                continue
            for sg in (1.0, -1.0):
                t = (math.atan2(w[2], u[2]) + sg * math.acos(max(-1.0, min(1.0, h / rr)))) % (2 * math.pi)
                if t <= th + 1e-12 and along(math.degrees(math.atan2(u[1] * math.cos(t) + w[1] * math.sin(t), u[0] * math.cos(t) + w[0] * math.sin(t)))):
                    return True
    return False
