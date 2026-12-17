"""ivoa.obscore and the image protocol (TAP/sia.py, tools/make_duckdb_catalog.py)."""
from __future__ import annotations

import io
import warnings
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import requests
from conftest import STUBS, TESTS_DIR, _free_port

from TAP import footprint as fp
from TAP import sia

REPO = Path(__file__).resolve().parent.parent


def _query(**params):
    return sia.request(list(params.items()))['QUERY']


def test_a_request_becomes_one_query_on_obscore():
    q = _query(POS='CIRCLE 85.4 -2.3 0.1', BAND='1e-6 2.5e-5', COLLECTION="O'Neill", calib='3')
    assert q.startswith('SELECT dataproduct_type, calib_level, ') and ' FROM ivoa.obscore WHERE ' in q
    assert "INTERSECTS(CIRCLE('ICRS', 85.4, -2.3, 0.1), s_region) = 1" in q
    assert 'em_min <= 0.000025 AND em_max >= 0.000001' in q                 # no exponents:  the translator does not read them
    assert "obs_collection = 'O''Neill'" in q and 'calib_level = 3' in q
    assert q.count(' AND ') == 4
    assert len(sia.columns()) == 30


def test_values_of_one_parameter_are_alternatives():
    q = sia.request([('POS', 'CIRCLE 1 2 0.5'), ('pos', 'CIRCLE 3 4 0.5'), ('INSTRUMENT', 'PACS'), ('INSTRUMENT', 'MIPS')])['QUERY']
    assert "(INTERSECTS(CIRCLE('ICRS', 1.0, 2.0, 0.5), s_region) = 1) OR (INTERSECTS(CIRCLE('ICRS', 3.0, 4.0, 0.5), s_region) = 1)" in q
    assert "((instrument_name = 'PACS') OR (instrument_name = 'MIPS'))" in q


def test_intervals_open_closed_and_single():
    assert 't_min <= 55000.5 AND t_max >= 55000.5' in _query(TIME='55000.5')
    assert _query(TIME='-Inf 55000').endswith('WHERE t_min <= 55000.0')
    assert _query(FOV='0.5 +Inf').endswith('WHERE s_fov >= 0.5')
    assert _query(EXPTIME='10 20').endswith('WHERE t_exptime <= 20.0 AND t_exptime >= 10.0')
    assert _query(BAND='-Inf +Inf').endswith('WHERE em_min IS NOT NULL')


def test_a_range_and_a_polygon_are_searches_by_footprint_too():
    assert "INTERSECTS(RANGE(10.0, 11.0, -1.0, 1.0), s_region) = 1" in _query(POS='RANGE 10 11 -1 1')
    assert "INTERSECTS(RANGE(0.0, 360.0, 80.0, 90.0), s_region) = 1" in _query(POS='RANGE -Inf +Inf 80 +Inf')
    assert "INTERSECTS(POLYGON('ICRS', 10.0, 10.0, 11.0, 10.0, 10.5, 11.0), s_region) = 1" in _query(POS='POLYGON 10 10 11 10 10.5 11')


def test_no_parameters_is_every_image_and_unknown_ones_are_ignored():
    asked = sia.request([('SOMETHING', 'else'), ('MAXREC', '5'), ('RESPONSEFORMAT', 'votable'), ('POS', '')])
    assert asked['QUERY'].endswith('FROM ivoa.obscore') and asked['MAXREC'] == '5' and asked['FORMAT'] == 'votable'


@pytest.mark.parametrize('pairs, says', [
    ([('POS', 'RANGE 3 2 3 4')], 'the smaller first'),
    ([('POS', 'RANGE 1 2 3')], 'POS is CIRCLE'),
    ([('POS', 'POLYGON 1 2 3 4')], 'POS is CIRCLE'),
    ([('POS', 'POLYGON 0 0 2 0 1 0.5 2 2 0 2')], 'convex'),
    ([('POS', 'POLYGON 0 0 2 0 1 0 0 2')], 'convex'),
    ([('POS', 'POLYGON 0 20 120 20 240 20')], 'fits in a circle'),
    ([('POS', 'POLYGON 0 0 2 0 2 95')], 'latitude'),
    ([('POS', 'CIRCLE 1 2')], 'CIRCLE longitude latitude radius'),
    ([('POS', 'CIRCLE 1 2 x')], 'not a number'),
    ([('POS', 'CIRCLE 1 95 1')], 'latitude'),
    ([('POS', 'CIRCLE 1 2 90')], 'radius'),
    ([('BAND', '2 1')], 'larger than the second'),
    ([('BAND', '1 2 3')], 'one value, or two'),
    ([('TIME', 'nan')], 'not a number'),
    ([('CALIB', '7')], '0 to 4'),
    ([('POL', "I' OR 1=1")], 'polarization'),
    ([('MAXREC', '-1')], 'whole number'),
    ([('RESPONSEFORMAT', 'csv')], 'VOTable'),
    ([('TARGET', 'x' * 300)], 'at most'),
    ([('ID', 'a')] * 25, 'at most 20 values'),
])
def test_what_it_cannot_answer_is_refused_with_the_reason(pairs, says):
    with pytest.raises(sia.SiaError) as e:
        sia.request(pairs)
    assert says in str(e.value)


def test_a_value_cannot_leave_its_quotes():
    q = _query(TARGET="x' OR '1'='1")
    assert "target_name = 'x'' OR ''1''=''1'" in q


def test_a_cone_on_the_standards_center_columns_is_one_on_the_indexed_ones():
    names = {'xcol': 'aiab_x', 'ycol': 'aiab_y', 'zcol': 'aiab_z'}
    assert fp.centers("CONTAINS(POINT('ICRS', s_ra, s_dec), CIRCLE('ICRS', 1, 2, 3)) = 1", names) == \
        "CONTAINS(POINT('ICRS', ra, dec), CIRCLE('ICRS', 1, 2, 3)) = 1"
    assert fp.centers('point( o.s_ra , o."s_dec" )', names) == 'point( o.ra , o.dec )'
    assert fp.centers('SELECT s_ra, s_dec FROM t WHERE s_ra > 1', names) == 'SELECT s_ra, s_dec FROM t WHERE s_ra > 1'
    assert 'POINT(ra, dec)' in fp.prepare('SELECT 1 FROM t WHERE CONTAINS(POINT(s_ra, s_dec), CIRCLE(1, 2, 3)) = 1', names)[0]


# ---------------------------------------------------------------- the view, and the service

IMAGES = [  # name, collection, instrument, center, half size, em_min, em_max
    ('a1', 'ALPHA', 'CAM', (10.0, 10.0), 0.5, 1e-6, 2e-6),
    ('a2', 'ALPHA', 'CAM', (10.9, 10.0), 0.5, 3e-6, 4e-6),
    ('a3', 'ALPHA', 'WIDE', (40.0, -30.0), 5.0, 1e-6, 2e-6),
]


def _region(lon, lat, half):
    w = half / max(0.01, abs(__import__('math').cos(__import__('math').radians(lat))))
    return 'POLYGON ICRS ' + ' '.join(f'{x:.6f} {y:.6f}' for x, y in
                                      ((lon - w, lat - half), (lon - w, lat + half), (lon + w, lat + half), (lon + w, lat - half)))


@pytest.fixture(scope='module')
def catalog(tmp_path_factory):
    duckdb = pytest.importorskip('duckdb')
    tmp = tmp_path_factory.mktemp('obscore')
    con = duckdb.connect()

    # One image table with most of ObsCore's columns, some of them typed as an all-null column comes out (text).
    con.execute("""CREATE TABLE alpha(obs_publisher_did VARCHAR, obs_collection VARCHAR, obs_id VARCHAR, dataproduct_type VARCHAR,
                   calib_level BIGINT, access_url VARCHAR, access_format VARCHAR, access_estsize BIGINT, ra DOUBLE, dec DOUBLE,
                   s_ra DOUBLE, s_dec DOUBLE, s_fov DOUBLE, s_region VARCHAR, em_min DOUBLE, em_max DOUBLE,
                   em_res_power VARCHAR, instrument_name VARCHAR, filter VARCHAR)""")
    for name, coll, inst, (lon, lat), half, lo, hi in IMAGES:
        con.execute('INSERT INTO alpha VALUES (?, ?, ?, ?, 2, ?, ?, 100, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)',
                    [f'ivo://x/{name}', coll, name, 'image', f'http://h/{name}.fits', 'image/fits',
                     lon, lat, lon, lat, 2.9 * half, _region(lon, lat, half), lo, hi, inst, 'F1'])
    # A second, with the least an image table may have.
    con.execute("""CREATE TABLE beta AS SELECT 'ivo://x/b1' obs_publisher_did, 'BETA' obs_collection, 'b1' obs_id, 'image' dataproduct_type,
                   3 calib_level, 'http://h/b1.fits' access_url, 'image/fits' access_format, 200.0 ra, 45.0 dec,
                   200.0 s_ra, 45.0 s_dec, 2.9 s_fov, ? s_region""", [_region(200.0, 45.0, 1.0)])
    # And a catalog, which is no part of it.
    con.execute("CREATE TABLE stars AS SELECT 'x' name, 10.0 ra, 10.0 dec")
    for t in ('alpha', 'beta', 'stars'):
        con.execute(f"COPY {t} TO '{tmp}/{t}.parquet' (FORMAT parquet)")
    con.close()

    db = tmp / 'catalog.duckdb'

    def build(*tables):
        return subprocess.run([sys.executable, str(REPO / 'tools' / 'make_duckdb_catalog.py'), '--db', str(db)]
                              + [a for t in tables for a in ('--table', f'{t}={tmp}/{t}.parquet')],
                              check=True, capture_output=True, text=True)
    return tmp, db, build


def test_the_image_tables_are_one_view_in_the_standards_columns(catalog):
    import duckdb
    tmp, db, build = catalog
    done = build('alpha', 'beta', 'stars')
    assert 'ivoa.obscore: alpha, beta' in done.stdout
    assert sia.served({'db': str(db)}) == ['alpha', 'beta']

    con = duckdb.connect(str(db), read_only=True)
    cols = con.execute('DESCRIBE ivoa.obscore').fetchall()
    assert [c[0] for c in cols][:30] == sia.columns()
    assert [c[0] for c in cols][30:] == ['ra', 'dec', 'aiab_x', 'aiab_y', 'aiab_z', 'aiab_table']        # (and hdu, where the tables have it)
    assert con.execute("SELECT aiab_table, count(*) FROM ivoa.obscore GROUP BY 1 ORDER BY 1").fetchall() == [('alpha', 3), ('beta', 1)]
    types = {c[0]: c[1] for c in cols}
    assert types['calib_level'] == 'INTEGER' and types['em_res_power'] == 'DOUBLE' and types['access_estsize'] == 'BIGINT'

    assert con.execute('SELECT count(*), count(em_min), count(t_min) FROM ivoa.obscore').fetchone() == (4, 3, 0)
    assert con.execute("SELECT obs_collection, calib_level FROM ivoa.obscore WHERE obs_id = 'b1'").fetchone() == ('BETA', 3)

    said = con.execute("SELECT schema_name, table_type, utype, description FROM tap_schema.tables WHERE table_name = 'ivoa.obscore'").fetchone()
    assert said[:3] == ('ivoa', 'view', 'obscore:ObsDataset') and 'From:  alpha (3 images, ' in said[3] and said[3].endswith('beta (1 image, most near RA 200.00, Dec 45.00).')
    assert con.execute("SELECT count(*) FROM tap_schema.schemas WHERE schema_name = 'ivoa'").fetchone()[0] == 1
    described = con.execute("""SELECT column_name, datatype, unit, ucd, utype, std, principal FROM tap_schema.columns
                               WHERE table_name = 'ivoa.obscore' ORDER BY column_index""").fetchall()
    assert [d[0] for d in described] == [c[0] for c in cols]
    by = {d[0]: d[1:] for d in described}
    assert by['s_ra'] == ('double', 'deg', 'pos.eq.ra', 'obscore:Char.SpatialAxis.Coverage.Location.Coord.Position2D.Value2.C1', 1, 1)
    assert by['access_estsize'][:2] == ('long', 'kbyte') and by['calib_level'][0] == 'int'
    assert by['dataproduct_type'][2] == 'meta.code.class'               # as the standard's erratum has it;  TOPCAT's validator checks
    assert by['aiab_x'][4:] == (0, 0) and by['ra'][4:] == (0, 0)
    assert all(d[4] and d[4].startswith('obscore:') for d in described[:30])
    con.close()


def test_a_service_with_no_image_table_has_no_obscore(catalog):
    import duckdb
    tmp, db, build = catalog
    done = build('stars')
    assert 'ivoa.obscore' not in done.stdout and sia.served({'db': str(db)}) == []
    con = duckdb.connect(str(db), read_only=True)
    assert con.execute("SELECT count(*) FROM tap_schema.tables WHERE schema_name = 'ivoa'").fetchone()[0] == 0
    assert con.execute("SELECT count(*) FROM duckdb_views() WHERE schema_name = 'ivoa'").fetchone()[0] == 0
    con.close()


@pytest.fixture(scope='module')
def service(catalog):
    tmp, db, build = catalog
    build('alpha', 'beta', 'stars')
    port = _free_port()
    (tmp / 'work' / 'TAP').mkdir(parents=True, exist_ok=True)
    conf = tmp / 'TAP.conf'
    conf.write_text(f"""
[WEB]
    TAP_WORKDIR={tmp}/work
    TAP_WORKURL=/workspace
    HTTP_URL=http://127.0.0.1
    HTTP_PORT={port}
    CGI_PGM=TAP
[DBMS]
    DBMS=duckdb
    DB={db}
    ALLOWED_DIRECTORIES={tmp}/
[SPTIND]
    MODE=HPX
    LEVEL=14
    XCOL=aiab_x
    YCOL=aiab_y
    ZCOL=aiab_z
    COLNAME=hpx14
    ENCODING=BASE10
""")
    env = os.environ.copy()
    env['PYTHONPATH'] = os.pathsep.join([str(TESTS_DIR.parent), str(STUBS)] + ([env['PYTHONPATH']] if env.get('PYTHONPATH') else []))
    proc = subprocess.Popen([sys.executable, '-m', 'TAP.forkserver', '--conf', str(conf), '--port', str(port)], env=env, cwd=str(tmp))
    base = f'http://127.0.0.1:{port}'
    for _ in range(100):
        try:
            requests.get(base + '/nothing', timeout=1)
            break
        except requests.ConnectionError:
            assert proc.poll() is None, 'fork server exited during start-up'
            time.sleep(0.1)
    yield base
    proc.terminate()
    proc.wait(timeout=10)


def _ids(response):
    from astropy.io.votable import parse_single_table
    assert response.status_code == 200, response.text[:500]
    table = parse_single_table(io.BytesIO(response.content)).to_table()
    return sorted(str(v) for v in table['obs_id']), table


def test_images_are_found_by_footprint_through_the_image_endpoint(service):
    # A position inside a1 and a2, whose centers are 0.45 degrees from it, and inside nothing else.
    ids, table = _ids(requests.get(service + '/sia/query', params={'POS': 'CIRCLE 10.45 10.0 0.001'}, timeout=30))
    assert ids == ['a1', 'a2']
    assert list(table.colnames) == sia.columns()
    assert table['s_ra'].unit == 'deg'

    # The wide image, 4 degrees from its center;  and the other collection.
    assert _ids(requests.get(service + '/sia/query', params={'POS': 'CIRCLE 43.5 -27.0 0.01'}, timeout=30))[0] == ['a3']
    assert _ids(requests.get(service + '/sia/query', params={'POS': 'CIRCLE 200.5 45.5 0.01'}, timeout=30))[0] == ['b1']
    # ... and at the bare address, where a portal given "<service>/sia" asks
    assert _ids(requests.get(service + '/sia/', params={'POS': 'CIRCLE 200.5 45.5 0.01'}, timeout=30))[0] == ['b1']


def test_a_range_and_a_polygon_find_images_through_the_image_endpoint(service):
    def ids(pos):
        return _ids(requests.get(service + '/sia/query', params={'POS': pos}, timeout=30))[0]
    # A sliver between the centers of a1 and a2, inside both and holding no corner of either.
    assert ids('RANGE 10.44 10.46 9.9 10.1') == ['a1', 'a2']
    assert ids('POLYGON 10.44 9.9 10.46 9.9 10.46 10.1 10.44 10.1') == ['a1', 'a2']
    # A strip across the wide image that holds none of its corners, nor it any of the strip's.
    assert ids('RANGE 30 50 -30.1 -29.9') == ['a3']
    assert ids('POLYGON 40.1 -40 40.1 -20 39.9 -20 39.9 -40') == ['a3']             # clockwise, as some write it
    assert ids('RANGE 0 360 44.9 45.1') == ['b1'] and ids('RANGE 0 360 60 90') == []
    assert ids('RANGE 100 300 -90 90') == ['b1']


def test_the_other_parameters_narrow_it_and_a_form_is_read(service):
    every = _ids(requests.get(service + '/sia/query', timeout=30))[0]
    assert every == ['a1', 'a2', 'a3', 'b1']
    assert _ids(requests.get(service + '/sia/query', params={'BAND': '2.5e-6 5e-6'}, timeout=30))[0] == ['a2']
    assert _ids(requests.get(service + '/sia/query', params={'COLLECTION': 'ALPHA', 'INSTRUMENT': 'WIDE'}, timeout=30))[0] == ['a3']
    assert _ids(requests.get(service + '/sia/query', params={'CALIB': ['3', '4']}, timeout=30))[0] == ['b1']
    assert _ids(requests.post(service + '/sia/query', data={'POS': 'CIRCLE 10.45 10.0 0.001', 'BAND': '1e-6'}, timeout=30))[0] == ['a1']
    assert len(_ids(requests.get(service + '/sia/query', params={'MAXREC': '2'}, timeout=30))[0]) == 2


def test_a_request_it_cannot_answer_is_an_error_document(service):
    r = requests.get(service + '/sia/query', params={'POS': 'POLYGON 0 0 2 0 1 0.5 2 2 0 2'}, timeout=30)
    assert r.status_code == 400 and 'QUERY_STATUS' in r.text and 'value="ERROR"' in r.text
    assert 'convex' in r.text and 'votable' in r.headers['Content-Type']
    assert requests.get(service + '/sia/nothing', timeout=30).status_code == 404
    assert requests.delete(service + '/sia/query', timeout=30).status_code == 404


def test_capabilities_name_the_data_model_and_the_image_endpoint(service):
    for where in ('/TAP/capabilities', '/sia/capabilities'):
        text = requests.get(service + where, timeout=30).text
        assert 'ivo://ivoa.net/std/ObsCore#core-1.1' in text
        assert 'standardID="ivo://ivoa.net/std/SIA#query-2.0"' in text and '/sia/query</accessURL>' in text
        assert text.index('<dataModel') < text.index('<language>')
    assert 'available>true' in requests.get(service + '/sia/availability', timeout=30).text


def test_obscore_answers_tap_queries_by_its_qualified_name(service):
    def ask(adql):
        r = requests.get(service + '/TAP/sync', params={'QUERY': adql, 'FORMAT': 'csv'}, timeout=30)
        assert r.status_code == 200, r.text[:500]
        return r.text.strip().splitlines()
    assert ask('SELECT count(*) FROM ivoa.obscore')[1] == '4'
    assert ask("SELECT obs_id FROM ivoa.obscore WHERE CONTAINS(POINT('ICRS', 43.5, -27.0), s_region) = 1")[1].strip('"') == 'a3'
    assert ask("SELECT obs_id FROM ivoa.obscore o WHERE o.obs_collection = 'BETA'")[1].strip('"') == 'b1'
    listed = ask("SELECT table_name FROM TAP_SCHEMA.tables WHERE schema_name = 'ivoa'")
    assert listed[1].strip('"') == 'ivoa.obscore'
    tables = requests.get(service + '/TAP/tables', timeout=30).text
    assert '<name>ivoa</name>' in tables and 'ivoa.obscore' in tables


def test_pyvo_finds_the_endpoint_and_searches(service):
    pyvo = pytest.importorskip('pyvo')
    found = pyvo.dal.SIA2Service(service + '/sia').search(pos=(10.45, 10.0, 0.001))
    assert sorted(r.obs_id for r in found) == ['a1', 'a2']
    assert found[0].access_url.startswith('http://h/a')


def test_what_the_security_review_sent_is_refused_with_a_reason():
    for pairs in ([('POS', 'CIRCLE 1 2 3'), ('MAXREC', '²')], [('POS', 'POLYGON inf 1 2 2 3 3')],
                  [('POS', 'CIRCLE 1 2 3')] * (sia.MOST_POS + 1)):
        with pytest.raises(sia.SiaError):
            sia.request(pairs)


def test_asked_for_no_rows_the_service_says_what_may_be_asked(service):
    votable = pytest.importorskip('astropy.io.votable')
    r = requests.get(service + '/sia/query', params={'MAXREC': '0'}, timeout=30)
    assert r.status_code == 200 and 'utype="adhoc:this"' in r.text and '<GROUP name="inputParams">' in r.text
    assert '<PARAM name="POS"' in r.text and '<PARAM name="BAND" datatype="double" arraysize="2" xtype="interval" unit="m"' in r.text
    part = r.text[r.text.index('<PARAM name="COLLECTION"'):r.text.index('<PARAM name="FACILITY"')]
    assert r.text.index('utype="adhoc:this"') < r.text.index('utype="adhoc:service"')     # first:  a portal takes the first it finds
    assert part.count('<OPTION') >= 2                                 # the collections served, to choose from
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        votable.parse(io.BytesIO(r.content))                           # and the document still reads
    # An answer with rows carries none of it.
    assert 'adhoc:this' not in requests.get(service + '/sia/query', params={'POS': 'CIRCLE 200.5 45.5 0.01'}, timeout=30).text
