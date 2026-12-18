"""
The spectral axis of a FITS image:  what wavelength each plane, or each pixel, records.

Three forms are read, those met in the files this service hosts:

  - a linear spectral axis of a cube (CTYPEn of WAVE, FREQ, ENER, VRAD and the like), by astropy;
  - a lookup table along one axis of a cube (CTYPEn = 'WAVE-TAB'):  a plane's index looked up in an
    array of a binary-table extension, as SPHEREx's all-sky cube tiles have it;
  - a lookup table over both axes of an image, in an alternative coordinate system ('W'):  each
    pixel's wavelength (and band width) interpolated from a grid of control points, as SPHEREx's
    spectral images have it (a linear variable filter:  each pixel sees one wavelength).

A table is kept in the service's own tables in compact form (`compact`), so that a wavelength can be
had without reading the file again.  Everything is in meters.

Written for SPHEREx, 16 December 2026 (SPECTRA-DESIGN.md);  the table forms checked against astropy's
own reading of real files in the tests.
"""
import json
import math
import re

SPECTRAL = ('WAVE', 'FREQ', 'ENER', 'WAVN', 'VRAD', 'VOPT', 'ZOPT', 'AWAV', 'VELO', 'BETA')
MOST_POINTS = 4096          # values a lookup table may hold:  SPHEREx's have 102 and 162
TABLE_BYTES = 1024 ** 2     # bytes of a table extension read for one


class NotSpectral(Exception):
    """The header's spectral axis cannot be read;  the message says why, for a person."""


def axis_of(h, key=''):
    """The spectral axis (counted from 1) of the coordinate system `key` of this header, or None."""
    n = h.get('WCSAXES' + key, h.get('NAXIS', 0) if not key else 0)
    try:
        n = int(n)
    except (TypeError, ValueError):
        return None
    found = [i for i in range(1, min(n, 9) + 1) if str(h.get(f'CTYPE{i}{key}', ''))[:4].upper() in SPECTRAL]
    return found[0] if found else None


def tabular(h, key=''):
    """The axes of system `key` given by lookup tables ('-TAB'), counted from 1."""
    return [i for i in range(1, 10) if str(h.get(f'CTYPE{i}{key}', '')).upper().endswith('-TAB')]


def other_keys(h):
    """The letters of the alternative coordinate systems this header has (WCSAXESa or CTYPE1a)."""
    return sorted({k[-1] for k in h if re.fullmatch(r'(WCSAXES|CTYPE1)[A-Z]', k)})


LENGTH_UNITS = {'ANGSTROM', 'ANGSTROMS', 'A', 'NM', 'UM', 'MICRON', 'MICRONS', 'M', 'CM', 'MM'}


def one_d(h):
    """
    Whether this header-data unit is a spectrum written as a 1-D image:  one axis (more only if of length
    1), and that axis spectral, by its CTYPE1 (WAVE, FREQ, WAVE-LOG ...) or as IRAF writes it, CTYPE1
    LINEAR with a length for its unit.
    """
    if 'XTENSION' in h and str(h['XTENSION']).strip() != 'IMAGE':
        return False
    try:
        dims = [int(h[f'NAXIS{i}']) for i in range(1, int(h.get('NAXIS', 0)) + 1)]
    except (KeyError, TypeError, ValueError):
        return False
    if not dims or dims[0] < 2 or any(d != 1 for d in dims[1:]):
        return False
    kind = str(h.get('CTYPE1', '')).strip().upper()
    if kind[:4] in SPECTRAL:
        return True
    unit = str(h.get('CUNIT1', '') or '').strip().upper().rstrip('.')
    return kind in ('LINEAR', '') and unit in LENGTH_UNITS and h.get('CRVAL1') is not None


def wavelengths_1d(h):
    """The wavelength of each pixel of a 1-D spectrum's image, in meters (a numpy array)."""
    import warnings
    import numpy as np
    n = int(h['NAXIS1'])
    kind = str(h.get('CTYPE1', '')).strip().upper()
    if kind[:4] in SPECTRAL:
        from astropy.wcs import WCS
        from astropy.io import fits
        hh = fits.Header()
        for k in ('NAXIS1', 'CTYPE1', 'CUNIT1', 'CRVAL1', 'CDELT1', 'CRPIX1', 'CD1_1', 'PC1_1', 'RESTFRQ', 'RESTWAV',
                  'SPECSYS', 'MJD-OBS', 'DATE-OBS'):
            if h.get(k) is not None:
                hh[k] = h[k]
        hh['NAXIS'], hh['WCSAXES'] = 1, 1
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('ignore')
                w = WCS(hh)
                values = np.asarray(w.wcs_pix2world(np.arange(n, dtype=float), 0)[0], dtype=float)
                unit = str(w.wcs.cunit[0]) or 'm'
        except Exception as e:
            raise NotSpectral(f'Its spectral axis could not be read ({str(e)[:120]}).')
        return _meters(values, unit)
    step = h.get('CDELT1', h.get('CD1_1'))
    if step is None:
        raise NotSpectral('Its axis has no step (CDELT1 or CD1_1).')
    values = float(h['CRVAL1']) + (np.arange(n, dtype=float) + 1 - float(h.get('CRPIX1', 1))) * float(step)
    if int(h.get('DC-FLAG', 0) or 0) == 1:
        values = 10 ** values                                       # IRAF:  log10 of the wavelength
    unit = str(h.get('CUNIT1', 'Angstrom')).strip().rstrip('.')
    unit = {'ANGSTROMS': 'Angstrom', 'ANGSTROM': 'Angstrom', 'A': 'Angstrom', 'MICRONS': 'um', 'MICRON': 'um'}.get(unit.upper(), unit)
    return _meters(values, unit)


_VOUNITS = {}


def vounit(text):
    """
    A unit as the IVOA's VOUnit standard writes it, where astropy can read it:  Euclid's "erg/s/cm2/Angstrom"
    becomes "erg.Angstrom**-1.s**-1.cm**-2".  A unit it cannot read, or one VOUnit has no name for (TESS's
    "e-/s"), is given back as it was.
    """
    text = (text or '').strip()
    if not text or text in _VOUNITS:
        return _VOUNITS.get(text, text)
    import warnings
    try:
        from astropy import units as u
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            out = u.Unit(text, parse_strict='raise').to_string('vounit')
    except Exception:
        out = text
    if len(_VOUNITS) < 256:
        _VOUNITS[text] = out
    return out


def _meters(values, unit):
    """Wavelengths in a unit, or frequencies, energies or wave numbers, as wavelengths in meters."""
    import numpy as np
    from astropy import units as u
    try:
        q = np.asarray(values, dtype=float) * u.Unit(str(unit or 'm').strip() or 'm', parse_strict='raise')
        return np.asarray(q.to(u.m, equivalencies=u.spectral()).value, dtype=float)
    except Exception as e:
        raise NotSpectral(f'Its spectral unit {unit!r} is not one of wavelength, frequency or energy ({str(e)[:120]}).')


# --- lookup tables ------------------------------------------------------------------------------------------

def table_of(h, key, axes, tables):
    """
    The lookup table that the '-TAB' axes `axes` of system `key` name, from `tables`:  {EXTNAME:
    {column: array}} of this file's binary tables (each of one row), in compact form:

        {"axes": [...], "index": [vector, ...], "values": nested lists, "unit": "m", "fields": n}

    Two layouts are read.  One axis:  a vector of values (PSi_1) over a vector of plane numbers (PSi_2),
    as a cube's wavelengths.  Two axes of one system:  an array over a grid of control points, whose
    index vectors the two axes name (PS1_2a for x, PS2_2a for y), holding the two axes' quantities
    (PVi_3a:  which), as a spectral image's wavelength and band width.  values is indexed [y][x][field]
    or [plane][field].
    """
    import numpy as np
    if len(axes) not in (1, 2):
        raise NotSpectral('Its lookup table spans more than two axes;  this service reads one or two.')
    ext = str(h.get(f'PS{axes[0]}_0{key}', '')).strip()
    col = str(h.get(f'PS{axes[0]}_1{key}', '')).strip()
    if not ext or not col or ext not in tables or col not in tables[ext]:
        raise NotSpectral(f'Its wavelength table ({ext or "no extension named"}, column {col or "none named"}) is not in the file.')
    for a in axes[1:]:
        if str(h.get(f'PS{a}_0{key}', '')).strip() != ext or str(h.get(f'PS{a}_1{key}', '')).strip() != col:
            raise NotSpectral('Its lookup axes name different tables;  this service reads one table only.')
    values = np.asarray(tables[ext][col], dtype=float)
    if values.size == 0 or values.size > MOST_POINTS:
        raise NotSpectral(f'Its wavelength table holds {values.size:,} values;  this service reads 1 to {MOST_POINTS:,}.')

    def vector(a, n):
        ix = str(h.get(f'PS{a}_2{key}', '')).strip()
        if ix:
            if ix not in tables[ext]:
                raise NotSpectral(f'The index column {ix} of its wavelength table is not in the table.')
            v = np.asarray(tables[ext][ix], dtype=float).ravel()
        else:
            v = np.arange(1, n + 1, dtype=float)
        if len(v) != n:
            raise NotSpectral('The index of its wavelength table does not match the table.')
        if np.any(np.diff(v) <= 0):
            raise NotSpectral('The index of its wavelength table does not increase.')
        return v

    which = [int(h.get(f'PV{a}_3{key}', 1)) - 1 for a in axes]
    if len(axes) == 1:
        v = values.reshape(values.shape[0], -1) if values.ndim > 1 else values[:, None]
        if not 0 <= which[0] < v.shape[1]:
            raise NotSpectral('Its wavelength table has no such quantity (PV_3).')
        v = v[:, which[0]:which[0] + 1]
        index = [vector(axes[0], v.shape[0])]
    else:
        if values.ndim != 3 or not all(0 <= k < values.shape[2] for k in which):
            raise NotSpectral('Its per-pixel wavelength table is not a grid of control points.')
        v = np.stack([values[..., k] for k in which], axis=-1)
        index = [vector(axes[0], v.shape[1]), vector(axes[1], v.shape[0])]
    v = _meters(v, h.get(f'CUNIT{axes[0]}{key}', 'm'))
    if not np.all(np.isfinite(v)) or np.any(v <= 0):
        raise NotSpectral('Its wavelength table has values that are not positive numbers.')
    return {'axes': list(axes), 'index': [x.tolist() for x in index], 'unit': 'm', 'fields': v.shape[-1], 'values': v.tolist()}


def _flat(v):
    if isinstance(v, list):
        for x in v:
            yield from _flat(x)
    else:
        yield v


def look_up(tab, *pixels):
    """
    Values of the table at pixel coordinates counted from 0 (one array for each axis of the table):
    an array of shape (len(pixels[0]), fields), linear between points, held to the table's edges.
    """
    import numpy as np
    v = np.asarray(tab['values'], dtype=float)
    p = [np.atleast_1d(np.asarray(x, dtype=float)) + 1.0 for x in pixels]      # the table counts from 1
    if len(p) != len(tab['index']):
        raise ValueError('wrong number of axes')
    # (Separable:  linear along each axis in turn.  For two axes, bilinear;  the order of the arrays is
    # the reverse of the axes', as numpy has FITS arrays.)
    weights = []
    for ax, x in enumerate(p):
        ix = np.asarray(tab['index'][ax], dtype=float)
        x = np.clip(x, ix[0], ix[-1])
        i = np.clip(np.searchsorted(ix, x) - 1, 0, max(len(ix) - 2, 0))
        f = (x - ix[i]) / np.where(len(ix) > 1, (ix[np.minimum(i + 1, len(ix) - 1)] - ix[i]), 1.0) if len(ix) > 1 else np.zeros_like(x)
        weights.append((i, np.nan_to_num(f)))
    if len(p) == 1:
        (i, f), = weights
        nxt = np.minimum(i + 1, v.shape[0] - 1)
        return v[i] * (1 - f)[:, None] + v[nxt] * f[:, None]
    if len(p) == 2:
        (i, fx), (j, fy) = weights
        i1, j1 = np.minimum(i + 1, v.shape[1] - 1), np.minimum(j + 1, v.shape[0] - 1)
        return (v[j, i] * ((1 - fx) * (1 - fy))[:, None] + v[j, i1] * (fx * (1 - fy))[:, None]
                + v[j1, i] * ((1 - fx) * fy)[:, None] + v[j1, i1] * (fx * fy)[:, None])
    raise ValueError('tables of more than two axes are not read')


# --- the forms ---------------------------------------------------------------------------------------------

def tables_needed(h):
    """The EXTNAMEs of the tables this header's lookup axes need (to read from the file before `describe`)."""
    out = set()
    for key in [''] + other_keys(h):
        for a in tabular(h, key):
            ext = str(h.get(f'PS{a}_0{key}', '')).strip()
            if ext:
                out.add(ext)
    return out


def describe(h, dims, tables=None):
    """
    What a header-data unit's spectral axis says, or None if it has none.  `dims` are its axes'
    lengths, first axis first.  Returns:

        {"kind": "cube", "axis": n, "n": channels, "waves": [...], "widths": [...] or None, "tab": compact or None}
        {"kind": "spectral image", "key": "W", "tab": compact}

    with "em_min", "em_max" and "em_res_power" worked out.  Raises NotSpectral when there is an axis
    and it cannot be read.
    """
    import numpy as np
    tables = tables or {}
    axis = axis_of(h)
    if axis:
        n = int(dims[axis - 1]) if axis - 1 < len(dims) else 0
        if n < 1:
            raise NotSpectral('Its spectral axis has no planes.')
        if str(h.get(f'CTYPE{axis}', '')).upper().endswith('-TAB'):
            tab = table_of(h, '', [axis], tables)
            got = look_up(tab, np.arange(n, dtype=float))
            waves, widths = got[:, 0], None
            # A band width beside the wavelengths, if the table has one (SPHEREx's cube tiles do).
            ext, col = str(h.get(f'PS{axis}_0', '')).strip(), 'BANDWIDTHS'
            if col in tables.get(ext, {}):
                bw = np.asarray(tables[ext][col], dtype=float).ravel()
                if len(bw) == len(tab['index'][0]):
                    widths = _meters(np.interp(np.arange(n) + 1.0, tab['index'][0], bw), h.get(f'CUNIT{axis}', 'm'))
        else:
            waves, tab, widths = linear(h, axis, n), None, None
        out = {'kind': 'cube', 'axis': axis, 'n': n, 'waves': [float(w) for w in waves],
               'widths': None if widths is None else [float(w) for w in widths], 'tab': tab}
        return _summed(out, np.asarray(waves), None if widths is None else np.asarray(widths))
    for key in other_keys(h):
        tabs = tabular(h, key)
        if tabs and str(h.get(f'CTYPE{tabs[0]}{key}', ''))[:4].upper() in SPECTRAL:
            tab = table_of(h, key, tabs, tables)
            v = np.asarray(tab['values'], dtype=float)
            if v.ndim != 3:
                raise NotSpectral('Its per-pixel wavelength table is not two-dimensional.')
            waves = v[..., 0].ravel()
            widths = v[..., 1].ravel() if v.shape[-1] > 1 else None
            out = {'kind': 'spectral image', 'key': key, 'tab': tab}
            return _summed(out, waves, widths)
    return None


def _summed(out, waves, widths):
    import numpy as np
    ok = np.isfinite(waves) & (waves > 0)
    if not ok.any():
        raise NotSpectral('Its spectral axis gives no wavelength.')
    w = waves[ok]
    if widths is None and len(w) > 1:
        widths = np.abs(np.gradient(np.sort(w)))
        w = np.sort(w)
    elif widths is not None:
        widths = np.asarray(widths)[ok]
    power = float(np.median(w / widths)) if widths is not None and np.all(widths > 0) else None
    out.update(em_min=float(w.min()), em_max=float(w.max()),
               em_res_power=power if power is not None and math.isfinite(power) else None)
    return out


def linear(h, axis, n):
    """The wavelength of each plane of a linear spectral axis, by astropy (velocities by the rest frequency)."""
    import warnings
    import numpy as np
    from astropy import units as u
    from astropy.wcs import WCS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            w = WCS(h).sub([axis])
            world = w.pixel_to_world(np.arange(n, dtype=float))
            q = getattr(world, 'quantity', world)
            if q.unit.physical_type in ('speed', 'velocity', 'dimensionless'):
                rest = h.get('RESTFRQ', h.get('RESTFREQ'))
                restw = h.get('RESTWAV')
                if hasattr(world, 'to'):
                    try:
                        return np.asarray(world.to(u.m).value, dtype=float)       # a SpectralCoord knows its rest value
                    except Exception:
                        pass
                if rest:
                    f = (float(rest) * u.Hz) * (1 - q.to(u.m / u.s) / (299792458 * u.m / u.s))      # radio convention
                    return np.asarray(f.to(u.m, equivalencies=u.spectral()).value, dtype=float)
                if restw:
                    return np.asarray((float(restw) * u.m * (1 + q.to(u.m / u.s) / (299792458 * u.m / u.s))).to(u.m).value, dtype=float)
                raise NotSpectral('Its spectral axis is a velocity, and the header gives no rest frequency or wavelength.')
            return np.asarray(q.to(u.m, equivalencies=u.spectral()).value, dtype=float)
    except NotSpectral:
        raise
    except Exception as e:
        raise NotSpectral(f'Its spectral axis cannot be read: {str(e)[:160]}')


def compact(info):
    """What is kept of a spectral axis in the service's table:  JSON, a few kilobytes at most."""
    keep = {k: info[k] for k in ('kind', 'axis', 'n', 'key', 'tab') if k in info and info[k] is not None}
    if info.get('kind') == 'cube' and not info.get('tab'):
        keep['waves'] = info['waves']
    if info.get('widths'):
        keep['widths'] = info['widths']
    return json.dumps(keep, separators=(',', ':'))


def waves_of(kept, planes=None):
    """
    From what `compact` kept:  for a cube, (wavelengths, widths) of its planes (or of `planes`);
    widths may be None.
    """
    import numpy as np
    info = json.loads(kept) if isinstance(kept, str) else kept
    n = info['n']
    planes = np.arange(n) if planes is None else np.asarray(planes)
    if info.get('tab'):
        w = look_up(info['tab'], planes.astype(float))[:, 0]
    else:
        w = np.asarray(info['waves'], dtype=float)[planes]
    widths = np.asarray(info['widths'], dtype=float)[planes] if info.get('widths') else None
    return w, widths


def at_pixels(kept, x, y):
    """From what `compact` kept of a spectral image:  (wavelength, band width or None) at pixels (x, y), from 0."""
    info = json.loads(kept) if isinstance(kept, str) else kept
    got = look_up(info['tab'], x, y)
    return got[:, 0], (got[:, 1] if got.shape[1] > 1 else None)
