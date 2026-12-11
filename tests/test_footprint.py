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
    assert 'trim(s_region)' in sql and 'sin(radians(0.5))' in sql and 's_fov / 2 + 0.50001' in sql and '9753' not in sql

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
    assert sql.count('trim(h.s_region)') == 4 and 'LIMIT 5' in sql and 'h.calib_level > 1' in sql and '9753' not in sql
