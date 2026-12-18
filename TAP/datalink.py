"""
What can be had of an image, as a document (IVOA DataLink 1.1).

    /datalink/links?ID=<obs_publisher_did>[&ID=...]

answers with a table of links for each image named:  the file itself
(semantics "#this") and a cutout of it ("#cutout"), the second by way of
a service descriptor, which tells a client how to ask /soda/sync
(TAP/cutout.py) for a part of that image and how large a region may be.

A client finds this endpoint without being told of it:  every VOTable
result that has a column obs_publisher_did ends with a service
descriptor that says where the links for a row are had (describe,
below).  That is how TOPCAT, pyvo and Firefly come to offer a cutout of
a row of a search.

Nothing here reads an image.  The links are made from the row of
ivoa.obscore.
"""
import math
import os
import re
from urllib.parse import quote
from xml.sax.saxutils import escape, quoteattr

from TAP import cutout, footprint, preview

STANDARD_ID = 'ivo://ivoa.net/std/DataLink#links-1.1'
CONTENT_TYPE = 'application/x-votable+xml;content=datalink'
MOST = 100                          # images in one request;  the rest are left out and the answer says so
COLUMN = 'obs_publisher_did'

# The columns of ivoa.obscore a link is made from, in the order `links` takes them.
NEEDS = ('obs_publisher_did', 'access_url', 'access_format', 'access_estsize', 's_ra', 's_dec', 's_region',
         'dataproduct_type', 'em_min', 'em_max', 'obs_collection', 'aiab_table')

_FIELDS = (
    ('ID', 'char', 'meta.id;meta.main', '', 'The image asked for'),
    ('access_url', 'char', 'meta.ref.url', '', 'Where the linked thing is fetched'),
    ('service_def', 'char', 'meta.ref', '', 'The service descriptor, in this document, of a link that is a service'),
    ('error_message', 'char', 'meta.code.error', '', 'Why there is no link'),
    ('description', 'char', 'meta.note', '', 'What the link is'),
    ('semantics', 'char', 'meta.code', '', 'What the link is to the image, in the DataLink vocabulary'),
    ('local_semantics', 'char', 'meta.id.assoc', '', 'A name of this service for the kind of link'),
    ('content_type', 'char', 'meta.code.mime', '', 'The format of what is fetched'),
    ('content_length', 'long', 'phys.size;meta.file', 'byte', 'The size of what is fetched'),
    ('content_qualifier', 'char', '', '', 'What kind of data is fetched'),
    ('link_auth', 'char', 'meta.code', '', 'Whether the link needs a sign-in'),
    ('link_authorized', 'boolean', 'meta.code', '', 'Whether this caller may follow the link'),
)


def _param(name, value, **more):
    extra = ''.join(f' {k}={quoteattr(str(v))}' for k, v in more.items())
    return f'<PARAM name={quoteattr(name)} datatype="char" arraysize="*" value={quoteattr(value)}{extra}/>'


def _numbers(values):
    return ' '.join(f'{v:.8f}'.rstrip('0').rstrip('.') for v in values)


def bounds(s_ra, s_dec, s_region):
    """
    The largest circle and polygon worth asking a cutout of this image
    for:  ((lon, lat, radius), [lon, lat, ...]), or None if the footprint
    is not known.
    """
    corners = footprint.corners_of(s_region)
    if not corners or s_ra is None or s_dec is None:
        return None
    center = footprint._vec(float(s_ra), float(s_dec))
    radius = max(math.degrees(math.acos(max(-1.0, min(1.0, footprint._dot(center, footprint._vec(*c)))))) for c in corners)
    return (float(s_ra), float(s_dec), radius), [x for c in corners for x in c]


def _cutout_service(ident, base, key, row):
    """The service descriptor of the cutouts of one image."""
    out = [f'  <RESOURCE type="meta" utype="adhoc:service" ID="{ident}" name="cutout">',
           '    <DESCRIPTION>A part of this image, in the image\'s own pixels (IVOA SODA).  Give CIRCLE or POLYGON'
           + (', and for a cube BAND (wavelengths in meters) to take only the planes in it, or BAND alone.' if _kind(row) == 'cube' else '.')
           + '</DESCRIPTION>',
           '    ' + _param('standardID', cutout.STANDARD_ID),
           '    ' + _param('accessURL', base + '/soda/sync'),
           '    ' + _param('contentType', 'application/fits'),
           '    <GROUP name="inputParams">',
           '      ' + _param('ID', key, ucd='meta.id;meta.dataset')]
    limit = bounds(row[4], row[5], row[6])
    shapes = (('CIRCLE', 'circle', '3', 'A circle:  longitude, latitude and radius, ICRS', limit and _numbers(limit[0])),
              ('POLYGON', 'polygon', '*', 'A convex polygon:  longitude and latitude of each corner, ICRS', limit and _numbers(limit[1])))
    for name, xtype, size, about, most in shapes:
        head = (f'      <PARAM name="{name}" ucd="obs.field" unit="deg" datatype="double" arraysize="{size}" '
                f'xtype="{xtype}" value="">')
        out.append(head)
        out.append(f'        <DESCRIPTION>{escape(about)}</DESCRIPTION>')
        if most:
            out.append(f'        <VALUES><MAX value="{most}"/></VALUES>')
        out.append('      </PARAM>')
    if _kind(row) == 'cube':
        lo, hi = (row[8] if len(row) > 8 else None), (row[9] if len(row) > 9 else None)
        out.append('      <PARAM name="BAND" ucd="em.wl;stat.interval" unit="m" datatype="double" arraysize="2" xtype="interval" value="">')
        out.append('        <DESCRIPTION>Wavelengths in meters, the shorter first:  the planes of the cube that meet them</DESCRIPTION>')
        if lo is not None and hi is not None:
            out.append(f'        <VALUES><MIN value="{float(lo)!r}"/><MAX value="{float(hi)!r}"/></VALUES>')
        out.append('      </PARAM>')
    out += ['    </GROUP>', '  </RESOURCE>']
    return out


def _kind(row):
    """'cube', 'image', 'spectrum' or 'timeseries':  the row's dataproduct_type, where the row has it."""
    return str(row[7]).strip().lower() if len(row) > 7 and row[7] else 'image'


def _row(cells):
    out = ['        <TR>']
    for cell in cells:
        out.append('<TD/>' if cell is None or cell == '' else f'<TD>{escape(str(cell))}</TD>')
    out.append('</TR>')
    return ''.join(out)


def own_way(address, base, public):
    """
    A file of this service's own (its address is the public one, under /data/), named by the way
    the request came in when that is another:  a portal fetches the file itself, so it fetches it
    inside the task, with the person it asks for, and never through CloudFront's door (security
    review of 12 December 2026:  the door's exception for the task's own address believed whatever
    a sender put in its headers).  Any other address is as the table gives it.
    """
    if not address or not public or not base or base.rstrip('/') == public.rstrip('/'):
        return address
    # (/spectrum and /lightcurve too:  a stored spectrum's or light curve's address is the service's own,
    # a VOTable made from its file.)
    for part in ('/data/', '/spectrum?', '/lightcurve?'):
        root = public.rstrip('/') + part
        if address.startswith(root):
            return base.rstrip('/') + part + address[len(root):]
    return address


def _spectrum_service(ident, base, key, row, kind):
    """The service descriptor of a spectrum at a position:  from every spectral image of the collection, or from this cube."""
    out = [f'  <RESOURCE type="meta" utype="adhoc:service" ID="{ident}" name="spectrum">',
           '    <DESCRIPTION>A spectrum at a position (POS:  ra dec, degrees), as a Spectrum DM VOTable:  '
           + ('one point for each image of this collection that covers it, at the wavelength its pixel there records.'
              if kind == 'spectral image' else 'one point for each plane of this cube.')
           + '  Aperture photometry at fixed pixels;  RADIUS is the aperture in arcseconds.</DESCRIPTION>',
           '    ' + _param('accessURL', base + '/spectrum'),
           '    ' + _param('contentType', 'application/x-votable+xml'),
           '    <GROUP name="inputParams">']
    if kind == 'spectral image':
        out.append('      ' + _param('COLLECTION', str(row[10] or ''), ucd='meta.id;meta.dataset'))
    else:
        out.append('      ' + _param('ID', key, ucd='meta.id;meta.dataset'))
    center = f'{float(row[4])!r} {float(row[5])!r}' if row[4] is not None and row[5] is not None else ''
    out += [f'      <PARAM name="POS" ucd="pos.eq" unit="deg" datatype="double" arraysize="2" value="{center}">',
            '        <DESCRIPTION>Right ascension and declination (ICRS) of the position</DESCRIPTION>',
            '      </PARAM>',
            '      <PARAM name="RADIUS" ucd="phys.angSize" unit="arcsec" datatype="double" value="">',
            '        <DESCRIPTION>The aperture\'s radius;  two pixels if not given</DESCRIPTION>',
            '      </PARAM>',
            '    </GROUP>', '  </RESOURCE>']
    return out


def links(base, idents, found, overflow=False, public=None, sign=None, spectra=None):
    """
    The links document, as bytes.

    idents    the IDs asked for, in order
    found     {ID: row of ivoa.obscore in the order of NEEDS} for those that are images of this service
    overflow  whether more were asked for than are answered
    public    the service's address as the world reaches it, if `base` is another (a portal's own way in):
              the pictures are fetched by a person's browser, not by the portal, and are named by this one
    spectra   {ID: 'spectral image' or 'cube'} of those that give a spectrum at a position (/spectrum)
    sign      a function of an ID giving a signature that lets the pictures of that image be had by
              whoever holds their address, for a while (Handler._preview_sig):  a portal's download job
              fetches them from inside the task with nobody named (seen 13 December 2026)
    """
    rows, services = [], []
    for ident in idents:
        row = found.get(ident)
        if row is None:
            rows.append(_row((ident, None, None, 'NotFoundFault: ' + ident + ' is not an image of this service',
                              None, '#this', None, None, None, None, None, None)))
            continue
        size = int(row[3]) * 1024 if row[3] is not None else None
        kind = _kind(row)
        rows.append(_row((ident, own_way(row[1], base, public), None, None, f'The {kind} file', '#this', None,
                          row[2] or 'application/fits', size, '#' + kind, 'false', 'true')))
        if kind == 'timeseries' and row[1] and '/lightcurve?' in row[1]:
            # Firefly's Time Series Tool (phase folding), on this light curve:  Firefly's server fetches the
            # table itself, inside the task, with the person it asks for (TIMESERIES-DESIGN.md, phase 4).
            from TAP import timeseries as tsm
            inner = 'http://localhost/lightcurve?' + row[1].split('/lightcurve?', 1)[1]
            rows.append(_row((ident, tsm.tool_link((public or base).rstrip('/') + '/firefly', inner), None, None,
                              'This light curve in Firefly\'s Time Series Tool (phase folding)', '#auxiliary', None,
                              'text/html', None, None, 'false', 'true')))
        if cutout.packed(row[1], row[2]) or kind in ('spectrum', 'timeseries'):
            continue                                # a file compressed whole, a spectrum or a light curve:  itself, and nothing made from it
        for local, size, about in (('#preview', None, 'A picture of the image (PNG, up to %d pixels a side)' % preview.DEFAULT_SIZE),
                                   ('#thumbnail', preview.THUMBNAIL_SIZE, 'A small picture of the image (PNG, up to %d pixels a side)'
                                    % preview.THUMBNAIL_SIZE)):
            where = preview.address(public or base, ident, size) + ('&SIG=' + sign(ident, size or preview.DEFAULT_SIZE) if sign else '')
            rows.append(_row((ident, where, None, None, about, local, None,
                              'image/png', None, None, 'false', 'true')))
        name = 'cutout%d' % (len(services) + 1)
        services.append(_cutout_service(name, base, ident, row))
        rows.append(_row((ident, None, name, None, f'A part of the {kind}, in its own pixels' + (' and planes' if kind == 'cube' else ''),
                          '#cutout', None, 'application/fits', None, '#' + kind, 'false', 'true')))
        spectral = (spectra or {}).get(ident)
        if spectral in ('spectral image', 'cube'):
            name = 'spectrum%d' % (len(services) + 1)
            services.append(_spectrum_service(name, base, ident, row, spectral))
            rows.append(_row((ident, None, name, None, 'A spectrum at a position, from ' + (
                'every image of this collection there' if spectral == 'spectral image' else 'this cube'),
                '#auxiliary', None, 'application/x-votable+xml', None, '#spectrum', 'false', 'true')))

    out = ['<?xml version="1.0" encoding="utf-8"?>',
           '<VOTABLE version="1.4" xmlns="http://www.ivoa.net/xml/VOTable/v1.3">',
           '  <RESOURCE type="results">',
           f'    <INFO name="standardID" value="{STANDARD_ID}"/>',
           '    <INFO name="QUERY_STATUS" value="OK"/>',
           '    <TABLE>']
    for name, kind, ucd, unit, about in _FIELDS:
        size = ' arraysize="*"' if kind == 'char' else ''
        unit = f' unit="{unit}"' if unit else ''
        ucd = f' ucd="{ucd}"' if ucd else ''
        out.append(f'      <FIELD name="{name}" ID="{name}" datatype="{kind}"{size}{ucd}{unit}>')
        out.append(f'        <DESCRIPTION>{escape(about)}</DESCRIPTION>')
        out.append('      </FIELD>')
    out += ['      <DATA>', '      <TABLEDATA>'] + rows + ['      </TABLEDATA>', '      </DATA>', '    </TABLE>']
    if overflow:
        out.append('    <INFO name="QUERY_STATUS" value="OVERFLOW">'
                   f'Links are given for at most {MOST} images in one request.</INFO>')
    out.append('  </RESOURCE>')
    for service in services:
        out += service
    out.append('</VOTABLE>')
    return ('\n'.join(out) + '\n').encode('utf-8')


def descriptor(base):
    """The service descriptor a result with obs_publisher_did ends with:  where the links of a row are had."""
    return '\n'.join((
        '  <RESOURCE type="meta" utype="adhoc:service" name="links">',
        '    <DESCRIPTION>The file of an image and a cutout of it (IVOA DataLink), by the row\'s obs_publisher_did.</DESCRIPTION>',
        '    ' + _param('standardID', STANDARD_ID),
        '    ' + _param('accessURL', base + '/datalink/links'),
        '    ' + _param('contentType', CONTENT_TYPE),
        '    <GROUP name="inputParams">',
        '      ' + _param('ID', '', ref=COLUMN),
        '    </GROUP>',
        '  </RESOURCE>')) + '\n'


_END = b'</VOTABLE>\n'
_HEAD_MOST = 4 * 1024 * 1024


def describe(path, base):
    """
    Add the service descriptor to a finished VOTable result that has a
    column obs_publisher_did.  True if it was added.  A file that is
    not such a result is left exactly as it is.
    """
    try:
        with open(path, 'r+b') as f:
            head, mark = b'', b'<FIELD ID="' + COLUMN.encode() + b'"'
            while len(head) < _HEAD_MOST:
                more = f.read(65536)
                if not more:
                    break
                head += more
                if b'<DATA>' in head or b'</TABLE>' in head:
                    break
            cut = min(i for i in (head.find(b'<DATA>'), head.find(b'</TABLE>'), len(head)) if i >= 0)
            if mark not in head[:cut] or b'<VOTABLE' not in head[:cut]:
                return False
            size = f.seek(0, os.SEEK_END)
            if size < len(_END):
                return False
            f.seek(size - len(_END))
            if f.read() != _END:
                return False
            f.seek(size - len(_END))
            f.truncate()
            f.write(descriptor(base).encode('utf-8') + _END)
            return True
    except OSError:
        return False


_FIELD = re.compile(rb'<FIELD ID="([^"]*)"')


def _cell_text(lines):
    """The text of a string cell as the result writer wrote it, or None for an empty cell."""
    cell = b''.join(lines).strip()
    if not (cell.startswith(b'<TD>') and cell.endswith(b'</TD>')):
        return None
    inner = cell[4:-5]
    if inner.startswith(b'<![CDATA[') and inner.endswith(b']]>'):
        inner = inner[9:-3].replace(b']]]]><![CDATA[>', b']]>')
    elif b'<' in inner or b'&' in inner:
        return None
    return inner.decode('utf-8', 'replace') or None


def as_links(path, base):
    """
    Rewrite a finished VOTable result so that each image's access_url is
    its links document and its access_format says so.  For a portal:
    Firefly offers a cutout of an image only when the row gives the
    links in place of the file (its source, 2026.4.1;  FIREFLY-FINDINGS
    8), and every other client is better served by the file's own
    address, so this is done for a portal's requests alone.

    True if the result was rewritten.  It is rewritten only if it has
    the three columns obs_publisher_did, access_url and access_format;
    a row with no identifier is left as it is.  The file is replaced
    whole or not at all.
    """
    other = path + '.links'
    try:
        with open(path, 'rb') as f:
            names, head = [], []
            for line in f:
                head.append(line)
                m = _FIELD.search(line)
                if m:
                    names.append(m.group(1).decode('utf-8', 'replace'))
                if b'<TABLEDATA>' in line or b'</TABLE>' in line or len(head) > 100000:
                    break
            try:
                did, url, kind = (names.index(n) for n in (COLUMN, 'access_url', 'access_format'))
            except ValueError:
                return False
            if not head or b'<TABLEDATA>' not in head[-1]:
                return False
            with open(other, 'wb') as out:
                out.writelines(head)
                row, cells = None, None             # the lines of the row being read, and where each of its cells starts and ends
                plain = True                        # every cell of the row so far is one line
                for line in f:
                    if row is None:
                        if line.strip() == b'<TR>':
                            row, cells, start, plain = [line], [], None, True
                        else:
                            out.write(line)
                        continue
                    row.append(line)
                    if line.strip() == b'</TR>' and start is None:
                        # A cell of several lines can hold a line that reads as a cell's end;  such a row is left as it is.
                        if plain and len(cells) == len(names):
                            ident = _cell_text(row[cells[did][0]:cells[did][1]])
                            if ident:
                                link = base + '/datalink/links?ID=' + quote(ident, safe='')
                                pad = row[cells[url][0]][:len(row[cells[url][0]]) - len(row[cells[url][0]].lstrip())]
                                new = {url: pad + b'<TD><![CDATA[' + link.encode() + b']]></TD>\n',
                                       kind: pad + b'<TD><![CDATA[' + CONTENT_TYPE.encode() + b']]></TD>\n'}
                                for i in sorted(new, reverse=True):
                                    row[cells[i][0]:cells[i][1]] = [new[i]]
                        out.writelines(row)
                        row = None
                        continue
                    if start is None and line.lstrip().startswith(b'<TD>'):
                        start = len(row) - 1
                    if start is not None and line.rstrip().endswith(b'</TD>'):
                        plain = plain and start == len(row) - 1
                        cells.append((start, len(row)))
                        start = None
                if row is not None:                 # a row that never ended:  not a result to touch
                    os.unlink(other)
                    return False
        os.replace(other, path)
        return True
    except OSError:
        try:
            os.unlink(other)
        except OSError:
            pass
        return False


def for_portal(client, shared):
    """Whether this request's result gives links in place of files:  a portal's, unless PORTAL_LINKS=0."""
    return bool(client) and client in (shared or ()) and os.environ.get('PORTAL_LINKS', '1').strip() != '0'


def capability(base):
    """This endpoint's entry in the capabilities document."""
    return ('  <!-- The file and the cutouts of an image (IVOA DataLink 1.1), by the obs_publisher_did of ivoa.obscore -->\n'
            f'  <capability standardID="{STANDARD_ID}">\n'
            '    <interface xsi:type="vod:ParamHTTP" role="std" version="1.1">\n'
            f'      <accessURL use="base">{base}/datalink/links</accessURL>\n'
            '    </interface>\n'
            '  </capability>\n')
