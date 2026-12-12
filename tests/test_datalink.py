"""The links of an image (TAP/datalink.py, /datalink/links) and the descriptor that leads a client to them."""
from __future__ import annotations

import io
import warnings

import pytest
import requests
from test_cutout import _open, service  # noqa: F401  (the service with four images, one of them an extension)

from TAP import datalink

REGION = 'POLYGON ICRS 150.2128 19.85 150.2128 20.15 149.7872 20.15 149.7872 19.85'
ROW = ('ivo://t/a#0', 'http://there/a.fits?x=1&y=2', 'image/fits', 12, 150.0, 20.0, REGION)


def _table(body):
    votable = pytest.importorskip('astropy.io.votable')
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        return votable.parse(io.BytesIO(body))


def test_the_links_of_an_image_are_its_file_and_its_cutouts():
    body = datalink.links('http://here', ['ivo://t/a#0', 'ivo://t/none'], {'ivo://t/a#0': ROW})
    doc = _table(body)
    rows = doc.get_first_table().to_table()
    assert list(rows['semantics']) == ['#this', '#preview', '#thumbnail', '#cutout', '#this']
    assert rows['access_url'][0] == ROW[1] and rows['content_length'][0] == 12 * 1024 and rows['content_type'][0] == 'image/fits'
    assert rows['service_def'][3] == 'cutout1' and not rows['access_url'][3] and rows['access_url'][1] == 'http://here/preview/image?ID=ivo%3A%2F%2Ft%2Fa%230'
    assert rows['error_message'][4].startswith('NotFoundFault') and rows['ID'][4] == 'ivo://t/none'
    # Each row is a link, a service or an error, and never two of them.
    for r in rows:
        assert sum(bool(r[c]) for c in ('access_url', 'service_def', 'error_message')) == 1
    # The service descriptor says where a cutout is asked for, of which image, and how large a region may be.
    service_ = [r for r in doc.resources if r.type == 'meta' and r.utype == 'adhoc:service']
    assert len(service_) == 1 and service_[0].ID == 'cutout1'
    params = {p.name: p for p in service_[0].params}
    assert params['accessURL'].value == 'http://here/soda/sync' and params['standardID'].value == 'ivo://ivoa.net/std/SODA#sync-1.0'
    inputs = {p.name: p for p in service_[0].groups[0].entries}
    assert inputs['ID'].value == 'ivo://t/a#0' and inputs['CIRCLE'].xtype == 'circle' and inputs['POLYGON'].xtype == 'polygon'
    lon, lat, radius = [float(x) for x in inputs['CIRCLE'].values.max]
    assert (lon, lat) == (150.0, 20.0) and 0.24 < radius < 0.26                      # the circle about the footprint's corners
    assert [float(x) for x in inputs['POLYGON'].values.max] == [float(x) for x in REGION.split()[2:]]


def test_no_images_is_an_empty_table_and_too_many_is_said():
    assert len(_table(datalink.links('http://here', [], {})).get_first_table().to_table()) == 0
    body = datalink.links('http://here', ['a'], {}, overflow=True).decode()
    assert 'value="OVERFLOW"' in body and body.index('OVERFLOW') > body.index('</TABLE>')
    # A footprint that is not four corners gives a cutout service with no bounds.
    row = ROW[:6] + ('CIRCLE ICRS 150 20 1',)
    assert datalink.bounds(*row[4:]) is None and b'<MAX' not in datalink.links('http://here', [row[0]], {row[0]: row})


def test_a_result_with_identifiers_gets_the_descriptor_and_nothing_else_is_touched(tmp_path):
    head = '<?xml version="1.0"?>\n<VOTABLE version="1.3">\n  <RESOURCE type="results">\n  <TABLE>\n'
    tail = '    <DATA>\n      <TABLEDATA>\n        <TR><TD>x</TD></TR>\n      </TABLEDATA>\n    </DATA>\n  </TABLE>\n  </RESOURCE>\n</VOTABLE>\n'
    with_id = tmp_path / 'a.xml'
    with_id.write_text(head + '    <FIELD ID="obs_publisher_did" arraysize="*" datatype="char" name="obs_publisher_did"/>\n' + tail)
    assert datalink.describe(str(with_id), 'http://here')
    text = with_id.read_text()
    assert text.endswith('  </RESOURCE>\n</VOTABLE>\n') and text.count('</VOTABLE>') == 1
    assert 'value="http://here/datalink/links"' in text and 'ref="obs_publisher_did"' in text
    doc = _table(text.encode())
    assert [r.utype for r in doc.resources] == [None, 'adhoc:service'] and len(doc.get_first_table().to_table()) == 1

    for name, content in (('b.xml', head + '    <FIELD ID="obs_id" datatype="char" name="obs_id"/>\n' + tail),          # no such column
                          ('c.csv', 'obs_publisher_did\n<FIELD ID="obs_publisher_did"\n</VOTABLE>\n'),                   # not a VOTable
                          ('d.xml', head + '    <FIELD ID="x" datatype="char" name="x"/>\n' +
                           tail.replace('<TD>x</TD>', '<TD>&lt;FIELD ID="obs_publisher_did"</TD>')),                     # only in the data
                          ('e.xml', (head + '    <FIELD ID="obs_publisher_did" datatype="char" name="i"/>\n' + tail)[:-12])):   # cut short
        path = tmp_path / name
        path.write_text(content)
        assert not datalink.describe(str(path), 'http://here') and path.read_text() == content
    assert not datalink.describe(str(tmp_path / 'none.xml'), 'http://here')


def test_links_through_the_service(service):  # noqa: F811
    base, data, log = service
    r = requests.get(base + '/datalink/links', params=[('ID', 'ivo://t/a#1'), ('ID', 'ivo://t/nothing')], timeout=30)
    assert r.status_code == 200 and r.headers['Content-Type'] == datalink.CONTENT_TYPE
    rows = _table(r.content).get_first_table().to_table()
    assert list(rows['semantics']) == ['#this', '#preview', '#thumbnail', '#cutout', '#this']
    assert rows['access_url'][0].endswith('/a.fits') and rows['error_message'][4].startswith('NotFoundFault')
    assert f'value="{base}/soda/sync"' in r.text
    # As a form;  with no image named, the table and no rows.
    assert requests.post(base + '/datalink/links', data={'ID': 'ivo://t/a#1'}, timeout=30).text.count('<TR>') == 4
    assert requests.get(base + '/datalink/links', timeout=30).text.count('<TR>') == 0
    assert requests.get(base + '/datalink/links', params={'ID': 'x', 'RESPONSEFORMAT': 'text/csv'}, timeout=30).status_code == 400
    assert requests.delete(base + '/datalink/links', timeout=30).status_code == 404
    assert requests.get(base + '/datalink/other', timeout=30).status_code == 404
    lines = [line for line in log.read_text().splitlines() if 'TAPQ' in line and '/datalink/links' in line]
    assert lines and 'ivo://t/a#1' in lines[0] and '"n":1' in lines[0]


def test_a_search_leads_a_client_to_the_cutout(service):  # noqa: F811
    """From a query's result to the links to the cutout, with nothing told to the client but the TAP address."""
    pyvo = pytest.importorskip('pyvo')
    base, data, _ = service
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        result = pyvo.dal.TAPService(base + '/TAP').search("SELECT obs_publisher_did, obs_id FROM ivoa.obscore WHERE obs_id = 'ivo://t/a#1'")
        assert len(result) == 1
        links = next(result.iter_datalinks())
        assert sorted(row.semantics for row in links) == ['#cutout', '#preview', '#this', '#thumbnail']
        proc = links.get_first_proc()
        got = proc.process(circle=(150.05, 20.03, 0.02)).read()
    direct = requests.get(base + '/soda/sync', params={'ID': 'ivo://t/a#1', 'CIRCLE': '150.05 20.03 0.02'}, timeout=30).content
    assert got == direct and _open(got)[0].data.shape[1] > 40


def test_only_a_votable_with_identifiers_is_changed(service):  # noqa: F811
    base, _, _ = service

    def ask(query, **more):
        return requests.get(base + '/TAP/sync', params={'QUERY': query, 'LANG': 'ADQL', **more}, timeout=30).text
    with_id = ask('SELECT obs_publisher_did FROM imgs')
    assert 'utype="adhoc:service"' in with_id and with_id.count('</VOTABLE>') == 1 and with_id.count('<TR>') == 4
    assert 'adhoc:service' not in ask('SELECT obs_id FROM imgs')
    text = ask('SELECT obs_publisher_did FROM imgs', FORMAT='csv')
    assert 'adhoc' not in text and text.startswith('obs_publisher_did')
    assert 'adhoc:service' in ask('SELECT TOP 0 obs_publisher_did FROM imgs')                 # an empty result too


def test_capabilities_name_the_links_endpoint(service):  # noqa: F811
    base, _, _ = service
    text = requests.get(base + '/TAP/capabilities', timeout=30).text
    assert 'standardID="ivo://ivoa.net/std/DataLink#links-1.1"' in text and '/datalink/links</accessURL>' in text


def test_a_portal_gets_the_links_in_place_of_the_files(tmp_path):
    fields = ''.join(f'    <FIELD ID="{n}" arraysize="*" datatype="char" name="{n}"/>\n' for n in ('access_format', 'obs_publisher_did', 'n', 'access_url'))
    fields = fields.replace('arraysize="*" datatype="char" name="n"', 'datatype="int" name="n"')

    def row(kind, ident, n, url):
        def cell(v):
            return '        <TD></TD>\n' if v is None else f'        <TD><![CDATA[{v}]]></TD>\n'
        return '        <TR>\n' + cell(kind) + cell(ident) + f'        <TD>{n}</TD>\n' + cell(url) + '        </TR>\n'
    head = '<?xml version="1.0"?>\n<VOTABLE version="1.3">\n  <RESOURCE type="results">\n  <TABLE>\n' + fields + '    <DATA>\n      <TABLEDATA>\n'
    tail = '      </TABLEDATA>\n    </DATA>\n  </TABLE>\n  </RESOURCE>\n</VOTABLE>\n'
    rows = (row('image/fits', 'ivo://t/a?b c#1', 1, 'http://there/a.fits') + row('image/fits', None, 2, 'http://there/b.fits')
            + row('image/fits', 'two\nlines & ]]]]><![CDATA[> more', 3, None))
    path = tmp_path / 'r.xml'
    path.write_text(head + rows + tail)
    assert datalink.as_links(str(path), 'http://localhost')
    got = _table(path.read_bytes()).get_first_table().to_table()
    assert got['access_url'][0] == 'http://localhost/datalink/links?ID=ivo%3A%2F%2Ft%2Fa%3Fb%20c%231'
    assert got['access_format'][0] == datalink.CONTENT_TYPE and list(got['n']) == [1, 2, 3]
    assert got['access_url'][1] == 'http://there/b.fits' and got['access_format'][1] == 'image/fits'      # no identifier:  as it was
    # A row with a cell of several lines is left as it was:  a line inside such a cell can read as a cell's end,
    # and a value written to do so became markup (security review, 11 December 2026).
    assert got['obs_publisher_did'][2] == 'two\nlines & ]]> more' and not got['access_url'][2] and got['access_format'][2] == 'image/fits'
    assert not list(tmp_path.glob('*.links'))

    for name, content in (('no-url.xml', head.replace('ID="access_url"', 'ID="other"') + rows + tail),      # not the three columns
                          ('cut.xml', head + rows[:-20]),                                                   # a row that never ends
                          ('c.csv', 'obs_publisher_did,access_url,access_format\na,b,c\n')):
        other = tmp_path / name
        other.write_text(content)
        assert not datalink.as_links(str(other), 'http://localhost') and other.read_text() == content
    assert datalink.for_portal('127.0.0.1', ('127.0.0.1',)) and not datalink.for_portal('1.2.3.4', ('127.0.0.1',))
    assert not datalink.for_portal('', ('',))


def test_only_a_portals_requests_get_the_links_form(service, monkeypatch):  # noqa: F811
    base, _, _ = service
    q = {'QUERY': "SELECT obs_publisher_did, access_url, access_format FROM ivoa.obscore WHERE obs_id = 'ivo://t/a#1'", 'LANG': 'ADQL'}
    plain = requests.get(base + '/TAP/sync', params=q, timeout=30).text
    assert '/a.fits' in plain and 'content=datalink]]' not in plain
    portal = requests.get(base + '/TAP/sync', params=q, headers={'X-Client': 'portal'}, timeout=30)
    rows = _table(portal.content).get_first_table().to_table()
    assert rows['access_format'][0] == datalink.CONTENT_TYPE and rows['access_url'][0].startswith(base + '/datalink/links?ID=ivo%3A')
    links = _table(requests.get(rows['access_url'][0], timeout=30).content).get_first_table().to_table()     # and that address answers
    assert sorted(links['semantics']) == ['#cutout', '#preview', '#this', '#thumbnail'] and 'fits' in links['content_type'][list(links['semantics']).index('#this')]
    # In CSV the portal gets what everyone gets.
    assert '/a.fits' in requests.get(base + '/TAP/sync', params={**q, 'FORMAT': 'csv'}, headers={'X-Client': 'portal'}, timeout=30).text


def test_a_portal_is_given_the_pictures_by_the_public_address():
    """A portal fetches the file and the cutout itself, by its own way in;  a person's browser fetches the pictures."""
    body = datalink.links('http://localhost', [ROW[0]], {ROW[0]: ROW}, public='https://service.example').decode()
    assert body.count('https://service.example/preview/image?ID=') == 2 and 'http://localhost/preview' not in body
    assert 'value="http://localhost/soda/sync"' in body


def test_a_portal_fetches_the_services_own_files_inside_the_task():
    # Security review of 12 December 2026:  a portal's fetch of /data/ no longer goes through the door.
    own = ('ivo://t/c#0', 'https://service.example/data/coll/20261211T000000Z/a.fits', 'image/fits', 12, 150.0, 20.0, REGION)
    body = datalink.links('http://localhost', [own[0], ROW[0]], {own[0]: own, ROW[0]: ROW}, public='https://service.example').decode()
    urls = list(_table(body.encode()).get_first_table().to_table()['access_url'])
    assert 'http://localhost/data/coll/20261211T000000Z/a.fits' in urls
    assert ROW[1] in urls                                 # another archive's file:  as the table gives it
    assert 'https://service.example/data/' not in body
    # Anyone else is given the public address, as before.
    body = datalink.links('https://service.example', [own[0]], {own[0]: own}, public='https://service.example').decode()
    assert own[1] in body and 'localhost' not in body
    assert datalink.own_way('https://service.example/dataX/a', 'http://localhost', 'https://service.example') == \
        'https://service.example/dataX/a'


def test_a_file_compressed_whole_has_its_file_and_nothing_made_from_it():
    row = ('ivo://t/z#0', 'https://irsa.example/obs1/acis_img.fits.gz', 'application/gzip', 12, 150.0, 2.0,
           'POLYGON ICRS 150.1 1.9 150.1 2.1 149.9 2.1 149.9 1.9')
    text = datalink.links('https://aiab.example', ['ivo://t/z#0'], {'ivo://t/z#0': row}).decode()
    assert text.count('<TR>') == 1 and '#this' in text and '#cutout' not in text and '#preview' not in text
