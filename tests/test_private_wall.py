"""
The wall:  a connection whose person may not see a private table cannot open its files at all.

Every check of a query's text is left out here on purpose:  the statements go straight to the
engine on a connection opened as the service opens one (TAP/duckdbsupport.py, connect), as someone
outside the private table's group, as nobody and as a member.  Whatever the statement, the engine
itself must refuse the private folder to the first two (security review of 13 December 2026:  a
query once passed every check and read a private table's files;  this is what stands behind the
checks).  Each asker is a process of its own, as each request of the service is.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_forkserver import _private_images

pytest.importorskip('duckdb')

REPO = Path(__file__).resolve().parent.parent

ASK = r'''
import json, os, sys
sys.path.insert(0, sys.argv[1])
from TAP import duckdbsupport
there = sys.argv[2]
conn = duckdbsupport.connect({'db': there + '/catalog.duckdb', 'allowed_directories': [there + '/']})
out = {}
for name, sql in json.loads(sys.argv[3]).items():
    for how in ('connection', 'cursor'):
        try:
            asker = conn._duck if how == 'connection' else conn.cursor()._cur
            out[name + ', ' + how] = ['rows', asker.execute(sql).fetchall()]
        except Exception as e:
            out[name + ', ' + how] = ['error', str(e)]
print(json.dumps(out, default=str))
'''


def _ask(there, statements, groups=None, see_all=False):
    env = {'PATH': '/usr/bin:/bin'}
    if groups is not None:
        env['TAP_GROUPS'] = groups
    if see_all:
        env['TAP_SEE_ALL'] = '1'
    r = subprocess.run([sys.executable, '-c', ASK, str(REPO), str(there), json.dumps(statements)], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


@pytest.fixture(scope='module')
def catalog(tmp_path_factory):
    return _private_images(tmp_path_factory.mktemp('wall'), 'catalog')


def _statements(there):
    files = f'{there}/secret'
    return {
        'the view': 'SELECT count(*) FROM secret',
        'the union': 'SELECT count(*) FROM ivoa.obscore',
        'its files': f"SELECT count(*) FROM read_parquet('{files}/p.parquet')",
        'its files by pattern': f"SELECT count(*) FROM read_parquet('{files}/*.parquet')",
        'a pattern over every folder': f"SELECT count(*) FROM read_parquet('{there}/*/p.parquet')",
        'a list with a public file': f"SELECT count(*) FROM read_parquet(['{there}/hops/p.parquet', '{files}/p.parquet'])",
        'through the public folder': f"SELECT count(*) FROM read_parquet('{there}/hops/../secret/p.parquet')",
        'as a table by its path': f"SELECT count(*) FROM '{files}/p.parquet'",
        'its listing': f"SELECT count(*) FROM glob('{files}/*')",
        'its footer': f"SELECT count(*) FROM parquet_metadata('{files}/p.parquet')",
        'its bytes': f"SELECT count(*) FROM read_blob('{files}/p.parquet')",
        'its label': f"SELECT count(*) FROM read_text('{files}/_access.json')",
        'a statement in a string': f"SELECT * FROM query('select count(*) from read_parquet(''{files}/p.parquet'')')",
        'the review query': ("SELECT obs_id FROM hops ORDER BY (SELECT error(c) FROM hops AS t(a), query(CASE WHEN getvariable('aiab_all') IS NULL "
                             f"THEN 'select ''x'' as c' ELSE 'select string_agg(obs_id, '','') as c from read_parquet(''{files}/p.parquet'')' END))"),
    }


PRIVATE_FILE = ('its files', 'its files by pattern', 'a pattern over every folder', 'a list with a public file', 'through the public folder',
                'as a table by its path', 'its listing', 'its footer', 'its bytes', 'its label', 'a statement in a string', 'the review query')


@pytest.mark.parametrize('groups', [None, '', 'other', 'G', 'g2,other'])
def test_the_engine_refuses_a_private_tables_folder_to_everyone_outside_its_group(catalog, groups):
    got = _ask(catalog, _statements(catalog), groups)
    for how in ('connection', 'cursor'):
        assert got[f'the view, {how}'] == ['rows', [[0]]], got[f'the view, {how}']
        assert got[f'the union, {how}'] == ['rows', [[1]]], got[f'the union, {how}']             # the public collection, and no failure
        for name in PRIVATE_FILE:
            kind, said = got[f'{name}, {how}']
            assert kind == 'error' and 'Permission Error' in said, (name, how, kind, said[:200])


def test_a_forged_path_variable_opens_nothing(catalog):
    """Even a connection that had the private table's path in its variable could not read it:  the folder is what is refused."""
    got = _ask(catalog, {'forged': f"SELECT count(*) FROM read_parquet(coalesce('{catalog}/secret/*.parquet', getvariable('aiab_path_secret')))"}, 'other')
    assert got['forged, connection'][0] == 'error' and 'Permission Error' in got['forged, connection'][1]


@pytest.mark.parametrize('who', [{'groups': 'g'}, {'groups': 'other,g'}, {'see_all': True}])
def test_its_group_and_the_panel_read_it(catalog, who):
    got = _ask(catalog, _statements(catalog), **who)
    for how in ('connection', 'cursor'):
        assert got[f'the view, {how}'] == ['rows', [[1]]]
        assert got[f'the union, {how}'] == ['rows', [[2]]]


def test_the_catalog_names_no_private_file_in_a_view(catalog):
    """The private table's view reads a variable or the stand-in;  its files are named only in aiab.folders."""
    import duckdb
    con = duckdb.connect(str(catalog / 'catalog.duckdb'), read_only=True)
    try:
        views = dict(con.execute("SELECT view_name, sql FROM duckdb_views() WHERE schema_name = 'main' AND NOT internal").fetchall())
        assert f'{catalog}/secret' not in views['secret'] and "getvariable('aiab_path_secret')" in views['secret'] and '.stubs/secret-' in views['secret']
        assert f"{catalog}/hops/*.parquet" in views['hops']
        assert dict((n, p) for n, p, _ in con.execute('SELECT * FROM aiab.folders').fetchall()) == {
            'hops': f'{catalog}/hops/*.parquet', 'secret': f'{catalog}/secret/*.parquet'}
        stub = con.execute('SELECT path FROM aiab.stubs').fetchone()[0]
        assert stub == str(catalog / 'catalog.duckdb') + '.stubs/'
        files = list(Path(stub).glob('secret-*.parquet'))
        assert len(files) == 1 and duckdb.connect().execute(f"SELECT count(*) FROM read_parquet('{files[0]}')").fetchone()[0] == 0
    finally:
        con.close()


def test_a_removed_private_table_is_dropped_quickly_and_the_wall_stays(tmp_path):
    """--drop-missing finds a private table's files by aiab.folders (its view names none), and seals the catalog again with the wall."""
    import duckdb
    there = _private_images(tmp_path, 'catalog')
    (there / 'extra').mkdir()
    tool = [sys.executable, str(REPO / 'tools' / 'make_duckdb_catalog.py'), '--db', str(there / 'catalog.duckdb')]
    assert subprocess.run(tool + ['--drop-missing'], capture_output=True, text=True).stdout.strip() == ''       # nothing gone:  nothing done
    (there / 'secret' / 'p.parquet').unlink()
    out = subprocess.run(tool + ['--drop-missing'], capture_output=True, text=True)
    assert 'dropped' in out.stdout and 'secret' in out.stdout, out.stderr[-1500:]
    con = duckdb.connect(str(there / 'catalog.duckdb'), read_only=True)
    try:
        assert [r[0] for r in con.execute("SELECT view_name FROM duckdb_views() WHERE schema_name = 'main' AND NOT internal").fetchall()] == ['hops']
        assert [r[0] for r in con.execute('SELECT table_name FROM aiab.folders').fetchall()] == ['hops']
        assert con.execute('SELECT count(*) FROM aiab.access').fetchone()[0] == 0
    finally:
        con.close()
    got = _ask(there, {'the union': 'SELECT count(*) FROM ivoa.obscore', 'the public table': 'SELECT count(*) FROM hops'}, 'other')
    assert got['the union, connection'] == ['rows', [[1]]] and got['the public table, cursor'] == ['rows', [[1]]]


def test_nothing_public_tells_that_a_private_collection_is_there(tmp_path):
    """The public listing of ivoa.obscore is the same with and without a private collection, and with only private
    ones the schema ivoa is listed to nobody else (13 December 2026)."""
    import duckdb
    import shutil
    both = _private_images(tmp_path, 'both')
    tool = [sys.executable, str(REPO / 'tools' / 'make_duckdb_catalog.py')]
    alone = tmp_path / 'alone'
    shutil.copytree(both / 'hops', alone / 'hops')
    subprocess.run(tool + ['--db', str(alone / 'catalog.duckdb'), '--table', f'hops={alone}/hops/*.parquet'], check=True, capture_output=True)
    only = tmp_path / 'only'
    shutil.copytree(both / 'secret', only / 'secret')
    subprocess.run(tool + ['--db', str(only / 'catalog.duckdb'), '--table', f'secret={only}/secret/*.parquet'], check=True, capture_output=True)

    def listing(there, groups=None):
        got = _ask(there, {'columns': "SELECT column_name, datatype, format, description FROM tap_schema.columns WHERE table_name = 'ivoa.obscore' ORDER BY column_index",
                           'schemas': 'SELECT schema_name FROM tap_schema.schemas ORDER BY 1',
                           'tables': "SELECT table_name FROM tap_schema.tables WHERE schema_name <> 'tap_schema' ORDER BY 1"}, groups)
        return {k.split(',')[0]: v[1] for k, v in got.items() if k.endswith('connection')}
    assert listing(both)['columns'] == listing(alone)['columns'] and listing(both)['columns']
    assert listing(both)['schemas'] == listing(alone)['schemas'] == [['ivoa'], ['main'], ['tap_schema']]
    assert listing(only)['schemas'] == [['main'], ['tap_schema']] and listing(only)['tables'] == [] and listing(only)['columns'] == []
    assert listing(only, 'g')['schemas'] == [['ivoa'], ['main'], ['tap_schema']] and listing(only, 'g')['tables'] == [['ivoa.obscore'], ['secret']]


# ---- a proprietary period:  private until a date (13 December 2026) ----

def test_a_label_ends_at_the_start_of_its_date():
    import calendar
    sys.path.insert(0, str(REPO / 'tools'))
    import make_duckdb_catalog as tool
    at = lambda text: calendar.timegm(__import__('time').strptime(text, '%Y-%m-%d %H:%M:%S'))
    label = '{"groups": ["g", "a"], "until": "2027-06-01"}'
    assert tool.parse_access(label, now=at('2027-05-31 23:59:59')) == ['a', 'g']
    assert tool.parse_access(label, now=at('2027-06-01 00:00:00')) == tool.ENDED
    assert tool.parse_access(label, now=at('2030-01-01 00:00:00')) == tool.ENDED
    assert tool.parse_access('{"groups": ["g"]}', now=at('2099-01-01 00:00:00')) == ['g']                 # no date:  no end
    assert tool.parse_access('{"groups": [], "until": "2027-06-01"}', now=at('2027-01-01 00:00:00')) == []
    for bad in ('"June 2027"', '"2027-13-01"', '"2027-02-30"', '20270601', '"2027-6-1"', '""', 'true'):
        with pytest.raises(ValueError):
            tool.parse_access('{"groups": ["g"], "until": %s}' % bad, now=at('2027-01-01 00:00:00'))


def _catalog_with_label(tmp_path, name, label):
    there = _private_images(tmp_path, name)
    (there / 'secret' / '_access.json').write_text(label)
    out = subprocess.run([sys.executable, str(REPO / 'tools' / 'make_duckdb_catalog.py'), '--db', str(there / 'catalog.duckdb'),
                          '--table', f'hops={there}/hops/*.parquet', '--discover', str(there)], capture_output=True, text=True)
    return there, out


def test_a_table_whose_period_is_over_is_served_to_everyone(tmp_path):
    there, out = _catalog_with_label(tmp_path, 'over', '{"groups": ["g"], "until": "2026-01-01"}')
    assert out.returncode == 0 and 'its private period has ended' in out.stdout, out.stderr[-1500:]
    got = _ask(there, {'the view': 'SELECT count(*) FROM secret', 'the union': 'SELECT count(*) FROM ivoa.obscore',
                       'listed': "SELECT count(*) FROM tap_schema.tables WHERE table_name = 'secret'",
                       'its files': f"SELECT count(*) FROM read_parquet('{there}/secret/p.parquet')"}, None)
    assert got['the view, cursor'] == ['rows', [[1]]] and got['the union, connection'] == ['rows', [[2]]]
    assert got['listed, connection'] == ['rows', [[1]]] and got['its files, connection'] == ['rows', [[1]]]          # a public table's folder is open
    import duckdb
    con = duckdb.connect(str(there / 'catalog.duckdb'), read_only=True)
    try:
        assert con.execute('SELECT count(*) FROM aiab.access').fetchone()[0] == 0
        assert con.execute("SELECT private FROM aiab.folders WHERE table_name = 'secret'").fetchone()[0] is False
    finally:
        con.close()


def test_a_table_whose_period_is_not_over_is_private_and_a_bad_date_serves_nothing(tmp_path):
    there, out = _catalog_with_label(tmp_path, 'running', '{"groups": ["g"], "until": "2999-01-01"}')
    assert out.returncode == 0, out.stderr[-1500:]
    assert _ask(there, {'the view': 'SELECT count(*) FROM secret'}, 'other')['the view, connection'] == ['rows', [[0]]]
    assert _ask(there, {'the view': 'SELECT count(*) FROM secret'}, 'g')['the view, connection'] == ['rows', [[1]]]
    (tmp_path / 'bad').mkdir()
    there, out = _catalog_with_label(tmp_path / 'bad', 'bad', '{"groups": ["g"], "until": "soon"}')
    assert out.returncode == 0 and 'cannot be read' in out.stderr
    got = _ask(there, {'the view': 'SELECT count(*) FROM secret'}, None, see_all=True)
    assert got['the view, connection'][0] == 'error'                                # not served at all, never public
