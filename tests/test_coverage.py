"""Maps of where a table has data (TAP/coverage.py, tools/make_coverage.py)."""
import io
import json
import math
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

np = pytest.importorskip('numpy')
ah = pytest.importorskip('astropy_healpix')
from astropy import units as u  # noqa: E402

from TAP import coverage  # noqa: E402

REPO = Path(__file__).resolve().parent.parent


def cells_of(at, order=coverage.FINEST):
    c = ah.lonlat_to_healpix([p[0] for p in at] * u.deg, [p[1] for p in at] * u.deg, 2 ** order, order='nested')
    return np.unique(np.asarray(c, dtype=np.int64), return_counts=True)


def sky(n, seed=3, low=-1.0, high=1.0):
    rng = random.Random(seed)
    return [(rng.uniform(0, 360), math.degrees(math.asin(rng.uniform(low, high)))) for _ in range(n)]


@pytest.mark.parametrize('n', [2000, 12000, 200000])
def test_a_thin_catalog_of_the_whole_sky_is_the_whole_sky(n):
    order, cells, points = coverage.moc(*cells_of(sky(n)))
    assert not points and coverage.fraction(order, cells) > 0.98


def test_half_the_sky_is_half():
    order, cells, points = coverage.moc(*cells_of(sky(100000, low=0.0)))
    assert not points and coverage.fraction(order, cells) == pytest.approx(0.5, abs=0.03)


def test_a_small_field_stays_small():
    rng = random.Random(1)
    order, cells, points = coverage.moc(*cells_of([(rng.uniform(149, 151), rng.uniform(1, 3)) for _ in range(20000)]))
    assert order == coverage.FINEST and not points
    assert 41253 * coverage.fraction(order, cells) == pytest.approx(4, rel=0.15)               # square degrees


def test_a_few_rows_are_points_and_not_a_claim_of_area():
    order, cells, points = coverage.moc(*cells_of(sky(60)))
    assert points and order == coverage.POINTS and len(cells) <= 60


def unfold(uniq, order):
    """The cells of one order that a MOC's numbers stand for."""
    out = []
    for n in uniq:
        o = (int(math.log2(int(n))) - 2) // 2
        c, k = int(n) - 4 * 4 ** o, 4 ** (order - o)
        assert 0 <= c < 12 * 4 ** o and o <= order
        out += range(c * k, (c + 1) * k)
    return out


def test_a_moc_holds_the_cells_it_was_made_of_once_each():
    rng = random.Random(2)
    cells = np.array(sorted(set(range(5000, 5400)) | set(rng.sample(range(12 * 4 ** 6), 900))))
    got = unfold(coverage.uniq(6, cells), 6)
    assert len(got) == len(set(got)) and sorted(got) == list(cells)
    assert len(coverage.uniq(6, cells)) < len(cells) - 200                                      # (and the large ones are written large)
    assert list(coverage.uniq(3, np.arange(12 * 4 ** 3))) == list(range(4, 16))                 # the whole sky:  twelve


def test_the_fits_file_says_what_a_moc_must():
    from astropy.io import fits
    with fits.open(io.BytesIO(coverage.fits(5, np.array([1, 2, 3, 77]), 'mine'))) as h:
        t = h[1]
        assert (t.header['PIXTYPE'], t.header['ORDERING'], t.header['COORDSYS'], t.header['MOCORDER'], t.header['TTYPE1']) == ('HEALPIX', 'NUNIQ', 'C', 5, 'UNIQ')
        assert sorted(unfold(t.data['UNIQ'], 5)) == [1, 2, 3, 77]


def test_the_picture_puts_a_place_where_it_is():
    x, y = np.meshgrid(np.linspace(-0.95, 0.95, 41), np.linspace(-0.95, 0.95, 41))
    lon, lat = coverage._unproject(x, y)
    ok = np.isfinite(lon)
    px, py = coverage._project(lon[ok], lat[ok])
    assert np.allclose(px, x[ok], atol=1e-3) and np.allclose(py, y[ok], atol=1e-3)
    assert coverage._project([90], [0])[0][0] == pytest.approx(-0.5) and coverage._project([270], [0])[0][0] == pytest.approx(0.5)      # RA grows to the left
    assert coverage._project([0], [60])[1][0] > 0                                                                                    # north is up


def pixels(png):
    import struct
    import zlib
    at, data = 8, b''
    while at < len(png):
        n, = struct.unpack('>I', png[at:at + 4])
        if png[at + 4:at + 8] == b'IDAT':
            data += png[at + 8:at + 8 + n]
        at += 12 + n
    return np.frombuffer(zlib.decompress(data), np.uint8).reshape(coverage.HIGH, 1 + 4 * coverage.WIDE)[:, 1:].reshape(coverage.HIGH, coverage.WIDE, 4)


def test_the_picture_shows_the_cells_and_rings_a_small_field():
    south, n = cells_of(sky(100000, low=-1.0, high=-0.5))
    im = pixels(coverage.picture(*coverage.moc(south, n)))
    full = (im[..., :3] == coverage.FULL).all(axis=-1)
    assert full[coverage.HIGH * 3 // 4:, :].sum() > 5000 and full[:coverage.HIGH // 2, :].sum() == 0
    assert not (im[..., :3] == coverage.RING).all(axis=-1).any()
    rng = random.Random(1)
    im = pixels(coverage.picture(*coverage.moc(*cells_of([(rng.uniform(89, 91), rng.uniform(-1, 1)) for _ in range(20000)]))))
    ring = np.argwhere((im[..., :3] == coverage.RING).all(axis=-1))
    assert len(ring) > 30 and ring[:, 1].mean() == pytest.approx(coverage.WIDE / 4, abs=3) and ring[:, 0].mean() == pytest.approx(coverage.HIGH / 2, abs=3)


def test_images_are_mapped_by_what_they_cover():
    cells = coverage.outlines(['POLYGON ICRS 151 19 151 21 149 21 149 19', None], [(150, 20), (10, 5)], [2.9, 0.1])
    area = 41253 * coverage.fraction(coverage.FINEST, cells)
    assert area == pytest.approx(4 * math.cos(math.radians(20)), rel=0.12)
    assert int(ah.lonlat_to_healpix(10 * u.deg, 5 * u.deg, 2 ** 9, order='nested')) in set(cells)         # no outline:  its center


def test_the_tool_makes_each_map_once_and_again_when_the_files_change(tmp_path):
    duckdb = pytest.importorskip('duckdb')

    def write(name, at):
        con = duckdb.connect()
        con.execute('CREATE TABLE t(ra DOUBLE, dec DOUBLE, hpx29 BIGINT)')
        index = ah.lonlat_to_healpix([p[0] for p in at] * u.deg, [p[1] for p in at] * u.deg, 2 ** 29, order='nested')
        con.executemany('INSERT INTO t VALUES (?, ?, ?)', [(a, b, int(i)) for (a, b), i in zip(at, index)])
        con.execute(f"COPY (SELECT * FROM t ORDER BY hpx29) TO '{tmp_path}/{name}.parquet' (FORMAT parquet)")
        con.close()

    def run():
        subprocess.run([sys.executable, str(REPO / 'tools' / 'make_duckdb_catalog.py'), '--db', f'{tmp_path}/c.duckdb', '--table', f'a={tmp_path}/a.parquet',
                        '--table', f'b={tmp_path}/b.parquet'], check=True, capture_output=True)
        done = subprocess.run([sys.executable, str(REPO / 'tools' / 'make_coverage.py'), '--db', f'{tmp_path}/c.duckdb', '--out', f'{tmp_path}/maps'],
                              check=True, capture_output=True, text=True)
        return done.stdout, json.load(open(tmp_path / 'c.duckdb.coverage'))
    write('a', sky(3000))
    write('b', sky(3000, low=0))
    said, first = run()
    assert 'coverage: a, the whole sky' in said and 'coverage: b, ' in said and set(first) == {'a', 'b'}
    for base in first.values():
        assert all(os.path.getsize(base + end) for end in ('.json', '.png', '.fits'))
    assert run() == ('', first)
    write('b', sky(3100, seed=9, low=0.5))
    said, then = run()
    assert 'coverage: b' in said and 'coverage: a' not in said and then['a'] == first['a'] and then['b'] != first['b']
    # An old map nothing uses is removed;  one in use is not, however old.
    for base in (first['b'], then['a']):
        for end in ('.json', '.png', '.fits'):
            os.utime(base + end, (1, 1))
    run()
    assert not os.path.exists(first['b'] + '.json') and not os.path.exists(first['b'] + '.png') and os.path.exists(then['a'] + '.png')


@pytest.mark.parametrize('part, points, words', [(1.0, False, 'the whole sky'), (0.27, False, '27% of the sky'), (0.0834, False, '8.3% of the sky'),
                                                 (0.00011, False, '0.011% of the sky'), (0.001, True, 'scattered over the sky')])
def test_how_much_of_the_sky_in_words(part, points, words):
    assert coverage.in_words({'fraction': part, 'points': points}) == words


# ---- shading by how much each place holds (asked for on 16 December 2026)

def test_a_denser_part_is_drawn_darker_and_its_range_is_given():
    rows = sky(60000, low=-1.0, high=0.0) + sky(600000, seed=4, low=0.0, high=1.0)      # ten times as dense in the north
    cells, n = cells_of(rows)
    order, chosen, points = coverage.moc(cells, n)
    unit, dense, light, dark = coverage.shading(order, chosen, (cells, n))
    per = len(rows) / 11 / (41253 / 2)
    assert light == pytest.approx(per, rel=0.35) and dark == pytest.approx(10 * per, rel=0.35)
    words = coverage.shade_words({'kind': 'sources', 'light': light, 'dark': dark})
    assert words.startswith('darker where denser') and 'square degree' in words
    im = pixels(coverage.picture(order, chosen, points, (cells, n)))
    north, south = im[coverage.HIGH // 4, coverage.WIDE // 2, :3].astype(int), im[3 * coverage.HIGH // 4, coverage.WIDE // 2, :3].astype(int)
    assert north.sum() < south.sum() - 100                                              # darker is less light


def test_an_even_table_and_a_thin_one_are_not_shaded():
    cells, n = cells_of(sky(300000))
    order, chosen, _ = coverage.moc(cells, n)
    assert coverage.shading(order, chosen, (cells, n))[2:] == (None, None)
    im = pixels(coverage.picture(order, chosen, False, (cells, n)))
    assert (im[coverage.HIGH // 2, coverage.WIDE // 2, :3] == coverage.FULL).all()
    cells, n = cells_of(sky(3000))                                                       # chance alone, in a few rows
    order, chosen, _ = coverage.moc(cells, n)
    assert coverage.shading(order, chosen, (cells, n))[2:] == (None, None)
    assert coverage.shade_words({'kind': 'sources', 'light': None, 'dark': None}) is None


def test_images_are_shaded_by_how_many_overlap():
    square = 'POLYGON ICRS {0} 19 {0} 21 {1} 21 {1} 19'
    cells, counts = coverage.outlines([square.format(151, 149), square.format(152, 150), square.format(151, 149)],
                                      [(150, 20), (151, 20), (150, 20)], [2.9, 2.9, 2.9], counts=True)
    assert counts.max() == 3 and counts.min() == 1
    assert set(cells) == set(coverage.outlines([square.format(151, 149), square.format(152, 150)], [(150, 20), (151, 20)], [2.9, 2.9]))
    words = coverage.shade_words({'kind': 'images', 'light': 1, 'dark': 3})
    assert words == 'darker where more images overlap:  1 to 3 deep'


def test_the_search_page_marks_the_place_where_the_map_draws_it():
    import re
    import shutil
    node = shutil.which('node')
    if not node:
        pytest.skip('no node')
    js = (REPO / 'deploy/fargate/site/about/find.js').read_text()
    body = re.search(r'(var lat = dec.*?var x = .*?;)', js, re.S).group(1)
    places = [(0, 0), (90, 30), (200, -60), (359, 80), (45, -1)]
    out = subprocess.run([node, '-e', 'var r=[];' + ''.join(f'(function(ra,dec){{{body} r.push([x,y]);}})({a},{b});' for a, b in places)
                          + 'console.log(JSON.stringify(r))'], capture_output=True, text=True, check=True).stdout
    for (x, y), (a, b) in zip(json.loads(out), places):
        px, py = coverage._project([a], [b])
        assert x == pytest.approx(px[0], abs=1e-6) and y == pytest.approx(py[0], abs=1e-6)
