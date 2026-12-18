"""
Light curves:  the time axis, and the VOTable a light curve is answered with.

A light curve here is a list of points, each a time, a value (a magnitude or a flux), its error, the
band, flags, and what it came from.  Two sources make them (TIMESERIES-DESIGN.md):  a stored light
curve, one table of a file (TESS, Kepler), and the detections of a catalog of single-epoch photometry
within a small radius of a position (NEOWISE).

Time.  Each light curve stays in its own time system, which the answer states in a VOTable 1.4
TIMESYS:  the scale (TDB, UTC ...) and the place the times refer to (the solar system's barycenter,
the observer ...).  Times are never converted from one system to another;  only their origin is
moved, so that the column is MJD in that system:  TESS's BTJD (BJD - 2457000) and Kepler's BKJD
(BJD - 2454833) by their files' BJDREFI + BJDREFF, a JD by 2400000.5.  The column is called `mjd`,
which is what Firefly looks for.

The answer follows the IVOA Note "Annotation of light curves in VOTable" where it can:  TIMESYS,
UCDs `time.epoch;meta.main`, `phot.mag` or `phot.flux`, their errors, and a group describing each
band.  It does not put each band in a table of its own, as the Note does, because Firefly reads only
the first table:  a `band` column says which band a point is in.  It carries Firefly's own hints as
table INFOs:  the chart to draw (magnitudes upside down), and which columns the Time Series Tool is to
use for time, value and error.

Written 17 December 2026 (TIMESERIES-DESIGN.md, phase 1).
"""
import json
import math
import re
from urllib.parse import quote
from xml.sax.saxutils import escape

MJD_ZERO = 2400000.5

# FITS TIMEREF (and a few spellings of it) to VOTable's refposition
REFPOSITION = {
    'SOLARSYSTEM': 'BARYCENTER', 'BARYCENTER': 'BARYCENTER', 'BARYCENTRIC': 'BARYCENTER', 'SSB': 'BARYCENTER',
    'HELIOCENTER': 'HELIOCENTER', 'HELIOCENTRIC': 'HELIOCENTER',
    'GEOCENTER': 'GEOCENTER', 'GEOCENTRIC': 'GEOCENTER',
    'TOPOCENTER': 'TOPOCENTER', 'TOPOCENTRIC': 'TOPOCENTER', 'LOCAL': 'TOPOCENTER', 'SPACECRAFT': 'TOPOCENTER',
    'EMBARYCENTER': 'EMBARYCENTER',
}
TIMESCALES = ('TDB', 'TT', 'TAI', 'UTC', 'TCB', 'TCG', 'GPS', 'UT1', 'LOCAL', 'UNKNOWN')

MOST_POINTS = 200000        # points one light curve gives at most
DEFAULT_POINTS = 50000      # and without MAXREC


class LightCurveError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def timesys(scale, position, origin='MJD-origin'):
    """A time system, checked:  {'timescale', 'refposition', 'timeorigin'}."""
    scale = (scale or 'UNKNOWN').strip().upper()
    if scale not in TIMESCALES:
        raise LightCurveError(f'Unknown time scale {scale!r}.')
    pos = REFPOSITION.get((position or 'TOPOCENTER').strip().upper())
    if pos is None:
        raise LightCurveError(f'Unknown time reference position {position!r}.')
    return {'timescale': scale, 'refposition': pos, 'timeorigin': origin}


def timesys_of_header(h, scale=None, position=None):
    """The time system a FITS header states (TIMESYS, TIMEREF), unless given."""
    return timesys(scale or h.get('TIMESYS') or 'UNKNOWN', position or h.get('TIMEREF') or 'TOPOCENTER')


def jd_reference(h, keys=None):
    """
    The Julian date a file's times count from:  BJDREFI + BJDREFF (TESS, Kepler), MJDREFI + MJDREFF,
    MJDREF or JDREF, by whichever the header has (or the keys named, as `["BJDREFI", "BJDREFF"]`).
    None when it has none.
    """
    if keys:
        vals = [h.get(k) for k in keys]
        if any(v is None for v in vals):
            return None
        total = sum(float(v) for v in vals)
        return total + MJD_ZERO if any(k.upper().startswith('MJD') for k in keys) else total
    for i, f, add in (('BJDREFI', 'BJDREFF', 0.0), ('JDREFI', 'JDREFF', 0.0), ('MJDREFI', 'MJDREFF', MJD_ZERO)):
        if h.get(i) is not None:
            return float(h[i]) + float(h.get(f) or 0.0) + add
    if h.get('MJDREF') is not None:
        return float(h['MJDREF']) + MJD_ZERO
    if h.get('JDREF') is not None:
        return float(h['JDREF'])
    return None


def to_mjd(values, reference_jd=None, origin='MJD'):
    """
    Times as MJD in their own system:  counted from a reference Julian date, or given as JD or MJD.
    Works on a number or a numpy array.
    """
    if reference_jd is not None:
        return values + (float(reference_jd) - MJD_ZERO)
    origin = (origin or 'MJD').upper()
    if origin == 'JD':
        return values - MJD_ZERO
    if origin == 'MJD':
        return values
    raise LightCurveError(f'Unknown time origin {origin!r}:  MJD or JD, or a reference date.')


# ------------------------------------------------------------------------------------- stored light curves

STORED = ('A light curve as this service holds it:  from {source}, the table {hdu} of its file;  its times moved to MJD '
          'in the file\'s own time system (TIMESYS), and nothing else changed.  Points its quality flags mark not to use '
          'are left out unless BAD=keep.')


def from_stored(read, row, keep_bad=False):
    """
    The points of a stored light curve (a binary table of its file, as the ingest found it), and how many
    its quality flags marked not to use.  Read by byte range at the place the ingest recorded.
    Returns (points, bad, kept), kept being what the ingest recorded of it (time system, band, unit ...).
    """
    import warnings
    import numpy as np
    from astropy.io import fits
    from TAP import cutout
    kept = json.loads(row['spectral'])
    lay = json.loads(row['companions'])['layout'][str(row['hdu'])]
    if lay['bytes'] > 64 * 1024 * 1024:
        raise LightCurveError('This light curve is larger than this service reads for one.', 413)
    h, length = cutout._header_at(read, int(lay['head']))
    if int(lay['head']) + length != lay['start']:
        raise LightCurveError('The light curve\'s file is not as its table describes it.', 502)
    raw = read(lay['start'], lay['start'] + lay['bytes'] - 1) if lay['bytes'] else b''
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        data = fits.BinTableHDU.fromstring(h.tostring().encode('ascii') + raw + b'\0' * (-len(raw) % 2880)).data
    times = to_mjd(np.asarray(data[kept['time']], dtype=float).ravel(), kept.get('reference_jd'), kept.get('time_origin') or 'MJD')
    value = np.asarray(data[kept['flux']], dtype=float).ravel()
    err = None
    if kept.get('error'):
        e = np.asarray(data[kept['error']], dtype=float).ravel()
        with np.errstate(invalid='ignore', divide='ignore'):
            err = {'variance': np.sqrt(e), 'ivar': 1 / np.sqrt(e)}.get(kept.get('error_is'), e)
    flags = None
    bad = ~np.isfinite(times) | ~np.isfinite(value)
    if kept.get('mask'):
        flags = np.asarray(data[kept['mask']]).ravel().astype(np.int64)
        bad |= (flags & kept['mask_bad']) != 0 if kept.get('mask_bad') else flags != 0
    source = row['obs_publisher_did']
    band = kept.get('band') or ''
    out = []
    for i in range(len(times)):
        if (bad[i] and not keep_bad) or not math.isfinite(times[i]):
            continue
        out.append({'mjd': float(times[i]), 'value': float(value[i]),
                    'err': None if err is None or not np.isfinite(err[i]) else float(err[i]),
                    'band': band, 'flags': None if flags is None else int(flags[i]), 'bad': bool(bad[i]), 'source': source})
    return out, int(bad.sum()), kept


# ------------------------------------------------------------------------------------- a catalog of detections
#
# A catalog of single-epoch photometry (one row a detection) is marked at ingest as time series by a
# descriptor, kept in its Parquet files' metadata under KEY and listed by the catalog tool in
# aiab.timeseries:
#
#   {"time": "mjd", "timesys": "UTC", "refposition": "TOPOCENTER", "time_origin": "MJD",
#    "value": "mag", "unit": "mag",
#    "bands": [{"name": "W1", "value": "w1mpro", "error": "w1sigmpro", "id": "WISE/WISE.W1", "wavelength": 3.368,
#               "system": "Vega", "good": [{"column": "cc_flags", "char": 0, "op": "=", "value": "0"}]}, ...],
#    "good": [{"column": "qual_frame", "op": ">", "value": 0}, ...],
#    "id": "source_id", "frame": ["scan_id", "frame_num"]}
#
# "good" are the conditions a detection must meet to be used (IRSA's advice for NEOWISE, for one);  one
# that fails them is left out, or kept and marked with BAD=keep.  "frame" names the columns that say
# which exposure a detection is from:  two detections within the radius from one exposure are two
# sources, which the answer says.  Every name is checked against the table's columns, and every value
# is a number or a short plain word, so nothing of it reaches SQL but quoted names and literals.

KEY = 'aiab.timeseries'
OPS = ('=', '!=', '<', '<=', '>', '>=')
RADIUS = 1.0                # arcsec, the default
MOST_RADIUS = 10.0
_WORD = re.compile(r'[A-Za-z0-9 _.+-]{0,20}')
_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,62}')


def _conditions(given, columns, where):
    out = []
    if not isinstance(given, list) or len(given) > 12:
        raise LightCurveError(f'{where}:  "good" is a list of at most 12 conditions.')
    for c in given:
        if not isinstance(c, dict) or set(c) - {'column', 'op', 'value', 'char'} or not {'column', 'op', 'value'} <= set(c):
            raise LightCurveError(f'{where}:  a condition is {{"column", "op", "value"}}, and "char" if it looks at one character.')
        if c['column'] not in columns:
            raise LightCurveError(f'{where}:  there is no column {str(c["column"])[:64]!r}.')
        if c['op'] not in OPS:
            raise LightCurveError(f'{where}:  op is one of ' + ' '.join(OPS) + '.')
        v = c['value']
        if isinstance(v, bool) or not (isinstance(v, (int, float)) and math.isfinite(v)) and not (isinstance(v, str) and _WORD.fullmatch(v)):
            raise LightCurveError(f'{where}:  a value is a number or a short plain word.')
        char = c.get('char')
        if char is not None and (isinstance(char, bool) or not isinstance(char, int) or not 0 <= char < 64):
            raise LightCurveError(f'{where}:  char is the place of the character, from 0.')
        out.append({'column': c['column'], 'op': c['op'], 'value': v, **({'char': char} if char is not None else {})})
    return out


def check_descriptor(d, columns):
    """A time-series descriptor, checked against the table's columns and put in order;  or LightCurveError."""
    columns = set(columns)
    if not isinstance(d, dict):
        raise LightCurveError('The time-series descriptor is a JSON object.')
    extra = set(d) - {'time', 'timesys', 'refposition', 'time_origin', 'value', 'unit', 'bands', 'good', 'id', 'frame'}
    if extra:
        raise LightCurveError('The time-series descriptor has keys it may not:  ' + ', '.join(sorted(map(str, extra)))[:200])
    if d.get('time') not in columns:
        raise LightCurveError('The time-series descriptor\'s "time" is not a column of the table.')
    system = timesys(d.get('timesys') or 'UNKNOWN', d.get('refposition') or 'TOPOCENTER')
    origin = (d.get('time_origin') or 'MJD').upper()
    if origin not in ('MJD', 'JD'):
        raise LightCurveError('The time-series descriptor\'s "time_origin" is MJD or JD.')
    if d.get('value', 'mag') not in ('mag', 'flux'):
        raise LightCurveError('The time-series descriptor\'s "value" is mag or flux.')
    unit = d.get('unit') or ''
    if not isinstance(unit, str) or not _WORD.fullmatch(unit.replace('/', '')):
        raise LightCurveError('The time-series descriptor\'s "unit" is a short unit.')
    bands = d.get('bands')
    if not isinstance(bands, list) or not 0 < len(bands) <= 8:
        raise LightCurveError('The time-series descriptor has one to eight "bands".')
    out_bands, names = [], set()
    for b in bands:
        if not isinstance(b, dict) or set(b) - {'name', 'value', 'error', 'id', 'wavelength', 'system', 'good'}:
            raise LightCurveError('A band of the time-series descriptor has "name", "value", and may have "error", "id", '
                                  '"wavelength", "system" and "good".')
        if not isinstance(b.get('name'), str) or not _WORD.fullmatch(b['name']) or not b['name'] or b['name'] in names:
            raise LightCurveError('Each band of the time-series descriptor has a name of its own, a short plain word.')
        names.add(b['name'])
        for role in ('value', 'error'):
            if (role == 'value' or b.get(role)) and b.get(role) not in columns:
                raise LightCurveError(f'The band {b["name"]}:  its {role} is not a column of the table.')
        w = b.get('wavelength')
        if w is not None and (isinstance(w, bool) or not isinstance(w, (int, float)) or not 0 < w < 1e6):
            raise LightCurveError(f'The band {b["name"]}:  its wavelength is a positive number of micrometers.')
        for k in ('id', 'system'):
            if b.get(k) is not None and not (isinstance(b[k], str) and re.fullmatch(r'[A-Za-z0-9 _./+-]{1,64}', b[k])):
                raise LightCurveError(f'The band {b["name"]}:  its {k} is a short plain name.')
        out_bands.append({'name': b['name'], 'value': b['value'], 'error': b.get('error'), 'id': b.get('id'),
                          'wavelength': w, 'system': b.get('system'),
                          'good': _conditions(b.get('good', []), columns, f'The band {b["name"]}')})
    for k in ('id',):
        if d.get(k) is not None and d[k] not in columns:
            raise LightCurveError(f'The time-series descriptor\'s "{k}" is not a column of the table.')
    frame = d.get('frame') or []
    if not isinstance(frame, list) or len(frame) > 4 or any(f not in columns for f in frame):
        raise LightCurveError('The time-series descriptor\'s "frame" is a list of at most four columns of the table.')
    return {'time': d['time'], 'timesys': system['timescale'], 'refposition': system['refposition'], 'time_origin': origin,
            'value': d.get('value', 'mag'), 'unit': unit, 'bands': out_bands,
            'good': _conditions(d.get('good', []), columns, 'The time-series descriptor'), 'id': d.get('id'), 'frame': list(frame)}


def renamed(d, renames):
    """A descriptor with its columns renamed as {old: new} says (for a rewrite of the table)."""
    r = lambda c: renames.get(c, c) if c else c
    out = dict(d, time=r(d['time']), id=r(d.get('id')), frame=[r(f) for f in d.get('frame') or []],
               good=[dict(c, column=r(c['column'])) for c in d.get('good') or []],
               bands=[dict(b, value=r(b['value']), error=r(b.get('error')), good=[dict(c, column=r(c['column'])) for c in b.get('good') or []])
                      for b in d['bands']])
    return out


def _q(name):
    if not _NAME.fullmatch(str(name)):
        raise LightCurveError('A column\'s name is not one this service can ask for.', 500)
    return f'"{name}"'


def _literal(v):
    return repr(float(v)) if isinstance(v, (int, float)) else "'" + str(v).replace("'", "''") + "'"


def _good_sql(conditions):
    parts = []
    for c in conditions:
        col = _q(c['column'])
        if 'char' in c:
            col = f'substr(CAST({col} AS VARCHAR), {int(c["char"]) + 1}, 1)'
        elif isinstance(c['value'], str):
            col = f'CAST({col} AS VARCHAR)'
        parts.append(f'coalesce({col} {c["op"]} {_literal(c["value"])}, false)')
    return ' AND '.join(parts) or 'true'


def assemble(cursor, table, desc, vector, lon, lat, radius, window=None, bands=None, keep_bad=False, most=DEFAULT_POINTS):
    """
    The light curve at a position from a catalog of detections:  (points, said), points as votable()
    takes them, said the warnings to give.  radius in arcseconds.  Through the cursor of the person's
    own connection, so a table they may not see gives nothing.
    """
    from TAP import duckdbsupport
    r = math.radians(radius / 3600)
    a, d = math.radians(lon), math.radians(lat)
    p = (math.cos(d) * math.cos(a), math.cos(d) * math.sin(a), math.sin(d))
    dot = ' + '.join(f'{_q(c)} * {v!r}' for c, v in zip(vector, p))
    where = f'({dot}) >= {math.cos(r)!r} AND (' + ' OR '.join(
        f'hpx29 BETWEEN {lo} AND {hi}' for lo, hi in duckdbsupport._cap_ranges(lon, lat, radius / 3600, 29)) + ')'
    t = _q(desc['time'])
    if window:
        offset = 0.0 if desc['time_origin'] == 'MJD' else MJD_ZERO
        where += f' AND {t} BETWEEN {window[0] + offset!r} AND {window[1] + offset!r}'
    common = _good_sql(desc['good'])
    ident = _q(desc['id']) if desc.get('id') else 'NULL'
    frame = ' || \'/\' || '.join(f'CAST({_q(f)} AS VARCHAR)' for f in desc['frame']) if desc['frame'] else 'NULL'
    chosen = [b for b in desc['bands'] if not bands or b['name'] in bands]
    if bands and not chosen:
        raise LightCurveError('This table has no band ' + ', '.join(sorted(bands))[:100] + ';  it has '
                              + ', '.join(b['name'] for b in desc['bands']) + '.')
    points, cut, frames, bad_n = [], False, {}, 0
    for b in chosen:
        err = _q(b['error']) if b.get('error') else 'NULL'
        good = f'({common}) AND ({_good_sql(b["good"])})'
        cursor.execute(f'SELECT {t}, {_q(b["value"])}, {err}, {ident}, {frame}, {good}, '
                       f'2 * asin(least(1.0, sqrt(greatest(0.0, 2 - 2 * ({dot}))) / 2)) '
                       f'FROM main.{_q(table)} WHERE {where} AND {_q(b["value"])} IS NOT NULL '
                       + ('' if keep_bad else f'AND {good} ') + f'ORDER BY 1 LIMIT {int(most) + 1}')
        rows = cursor.fetchall()
        if len(rows) > most:
            rows, cut = rows[:most], True
        if not keep_bad:
            cursor.execute(f'SELECT count(*) FROM main.{_q(table)} WHERE {where} AND {_q(b["value"])} IS NOT NULL AND NOT ({good})')
            bad_n += int(cursor.fetchone()[0])
        for when, value, e, i, f, ok, dist in rows:
            bad_n += 0 if (ok or not keep_bad) else 1
            if f is not None:
                frames[(b['name'], f)] = frames.get((b['name'], f), 0) + 1
            points.append({'mjd': float(to_mjd(float(when), None, desc['time_origin'])), 'value': float(value),
                           'err': None if e is None else float(e), 'band': b['name'], 'flags': None, 'bad': not ok,
                           'source': None if i is None else str(i), 'dist': math.degrees(dist) * 3600})
    said = []
    if bad_n:
        said.append(f'{bad_n} detection(s) that fail the quality conditions are '
                    + ('marked bad.' if keep_bad else 'left out (BAD=keep gives them, marked).'))
    two = sum(1 for n in frames.values() if n > 1)
    if two:
        said.append(f'{two} exposure(s) have more than one detection within {radius:g} arcsec:  more than one source is '
                    'within the radius, and their points are mixed.  A smaller RADIUS may part them.')
    if cut:
        said.append(f'At most {most} points of a band are given (MAXREC);  there are more.  TIME narrows them.')
    return points, said


ASSEMBLED = ('A light curve assembled by this service at a position:  the detections of {table} within {r:g} arcsec of it, '
             'by band, with nothing cross-matched, deblended or averaged.  Times are as the catalog gives them, in the '
             'system TIMESYS names.')


# ------------------------------------------------------------------------------------- the answer

def _cell(v, kind):
    if v is None or (isinstance(v, float) and not math.isfinite(v)):
        return '<TD/>'
    if kind == 'boolean':
        return f'<TD>{"T" if v else "F"}</TD>'
    if kind == 'double':
        return f'<TD>{float(v)!r}</TD>'
    if kind in ('int', 'long'):
        return f'<TD>{int(v)}</TD>'
    return f'<TD>{escape(str(v))}</TD>'


def _attr(text):
    return escape(str(text), {'"': '&quot;'})


def fields(kind, unit, has_distance=False):
    """The columns of a light curve:  (name, datatype, unit, ucd, description)."""
    mag = kind == 'mag'
    name = 'mag' if mag else 'flux'
    ucd = 'phot.mag' if mag else 'phot.flux'
    out = [
        ('mjd', 'double', 'd', 'time.epoch;meta.main', 'Time of the point, MJD in the system TIMESYS names'),
        (name, 'double', unit or None, ucd, 'Magnitude' if mag else 'Flux'),
        (name + '_err', 'double', unit or None, 'stat.error;' + ucd, 'Its error'),
        ('band', 'char', None, 'instr.bandpass', 'The band the point was measured in'),
        ('band_index', 'int', None, 'meta.code', 'The band, as a number (for coloring a chart)'),
        ('flags', 'long', None, 'meta.code.qual', 'Quality flags of the point, as its source gives them'),
        ('bad', 'boolean', None, 'meta.code.qual', 'The source marks this point not to use (kept only when asked)'),
        ('source', 'char', None, 'meta.id', 'What the point came from:  a detection\'s id, or the light curve\'s'),
    ]
    if has_distance:
        out.append(('dist', 'double', 'arcsec', 'pos.angDistance', 'Distance of the detection from the position asked'))
    return out


def chart(kind, value, error, bands):
    """Firefly's defaultChartDef:  the light curve as markers with error bars, magnitudes upside down."""
    trace = {'type': 'scatter', 'mode': 'markers', 'x': 'tables::mjd', 'y': f'tables::{value}',
             'error_y': {'array': f'tables::{error}'}, 'marker': {'size': 4}}
    if len(bands) > 1:
        trace['marker']['color'] = 'tables::band_index'
    layout = {'xaxis': {'title': {'text': 'MJD'}},
              'yaxis': {'title': {'text': ('magnitude' if kind == 'mag' else 'flux') + (' (' + ', '.join(bands) + ')' if bands else '')}}}
    if kind == 'mag':
        layout['yaxis']['autorange'] = 'reversed'
    return {'data': [trace], 'layout': layout}


def votable(points, about, system, kind='mag', unit=None, ra=None, dec=None, bands=None, warnings_=(), has_distance=False):
    """
    A light curve as a VOTable, as bytes.  points:  dicts with mjd, value, err, band, flags, bad, source
    (and dist).  bands:  {name: {'identifier', 'wavelength' (um), 'system'}}, any of them may be left
    out.  system:  as timesys() makes it.
    """
    from TAP import spectral as sp
    points = sorted(points, key=lambda q: q['mjd'])
    unit = sp.vounit(unit) if unit else unit
    bands = dict(bands or {})
    for q in points:
        bands.setdefault(q.get('band') or '', {})
    names = sorted(b for b in bands if b)
    index = {b: i for i, b in enumerate(names)}
    cols = fields(kind, unit, has_distance)
    value, error = cols[1][0], cols[2][0]
    out = ['<?xml version="1.0" encoding="utf-8"?>',
           '<VOTABLE version="1.4" xmlns="http://www.ivoa.net/xml/VOTable/v1.3">',
           f'  <TIMESYS ID="time_frame" timeorigin="{system["timeorigin"]}" timescale="{system["timescale"]}" '
           f'refposition="{system["refposition"]}"/>',
           '  <RESOURCE type="results">',
           '    <INFO name="QUERY_STATUS" value="OK"/>']
    for w in warnings_:
        out.append(f'    <INFO name="WARNING" value="{_attr(w)}"/>')
    out += ['    <TABLE name="lightcurve" utype="timeseries">',
            f'      <DESCRIPTION>{escape(about)}</DESCRIPTION>',
            f'      <INFO name="defaultChartDef" value="{_attr(json.dumps(chart(kind, value, error, names)))}"/>',
            '      <INFO name="ts_timeCName" value="mjd"/>',
            f'      <INFO name="ts_fluxCName" value="{value}"/>',
            f'      <INFO name="ts_errorCName" value="{error}"/>',
            '      <INFO name="TSDatasetId" value="other"/>']
    if ra is not None and dec is not None:
        out += [f'      <PARAM name="ra" datatype="double" unit="deg" ucd="pos.eq.ra;meta.main" value="{float(ra)!r}"/>',
                f'      <PARAM name="dec" datatype="double" unit="deg" ucd="pos.eq.dec;meta.main" value="{float(dec)!r}"/>']
    for name, dtype, u, ucd, text in cols:
        attrs = [f'name="{name}"', f'ID="{name}"', f'datatype="{dtype}"']
        if dtype == 'char':
            attrs.append('arraysize="*"')
        if u:
            attrs.append(f'unit="{_attr(u)}"')
        attrs.append(f'ucd="{ucd}"')
        if name == 'mjd':
            attrs.append('ref="time_frame"')
        out.append(f'      <FIELD {" ".join(attrs)}><DESCRIPTION>{escape(text)}</DESCRIPTION></FIELD>')
    if names:
        out.append('      <GROUP name="FILTERSYS">')
        for b in names:
            d = bands[b]
            out.append(f'        <GROUP ID="band_{index[b]}" name="{_attr(b)}" utype="photdm:PhotCal">')
            out.append(f'          <PARAM name="filterIdentifier" datatype="char" arraysize="*" '
                       f'utype="photdm:PhotometryFilter.identifier" value="{_attr(d.get("identifier") or b)}"/>')
            if d.get('wavelength'):
                out.append(f'          <PARAM name="effectiveWavelength" datatype="double" unit="um" ucd="em.wl.effective" '
                           f'utype="photdm:PhotometryFilter.spectralLocation.value" value="{float(d["wavelength"])!r}"/>')
            if d.get('system'):
                out.append(f'          <PARAM name="magnitudeSystem" datatype="char" arraysize="*" '
                           f'utype="photdm:MagnitudeSystem.type" value="{_attr(d["system"])}"/>')
            out.append('        </GROUP>')
        out.append('      </GROUP>')
    out.append('      <DATA><TABLEDATA>')
    for q in points:
        cells = {'mjd': q['mjd'], value: q.get('value'), error: q.get('err'), 'band': q.get('band'),
                 'band_index': index.get(q.get('band')), 'flags': q.get('flags'), 'bad': bool(q.get('bad')),
                 'source': q.get('source'), 'dist': q.get('dist')}
        out.append('        <TR>' + ''.join(_cell(cells[n], k) for n, k, *_ in cols) + '</TR>')
    out += ['      </TABLEDATA></DATA>', '    </TABLE>', '  </RESOURCE>', '</VOTABLE>']
    return ('\n'.join(out) + '\n').encode('utf-8')


def tool_link(firefly, table_url):
    """
    The address of Firefly's Time Series Tool, set to load the light curve at table_url.  NOT USED:  in
    Firefly 2026.4.1 the tool goes to its Upload panel and does not load the address (seen 17 December
    2026);  kept for a Firefly that does.  "other" is the tool's mission for a table with no positions
    or images ("generic" asks for both and refuses the Period Finder).
    """
    return f'{firefly.rstrip("/")}/ts.html?api=lc&dataset=other&execute=true&url={quote(table_url, safe="")}'
