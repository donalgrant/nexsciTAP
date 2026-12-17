"""
Where on the sky a table has data:  a map made from its own rows.

tools/make_coverage.py makes one for each table, once for each set of its files, and the server gives
them at /TAP/coverage (TAP/forkserver.py):  a picture of the whole sky for people, and a MOC (the IVOA's
Multi-Order Coverage map, a list of HEALPix cells) for Firefly, Aladin and other programs.

A map made from a catalog's rows can only say where there are rows.  How finely to say it is the one
choice here:  cells too small leave a thin catalog of the whole sky looking full of holes, and cells too
large make a small field look like a twelfth of the sky.  So the cells are the smallest that hold
`ENOUGH` rows each on the average (with six, one cell in four hundred of an evenly filled region is
empty by chance).  A table too thin for that even in cells of 15 degrees is shown as points.

The picture is shaded by how much each place holds, on a scale of the table's own (`shading`):  sources a
square degree for a catalog, how many images overlap for a collection of images.

Asked for by a tester, Rachel Akeson, 16 December 2026.
"""
import io
import math
import struct
import zlib

FINEST, COARSEST = 9, 2                 # HEALPix orders:  cells of 7 arcminutes, and of 15 degrees
ENOUGH = 6                              # rows in a cell, on the average
POINTS = 5                              # the order of the cells of a table shown as points (1.8 degrees)
WIDE, HIGH = 720, 360                   # the picture, in pixels
VERSION = 2                             # raise it when a map would come out otherwise:  they are then made again


def moc(cells, counts):
    """
    (order, cells of that order, whether they are only points) for the cells of order FINEST that have
    rows, and how many rows each has.
    """
    import numpy as np
    cells, rows = np.asarray(cells, dtype=np.int64), int(np.sum(counts))
    for order in range(FINEST, COARSEST - 1, -1):
        here = np.unique(cells >> (2 * (FINEST - order)))
        if len(here) and rows >= ENOUGH * len(here):
            return order, here, False
    return POINTS, np.unique(cells >> (2 * (FINEST - POINTS))), True


def outlines(regions, centers, fields, counts=False):
    """
    The cells of order FINEST that the footprints of images cover, given their s_region, centers and
    s_fov;  with counts, also how many images cover each.
    """
    from collections import Counter
    import numpy as np
    from astropy import units as u
    from astropy_healpix import HEALPix
    from TAP import footprint
    grid = HEALPix(nside=2 ** FINEST, order='nested')
    out = Counter()
    for region, (lon, lat), fov in zip(regions, centers, fields):
        if lon is None or lat is None or not (math.isfinite(lon) and abs(lat) <= 90):
            continue
        corners = footprint.corners_of(region) if region else None
        at = np.array([(lon, lat)] + (corners or []))
        mine = {int(c) for c in grid.lonlat_to_healpix(at[:, 0] * u.deg, at[:, 1] * u.deg)}
        if corners:
            near = grid.cone_search_lonlat(lon * u.deg, lat * u.deg, min(60.0, (fov or 0) / 2 + 0.1) * u.deg)
            x, y = grid.healpix_to_lonlat(near)
            mine.update(int(c) for c, a, b in zip(near, x.deg, y.deg) if footprint.covers(corners, a, b))
        out.update(mine)                                    # (each image once in each cell)
    cells = np.array(sorted(out), dtype=np.int64)
    return (cells, np.array([out[int(c)] for c in cells], dtype=np.int64)) if counts else cells


def fraction(order, cells):
    """How much of the sky, 0 to 1."""
    return len(cells) / (12 * 4 ** order)


def uniq(order, cells):
    """The cells as a MOC has them:  four that make a larger one written as that one, each as 4 * 4**order + cell."""
    import numpy as np
    out, cells = [], np.unique(np.asarray(cells, dtype=np.int64))
    while order > 0 and len(cells):
        parents, n = np.unique(cells >> 2, return_counts=True)
        whole = parents[n == 4]
        out.append(4 * 4 ** order + cells[~np.isin(cells >> 2, whole)])
        order, cells = order - 1, whole
    out.append(4 * 4 ** order + cells)
    return np.sort(np.concatenate(out))


def fits(order, cells, name):
    """The MOC as a FITS file."""
    from astropy.io import fits as f
    table = f.BinTableHDU.from_columns([f.Column(name='UNIQ', format='1K', array=uniq(order, cells))])
    for key, value, why in (('PIXTYPE', 'HEALPIX', 'HEALPix magic code'), ('ORDERING', 'NUNIQ', 'NUNIQ coding method'),
                            ('COORDSYS', 'C', 'ICRS reference frame'), ('MOCVERS', '2.0', 'MOC version'), ('MOCDIM', 'SPACE', 'Physical dimension'),
                            ('MOCORD_S', order, 'MOC resolution (best order)'), ('MOCORDER', order, 'MOC resolution (best order)'),
                            ('MOCID', name[:60], 'Table of this service')):
        table.header[key] = (value, why)
    out = io.BytesIO()
    f.HDUList([f.PrimaryHDU(), table]).writeto(out)
    return out.getvalue()


# ---- the picture:  the whole sky in Mollweide's projection, RA 0 in the middle and growing to the left

def _unproject(x, y):
    """(lon, lat) in degrees of points of the picture, x and y from -1 to 1;  NaN outside the sky."""
    import numpy as np
    with np.errstate(invalid='ignore', divide='ignore'):
        inside = x * x + y * y <= 1
        t = np.arcsin(np.clip(y, -1, 1))
        lat = np.degrees(np.arcsin(np.clip((2 * t + np.sin(2 * t)) / np.pi, -1, 1)))
        lon = np.where(np.cos(t) > 1e-9, -180.0 * x / np.where(np.cos(t) > 1e-9, np.cos(t), 1), 0.0)
    return np.where(inside, lon % 360, np.nan), np.where(inside, lat, np.nan)


def _project(lon, lat):
    """(x, y) of the picture, each from -1 to 1, of positions in degrees."""
    import numpy as np
    lon, lat = np.asarray(lon, dtype=float), np.radians(np.asarray(lat, dtype=float))
    t = lat.copy()
    for _ in range(40):                                     # (slow at the poles, where it does not matter)
        t = t - (2 * t + np.sin(2 * t) - np.pi * np.sin(lat)) / np.maximum(2 + 2 * np.cos(2 * t), 1e-6)
        t = np.clip(t, -np.pi / 2, np.pi / 2)
    return -(((lon + 180) % 360) - 180) / 180 * np.cos(t), np.sin(t)


def _groups(lon, lat, within):
    """Positions gathered into groups no farther apart than `within` degrees:  [(lon, lat, radius)] of each."""
    import numpy as np
    a, d = np.radians(lon), np.radians(lat)
    v = np.stack([np.cos(d) * np.cos(a), np.cos(d) * np.sin(a), np.sin(d)], axis=1)
    left, out, near = set(range(len(v))), [], math.cos(math.radians(within))
    while left:
        group, edge = set(), [left.pop()]
        while edge:
            i = edge.pop()
            group.add(i)
            new = [j for j in np.nonzero(v @ v[i] >= near)[0] if j in left]
            left.difference_update(new)
            edge += new
        m = v[sorted(group)].sum(axis=0)
        m = m / np.linalg.norm(m)
        out.append((math.degrees(math.atan2(m[1], m[0])) % 360, math.degrees(math.asin(max(-1, min(1, m[2])))),
                    max(math.degrees(math.acos(max(-1, min(1, float(v[i] @ m))))) for i in group)))
    return out


CELL_DEG2 = 4 * 180 ** 2 / math.pi / (12 * 4 ** FINEST)     # square degrees in a cell of order FINEST
MANY = 100                                                  # rows in each place shaded, as the median (chance:  10 percent)
LEAST_UNIT = 3
DRAWN = 6                                                   # cells of 0.9 degrees, about two pixels
SPREAD = 0.3                                                # decades:  less than this between light and dark is not shaded,
                                                            # nor less than 1.5 times what chance gives


def shading(order, cells, rows, images=False):
    """
    How densely each place of the map is filled:  (unit, {cell of order `unit`: density}, light, dark),
    `rows` being (cells of order FINEST, rows in each).  A density is sources a square degree of what
    is covered, or for images how many cover a place on the average.  `light` and `dark` are the ends of
    the scale (its 5th and 99th hundredths, of the area covered);  None for both when the table is near
    enough even (less than SPREAD decades between them), and drawn all dark.
    """
    import numpy as np
    cells = np.unique(np.asarray(cells, dtype=np.int64))
    c9, n9 = np.asarray(rows[0], dtype=np.int64), np.asarray(rows[1], dtype=float)
    unit = min(order, DRAWN)
    if not images:
        # Places large enough to hold MANY rows each, so that the shading is not chance;  none smaller than order 3 (7 degrees).
        while True:
            held = np.unique(c9 >> (2 * (FINEST - unit)), return_counts=False)
            per = np.bincount(np.searchsorted(held, c9 >> (2 * (FINEST - unit))), weights=n9)
            if np.median(per) >= MANY or unit <= LEAST_UNIT:
                break
            unit -= 1
        if np.median(per) < MANY:
            return unit, {}, None, None
    u, area = np.unique(cells >> (2 * (order - unit)), return_counts=True)
    area = area * 4.0 ** (FINEST - order)                   # in cells of order FINEST
    sums = {}
    for k, n in zip((c9 >> (2 * (FINEST - unit))).tolist(), n9.tolist()):
        sums[k] = sums.get(k, 0.0) + n
    per = 1.0 if images else CELL_DEG2
    dense = {int(k): sums.get(int(k), 0.0) / (a * per) for k, a in zip(u, area)}
    values = np.array([v for v in dense.values() if v > 0])
    if not len(values):
        return unit, dense, None, None
    weights = np.array([a for k, a in zip(u, area) if dense[int(k)] > 0])
    order_ = np.argsort(values)
    cum = np.cumsum(weights[order_]) / weights.sum()
    light, dark = (float(values[order_][min(np.searchsorted(cum, q), len(values) - 1)]) for q in (0.05, 0.99))
    # How far apart chance alone puts them, with so few rows in a place:  a thin table's shading would be noise.
    m = float(np.median([sums.get(int(k), 0.0) for k in u]))
    chance = 0.0 if images else math.log10((m + 2.33 * math.sqrt(m)) / max(m - 1.64 * math.sqrt(m), 1.0)) if m > 0 else 9.0
    if not (light > 0 and math.log10(dark / light) >= max(SPREAD, 1.5 * chance)):
        return unit, dense, None, None
    return unit, dense, light, dark


SKY, LINES, FULL, THIN, PLANE, RING = (244, 246, 249), (214, 220, 228), (31, 88, 148), (176, 203, 230), (150, 150, 158), (232, 115, 12)
PALE = (198, 220, 242)


def picture(order, cells, points=False, rows=None, images=False):
    """
    A PNG of the whole sky with the cells on it, shaded by how densely each place is filled (`shading`)
    if `rows` are given;  at the edge of what is covered, by how much of the place is.
    """
    import numpy as np
    from astropy import units as u
    from astropy_healpix import HEALPix
    drawn = DRAWN
    cells = np.unique(np.asarray(cells, dtype=np.int64))
    part = np.zeros(12 * 4 ** drawn)
    if order >= drawn:
        np.add.at(part, cells >> (2 * (order - drawn)), 4.0 ** (drawn - order))
    else:
        k = 4 ** (drawn - order)
        part[(cells[:, None] * k + np.arange(k)).ravel()] = 1.0

    x, y = np.meshgrid((np.arange(WIDE) + 0.5) / WIDE * 2 - 1, 1 - (np.arange(HIGH) + 0.5) / HIGH * 2)
    lon, lat = _unproject(x, y)
    sky = np.isfinite(lon)
    out = np.zeros((HIGH, WIDE, 4), dtype=np.uint8)
    out[sky] = SKY + (255,)

    def dots(a, b, color, size=0):
        px, py = _project(a, b)
        i, j = ((px + 1) / 2 * WIDE).astype(int), ((1 - py) / 2 * HIGH).astype(int)
        for di in range(-size, size + 1):
            for dj in range(-size, size + 1):
                if di * di + dj * dj <= size * size + 1:
                    ii, jj = np.clip(i + di, 0, WIDE - 1), np.clip(j + dj, 0, HIGH - 1)
                    ok = sky[jj, ii]
                    out[jj[ok], ii[ok]] = color + (255,)

    run = np.linspace(-179.99, 179.99, 2400)
    for b in (-60, -30, 0, 30, 60):
        dots(run, np.full_like(run, b), LINES)
    for a in range(0, 360, 60):
        dots(np.full(1200, a if a != 180 else 179.99), np.linspace(-89, 89, 1200), LINES)

    grid = HEALPix(nside=2 ** drawn, order='nested')
    if points:
        a, b = HEALPix(nside=2 ** order, order='nested').healpix_to_lonlat(cells)
        dots(a.deg, b.deg, FULL, 2)
    else:
        at = np.zeros(sky.shape)
        at[sky] = part[grid.lonlat_to_healpix(lon[sky] * u.deg, lat[sky] * u.deg)]
        some = at > 0
        color = np.tile(np.array(FULL, dtype=float), (int(some.sum()), 1))
        if rows is not None:
            unit, dense, light, dark = shading(order, cells, rows, images)
            if light is not None:
                here = grid.lonlat_to_healpix(lon[some] * u.deg, lat[some] * u.deg) >> (2 * (drawn - unit))
                d = np.array([dense.get(int(k), 0.0) for k in here])
                t = np.clip((np.log10(np.maximum(d, 1e-30)) - math.log10(light)) / math.log10(dark / light), 0, 1)[:, None]
                color = np.array(PALE) + (np.array(FULL) - np.array(PALE)) * (0.08 + 0.92 * t)
        edge = np.clip(np.sqrt(at[some]) * 1.6, 0, 1)[:, None]          # (part of a place covered, at an edge)
        out[some, :3] = np.round(np.array(SKY) + (color - np.array(SKY)) * edge).astype(np.uint8)

    # The plane of the Galaxy, for bearings.
    from astropy.coordinates import SkyCoord
    plane = SkyCoord(np.linspace(0, 360, 2400) * u.deg, np.zeros(2400) * u.deg, frame='galactic').icrs
    dots(plane.ra.deg, plane.dec.deg, PLANE)

    # A field of a degree or two is a speck:  each gets a ring, if they are few.
    drawn_cells = np.nonzero(part)[0]
    if not points and 0 < len(drawn_cells) <= 600:
        a, b = grid.healpix_to_lonlat(drawn_cells)
        groups = _groups(a.deg, b.deg, 4.0)
        if len(groups) <= 12:
            for lo, la, radius in groups:
                if radius < 8:
                    px, py = _project([lo], [la])
                    r = 20 + radius / 180 * WIDE / 2            # (seen also when the picture is drawn small)
                    turn = np.linspace(0, 2 * np.pi, 1440)
                    for w in np.arange(0, 6, 0.6):
                        i = ((px[0] + 1) / 2 * WIDE + (r + w) * np.cos(turn)).astype(int)
                        j = ((1 - py[0]) / 2 * HIGH + (r + w) * np.sin(turn)).astype(int)
                        ok = (i >= 0) & (i < WIDE) & (j >= 0) & (j < HIGH)
                        out[j[ok], i[ok]] = RING + (255,)

    rim = sky & ~(np.roll(sky, 1, 0) & np.roll(sky, -1, 0) & np.roll(sky, 1, 1) & np.roll(sky, -1, 1))
    out[rim] = PLANE + (255,)
    return _png(out)


def _png(rgba):
    import numpy as np
    high, wide, _ = rgba.shape
    rows = np.zeros((high, 1 + 4 * wide), dtype=np.uint8)
    rows[:, 1:] = rgba.reshape(high, -1)

    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', wide, high, 8, 6, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows.tobytes(), 9)) + chunk(b'IEND', b''))


def in_words(about):
    """How much of the sky, for a person:  from what make_coverage.py kept of a map."""
    if about.get('points'):
        return 'scattered over the sky'
    part = 100 * about['fraction']
    if part >= 99.5:
        return 'the whole sky'
    return f'{part:.0f}% of the sky' if part >= 9.5 else f'{part:.1f}% of the sky' if part >= 0.95 else f'{part:.2g}% of the sky'


def shade_words(about):
    """What the shading of a map means, for a person;  None if it is not shaded."""
    light, dark = about.get('light'), about.get('dark')
    if light is None or dark is None:
        return None

    def n(v):
        return f'{v:,.0f}' if v >= 10 else f'{v:.2g}'
    if about.get('kind') == 'images':
        return f'darker where more images overlap:  {n(light)} to {n(dark)} deep'
    return f'darker where denser:  about {n(light)} to {n(dark)} sources a square degree'
