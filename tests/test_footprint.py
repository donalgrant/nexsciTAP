"""Search by extent (TAP/footprint.py):  the images whose footprint covers a position or touches a circle."""
import math
import random
import subprocess
import sys
from pathlib import Path

import pytest

from TAP import footprint as fp

REPO = Path(__file__).resolve().parent.parent
NAMES = {'xcol': 'aiab_x', 'ycol': 'aiab_y', 'zcol': 'aiab_z'}


def _offset(lon, lat, bearing, dist):
    a, d, b, s = (math.radians(v) for v in (lon, lat, bearing, dist))
    d2 = math.asin(math.sin(d) * math.cos(s) + math.cos(d) * math.sin(s) * math.cos(b))
    a2 = a + math.atan2(math.sin(b) * math.sin(s) * math.cos(d), math.cos(s) - math.sin(d) * math.sin(d2))
    return math.degrees(a2) % 360, math.degrees(d2)


def _sep(p, q):
    return math.degrees(math.acos(max(-1, min(1, fp._dot(fp._vec(*p), fp._vec(*q))))))


def _rectangle(lon, lat, width, height, turn, backward=False):
    half, angle = math.hypot(width, height) / 2, math.degrees(math.atan2(width, height))
    corners = [_offset(lon, lat, turn + b, half) for b in (angle, 180 - angle, 180 + angle, 360 - angle)]
    return corners[::-1] if backward else corners


def _region(corners):
    return 'POLYGON ICRS ' + ' '.join(f'{a:.7f} {b:.7f}' for a, b in corners)


def test_the_two_conditions_are_taken_out_and_put_back():
    adql = ("SELECT obs_id FROM hops h WHERE CONTAINS(POINT('ICRS', 85.4, -2.3), h.s_region) = 1 "
            "AND 1 = INTERSECTS(s_region, CIRCLE(10, 20, 0.5)) AND calib_level > 1")
    left, context = fp.prepare(adql, NAMES)
    assert 's_region' not in left and 'CONTAINS' not in left and 'INTERSECTS' not in left
    assert left.startswith('SELECT obs_id FROM hops h WHERE (975310000 = 975310000) AND (975310001 = 975310001) AND calib_level > 1')
    sql = fp.finish(left.replace('(975310000 = 975310000)', '( 975310000=975310000 )'), context)
    assert 'trim(h.s_region)' in sql and 'radians(85.4)' in sql and 'h.aiab_x * ' in sql and 'h.s_fov / 2 + 1e-05' in sql
    assert 'trim(s_region)' in sql and 'sin(radians(0.5))' in sql and 's_fov / 2 + 0.50001' in sql and '97531' not in sql and '9753' not in fp.plain(sql)

    # The forms a client may write.
    for form in ("CONTAINS(POINT(10, 20), s_region)=1", "contains( point( 'icrs', 10 , 20 ) , \"s_region\" ) = 1",
                 "CONTAINS(POINT('', 1e1, +20.), s_region)", "INTERSECTS(CIRCLE('ICRS', 10, 20, 1), t.s_region) = 1",
                 "1=INTERSECTS(main.t.s_region, CIRCLE(10, 20, 1))"):
        left, context = fp.prepare(f'SELECT * FROM t WHERE {form}', NAMES)
        assert left == 'SELECT * FROM t WHERE (975310000 = 975310000)', form
        assert 'radians(10.0)' in fp.finish(left, context) and 'radians(20.0)' in fp.finish(left, context)

    # A query with nothing of the kind is not touched;  a cone search on positions is left to the translator.
    for other in ("SELECT * FROM t WHERE CONTAINS(POINT('ICRS', ra, dec), CIRCLE('ICRS', 10, 20, 1)) = 1",
                  'SELECT s_region FROM t WHERE s_fov > 1'):
        assert fp.prepare(other, NAMES) == (other, {'sql': {}}) and fp.finish(other, {'sql': {}}) == other


@pytest.mark.parametrize('condition, says', [
    ("CONTAINS(POINT('GALACTIC', 10, 20), s_region) = 1", 'ICRS'),
    ("CONTAINS(POINT('ICRS', 10, 95), s_region) = 1", 'latitude'),
    ("INTERSECTS(CIRCLE('ICRS', 10, 20, 75), s_region) = 1", 'radius'),
    ("INTERSECTS(CIRCLE('ICRS', 10, 20, -1), s_region) = 1", 'radius'),
    ("CONTAINS(POINT('ICRS', ra, dec), s_region) = 1", 'numbers for the position'),
    ("INTERSECTS(s_region, BOX('ICRS', 10, 20, 1, 1)) = 1", 'this service answers'),
    ("CONTAINS(s_region, CIRCLE('ICRS', 10, 20, 1)) = 1", 'this service answers'),
])
def test_what_it_cannot_answer_is_refused_with_the_reason(condition, says):
    with pytest.raises(fp.FootprintError) as e:
        fp.prepare(f'SELECT * FROM t WHERE {condition}', NAMES)
    assert says in str(e.value)


def test_a_condition_the_translator_lost_is_an_error():
    left, context = fp.prepare("SELECT * FROM t WHERE CONTAINS(POINT(1, 2), s_region) = 1", NAMES)
    with pytest.raises(fp.FootprintError):
        fp.finish('SELECT * FROM t', context)


def test_inside_and_near_by_hand():
    square = [(10.0, 10.0), (10.0, 11.0), (11.0, 11.0), (11.0, 10.0)]
    for corners in (square, square[::-1]):                                  # either way round
        assert fp.covers(corners, 10.5, 10.5) and fp.covers(corners, 10.001, 10.999)
        assert not fp.covers(corners, 9.99, 10.5) and not fp.covers(corners, 10.5, 11.02) and not fp.covers(corners, 190.5, -10.5)
        assert fp.touches(corners, 9.9, 10.5, 0.11) and not fp.touches(corners, 9.9, 10.5, 0.09)       # beside an edge
        # Beyond a corner the distance is to the corner, not to the lines of the two edges.
        assert not fp.touches(corners, 9.9, 9.9, 0.12) and fp.touches(corners, 9.9, 9.9, 0.15)
    assert fp.corners_of('POLYGON ICRS 1 2 3 4 5 6 7 8') == [(1.0, 2.0), (3.0, 4.0), (5.0, 6.0), (7.0, 8.0)]
    assert fp.corners_of('polygon 1 2 3 4 5 6 7 8') and fp.corners_of(' POLYGON  ICRS 1 2 3 4 5 6 7 8 ')
    for odd in (None, '', 'CIRCLE ICRS 1 2 3', 'POLYGON ICRS 1 2 3 4 5 6', 'POLYGON ICRS 1 2 3 4 5 6 7 8 9 10', 'POLYGON ICRS a 2 3 4 5 6 7 8'):
        assert fp.corners_of(odd) is None


@pytest.fixture(scope='module')
def served(tmp_path_factory):
    """A table of footprints, served as the service serves one, and a connection to it as the service makes one."""
    duckdb = pytest.importorskip('duckdb')
    from TAP import duckdbsupport
    from TAP.configparam import configParam

    tmp = tmp_path_factory.mktemp('footprints')
    rng = random.Random(11)
    rows = []
    for i in range(1500):
        lat = rng.choice((rng.uniform(-89.9, 89.9), 89.6, -89.7, 0.05))
        lon = rng.choice((rng.uniform(0, 360), 0.01, 359.99))
        w, h = (rng.choice((0.02, 0.3, 2.0, 8.0)) * rng.uniform(0.5, 1.5) for _ in 'wh')
        corners = _rectangle(lon, lat, w, h, rng.uniform(0, 360), backward=rng.random() < 0.5)
        rows.append((i, lon, lat, 2 * max(_sep((lon, lat), c) for c in corners), _region(corners)))
    # A mosaic 30 degrees across whose center is far from most of what it covers, and rows with no four corners.
    big = _rectangle(200.0, 40.0, 30.0, 20.0, 25.0)
    rows.append((5000, 200.0, 40.0, 2 * max(_sep((200.0, 40.0), c) for c in big), _region(big)))
    rows += [(9001, 200.0, 40.0, 1.0, None), (9002, 200.0, 40.0, 1.0, 'CIRCLE ICRS 200 40 1'), (9003, 200.0, 40.0, 1.0, 'POLYGON ICRS 1 2 3 x 5 6 7 8')]

    con = duckdb.connect()
    con.execute('CREATE TABLE t(id INTEGER, ra DOUBLE, dec DOUBLE, s_fov DOUBLE, s_region VARCHAR)')
    con.executemany('INSERT INTO t VALUES (?, ?, ?, ?, ?)', rows)
    con.execute(f"COPY t TO '{tmp}/images.parquet' (FORMAT parquet)")
    con.close()
    db = tmp / 'catalog.duckdb'
    subprocess.run([sys.executable, str(REPO / 'tools' / 'make_duckdb_catalog.py'), '--db', str(db),
                    '--table', f'images={tmp}/images.parquet'], check=True, capture_output=True)
    conf = tmp / 'TAP.conf'
    conf.write_text(f"""
[WEB]
    TAP_WORKDIR={tmp}
    TAP_WORKURL=/workspace
    HTTP_URL=http://localhost
    HTTP_PORT=8080
    CGI_PGM=TAP
[DBMS]
    DBMS=duckdb
    DB={db}
    ALLOWED_DIRECTORIES={tmp}/
[SPTIND]
    MODE=HPX
    LEVEL=14
    XCOL=aiab_x
    YCOL=aiab_y
    ZCOL=aiab_z
    COLNAME=hpx14
    ENCODING=BASE10
""")
    conn = duckdbsupport.connect(configParam(str(conf)).connectInfo)

    def ask(condition):
        cursor = conn.cursor()
        cursor.execute(fp.finish(*fp.prepare(f'SELECT id FROM images WHERE {condition}', NAMES)))
        return {r[0] for r in cursor.fetchall()}
    yield rows, ask
    conn.close()


def _distance(corners, lon, lat):
    """How far a position is from a footprint, by walking its edges:  nothing in common with the test being tested."""
    if fp.covers(corners, lon, lat):
        return 0.0
    v, p, best = [fp._vec(*c) for c in corners], fp._vec(lon, lat), 999.0
    for i in range(4):
        a, b = v[i], v[(i + 1) % 4]
        for k in range(1501):
            q = tuple(a[j] * (1 - k / 1500) + b[j] * k / 1500 for j in range(3))
            best = min(best, math.degrees(math.acos(max(-1, min(1, fp._dot(q, p) / math.sqrt(fp._dot(q, q)))))))
    return best


def test_a_connection_can_search_by_footprint(served):
    """The service's own connection, locked down as it is, runs the search."""
    rows, ask = served
    assert 5000 in ask("CONTAINS(POINT('ICRS', 200, 40), s_region) = 1")


def test_the_image_that_covers_a_position_is_found_however_far_its_center(served):
    rows, ask = served
    lon, lat = _offset(200.0, 40.0, 25.0 + 80.0, 13.0)           # 13 degrees from the mosaic's center, inside it
    got = ask(f"CONTAINS(POINT('ICRS', {lon!r}, {lat!r}), s_region) = 1")
    assert 5000 in got and not got & {9001, 9002, 9003}
    lon, lat = _offset(200.0, 40.0, 25.0, 13.0)                  # as far, across its short side:  outside
    assert 5000 not in ask(f"CONTAINS(POINT('ICRS', {lon!r}, {lat!r}), s_region) = 1")
    assert 5000 in ask(f"INTERSECTS(CIRCLE('ICRS', {lon!r}, {lat!r}, 3.5), s_region) = 1")
    assert 5000 not in ask(f"INTERSECTS(CIRCLE('ICRS', {lon!r}, {lat!r}, 2.5), s_region) = 1")


def test_the_engine_and_a_measurement_of_every_row_agree(served):
    rows, ask = served
    rng = random.Random(3)
    found = 0
    for trial in range(60):
        _, lon0, lat0, fov, _ = rows[rng.randrange(1500)]
        lon, lat = _offset(lon0, lat0, rng.uniform(0, 360), rng.uniform(0, 1.2) * fov)
        radius = rng.choice((0.0, 0.01, 0.2, 1.5, 12.0))
        covers = ask(f"CONTAINS(POINT('ICRS', {lon!r}, {lat!r}), s_region) = 1")
        touches = ask(f"1 = INTERSECTS(s_region, CIRCLE({lon!r}, {lat!r}, {radius!r}))")
        want_covers, want_touches = set(), set()
        for i, lo, la, size, region in rows:
            corners = fp.corners_of(region)
            if corners is None or _sep((lo, la), (lon, lat)) > size / 2 + radius + 0.05:
                continue
            if fp.covers(corners, lon, lat):
                want_covers.add(i)
            d = _distance(corners, lon, lat)
            if abs(d - radius) < 3e-4 * max(size, 0.01) and d > 0:
                want_touches |= {i} & touches                   # too close to the edge of the circle for the walk to call
            elif d <= radius:
                want_touches.add(i)
        assert covers == want_covers and touches == want_touches, (lon, lat, radius)
        assert covers <= touches
        found += len(touches)
    assert found > 1000


def test_the_translator_carries_the_conditions_through():
    """The ADQL translator itself, given what prepare leaves, returns SQL that finish can complete."""
    adql_module = pytest.importorskip('ADQL.adql')
    from spatial_index import SpatialIndex
    from TAP import duckdbsupport
    translator = adql_module.ADQL(dbms=duckdbsupport.adql_dialect('duckdb'), mode=SpatialIndex.HPX, level=14, indxcol='hpx29',
                                  encoding=SpatialIndex.BASE10, racol='ra', deccol='dec', xcol='aiab_x', ycol='aiab_y', zcol='aiab_z')
    left, context = fp.prepare("SELECT TOP 5 h.obs_id FROM hops_obscore h WHERE CONTAINS(POINT('ICRS', 85.4, -2.3), h.s_region) = 1 "
                               "AND 1 = INTERSECTS(CIRCLE('ICRS', 85.4, -2.3, 0.1), h.s_region) AND h.calib_level > 1 ORDER BY h.s_fov", NAMES)
    sql = fp.finish(translator.sql(left), context)
    assert sql.count('trim(h.s_region)') == 4 and 'LIMIT 5' in sql and 'h.calib_level > 1' in sql and '97531' not in sql and '9753' not in fp.plain(sql)


# ---------------------------------------------------------------- a polygon or a range against a footprint

def _grid(corners, n=40):
    """Points all over a footprint, edges and corners included:  the corners' vectors blended."""
    v = [fp._vec(*c) for c in corners]
    out = []
    for i in range(n + 1):
        for j in range(n + 1):
            a, b = i / n, j / n
            p = tuple((1 - a) * (1 - b) * v[0][k] + (1 - a) * b * v[1][k] + a * b * v[2][k] + a * (1 - b) * v[3][k] for k in range(3))
            size = math.sqrt(fp._dot(p, p))
            out.append((math.degrees(math.atan2(p[1], p[0])) % 360, math.degrees(math.asin(p[2] / size))))
    return out


def _edge_meets_side(corners, l1, l2, b1, b2, n=4000, slack=1e-3):
    """
    Does an edge of the footprint pass through a side of the range?  Found by walking the edge in
    small steps and watching for the step in which it passes the side's longitude or latitude.
    """
    v = [fp._vec(*c) for c in corners]
    for e in range(4):
        a, b = v[e], v[(e + 1) % 4]
        before = None
        for i in range(n + 1):
            p = tuple(a[k] * (1 - i / n) + b[k] * i / n for k in range(3))
            here = (math.degrees(math.atan2(p[1], p[0])) % 360, math.degrees(math.asin(p[2] / math.sqrt(fp._dot(p, p)))))
            if before:
                for side in (l1, l2):               # a meridian side:  passed in longitude, at a latitude of the range
                    d0, d1 = (((x[0] - side + 180) % 360) - 180 for x in (before, here))        # (longitude 0 is also 360)
                    if d0 * d1 <= 0 and abs(d0) < 90 and abs(d1) < 90 and b1 - slack <= here[1] <= b2 + slack:
                        return True
                for side in (b1, b2):               # a side along a parallel:  passed in latitude, at a longitude of the range
                    wide = slack / max(math.cos(math.radians(side)), 1e-6)
                    if (before[1] - side) * (here[1] - side) <= 0 and (l2 - l1 >= 360 or l1 - wide <= here[0] <= l2 + wide):
                        return True
            before = here
    return False


def _flat(lon, lat, lon0, lat0):
    """A position on the plane that touches the sky at (lon0, lat0), where great circles are straight lines."""
    p, c = fp._vec(lon, lat), fp._vec(lon0, lat0)
    east = (-math.sin(math.radians(lon0)), math.cos(math.radians(lon0)), 0.0)
    north = fp._cross(c, east)
    d = fp._dot(p, c)
    return (fp._dot(p, east) / d, fp._dot(p, north) / d) if d > 0.01 else None


def _in_flat(point, polygon):
    """Is a point of the plane in a polygon of the plane?  By counting crossings of a line to its right."""
    x, y = point
    inside = False
    for i in range(len(polygon)):
        (x1, y1), (x2, y2) = polygon[i], polygon[(i + 1) % len(polygon)]
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def _overlap_by_sampling(corners, in_region, region_points):
    """Is some sampled point of the footprint in the region, or some sampled point of the region in the footprint?"""
    if any(in_region(lon, lat) for lon, lat in _grid(corners)):
        return True
    lon0, lat0 = _grid(corners, 2)[4]                       # its middle
    flat = [_flat(lon, lat, lon0, lat0) for lon, lat in corners]
    for lon, lat in region_points:
        q = _flat(lon, lat, lon0, lat0)
        if q and _in_flat(q, flat):
            return True
    return False


def _scaled(values, factor):
    """A polygon grown or shrunk about its middle."""
    q, center, _ = fp.polygon_of(list(values))
    out = []
    for lon, lat in zip(values[::2], values[1::2]):
        v = fp._vec(lon, lat)
        p = tuple(center[k] + factor * (v[k] - center[k]) for k in range(3))
        size = math.sqrt(fp._dot(p, p))
        out += [math.degrees(math.atan2(p[1], p[0])) % 360, math.degrees(math.asin(p[2] / size))]
    return out


def test_a_polygon_against_every_footprint_agrees_with_sampling(served):
    """
    The service's answer against one found another way:  points sampled all over the footprint and
    the polygon, tested on a flat map.  Sampling cannot settle a near miss, so the answer must
    hold for the polygon shrunk a tenth where sampling finds an overlap, and grown a tenth where it finds none.
    """
    rows, ask = served
    rng = random.Random(5)
    known = [(r[0], fp.corners_of(r[4])) for r in rows if fp.corners_of(r[4])]
    settled = found = 0
    for _ in range(40):
        _, lon, lat = rng.choice(rows)[:3]
        lat = max(-85.0, min(85.0, lat + rng.uniform(-1, 1)))
        size, n = rng.choice((0.05, 0.5, 3.0, 12.0)), rng.choice((3, 4, 6))
        start = rng.uniform(0, 360)
        values = []
        for k in range(n):                                  # corners round a circle:  convex
            c = _rectangle(lon, lat, 2 * size, 2 * size, start + k * 360 / n)[0]
            values += [c[0], c[1]]
        if rng.random() < 0.5:                              # either way round
            values = [x for pair in reversed(list(zip(values[::2], values[1::2]))) for x in pair]
        got = ask('INTERSECTS(POLYGON(' + "'ICRS', " + ', '.join(repr(x) for x in values) + '), s_region) = 1')

        def sampled(poly):
            lon0, lat0 = fp.polygon_of(list(poly))[1], None
            lon0, lat0 = math.degrees(math.atan2(lon0[1], lon0[0])), math.degrees(math.asin(lon0[2]))
            flat = [_flat(a, b, lon0, lat0) for a, b in zip(poly[::2], poly[1::2])]
            ring = [(poly[2 * k], poly[2 * k + 1]) for k in range(len(poly) // 2)]
            inner = _grid(ring[:4] if len(ring) >= 4 else ring + ring[:1], 12) + ring

            def inside(a, b):
                q = _flat(a, b, lon0, lat0)
                return bool(q) and _in_flat(q, flat)
            return lambda corners: _overlap_by_sampling(corners, inside, inner)

        small, large = sampled(_scaled(values, 0.9)), sampled(_scaled(values, 1.1))
        for i, corners in known:
            if _sep(corners[0], (lon, lat)) > 1.5 * size + _sep(corners[0], corners[2]) + 0.5:      # nowhere near:  no need to sample
                assert i not in got, (i, values)
                continue
            assert fp.meets_polygon(corners, values) == (i in got), (i, values)         # the Python twin says the same
            if small(corners):
                assert i in got, (i, values)
                settled += 1
                found += 1
            elif not large(corners):
                assert i not in got, (i, values)
                settled += 1
    assert settled > 500 and found > 100


def test_a_range_against_every_footprint_agrees_with_sampling(served):
    rows, ask = served
    rng = random.Random(6)
    known = [(r[0], fp.corners_of(r[4])) for r in rows if fp.corners_of(r[4])]
    settled = found = 0
    cases = [(0.0, 360.0, 88.5, 90.0), (0.0, 360.0, -90.0, -89.0), (0.0, 360.0, -1.0, 1.0), (350.0, 360.0, -5.0, 5.0),
             (0.0, 5.0, 30.0, 60.0), (100.0, 300.0, 35.0, 45.0), (190.0, 210.0, 30.0, 50.0), (0.0, 360.0, 89.6, 89.6)]
    for _ in range(30):
        _, lon, lat = rng.choice(rows)[:3]
        w, h = rng.choice((0.05, 0.5, 4.0, 20.0)), rng.choice((0.05, 0.5, 4.0))
        l1, b1 = max(0.0, min(359.0, lon - w / 2)), max(-90.0, lat - h / 2)
        cases.append((l1, min(360.0, l1 + w), b1, min(90.0, b1 + h)))
    for l1, l2, b1, b2 in cases:
        got = ask(f'INTERSECTS(RANGE({l1!r}, {l2!r}, {b1!r}, {b2!r}), s_region) = 1')

        def sampled(grow):
            a1, a2 = (l1, l2) if l2 - l1 >= 360 else (max(0.0, l1 - grow * (l2 - l1)), min(360.0, l2 + grow * (l2 - l1)))
            c1, c2 = max(-90.0, b1 - grow * max(b2 - b1, 0.02)), min(90.0, b2 + grow * max(b2 - b1, 0.02))
            if a1 > a2 or c1 > c2:
                return None
            inner = [(a1 + (a2 - a1) * i / 60, c1 + (c2 - c1) * j / 12) for i in range(61) for j in range(13)]
            return lambda corners: _overlap_by_sampling(corners, lambda a, b: a1 <= a <= a2 and c1 <= b <= c2, inner)

        small, large = sampled(-0.1), sampled(0.1)
        for i, corners in known:
            assert fp.meets_range(corners, l1, l2, b1, b2) == (i in got), (i, l1, l2, b1, b2)
            reach = _sep(corners[0], corners[2]) + 0.5
            if all(c[1] < b1 - reach or c[1] > b2 + reach for c in corners) and (corners[0][1] - b1) * (corners[2][1] - b1) > 0:
                assert i not in got, (i, l1, l2, b1, b2)       # nowhere near in latitude:  no need to sample
                continue
            if small and small(corners):
                assert i in got, (i, l1, l2, b1, b2)
                settled += 1
                found += 1
            elif not large(corners):
                # Sampling proves an overlap and never its absence:  a sliver of a footprint can pass between
                # the points.  Where the service finds one that coarse sampling missed, fine sampling must find it.
                assert (i not in got or _edge_meets_side(corners, l1, l2, b1, b2)
                        or any(l1 <= a <= l2 and b1 <= b <= b2 for a, b in _grid(corners, 300))), (i, l1, l2, b1, b2)
                settled += 1
    assert settled > 2000 and found > 300


@pytest.mark.parametrize('condition, says', [
    ("INTERSECTS(POLYGON('ICRS', 0, 0, 2, 0, 1, 0.5, 2, 2, 0, 2), s_region) = 1", 'convex'),
    ("INTERSECTS(POLYGON('GALACTIC', 0, 0, 2, 0, 2, 2), s_region) = 1", 'ICRS'),
    ("INTERSECTS(POLYGON('ICRS', 0, 0, 2, 0), s_region) = 1", '3 to 16 positions'),
    ("INTERSECTS(POLYGON('ICRS', 0, 0, 2, ra, 2, 2), s_region) = 1", 'numbers'),
    ("INTERSECTS(RANGE(5, 1, 0, 1), s_region) = 1", 'the smaller first'),
    ("INTERSECTS(RANGE(1, 5, 0), s_region) = 1", 'four numbers'),
])
def test_a_region_it_cannot_answer_is_refused_with_the_reason(condition, says):
    with pytest.raises(fp.FootprintError) as e:
        fp.prepare(f'SELECT * FROM t WHERE {condition}', NAMES)
    assert says in str(e.value)


# ---------------------------------------------------------------- security review, 11 December 2026

def test_a_long_run_of_digits_costs_no_more_than_its_length():
    import time
    began = time.time()
    with pytest.raises(fp.FootprintError):
        fp.prepare("SELECT 1 FROM t WHERE CONTAINS(POINT(" + '1' * 90_000 + "x, 2), s_region) = 1", {})
    assert time.time() - began < 2


def test_a_query_has_a_few_conditions_on_footprints_not_any_number():
    one = "INTERSECTS(CIRCLE('ICRS', 10, 10, 1), s_region) = 1"
    fp.prepare('SELECT 1 FROM t WHERE ' + ' OR '.join([one] * fp.MOST_CONDITIONS), {})
    with pytest.raises(fp.FootprintError, match='at most'):
        fp.prepare('SELECT 1 FROM t WHERE ' + ' OR '.join([one] * (fp.MOST_CONDITIONS + 1)), {})
    with pytest.raises(fp.FootprintError, match='at most'):
        fp.prepare('SELECT 1 FROM t WHERE x = 1' + ' ' * fp.MOST_QUERY, {})


def test_the_stand_in_for_a_condition_is_not_the_users_to_write():
    with pytest.raises(fp.FootprintError):
        fp.prepare("SELECT 1 FROM t WHERE CONTAINS(POINT(1, 2), s_region) = 1 OR (975310000=975310000)", {})


@pytest.mark.parametrize('adql', ["SELECT obs_id FROM alpha, glob CONTAINS(POINT(1,2), s_region)",
                                  'SELECT obs_id FROM alpha, "read_text" CONTAINS(POINT(1,2), s_region) = 1'])
def test_a_condition_after_a_name_is_not_made_a_function_call(adql):
    with pytest.raises(fp.FootprintError, match='where a condition belongs'):
        fp.prepare(adql, {})


@pytest.mark.parametrize('adql', ["SELECT 1 FROM t WHERE CONTAINS(POINT(1,2), s_region) = 1",
                                  "SELECT 1 FROM t WHERE x > 1 AND NOT CONTAINS(POINT(1,2), s_region) = 1",
                                  "SELECT 1 FROM t WHERE (x > 1 OR (CONTAINS(POINT(1,2), t.s_region) = 1))",
                                  "SELECT 1 FROM t JOIN u ON 1 = INTERSECTS(CIRCLE(1, 2, 3), u.s_region)"])
def test_a_condition_where_one_belongs_is_taken(adql):
    assert len(fp.prepare(adql, {})[1]['sql']) == 1


def test_the_placed_conditions_can_be_set_aside_for_reading_table_names():
    one = "INTERSECTS(CIRCLE('ICRS', 10, 10, 1), s_region) = 1"
    adql, context = fp.prepare('SELECT a FROM t WHERE ' + ' OR '.join([one] * fp.MOST_CONDITIONS), {})
    sql = fp.finish(adql, context)
    assert len(sql) > 20_000 and fp.plain(sql) == 'SELECT a FROM t WHERE ' + ' OR '.join(['(1 = 1)'] * fp.MOST_CONDITIONS)
    from TAP.tablenames import TableNames
    assert TableNames().extract_tables(fp.plain(sql)) == ['t']
    # ... and the marks that bound a condition are not a user's to write
    with pytest.raises(fp.FootprintError):
        fp.prepare('SELECT a FROM t WHERE (975399998=975399998) AND secret_table.x = 1 AND (975399999=975399999)', {})
