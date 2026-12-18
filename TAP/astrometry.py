"""
What a catalog says of its own positions:  how good they are, when they were measured, and how its
objects move.  The match of one object across catalogs (TAP/xmatch.py, XMATCH-DESIGN.md) needs it, and
the catalogs say it unevenly (AllWISE has sigra and sigdec, the Chandra catalog 95-percent ellipses,
Euclid and SERVS nothing), so it is given at ingest, as a descriptor kept in the Parquet files' metadata
under KEY and listed by the catalog tool in aiab.astrometry:

    {"kind": "objects",                         objects (one row an object) or detections (many rows an object)
     "error": {"ra": "sigra", "dec": "sigdec", "unit": "arcsec"},
                                                or {"major": c, "minor": c, "angle": c, "unit": u, "level": 0.95}
                                                or {"radius": c, "unit": u, "level": "sigma"}
                                                or {"fixed": 0.4}           (arcsec, 1 sigma in each direction)
     "floor": 0.1,                              arcsec, added to the error in quadrature
     "epoch": {"year": 2010.5, "spread": 0.3}   or {"column": "jdate", "form": "jd", "year": 1999.0}
                                                (form mjd, jd or year;  "year" is then the typical epoch;
                                                "spread", years, how far a row's own epoch may be from
                                                the year given:  AllWISE's are its sources' own means)
     "pm": {"ra": "pmra", "dec": "pmdec", "unit": "mas/yr", "ra_error": "sigpmra", "dec_error": "sigpmdec"},
                                                proper motion in right ascension times cos(dec), as catalogs give it
     "id": "designation",                       the column that names a row
     "prior": 0.5}                              the chance that an object asked about is in this catalog at all

"level" says what an error number is:  "sigma" (one standard deviation in each direction) or a
confidence (0.95:  the radius or ellipse that holds the position with that chance, in two dimensions).
Every name is checked against the table's columns, and every number is a number, so nothing of it
reaches SQL but quoted names.
"""
import math
import re

KEY = 'aiab.astrometry'
UNITS = {'arcsec': 1.0, 'mas': 1e-3, 'deg': 3600.0, 'arcmin': 60.0}
PM_UNITS = {'mas/yr': 1.0, 'arcsec/yr': 1000.0}
FORMS = ('mjd', 'jd', 'year')
DEFAULT_PRIOR = 0.5
UNDESCRIBED_ERROR = 1.0         # arcsec, for a table with no descriptor
_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,62}')


class AstrometryError(ValueError):
    pass


def _number(v, where, low, high):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not low <= v <= high:
        raise AstrometryError(f'{where} is a number from {low} to {high}.')
    return float(v)


def _column(v, columns, where):
    if v not in columns:
        raise AstrometryError(f'{where} is not a column of the table:  {str(v)[:64]!r}.')
    return v


def _level(v, where):
    if v in (None, 'sigma'):
        return 'sigma'
    return _number(v, f'{where}\'s "level"', 0.5, 0.9999)


def check_descriptor(d, columns):
    """An astrometry descriptor, checked against the table's columns and put in order;  or AstrometryError."""
    columns = set(columns)
    if not isinstance(d, dict):
        raise AstrometryError('The astrometry descriptor is a JSON object.')
    extra = set(d) - {'kind', 'error', 'floor', 'epoch', 'pm', 'id', 'prior'}
    if extra:
        raise AstrometryError('The astrometry descriptor has keys it may not:  ' + ', '.join(sorted(map(str, extra)))[:200])
    kind = d.get('kind', 'objects')
    if kind not in ('objects', 'detections'):
        raise AstrometryError('The astrometry descriptor\'s "kind" is objects or detections.')

    e = d.get('error')
    if not isinstance(e, dict):
        raise AstrometryError('The astrometry descriptor has an "error":  columns, or {"fixed": arcsec}.')
    if set(e) == {'fixed'}:
        error = {'fixed': _number(e['fixed'], 'The fixed error', 0.0001, 600)}
    else:
        unit = e.get('unit', 'arcsec')
        if unit not in UNITS:
            raise AstrometryError('The error\'s "unit" is one of ' + ', '.join(UNITS) + '.')
        if {'ra', 'dec'} <= set(e):
            if set(e) - {'ra', 'dec', 'unit', 'level'}:
                raise AstrometryError('An error by axis is {"ra", "dec", "unit"}.')
            error = {'ra': _column(e['ra'], columns, 'The error\'s "ra"'), 'dec': _column(e['dec'], columns, 'The error\'s "dec"'),
                     'unit': unit, 'level': _level(e.get('level'), 'The error')}
        elif {'major', 'minor'} <= set(e):
            if set(e) - {'major', 'minor', 'angle', 'unit', 'level'}:
                raise AstrometryError('An error ellipse is {"major", "minor", "angle", "unit", "level"}.')
            error = {'major': _column(e['major'], columns, 'The error\'s "major"'),
                     'minor': _column(e['minor'], columns, 'The error\'s "minor"'),
                     'angle': _column(e['angle'], columns, 'The error\'s "angle"') if e.get('angle') else None,
                     'unit': unit, 'level': _level(e.get('level'), 'The error')}
        elif 'radius' in e:
            if set(e) - {'radius', 'unit', 'level'}:
                raise AstrometryError('An error radius is {"radius", "unit", "level"}.')
            error = {'radius': _column(e['radius'], columns, 'The error\'s "radius"'), 'unit': unit,
                     'level': _level(e.get('level'), 'The error')}
        else:
            raise AstrometryError('The error is {"ra", "dec"}, {"major", "minor", "angle"}, {"radius"} or {"fixed"}.')

    floor = _number(d.get('floor', 0), 'The "floor"', 0, 60)

    ep = d.get('epoch')
    if ep is None:
        epoch = None
    elif not isinstance(ep, dict) or set(ep) - {'year', 'column', 'form', 'spread'} or 'year' not in ep:
        raise AstrometryError('The "epoch" is {"year"}, or {"column", "form", "year"} with year the typical one, '
                              'and may have "spread".')
    else:
        epoch = {'year': _number(ep['year'], 'The epoch\'s "year"', 1800, 2200),
                 'spread': _number(ep.get('spread', 0), 'The epoch\'s "spread"', 0, 20)}
        if ep.get('column'):
            if ep.get('form') not in FORMS:
                raise AstrometryError('The epoch\'s "form" is ' + ', '.join(FORMS) + '.')
            epoch.update(column=_column(ep['column'], columns, 'The epoch\'s "column"'), form=ep['form'])

    p = d.get('pm')
    if p is None:
        pm = None
    elif not isinstance(p, dict) or set(p) - {'ra', 'dec', 'unit', 'ra_error', 'dec_error'} or not {'ra', 'dec'} <= set(p):
        raise AstrometryError('The "pm" is {"ra", "dec", "unit"}, and may have "ra_error" and "dec_error".')
    else:
        unit = p.get('unit', 'mas/yr')
        if unit not in PM_UNITS:
            raise AstrometryError('The motion\'s "unit" is mas/yr or arcsec/yr.')
        pm = {'ra': _column(p['ra'], columns, 'The motion\'s "ra"'), 'dec': _column(p['dec'], columns, 'The motion\'s "dec"'),
              'unit': unit,
              'ra_error': _column(p['ra_error'], columns, 'The motion\'s "ra_error"') if p.get('ra_error') else None,
              'dec_error': _column(p['dec_error'], columns, 'The motion\'s "dec_error"') if p.get('dec_error') else None}
    if pm and epoch is None:
        raise AstrometryError('A catalog with motions needs the "epoch" its positions are at.')

    ident = d.get('id')
    if ident is not None:
        _column(ident, columns, 'The "id"')
    prior = _number(d.get('prior', DEFAULT_PRIOR), 'The "prior"', 0.001, 0.999)
    return {'kind': kind, 'error': error, 'floor': floor, 'epoch': epoch, 'pm': pm, 'id': ident, 'prior': prior}


def renamed(d, renames):
    """A descriptor with its columns renamed as {old: new} says (for a rewrite of the table)."""
    r = lambda c: renames.get(c, c) if c else c
    out = dict(d, id=r(d.get('id')))
    out['error'] = {k: (r(v) if k in ('ra', 'dec', 'major', 'minor', 'angle', 'radius') else v) for k, v in d['error'].items()}
    if d.get('epoch'):
        out['epoch'] = dict(d['epoch'], **({'column': r(d['epoch']['column'])} if d['epoch'].get('column') else {}))
    if d.get('pm'):
        out['pm'] = {k: (r(v) if k in ('ra', 'dec', 'ra_error', 'dec_error') else v) for k, v in d['pm'].items()}
    return out


def columns_needed(d):
    """The columns a match reads of a row, besides ra and dec."""
    out = []
    e = d['error']
    out += [e[k] for k in ('ra', 'dec', 'major', 'minor', 'angle', 'radius') if e.get(k)]
    if d.get('epoch') and d['epoch'].get('column'):
        out.append(d['epoch']['column'])
    if d.get('pm'):
        out += [d['pm'][k] for k in ('ra', 'dec', 'ra_error', 'dec_error') if d['pm'].get(k)]
    if d.get('id'):
        out.append(d['id'])
    seen, kept = set(), []
    for c in out:
        if c not in seen:
            seen.add(c)
            kept.append(c)
    return kept


def _sigma(value, level):
    """One standard deviation in each direction, from a radius at a confidence (two-dimensional)."""
    return value if level == 'sigma' else value / math.sqrt(-2 * math.log(1 - level))


def _num(row, col):
    v = row.get(col)
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def ellipse(d, row):
    """(a, b, pa):  the row's position error, one standard deviation along each axis in arcsec, and the
    position angle of a (degrees east of north), the floor added.  A missing value is taken as the
    descriptor's floor, or UNDESCRIBED_ERROR when there is none."""
    if d is None:
        return UNDESCRIBED_ERROR, UNDESCRIBED_ERROR, 0.0
    e, floor = d['error'], d.get('floor', 0.0)
    a = b = pa = None
    if 'fixed' in e:
        a = b = e['fixed']
        pa = 0.0
    else:
        k = UNITS[e['unit']]
        if 'ra' in e:
            sa, sd = _num(row, e['ra']), _num(row, e['dec'])
            if sa is not None and sd is not None:
                a, b, pa = _sigma(sa * k, e['level']), _sigma(sd * k, e['level']), 90.0        # a along east
        elif 'major' in e:
            ma, mi = _num(row, e['major']), _num(row, e['minor'])
            if ma is not None and mi is not None:
                a, b = _sigma(ma * k, e['level']), _sigma(mi * k, e['level'])
                pa = (_num(row, e['angle']) if e.get('angle') else 0.0) or 0.0
        else:
            r = _num(row, e['radius'])
            if r is not None:
                a = b = _sigma(r * k, e['level'])
                pa = 0.0
    if a is None:
        a = b = floor or UNDESCRIBED_ERROR
        pa = 0.0
        floor = 0.0
    return math.hypot(a, floor), math.hypot(b, floor), pa


def covariance(a, b, pa):
    """[[ee, en], [en, nn]] in arcsec squared, (east, north), of an ellipse with axes a, b, a at position angle pa."""
    t = math.radians(pa)
    u = (math.sin(t), math.cos(t))          # along a
    v = (math.cos(t), -math.sin(t))         # along b
    return [[a * a * u[0] * u[0] + b * b * v[0] * v[0], a * a * u[0] * u[1] + b * b * v[0] * v[1]],
            [a * a * u[0] * u[1] + b * b * v[0] * v[1], a * a * u[1] * u[1] + b * b * v[1] * v[1]]]


def spread_of(d):
    """Years, one standard deviation, by which a row's epoch may differ from the one used."""
    return ((d or {}).get('epoch') or {}).get('spread', 0.0) or 0.0


def year_of(d, row):
    """The epoch of a row as a decimal year (Julian years from J2000), or None when the catalog does not say."""
    ep = (d or {}).get('epoch')
    if not ep:
        return None
    if ep.get('column'):
        v = _num(row, ep['column'])
        if v is not None:
            if ep['form'] == 'mjd':
                return 2000.0 + (v - 51544.5) / 365.25
            if ep['form'] == 'jd':
                return 2000.0 + (v - 2451545.0) / 365.25
            return v
    return ep['year']


def motion(d, row):
    """(pmra*cos dec, pmdec, their errors) in mas/yr of a row, or None."""
    p = (d or {}).get('pm')
    if not p:
        return None
    k = PM_UNITS[p['unit']]
    ra, dec = _num(row, p['ra']), _num(row, p['dec'])
    if ra is None or dec is None:
        return None
    ea = _num(row, p['ra_error']) if p.get('ra_error') else None
    ed = _num(row, p['dec_error']) if p.get('dec_error') else None
    return ra * k, dec * k, (ea or 0.0) * k, (ed or 0.0) * k
