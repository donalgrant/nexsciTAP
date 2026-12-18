"""
A spectrum at a position, from the images and cubes this service holds, as a Spectrum DM VOTable.

Two sources of points:

  - spectral images (SPHEREx's):  each image covering the position gives one point, at the wavelength
    its pixel there sees.  Many visits, at many wavelengths, make the spectrum;
  - cubes:  each plane gives one point.

A point is aperture photometry at fixed pixels:  the sum within a circle about the position, less the
median of an annulus about it, with its error from the variance plane where there is one.  Pixels a
flag marks unusable (the ingest's `flag_bad`) or that are not numbers are left out;  a point whose
aperture has any is kept and marked.  It is NOT forced photometry with a fitted profile (as IRSA's
SPHEREx Spectrophotometry Tool does with The Tractor), and is meant for bright, isolated sources;
the VOTable says so.

Only a few rows of each plane are read, by byte range, at offsets the ingest recorded (`layout`), so a
spectrum from hundreds of images reads a few hundred kilobytes of each and no headers.

Written 16 December 2026 (SPECTRA-DESIGN.md, phase 3).
"""
import json
import math
import zlib
from xml.sax.saxutils import escape

APERTURE = 2.0              # pixels:  the default radius of the aperture
ANNULUS = (4.0, 6.0)        # pixels:  the background's annulus
MOST_IMAGES = 2000          # images one spectrum reads at most
DEFAULT_IMAGES = 500        # and without MAXREC
SR_PER_DEG2 = (math.pi / 180) ** 2


class SpectrumError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _dtype(bitpix):
    import numpy as np
    return np.dtype({8: 'u1', 16: '>i2', 32: '>i4', 64: '>i8', -32: '>f4', -64: '>f8'}[int(bitpix)])


def rows_of(read, unit, y0, y1, plane=0):
    """
    Rows y0..y1 (from 0, clipped to the image) of one plane of a header-data unit, from its `layout`
    entry:  (array of (rows, width) as floats, first row).  A tile-compressed plane must have rows as tiles.
    """
    import numpy as np
    dims = unit['dims']
    nx, ny = int(dims[0]), int(dims[1])
    y0, y1 = max(0, y0), min(ny - 1, y1)
    if y1 < y0:
        return np.zeros((0, nx)), y0
    if unit.get('packed'):
        p = unit['packed']
        if p['tile'] != [nx, 1] or p['type'] not in ('RICE_1', 'GZIP_1') or p['zbitpix'] not in (8, 16, 32):
            raise SpectrumError('A plane is compressed in a way this service does not read in part.', 502)
        wide = p['form'].lstrip('1').upper().startswith('Q')
        raw = read(unit['start'] + y0 * p['rowbytes'], unit['start'] + (y1 + 1) * p['rowbytes'] - 1)
        desc = np.frombuffer(raw, dtype='>i8' if wide else '>i4').reshape(-1, 2)
        lo, hi = int(desc[:, 1].min()), int((desc[:, 1] + desc[:, 0]).max())
        heap = unit['start'] + p['theap']
        data = read(heap + lo, heap + hi - 1) if hi > lo else b''
        step = p['zbitpix'] // 8
        out = np.empty((y1 - y0 + 1, nx), dtype=np.int64)
        if p['type'] == 'RICE_1':
            from astropy.io.fits.hdu.compressed._codecs import Rice1
            codec = Rice1(blocksize=int(p['z'].get('BLOCKSIZE') or 32), bytepix=int(p['z'].get('BYTEPIX') or step), tilesize=nx)
        for i, (n, off) in enumerate(desc):
            piece = data[off - lo:off - lo + n]
            out[i] = (np.asarray(codec.decode(np.frombuffer(piece, dtype=np.uint8))) if p['type'] == 'RICE_1'
                      else np.frombuffer(zlib.decompress(piece), dtype=f'>i{step}'))
        return out, y0
    kind = _dtype(unit['bitpix'])
    width = nx * kind.itemsize
    first = unit['start'] + (plane * ny + y0) * width
    got = read(first, first + (y1 - y0 + 1) * width - 1)
    if len(got) != (y1 - y0 + 1) * width:
        raise SpectrumError('An image file is shorter than its table says.', 502)
    a = np.frombuffer(got, dtype=kind).reshape(-1, nx).astype(np.float64)
    if 'blank' in unit and int(unit['bitpix']) > 0:
        a[a == unit['blank']] = np.nan
    return a * float(unit.get('bscale', 1.0)) + float(unit.get('bzero', 0.0)), y0


def measure(image, x, y, variance=None, flags=None, bad=0, radius=APERTURE, annulus=ANNULUS):
    """
    Aperture photometry about (x, y), pixels from 0 in the arrays' own frame:
    (sum, error or None, flags or'd in the aperture, number of pixels, whether any was left out),
    in the image's units times pixels.  None if the aperture has no usable pixel.
    """
    import numpy as np
    ny, nx = image.shape
    yy, xx = np.mgrid[0:ny, 0:nx]
    r = np.hypot(xx - x, yy - y)
    usable = np.isfinite(image)
    if variance is not None:
        usable &= np.isfinite(variance) & (variance >= 0)
    if flags is not None and bad:
        usable &= (flags.astype(np.int64) & int(bad)) == 0
    inside = r <= radius
    ring = (r >= annulus[0]) & (r <= annulus[1]) & usable
    took = inside & usable
    if not took.any():
        return None
    sky = float(np.median(image[ring])) if ring.sum() >= 8 else 0.0
    n = int(took.sum())
    total = float(image[took].sum() - sky * n)
    if ring.sum() >= 8:
        # the background's own error, spread over the aperture's pixels
        spread = float(1.4826 * np.median(np.abs(image[ring] - sky)))
        sky_var = (spread ** 2) * n * n * math.pi / (2 * ring.sum())
    else:
        sky_var = 0.0
    err = math.sqrt(float(variance[took].sum()) + sky_var) if variance is not None else None
    fl = int(np.bitwise_or.reduce(flags[inside].astype(np.int64).ravel())) if flags is not None and inside.any() else 0
    return total, err, fl, n, bool((inside & ~usable).any())


def solid_angle(sky_wcs, x, y):
    """Steradians of the pixel at (x, y), from the image's celestial coordinates."""
    import numpy as np
    w = sky(sky_wcs)
    p = np.array([[x, y], [x + 1, y], [x, y + 1]], dtype=float)
    lonlat = w.all_pix2world(p, 0)
    def vec(lo, la):
        lo, la = math.radians(lo), math.radians(la)
        return np.array([math.cos(la) * math.cos(lo), math.cos(la) * math.sin(lo), math.sin(la)])
    a, b, c = (vec(*q) for q in lonlat)
    return float(np.linalg.norm(np.cross(b - a, c - a)))


_SKY = {}


def sky(sky_wcs):
    """The celestial WCS kept for an image, as astropy's (a few hundred kept, by their text)."""
    import warnings
    from astropy.io import fits
    from astropy.wcs import WCS
    w = _SKY.get(sky_wcs)
    if w is None:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            w = WCS(fits.Header.fromstring(sky_wcs))
        if len(_SKY) > 500:
            _SKY.clear()
        _SKY[sky_wcs] = w
    return w


def pixel(sky_wcs, ra, dec):
    """(x, y) from 0 of a position (ICRS degrees) in an image."""
    import warnings
    from astropy.coordinates import SkyCoord
    from astropy.wcs.utils import wcs_to_celestial_frame
    w = sky(sky_wcs)
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        c = SkyCoord(ra, dec, unit='deg', frame='icrs').transform_to(wcs_to_celestial_frame(w))
        x, y = w.all_world2pix([[c.spherical.lon.deg, c.spherical.lat.deg]], 0)[0]
    return float(x), float(y)


def _is_surface(unit):
    """Whether a unit is a surface brightness (per steradian):  then a sum is times a pixel's solid angle."""
    u = (unit or '').replace(' ', '').lower()
    return '/sr' in u or 'sr-1' in u or 'sr**-1' in u or '/arcsec2' in u or '/arcsec**2' in u


def from_image(read, row, ra, dec, radius=APERTURE, annulus=ANNULUS):
    """
    One point from a spectral image:  {'wave', 'width', 'flux', 'err', 'flags', 'npix', 'partial',
    'x', 'y', 'mjd', 'image'} in meters and microjansky (if the image is in MJy/sr;  else its unit),
    or None if the position is off the image or no pixel is usable.
    """
    from TAP import spectral as sp
    comp = json.loads(row['companions'])
    lay = comp['layout']
    unit = lay[str(row['hdu'])]
    nx, ny = int(unit['dims'][0]), int(unit['dims'][1])
    x, y = pixel(row['sky_wcs'], ra, dec)
    margin = annulus[1] + 1
    if not (-0.5 <= x <= nx - 0.5 and -0.5 <= y <= ny - 0.5):
        return None
    y0, y1 = int(math.floor(y - margin)), int(math.ceil(y + margin))
    img, first = rows_of(read, unit, y0, y1)
    var = rows_of(read, lay[str(comp['variance'])], y0, y1)[0] if 'variance' in comp and str(comp['variance']) in lay else None
    flg = None
    if 'flags' in comp and str(comp['flags']) in lay:
        try:
            flg = rows_of(read, lay[str(comp['flags'])], y0, y1)[0]
        except SpectrumError:
            flg = None
    got = measure(img, x, y - first, var, flg, comp.get('flag_bad', 0), radius, annulus)
    if got is None:
        return None
    total, err, flags, n, partial = got
    wave, width = sp.at_pixels(row['spectral'], [x], [y])
    scale, unit_out = 1.0, row.get('bunit') or ''
    if _is_surface(unit_out) and 'mjy' in unit_out.lower():
        scale, unit_out = solid_angle(row['sky_wcs'], x, y) * 1e12, 'uJy'      # MJy/sr x sr = MJy;  1 MJy = 1e12 uJy
    return {'wave': float(wave[0]), 'width': None if width is None else float(width[0]),
            'flux': total * scale, 'err': None if err is None else err * scale, 'flags': flags, 'npix': n,
            'partial': partial, 'x': x, 'y': y, 'mjd': row.get('t_min'), 'image': row['obs_publisher_did'], 'unit': unit_out}


def from_cube(read, row, ra, dec, radius=APERTURE, annulus=ANNULUS, band=None):
    """The points of a cube at a position, one a plane (in its band, if one is given);  [] if off the cube."""
    import concurrent.futures as cf
    import numpy as np
    from TAP import spectral as sp
    comp = json.loads(row['companions']) if row.get('companions') else {}
    lay = comp.get('layout') or {}
    unit = lay.get(str(row['hdu']))
    if not unit:
        raise SpectrumError('This cube\'s layout is not known to the service;  it must be ingested again.', 409)
    nx, ny, nz = (int(d) for d in unit['dims'][:3])
    x, y = pixel(row['sky_wcs'], ra, dec)
    if not (-0.5 <= x <= nx - 0.5 and -0.5 <= y <= ny - 0.5):
        return []
    waves, widths = sp.waves_of(row['spectral'])
    planes = range(nz)
    if band:
        half = (widths if widths is not None else np.zeros_like(waves)) / 2
        planes = [p for p in planes if waves[p] + half[p] >= band[0] and waves[p] - half[p] <= band[1]]
    margin = annulus[1] + 1
    y0, y1 = int(math.floor(y - margin)), int(math.ceil(y + margin))
    fl_unit = lay.get(str(comp.get('flags'))) if 'flags' in comp else None
    unit_out = row.get('bunit') or ''
    scale = 1.0
    if _is_surface(unit_out) and 'mjy' in unit_out.lower():
        scale, unit_out = solid_angle(row['sky_wcs'], x, y) * 1e12, 'uJy'

    def one(p):
        img, first = rows_of(read, unit, y0, y1, p)
        flg = rows_of(read, fl_unit, y0, y1, p)[0] if fl_unit and len(fl_unit['dims']) > 2 and not fl_unit.get('packed') else None
        got = measure(img, x, y - first, None, flg, comp.get('flag_bad', 0), radius, annulus)
        if got is None:
            return None
        total, err, flags, n, partial = got
        return {'wave': float(waves[p]), 'width': None if widths is None else float(widths[p]), 'flux': total * scale,
                'err': None, 'flags': flags, 'npix': n, 'partial': partial, 'x': x, 'y': y, 'mjd': row.get('t_min'),
                'image': f"{row['obs_publisher_did']} plane {p + 1}", 'unit': unit_out}
    with cf.ThreadPoolExecutor(8) as pool:
        return [q for q in pool.map(one, planes) if q is not None]


def from_table(read, row, keep_bad=False):
    """
    The points of a stored 1-D spectrum (a binary table of its file, as the ingest found it):  one a row,
    its flux times the table's scale, its error from the error column as the mapping says it is.  Rows
    the mask marks bad are left out, or kept and marked partial with keep_bad.
    """
    import numpy as np
    from astropy.io import fits
    import warnings
    from TAP import spectral as sp
    kept = json.loads(row['spectral'])
    if kept.get('kind') == 'image1d':
        return _from_image1d(read, row, kept, keep_bad)
    lay = json.loads(row['companions'])['layout'][str(row['hdu'])]
    if lay['bytes'] > 32 * 1024 * 1024:
        raise SpectrumError('This spectrum is larger than this service reads for one.', 413)
    from TAP import cutout
    if 'head' in lay:
        h, length = cutout._header_at(read, int(lay['head']))
        if int(lay['head']) + length != lay['start']:
            raise SpectrumError('The spectrum\'s file is not as its table describes it.', 502)
    else:
        h, start = cutout.find_hdu(read, int(row['hdu']))
        if start != lay['start']:
            raise SpectrumError('The spectrum\'s file is not as its table describes it.', 502)
    raw = read(lay['start'], lay['start'] + lay['bytes'] - 1) if lay['bytes'] else b''
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        data = fits.BinTableHDU.fromstring(h.tostring().encode('ascii') + raw + b'\0' * (-len(raw) % 2880)).data
    wave = sp._meters(np.asarray(data[kept['wave']], dtype=float).ravel(), kept.get('wave_unit') or 'Angstrom')
    scale = kept.get('scale') or 1.0
    flux = np.asarray(data[kept['flux']], dtype=float).ravel() * scale
    err = None
    if kept.get('error'):
        e = np.asarray(data[kept['error']], dtype=float).ravel()
        with np.errstate(invalid='ignore', divide='ignore'):
            err = {'variance': np.sqrt(e), 'ivar': 1 / np.sqrt(e)}.get(kept.get('error_is'), e) * scale
    bad = np.zeros(len(wave), dtype=bool)
    mask = None
    if kept.get('mask'):
        mask = np.asarray(data[kept['mask']]).ravel().astype(np.int64)
        bad = (mask & kept['mask_bad']) != 0 if kept.get('mask_bad') else mask != 0
    bad |= ~np.isfinite(flux) | ~np.isfinite(wave)
    out = []
    for i in range(len(wave)):
        if bad[i] and not keep_bad:
            continue
        out.append({'wave': float(wave[i]), 'width': None, 'flux': float(flux[i]),
                    'err': None if err is None or not np.isfinite(err[i]) else float(err[i]),
                    'flags': None if mask is None else int(mask[i]), 'partial': bool(bad[i]), 'npix': None,
                    'x': None, 'y': None, 'mjd': row.get('t_min'), 'image': row['obs_publisher_did'], 'unit': kept.get('flux_unit') or ''})
    return out, int(bad.sum())


def _image_at(read, lay):
    """The header and the data (as floats) of one image unit, at the place the ingest recorded."""
    import warnings
    import numpy as np
    from astropy.io import fits
    from TAP import cutout
    if lay['bytes'] > 32 * 1024 * 1024:
        raise SpectrumError('This spectrum is larger than this service reads for one.', 413)
    h, length = cutout._header_at(read, int(lay['head']))
    if int(lay['head']) + length != lay['start']:
        raise SpectrumError('The spectrum\'s file is not as its table describes it.', 502)
    raw = read(lay['start'], lay['start'] + lay['bytes'] - 1) if lay['bytes'] else b''
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        data = fits.ImageHDU.fromstring(h.tostring().encode('ascii') + raw + b'\0' * (-len(raw) % 2880)).data
    return h, np.asarray(data, dtype=float).ravel()


def _from_image1d(read, row, kept, keep_bad):
    """The points of a spectrum written as a 1-D image (TAP/spectral.py, one_d), with its error image if it has one."""
    import numpy as np
    from TAP import spectral as sp
    layout = json.loads(row['companions'])['layout']
    h, flux = _image_at(read, layout[str(row['hdu'])])
    try:
        wave = sp.wavelengths_1d(h)
    except sp.NotSpectral as e:
        raise SpectrumError(str(e), 502)
    err = None
    if kept.get('error_hdu') is not None and str(kept['error_hdu']) in layout:
        _, e = _image_at(read, layout[str(kept['error_hdu'])])
        if len(e) == len(flux):
            with np.errstate(invalid='ignore', divide='ignore'):
                err = {'variance': np.sqrt(e), 'ivar': 1 / np.sqrt(e)}.get(kept.get('error_is'), e)
    bad = ~np.isfinite(flux) | ~np.isfinite(wave) | (wave <= 0)
    out = []
    for i in range(len(wave)):
        if bad[i] and not keep_bad:
            continue
        out.append({'wave': float(wave[i]), 'width': None, 'flux': float(flux[i]),
                    'err': None if err is None or not np.isfinite(err[i]) else float(err[i]),
                    'flags': None, 'partial': bool(bad[i]), 'npix': None, 'x': None, 'y': None, 'mjd': row.get('t_min'),
                    'image': row['obs_publisher_did'], 'unit': kept.get('flux_unit') or ''})
    return out, int(bad.sum())


STORED = ('A spectrum as this service holds it:  from {source}, the unit {hdu} of its file, its flux times the '
          'table\'s scale, its error from the error column.  Points its mask marks not to use are left out.')


# ------------------------------------------------------------------------------------- the answer

_FIELDS = (
    # name, datatype, unit, ucd, utype, description
    ('wavelength', 'double', 'um', 'em.wl', 'spec:Data.SpectralAxis.Value', 'Wavelength the point was measured at'),
    ('wl_min', 'double', 'um', 'em.wl;stat.min', 'spec:Data.SpectralAxis.Accuracy.BinLow', 'Shortest wavelength of the band of the pixel or plane'),
    ('wl_max', 'double', 'um', 'em.wl;stat.max', 'spec:Data.SpectralAxis.Accuracy.BinHigh', 'Longest wavelength of the band of the pixel or plane'),
    ('flux', 'double', None, 'phot.flux.density', 'spec:Data.FluxAxis.Value', 'Aperture sum less the annulus\'s median'),
    ('flux_err', 'double', None, 'stat.error;phot.flux.density', 'spec:Data.FluxAxis.Accuracy.StatError',
     'Its error, from the variance plane and the background'),
    ('flags', 'long', None, 'meta.code.qual', None, 'Flags of the pixels in the aperture, or-ed together'),
    ('partial', 'boolean', None, 'meta.code.qual', None, 'Some pixels of the aperture were unusable and were left out'),
    ('npix', 'int', None, 'meta.number', None, 'Pixels summed'),
    ('mjd', 'double', 'd', 'time.epoch', None, 'Start of the observation, MJD'),
    ('x', 'double', 'pixel', 'pos.cartesian.x;instr.det', None, 'Position in the image, from 0'),
    ('y', 'double', 'pixel', 'pos.cartesian.y;instr.det', None, 'Position in the image, from 0'),
    ('image', 'char', None, 'meta.ref.ivoid', None, 'The image (or the cube and plane) the point is from'),
)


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


def _number(v):
    return '' if v is None else repr(float(v))


def votable(points, ra, dec, about, warnings_=()):
    """A Spectrum DM 1.1 VOTable of the points (sorted by wavelength), as bytes."""
    points = sorted(points, key=lambda q: q['wave'])
    from TAP import spectral as sp
    unit = sp.vounit(next((q['unit'] for q in points if q.get('unit')), '') or '')
    out = ['<?xml version="1.0" encoding="utf-8"?>',
           '<VOTABLE version="1.4" xmlns="http://www.ivoa.net/xml/VOTable/v1.3">',
           '  <RESOURCE type="results" utype="spec:Spectrum">',
           '    <INFO name="QUERY_STATUS" value="OK"/>']
    for w in warnings_:
        out.append(f'    <INFO name="WARNING" value="{escape(str(w), {chr(34): "&quot;"})}"/>')
    out += [f'    <TABLE name="spectrum" utype="spec:Spectrum">',
            f'      <DESCRIPTION>{escape(about)}</DESCRIPTION>',
            f'      <PARAM name="ra" datatype="double" unit="deg" ucd="pos.eq.ra" utype="spec:Target.Pos" value="{_number(ra)}"/>',
            f'      <PARAM name="dec" datatype="double" unit="deg" ucd="pos.eq.dec" value="{_number(dec)}"/>']
    for name, kind, u, ucd, utype, text in _FIELDS:
        u = unit if name in ('flux', 'flux_err') else u
        attrs = [f'name="{name}"', f'ID="{name}"', f'datatype="{kind}"']
        if kind == 'char':
            attrs.append('arraysize="*"')
        if u:
            attrs.append(f'unit="{escape(u)}"')
        if ucd:
            attrs.append(f'ucd="{ucd}"')
        if utype:
            attrs.append(f'utype="{utype}"')
        out.append(f'      <FIELD {" ".join(attrs)}><DESCRIPTION>{escape(text)}</DESCRIPTION></FIELD>')
    out += ['      <GROUP utype="spec:Data.SpectralAxis"><FIELDref ref="wavelength"/><FIELDref ref="wl_min"/><FIELDref ref="wl_max"/></GROUP>',
            '      <GROUP utype="spec:Data.FluxAxis"><FIELDref ref="flux"/><FIELDref ref="flux_err"/></GROUP>',
            '      <DATA><TABLEDATA>']
    for q in points:
        wave, width = q['wave'], q.get('width')
        cells = {'wavelength': wave * 1e6, 'wl_min': None if width is None else (wave - width / 2) * 1e6,
                 'wl_max': None if width is None else (wave + width / 2) * 1e6, 'flux': q['flux'], 'flux_err': q.get('err'),
                 'flags': q.get('flags'), 'partial': q.get('partial'), 'npix': q.get('npix'), 'mjd': q.get('mjd'),
                 'x': q.get('x'), 'y': q.get('y'), 'image': q.get('image')}
        out.append('        <TR>' + ''.join(_cell(cells[n], k) for n, k, *_ in _FIELDS) + '</TR>')
    out += ['      </TABLEDATA></DATA>', '    </TABLE>', '  </RESOURCE>', '</VOTABLE>']
    return ('\n'.join(out) + '\n').encode('utf-8')


ABOUT = ('A spectrum assembled by this service at a position:  one point for each image (or plane of a cube) '
         'that covers it, at the wavelength its pixel there records.  Each point is aperture photometry at fixed '
         'pixels (a circle of {r:g} pixels, less the median of an annulus of {a:g} to {b:g}), not forced photometry '
         'with a fitted profile:  sound for bright, isolated sources, not for faint or crowded ones.  For SPHEREx, '
         'IRSA\'s Spectrophotometry Tool is the reference.')
