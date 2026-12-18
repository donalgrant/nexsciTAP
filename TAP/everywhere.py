"""
One question of every catalog at once:  what is there at this position?

    /TAP/search-all?TARGET=M51&RADIUS=5

TARGET is a position (decimal degrees, or sexagesimal with the right ascension in hours) or the name
of an object, and RADIUS is in arcminutes.  The answer is JSON, one entry for each table the person
asking may see:

    n        for a catalog, its sources within the radius;  for a collection of images, the images
             whose footprint holds the position
    nearest  where there are none, how far the table's nearest source (or image center) is, in degrees;
             null if there is none within `looked` degrees
    adql     the query that returns the rows counted

It is this service's own, not a protocol of the IVOA:  a TAP query names its tables, and their columns
differ, so the same question of twelve tables is twelve queries, and a person has to know the tables first.
(Asked for on 16 December 2026, after a first tester looked for an object in one catalog that did not
cover it and was told nothing but "no rows".)

Distance rather than a map of what each table covers:  a map has to be made and kept, and for a catalog
of pointed observations it is a guess, while the distance to the nearest source is simply true.
"""
import csv
import json
import math
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from TAP import footprint

RADIUS = 5.0                    # arcminutes, where none is asked
MOST_RADIUS = 60.0              # arcminutes
LEAST_RADIUS = 1 / 60           # one arcsecond
LOOKED = 30.0                   # degrees:  how far the nearest source is looked for
AT_ONCE = 6                     # tables asked at the same time
MOST_NAME = 80                  # characters
WAIT = 8.0                      # seconds the name services have to answer, all together
GRACE = 2.0                     # seconds Simbad is waited for once NED has found the name
MOST_ANSWER = 200_000           # bytes read of its answer

INDEX, INDEX_LEVEL = 'hpx29', 29

# Simbad's answer before NED's:  it knows stars as well as galaxies, and for "M51" it gives the galaxy,
# where NED gives the middle of the pair, two arcminutes off.  It is asked at three addresses, and NED
# beside them, all at once:  on 16 December 2026, the day this was written, its home in Strasbourg was
# answering with redirects and one of the two at Harvard took connections and said nothing.
# Fixed addresses:  nothing a person types chooses the host.
SIMBAD = ('https://cds.unistra.fr/cgi-bin/nph-sesame/-ox/S?',
          'https://vizier.cfa.harvard.edu/viz-bin/nph-sesame/-ox/S?')
SIMBAD_TAP = 'https://simbad.cfa.harvard.edu/simbad/sim-tap/sync?request=doQuery&lang=adql&format=csv&query='
NED = 'https://ned.ipac.caltech.edu/srs/ObjectLookup?name='

class Problem(Exception):
    """What was asked cannot be answered;  the message is for the person, `status` for the program."""
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


_SEX = r'(\d{1,3})(?:\s*[h:d°]\s*|\s+)(\d{1,2})(?:\s*[m:\'′]\s*|\s+)(\d{1,2}(?:\.\d*)?)\s*[s"″]?'
_SEXAGESIMAL = re.compile(r'\s*' + _SEX + r'\s*[,\s]?\s*([-+−]?)\s*' + _SEX + r'\s*', re.I)
_NUMBER = r'[-+−]?(?:\d+(?:\.\d*)?|\.\d+)'
_DECIMAL = re.compile(r'\s*(' + _NUMBER + r')\s*d?(?:\s*,\s*|\s+)(' + _NUMBER + r')\s*d?\s*', re.I)


def position(text):
    """(lon, lat) in degrees if the text is a position, None if it is something else (a name)."""
    m = _DECIMAL.fullmatch(text)
    if m:
        lon, lat = (float(v.replace('−', '-')) for v in m.groups())
    else:
        m = _SEXAGESIMAL.fullmatch(text)
        if not m:
            return None
        h, hm, hs, sign, d, dm, ds = m.groups()
        if int(h) >= 24 or int(hm) >= 60 or float(hs) >= 60 or int(dm) >= 60 or float(ds) >= 60:
            raise Problem('That is not a position:  hours go to 23, and minutes and seconds to 59.')
        lon = 15 * (int(h) + int(hm) / 60 + float(hs) / 3600)
        lat = (int(d) + int(dm) / 60 + float(ds) / 3600) * (-1 if sign in ('-', '−') else 1)
    if not (-360 <= lon <= 360 and -90 <= lat <= 90):
        raise Problem('That is not a position:  right ascension is 0 to 360 degrees, declination -90 to 90.')
    return lon % 360.0, lat


class _Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _get(address):
    with urllib.request.build_opener(_Stay).open(
            urllib.request.Request(address, headers={'User-Agent': 'astronomical-archive'}), timeout=WAIT) as r:
        return r.read(MOST_ANSWER).decode('utf-8', 'replace')


def _of_simbad(text):
    if '<Sesame' not in text:
        raise ValueError('not an answer of Sesame')
    ra, dec = (re.search(rf'<{t}>\s*({_NUMBER})\s*</{t}>', text) for t in ('jradeg', 'jdedeg'))
    if not ra or not dec:
        return None
    name = re.search(r'<oname>([^<]{1,80})</oname>', text)
    # Its motion, at Simbad's epoch J2000 (for the match of one object across catalogs, TAP/xmatch.py).
    pm = [re.search(rf'<{t}>\s*({_NUMBER})\s*</{t}>', text) for t in ('pmRA', 'pmDE', 'epmRA', 'epmDE')]
    motion = (float(pm[0].group(1)), float(pm[1].group(1)), float(pm[2].group(1)) if pm[2] else 0.0,
              float(pm[3].group(1)) if pm[3] else 0.0) if pm[0] and pm[1] else None
    return float(ra.group(1)), float(dec.group(1)), ' '.join(name.group(1).split()) if name else '', motion


def _of_simbad_tap(text):
    rows = list(csv.reader(text.strip().splitlines()))
    if not rows or [c.strip().lower() for c in rows[0]] != ['ra', 'dec', 'main_id', 'pmra', 'pmdec']:
        raise ValueError('not an answer of the Simbad TAP service')
    if len(rows) < 2 or not rows[1][0] or not rows[1][1]:
        return None
    r = rows[1] + [''] * 2
    try:
        motion = (float(r[3]), float(r[4]), 0.0, 0.0) if r[3] and r[4] else None
    except ValueError:
        motion = None
    return float(r[0]), float(r[1]), ' '.join(r[2].split())[:80], motion


def _of_ned(text):
    best = json.loads(text).get('Preferred') or {}
    at = best.get('Position') or {}
    if at.get('RA') is None or at.get('Dec') is None:
        return None
    return float(at['RA']), float(at['Dec']), str(best.get('Name') or '')[:80]


def resolve(name):
    """{lon, lat, name, by} of the object of this name, asked of Simbad and of NED."""
    if len(name) > MOST_NAME or not re.fullmatch(r'[ -~]+', name):
        raise Problem(f'A name is at most {MOST_NAME} plain characters.')
    given = urllib.parse.quote(name, safe='')
    adql = "SELECT ra, dec, main_id, pmra, pmdec FROM basic JOIN ident ON oidref = oid WHERE id = '" + name.replace("'", "''") + "'"
    ask = [('Simbad', a + given, _of_simbad) for a in SIMBAD]
    ask += [('Simbad', SIMBAD_TAP + urllib.parse.quote(adql, safe=''), _of_simbad_tap), ('NED', NED + given, _of_ned)]

    pool = ThreadPoolExecutor(len(ask))
    waiting = {pool.submit(lambda a, read: read(_get(a)), address, read): by for by, address, read in ask}
    pool.shutdown(wait=False)
    until, ned, answered = time.monotonic() + WAIT, None, set()
    while waiting:
        # Simbad has said it has no such object, or NED has found it and Simbad has had its time.
        if ned and 'Simbad' in answered:
            break
        done, _ = wait(waiting, timeout=max(0, until - time.monotonic()), return_when=FIRST_COMPLETED)
        if not done:
            break
        for f in done:
            by = waiting.pop(f)
            try:
                found = f.result()
            except Exception:                               # silent, refused, or not an answer:  another may do
                continue
            answered.add(by)
            if not found or not (-90 <= found[1] <= 90 and 0 <= found[0] <= 360):
                continue
            at = {'lon': found[0], 'lat': found[1], 'name': re.sub(r'^NAME ', '', found[2]) or name, 'by': by}      # ("NAME" is Simbad's own mark)
            if len(found) > 3 and found[3] and all(math.isfinite(v) for v in found[3]):
                at['pm'], at['epoch'] = found[3], 2000.0            # mas/yr (times cos dec), at J2000
            if by == 'Simbad':
                return at
            ned, until = at, min(until, time.monotonic() + GRACE)
    if ned:
        return ned
    if not answered:
        raise Problem('Neither Simbad nor NED answered, so the name could not be looked up.  Try again shortly, or give a position.', 503)
    if 'Simbad' not in answered:
        raise Problem(f'NED has no object named "{name}", and Simbad, which knows the stars, is not answering just now.  '
                      'Try again shortly, or give a position.', 503)
    raise Problem(f'No object named "{name}" was found by {"Simbad or NED" if "NED" in answered else "Simbad"}.  '
                  'Check the spelling, or give a position.', 404)


def radius_of(text):
    """The radius in degrees, from arcminutes as text."""
    if not (text or '').strip():
        return RADIUS / 60
    try:
        r = float(text)
    except ValueError:
        r = math.nan
    if not LEAST_RADIUS * 0.999 <= r <= MOST_RADIUS:
        raise Problem(f'The radius is in arcminutes, from 1 arcsecond (0.0167) to {MOST_RADIUS:g}.')
    return r / 60


def _tables(cursor, vector):
    """[(table, its columns)] of those this connection may see and this module can ask, from the service's own listing."""
    cursor.execute("SELECT c.table_name, c.column_name FROM tap_schema.columns c JOIN tap_schema.tables t ON t.table_name = c.table_name "
                   "WHERE t.schema_name = 'main' ORDER BY c.table_name")
    out = {}
    for table, column in cursor.fetchall():
        out.setdefault(table, set()).add(column)
    return [(t, cols) for t, cols in out.items() if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', t) and all(v in cols for v in vector)]


def _steps(radius):
    """The radii looked within for the nearest source, in degrees:  from half a degree, doubling, to LOOKED."""
    r, out = max(0.5, 2 * radius), []
    while r < LOOKED:
        out.append(r)
        r *= 2
    return out + [LOOKED]


def _one(cursor, table, cols, vector, lon, lat, radius, series=()):
    """The entry of one table."""
    from TAP import duckdbsupport
    a, d = math.radians(lon), math.radians(lat)
    p = (math.cos(d) * math.cos(a), math.cos(d) * math.sin(a), math.sin(d))
    dot = ' + '.join(f'{c} * {v!r}' for c, v in zip(vector, p))
    chord = ' + '.join(f'({c} - {v!r}) * ({c} - {v!r})' for c, v in zip(vector, p))      # (exact where an angle is small)
    images = {'s_region', 's_fov'} <= cols

    def cone(r):
        cut = f'({dot}) >= {math.cos(math.radians(r))!r}'
        if INDEX in cols:
            cut += ' AND (' + ' OR '.join(f'{INDEX} BETWEEN {lo} AND {hi}'
                                          for lo, hi in duckdbsupport._cap_ranges(lon, lat, r, INDEX_LEVEL)) + ')'
        return cut

    entry = {'table': table, 'kind': 'images' if images else 'sources'}
    if images:
        where, adql = footprint._sql('covers', '', lon, lat, 0.0, *vector), f"CONTAINS(POINT('ICRS', {lon:.9f}, {lat:.9f}), s_region) = 1"
    else:
        where, adql = cone(radius), f"CONTAINS(POINT('ICRS', ra, dec), CIRCLE('ICRS', {lon:.9f}, {lat:.9f}, {radius:.9f})) = 1"
    entry['adql'] = f'SELECT * FROM {table} WHERE {adql}'

    try:
        cursor.execute(f'SELECT count(*) FROM "{table}" WHERE {where}')
        entry['n'] = int(cursor.fetchone()[0])
        if images and entry['n'] and 'spectral' in cols:
            # Spectral images or cubes here:  a spectrum at this place can be had (/spectrum, TAP/spectrum.py).
            # (Not stored light curves, which keep how they are read in the same column.)
            kind = "coalesce(dataproduct_type, '')" if 'dataproduct_type' in cols else "''"
            cursor.execute(f"SELECT count(*) FILTER (WHERE spectral IS NOT NULL AND {kind} <> 'timeseries'), "
                           f"count(*) FILTER (WHERE {kind} = 'timeseries') FROM \"{table}\" WHERE {where}")
            spectra, curves = cursor.fetchone()
            entry['spectra'] = bool(spectra)
            if curves:
                entry['lightcurves'] = int(curves)          # stored light curves (TAP/timeseries.py)
        if not images and entry['n'] and table in series:
            entry['lightcurve'] = True                      # a catalog of detections:  /lightcurve?POS=&TABLE=
        if not entry['n']:
            entry['nearest'] = None
            # Outward, doubling.  A step with nothing in it costs little (the index rules it out), and the
            # first with something holds no more than a few times what is nearer than its edge.  (A step
            # from 5 degrees to 30 read all 100 million rows of a table whose nearest source was at 8.)
            for r in _steps(radius):
                cursor.execute(f'SELECT min({chord}) FROM "{table}" WHERE {cone(r)}')
                least = cursor.fetchone()[0]
                if least is not None:
                    entry['nearest'] = round(math.degrees(2 * math.asin(min(1.0, math.sqrt(least) / 2))), 6)
                    break
    except duckdbsupport.QueryTimeout:
        raise
    except Exception as e:
        # One table that cannot be read does not take the others' answers with it.
        import sys
        sys.stderr.write(f'search-all: {table} was not searched: {type(e).__name__}\n')
        entry = {'table': table, 'kind': entry['kind'], 'n': None}
    finally:
        cursor.close()
    return entry


def search(conn, vector, lon, lat, radius):
    """The entries of every table, those with something first."""
    from TAP import duckdbsupport
    cursor = conn.cursor()
    try:
        tables = _tables(cursor, vector)
        try:
            cursor.execute('SELECT table_name FROM aiab.timeseries')
            series = {r[0] for r in cursor.fetchall()}
        except Exception:
            series = set()                  # (a catalog made before 17 December 2026 has no such listing)
    finally:
        cursor.close()
    # A cursor for each, made here, before anything runs beside anything else.  (And with no owner:  a
    # connection renewed under the other tables' questions would take theirs away.)
    tables = [(duckdbsupport.Cursor(conn._duck, None, conn._deadline), t, cols) for t, cols in tables]
    with ThreadPoolExecutor(AT_ONCE) as pool:
        found = list(pool.map(lambda t: _one(*t, vector, lon, lat, radius, series), tables))
    far = LOOKED + 1
    return sorted(found, key=lambda e: (-(e['n'] or 0), e['n'] is None, e['nearest'] if e.get('nearest') is not None else far, e['table']))
