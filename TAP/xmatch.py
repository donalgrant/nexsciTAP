"""
One object in every catalog:  which row of each is the object asked about, and how likely.

    /TAP/match?TARGET=<name or position>[&ERROR=arcsec][&TABLE=t][&PMRA=&PMDEC=&EPOCH=]

The search of every catalog (TAP/everywhere.py) says how many sources each table holds near a position;
this says which of them is the object (XMATCH-DESIGN.md, 18 December 2026).

Each catalog is matched to the position asked, not to the others.  For a candidate at separation d (a
vector east and north) with C the two positions' error covariances added, the likelihood ratio of
Sutherland and Saunders (1992) is

    LR = exp(-d' C^-1 d / 2) / (2 pi sqrt|C| rho)

where rho is the catalog's own density of sources there, counted each time in a ring of 1 to 3
arcminutes about the position;  and the chance that a candidate is the object is

    P_i = LR_i / (sum_j LR_j + (1 - c) / c)

with c the chance that the object is in that catalog at all (its descriptor's "prior", 0.5 if it says
nothing).  Positions alone:  no colors, magnitudes, shapes or fluxes, and no deblending.

What each catalog says of its errors, epoch and motions is its astrometry descriptor (TAP/astrometry.py).
When the object moves (Simbad's motion for a name, PMRA and PMDEC as given, or else the motion of its
match in a catalog that has motions, when that is significant), its position is moved to each
catalog's epoch, row by row where a catalog dates its rows, and the error grows with the motion's
error times the years.
"""
import json
import math
from concurrent.futures import ThreadPoolExecutor

from TAP import astrometry as am

INNER, OUTER = 1 / 60, 3 / 60           # degrees:  the ring the density is counted in
LEAST = 3.0                             # arcsec:  candidates are always looked for this far
FETCH = 30.0                            # arcsec:  rows read about the position, at least (and at most MOST_FETCH)
MOST_FETCH = 90.0
NSIGMA = 5.0                            # a candidate is within 5 sigma (or LEAST)
MATCH, LIKELY = 0.9, 0.5                # P at or above which a row is called a match, a likely match
OTHERS = 5
NAME_ERROR = 1.0                        # arcsec:  the error taken for a position from a name
POSITION_ERROR = 1.0                    # arcsec:  for a position given, unless ERROR says
MOST_ERROR = 60.0
SIGNIFICANT_PM = 3.0                    # a motion is used when it is this many times its error
LEAST_PM = 5.0                          # mas/yr, and at least this
SAID = ('Matched by position alone:  separations, the errors each catalog gives, and how crowded each catalog '
        'is there.  No colors, magnitudes or shapes;  no deblending.  P is the chance that the row is the object '
        'asked about, given that the object is in the catalog with the chance "prior".')


class Problem(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------------------------- geometry

def unit(lon, lat):
    a, d = math.radians(lon), math.radians(lat)
    return math.cos(d) * math.cos(a), math.cos(d) * math.sin(a), math.sin(d)


def offset(lon0, lat0, lon, lat):
    """(east, north) of (lon, lat) seen from (lon0, lat0), arcsec, on the tangent plane."""
    a0, d0, a, d = map(math.radians, (lon0, lat0, lon, lat))
    c = math.sin(d0) * math.sin(d) + math.cos(d0) * math.cos(d) * math.cos(a - a0)
    x = math.cos(d) * math.sin(a - a0) / c
    y = (math.cos(d0) * math.sin(d) - math.sin(d0) * math.cos(d) * math.cos(a - a0)) / c
    return math.degrees(x) * 3600, math.degrees(y) * 3600


def separation(lon0, lat0, lon, lat):
    """arcsec, exact at any angle."""
    p, q = unit(lon0, lat0), unit(lon, lat)
    chord = math.sqrt(sum((a - b) ** 2 for a, b in zip(p, q)))
    return math.degrees(2 * math.asin(min(1.0, chord / 2))) * 3600


def moved(lon, lat, pmra, pmdec, years):
    """The position after `years` of a motion of pmra (times cos dec) and pmdec, mas/yr:  along the
    tangent plane, which differs from the great circle by far less than any catalog's error for
    the motions and spans met here."""
    e, n = pmra * years / 1000, pmdec * years / 1000            # arcsec
    a0, d0 = math.radians(lon), math.radians(lat)
    x, y = math.radians(e / 3600), math.radians(n / 3600)
    rho = math.hypot(x, y)
    if rho == 0:
        return lon, lat
    c = math.atan(rho)
    lat2 = math.asin(math.cos(c) * math.sin(d0) + y * math.sin(c) * math.cos(d0) / rho)
    lon2 = a0 + math.atan2(x * math.sin(c), rho * math.cos(d0) * math.cos(c) - y * math.sin(d0) * math.sin(c))
    return math.degrees(lon2) % 360, math.degrees(lat2)


def chi2(d, C):
    det = C[0][0] * C[1][1] - C[0][1] * C[1][0]
    e, n = d
    return (C[1][1] * e * e - 2 * C[0][1] * e * n + C[0][0] * n * n) / det, det


def plus(*cs):
    return [[sum(c[i][j] for c in cs) for j in range(2)] for i in range(2)]


def circle(s):
    return [[s * s, 0.0], [0.0, s * s]]


# --------------------------------------------------------------------------------------------- the object

def seed_of(lon, lat, error, year=None, pm=None, by='position'):
    """The object asked about:  where, how well known (arcsec, 1 sigma), when, and how it moves
    (pmra*cos dec, pmdec, their errors, mas/yr)."""
    return {'lon': lon, 'lat': lat, 'error': error, 'year': year, 'pm': pm, 'by': by}


def seed_at(seed, year, spread=0.0):
    """(lon, lat, covariance) of the object at `year`;  `spread` the years, one sigma, by which the
    epoch itself is uncertain."""
    C = circle(seed['error'])
    if seed.get('pm') and seed.get('year') is not None and year is not None:
        dt = year - seed['year']
        pmra, pmdec, ea, ed = seed['pm']
        lon, lat = moved(seed['lon'], seed['lat'], pmra, pmdec, dt)
        C = plus(C, [[(ea * dt / 1000) ** 2 + (pmra * spread / 1000) ** 2, (pmra * pmdec * spread * spread / 1e6)],
                     [(pmra * pmdec * spread * spread / 1e6), (ed * dt / 1000) ** 2 + (pmdec * spread / 1000) ** 2]])
        return lon, lat, C
    return seed['lon'], seed['lat'], C


# --------------------------------------------------------------------------------------------- the chances

def chances(candidates, rho, prior):
    """Each candidate's LR and P, from its chi2 and |C| (set on it), rho per square arcsec."""
    for c in candidates:
        c['lr'] = math.exp(-c['chi2'] / 2) / (2 * math.pi * math.sqrt(c['det']) * rho)
    total = sum(c['lr'] for c in candidates) + (1 - prior) / prior
    for c in candidates:
        c['p'] = c['lr'] / total
    return sorted(candidates, key=lambda c: -c['p'])


def verdict(p):
    return 'match' if p >= MATCH else 'likely' if p >= LIKELY else 'uncertain'


# --------------------------------------------------------------------------------------------- one table

def _q(name):
    if not am._NAME.fullmatch(str(name)):
        raise Problem('A column\'s name is not one this service can ask for.', 500)
    return f'"{name}"'


def _cone(vector, lon, lat, r_deg, index=None):
    from TAP import duckdbsupport
    p = unit(lon, lat)
    dot = ' + '.join(f'{_q(c)} * {v!r}' for c, v in zip(vector, p))
    cut = f'({dot}) >= {math.cos(math.radians(r_deg))!r}'
    if index:
        cut += ' AND (' + ' OR '.join(f'{index} BETWEEN {lo} AND {hi}'
                                      for lo, hi in duckdbsupport._cap_ranges(lon, lat, r_deg, 29)) + ')'
    return cut, dot


def _literal(v):
    if isinstance(v, bool) or v is None:
        return 'NULL'
    if isinstance(v, (int, float)):
        return repr(v)
    return "'" + str(v).replace("'", "''") + "'"


def match_table(cursor, table, cols, vector, seed, desc, series=False):
    """The entry of one table:  its candidates and their chances, or for a catalog of detections the
    detections near the object."""
    index = 'hpx29' if 'hpx29' in cols else None
    nominal = (desc or {}).get('epoch', {}) or {}
    year0 = nominal.get('year')
    lon, lat, C0 = seed_at(seed, year0)
    moved_by = separation(seed['lon'], seed['lat'], lon, lat) if (lon, lat) != (seed['lon'], seed['lat']) else 0.0
    slack = 0.0
    if seed.get('pm') and seed.get('year') is not None and nominal.get('column'):
        slack = math.hypot(seed['pm'][0], seed['pm'][1]) * 10 / 1000      # rows dated up to 10 years from the typical
    fetch = min(MOST_FETCH, max(FETCH, NSIGMA * seed['error'] * 2) + slack)

    entry = {'table': table, 'kind': (desc or {}).get('kind', 'objects'), 'described': desc is not None,
             'prior': (desc or {}).get('prior', am.DEFAULT_PRIOR), 'epoch_used': year0,
             'moved_by': round(moved_by, 3)}
    if desc is None:
        entry['error_used'] = f'{am.UNDESCRIBED_ERROR} arcsec (the table does not say how good its positions are)'

    # How crowded:  the ring of 1 to 3 arcminutes.
    outer, _ = _cone(vector, lon, lat, OUTER, index)
    inner = _cone(vector, lon, lat, INNER)[0]
    cursor.execute(f'SELECT count(*), count(*) FILTER (WHERE {inner}) FROM "{table}" WHERE {outer}')
    n3, n1 = cursor.fetchone()
    area = math.pi * ((OUTER * 3600) ** 2 - (INNER * 3600) ** 2)
    rho = max(int(n3) - int(n1), 1) / area
    entry['density'] = round(rho * 3600, 3)                 # per square arcminute

    wanted = ['ra', 'dec'] + ([c for c in am.columns_needed(desc) if c in cols] if desc else [])
    if desc is None:
        for c in ('designation', 'name', 'source_id', 'object_id'):
            if c in cols:
                wanted.append(c)
                break
    cut, _ = _cone(vector, lon, lat, fetch / 3600, index)
    cursor.execute(f'SELECT {", ".join(_q(c) for c in wanted)} FROM "{table}" WHERE {cut}')
    rows = [dict(zip(wanted, r)) for r in cursor.fetchall()]
    ident = (desc or {}).get('id') or next((c for c in wanted[2:] if c in ('designation', 'name', 'source_id', 'object_id')), None)

    if entry['kind'] == 'detections':
        near = [r for r in rows if separation(lon, lat, float(r['ra']), float(r['dec'])) <= max(LEAST, NSIGMA * seed['error'])]
        entry['detections'] = len(near)
        entry['radius'] = max(LEAST, NSIGMA * seed['error'])
        if series and near:
            entry['lightcurve'] = True
        entry['adql'] = (f"SELECT * FROM {table} WHERE CONTAINS(POINT('ICRS', ra, dec), "
                         f"CIRCLE('ICRS', {lon:.9f}, {lat:.9f}, {entry['radius'] / 3600:.9f})) = 1")
        return entry

    found = []
    for r in rows:
        if r['ra'] is None or r['dec'] is None:
            continue
        ra, dec = float(r['ra']), float(r['dec'])
        y = am.year_of(desc, r)
        slon, slat, Cs = seed_at(seed, y if y is not None else year0, am.spread_of(desc))
        a, b, pa = am.ellipse(desc, r)
        C = plus(Cs, am.covariance(a, b, pa))
        d = offset(slon, slat, ra, dec)
        x2, det = chi2(d, C)
        sep = math.hypot(*d)
        if x2 > NSIGMA ** 2 and sep > LEAST:
            continue
        c = {'id': None if ident is None or r.get(ident) is None else str(r[ident]), 'ra': ra, 'dec': dec,
             'sep': round(sep, 3), 'nsig': round(math.sqrt(x2), 2), 'chi2': x2, 'det': det,
             'error': [round(a, 3), round(b, 3), round(pa, 1)]}
        if y is not None and nominal.get('column'):
            c['epoch'] = round(y, 3)
        pm = am.motion(desc, r)
        if pm:
            c['pm'] = [round(v, 3) for v in pm]
            c['year'] = y
        found.append(c)
    ranked = chances(found, rho, entry['prior'])
    for c in ranked:
        c['p'] = round(c['p'], 4)
        c['lr'] = float(f"{c['lr']:.4g}")
        c.pop('chi2')
        c.pop('det')
    entry['candidates'] = len(ranked)
    if ranked:
        best = ranked[0]
        entry['best'] = dict(best, verdict=verdict(best['p']))
        entry['others'] = ranked[1:1 + OTHERS]
        if ident is not None and best['id'] is not None:
            raw = next(r[ident] for r in rows if r.get(ident) is not None and str(r[ident]) == best['id'])
            # (The circle lets the index find it:  by its name alone, every row would be read.)
            entry['adql'] = (f"SELECT * FROM {table} WHERE {ident} = {_literal(raw)} AND CONTAINS(POINT('ICRS', ra, dec), "
                             f"CIRCLE('ICRS', {best['ra']:.9f}, {best['dec']:.9f}, {1 / 3600:.9f})) = 1")
        else:
            entry['adql'] = (f"SELECT * FROM {table} WHERE CONTAINS(POINT('ICRS', ra, dec), "
                             f"CIRCLE('ICRS', {best['ra']:.9f}, {best['dec']:.9f}, {0.01 / 3600:.9f})) = 1")
    return entry


# --------------------------------------------------------------------------------------------- every table

def described(cursor):
    """{table: descriptor} from the catalog's listing (none for a catalog made before 18 December 2026)."""
    try:
        cursor.execute('SELECT table_name, descriptor FROM aiab.astrometry')
        return {t: json.loads(d) for t, d in cursor.fetchall()}
    except Exception:
        return {}


def _motion_from(entries, descs):
    """A motion to use for the object, from its match in a catalog that has motions:  (entry, best) or None.
    The most precise significant one;  a catalog that gives no errors of its motions is taken as precise."""
    picks = []
    for e in entries:
        b = e.get('best')
        if not b or b['p'] < MATCH or 'pm' not in b or b.get('year') is None:
            continue
        pmra, pmdec, ea, ed = b['pm']
        size, err = math.hypot(pmra, pmdec), math.hypot(ea, ed)
        if size >= LEAST_PM and size >= SIGNIFICANT_PM * err:
            picks.append((err, e['table'], e, b))
    if not picks:
        return None
    picks.sort(key=lambda p: (p[0], p[1]))
    return picks[0][2], picks[0][3]


def match(conn, tables, vector, seed, series=frozenset(), only=None, at_once=6):
    """
    Every table's entry, those with a match first.  `tables` is [(table, columns)] as everywhere._tables
    gives (the ones this person may see);  collections of images are left out.
    """
    from TAP import duckdbsupport
    cursor = conn.cursor()
    try:
        descs = described(cursor)
    finally:
        cursor.close()
    tables = [(t, cols) for t, cols in tables if not ({'s_region', 's_fov'} <= cols) and (only is None or t == only)]

    def run(s):
        work = [(duckdbsupport.Cursor(conn._duck, None, conn._deadline), t, cols) for t, cols in tables]

        def one(cursor, t, cols):
            try:
                return match_table(cursor, t, cols, vector, s, descs.get(t), t in series)
            except duckdbsupport.QueryTimeout:
                raise
            except Problem:
                raise
            except Exception as e:
                import sys
                sys.stderr.write(f'match: {t} was not matched: {type(e).__name__}: {e}\n')
                return {'table': t, 'error': 'This table could not be matched just now.'}
            finally:
                cursor.close()
        with ThreadPoolExecutor(at_once) as pool:
            return list(pool.map(lambda w: one(*w), work))

    entries = run(seed)
    used = None
    if not seed.get('pm') and only is None:
        took = _motion_from(entries, descs)
        if took:
            e, b = took
            a = b['error'][0]
            year = b['year']
            seed = seed_of(b['ra'], b['dec'], max(a, 0.001), year, tuple(b['pm']), by=f"{e['table']} {b['id'] or ''}".strip())
            used = {'table': e['table'], 'id': b['id'], 'pm': b['pm'][:2], 'year': round(year, 3)}
            entries = run(seed)

    order = {'match': 0, 'likely': 1, 'uncertain': 2}
    entries.sort(key=lambda e: (order.get((e.get('best') or {}).get('verdict'), 3 if not e.get('detections') else 2),
                                -((e.get('best') or {}).get('p') or 0), e['table']))
    return {'tables': entries, 'motion_from': used, 'said': SAID}


# --------------------------------------------------------------------------------------------- what was asked

def _float(asked, key, low, high, what):
    v = asked.get(key)
    if v in (None, ''):
        return None
    try:
        x = float(v)
    except ValueError:
        x = float('nan')
    if not math.isfinite(x) or not low <= x <= high:
        raise Problem(f'{key} is {what}, from {low:g} to {high:g}.')
    return x


def seed_from(asked, everywhere):
    """The object asked about, from TARGET (a position or a name), ERROR (arcsec), and PMRA, PMDEC (mas/yr,
    pmra times cos dec) with EPOCH (a decimal year) where the asker gives the motion."""
    target = asked.get('TARGET', '')
    error = _float(asked, 'ERROR', 0.001, MOST_ERROR, 'the position\'s error in arcseconds (one sigma)')
    pmra = _float(asked, 'PMRA', -20000, 20000, 'a motion in mas/yr')
    pmdec = _float(asked, 'PMDEC', -20000, 20000, 'a motion in mas/yr')
    epoch = _float(asked, 'EPOCH', 1800, 2200, 'a year')
    if (pmra is None) != (pmdec is None) or (pmra is not None and epoch is None):
        raise Problem('A motion is PMRA and PMDEC together, with EPOCH, the year the position is at.')
    at = everywhere.position(target)
    if at:
        s = seed_of(at[0], at[1], error or POSITION_ERROR, epoch, (pmra, pmdec, 0.0, 0.0) if pmra is not None else None)
        return s
    found = everywhere.resolve(target)
    pm, year = found.get('pm'), found.get('epoch')
    if pmra is not None:
        pm, year = (pmra, pmdec, 0.0, 0.0), epoch
    s = seed_of(found['lon'], found['lat'], error or NAME_ERROR, year, pm, by=found.get('by') or 'name')
    s['name'] = found.get('name')
    return s


def as_votable(out):
    """The answer as a VOTable:  one row a table."""
    import io
    from astropy.table import Table
    rows = []
    for e in out['tables']:
        b = e.get('best') or {}
        rows.append((e['table'], e.get('kind', ''), b.get('verdict', 'none' if not e.get('detections') else 'detections'),
                     float(b.get('p', float('nan'))), str(b.get('id') or ''), float(b.get('ra', float('nan'))),
                     float(b.get('dec', float('nan'))), float(b.get('sep', float('nan'))), float(b.get('nsig', float('nan'))),
                     int(e.get('candidates') or 0), int(e.get('detections') or 0), float(e.get('density', float('nan'))),
                     float(e.get('prior', float('nan'))), bool(e.get('described')), e.get('adql', '')))
    t = Table(rows=rows or None, names=('table_name', 'kind', 'verdict', 'p', 'id', 'ra', 'dec', 'sep', 'nsig', 'candidates',
                                        'detections', 'density', 'prior', 'described', 'adql'),
              dtype=('U64', 'U16', 'U16', 'f8', 'U128', 'f8', 'f8', 'f8', 'f8', 'i4', 'i4', 'f8', 'f8', 'bool', 'U1024'))
    for c, u in (('ra', 'deg'), ('dec', 'deg'), ('sep', 'arcsec'), ('density', 'arcmin-2')):
        t[c].unit = u
    t['p'].description = 'The chance that the row is the object asked about'
    t['nsig'].description = 'The separation in units of the two positions\' errors combined'
    t.meta['description'] = SAID
    buf = io.BytesIO()
    t.write(buf, format='votable')
    return buf.getvalue()
