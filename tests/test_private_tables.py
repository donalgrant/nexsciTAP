"""Private tables (AUTH-DESIGN.md, phase 2):  a label in a table's folder, a view that returns rows only to its groups, listings per connection."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest

from TAP import duckdbsupport
from TAP.tablevalidator import TableValidationError, TableValidator

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / 'tools' / 'make_duckdb_catalog.py'


def _folder(base, name, n, label=None):
    folder = base / name
    folder.mkdir()
    duckdb.connect().execute(f"COPY (SELECT range AS id, (range % 360)::DOUBLE AS ra, ((range % 170) - 85)::DOUBLE AS dec, "
                             f"range::BIGINT AS hpx29 FROM range({n})) TO '{folder}/p.parquet' (FORMAT parquet)")
    if label is not None:
        (folder / '_access.json').write_text(label if isinstance(label, str) else json.dumps(label))


def _build(base, db):
    subprocess.run([sys.executable, str(TOOL), '--db', str(db), '--discover', str(base), '--require-column', 'hpx29',
                    '--no-index-check'], check=True, capture_output=True, cwd=str(ROOT / 'tools'))


@pytest.fixture
def catalog(tmp_path):
    base = tmp_path / 'catalogs'
    base.mkdir()
    _folder(base, 'open_cat', 50)
    _folder(base, 'hops_private', 30, {'groups': ['hops_team']})
    _folder(base, 'nobody_cat', 20, {'groups': []})
    _folder(base, 'broken_label', 10, 'not json')
    db = tmp_path / 'catalog.duckdb'
    _build(base, db)
    return base, db


_open = []


def _as(db, monkeypatch, groups=None, see_all=False):
    # The service opens the catalog once in each request's process;  here, one at a time too.
    while _open:
        try:
            _open.pop().close()
        except Exception:
            pass
    monkeypatch.delenv('TAP_GROUPS', raising=False)
    monkeypatch.delenv('TAP_SEE_ALL', raising=False)
    if groups is not None:
        monkeypatch.setenv('TAP_GROUPS', ','.join(groups))
    if see_all:
        monkeypatch.setenv('TAP_SEE_ALL', '1')
    conn = duckdbsupport.connect({'db': str(db), 'allowed_directories': [str(db.parent / 'catalogs')]})
    _open.append(conn)
    return conn


def _count(conn, table):
    cur = conn.cursor()
    cur.execute(f'SELECT count(*) FROM {table}')
    return cur.fetchone()[0]


def _listed(conn):
    cur = conn.cursor()
    cur.execute("SELECT table_name FROM tap_schema.tables WHERE schema_name = 'main' ORDER BY 1")
    return [r[0] for r in cur.fetchall()]


def _columns_of(conn, table):
    cur = conn.cursor()
    cur.execute('SELECT count(*) FROM tap_schema.columns WHERE table_name = ?', [table])
    return cur.fetchone()[0]


def test_a_private_table_is_nothing_to_those_outside_its_groups(catalog, monkeypatch):
    _, db = catalog
    for groups in (None, [], ['cosmos']):
        conn = _as(db, monkeypatch, groups)
        assert _listed(conn) == ['open_cat'] and _columns_of(conn, 'hops_private') == 0
        assert _count(conn, 'hops_private') == 0 and _count(conn, 'open_cat') == 50
        with pytest.raises(TableValidationError) as e:
            TableValidator(conn, {'tap_schema': 'tap_schema'}).validate(['hops_private'])
        # The same answer as for a table that does not exist.
        with pytest.raises(TableValidationError) as e2:
            TableValidator(conn, {'tap_schema': 'tap_schema'}).validate(['no_such_table'])
        assert str(e.value).replace('hops_private', 'X') == str(e2.value).replace('no_such_table', 'X')
        conn.close()


def test_its_groups_see_it_whole(catalog, monkeypatch):
    _, db = catalog
    conn = _as(db, monkeypatch, ['cosmos', 'hops_team'])
    assert _listed(conn) == ['hops_private', 'open_cat'] and _columns_of(conn, 'hops_private') > 0
    assert _count(conn, 'hops_private') == 30
    TableValidator(conn, {'tap_schema': 'tap_schema'}).validate(['hops_private'])
    conn.close()


def test_the_panel_sees_every_served_table_and_an_empty_label_opens_to_no_one_else(catalog, monkeypatch):
    _, db = catalog
    conn = _as(db, monkeypatch, see_all=True)
    assert _listed(conn) == ['hops_private', 'nobody_cat', 'open_cat'] and _count(conn, 'nobody_cat') == 20
    conn = _as(db, monkeypatch, ['hops_team'])
    assert _count(conn, 'nobody_cat') == 0


def test_a_label_that_cannot_be_read_keeps_the_table_out_entirely(catalog, monkeypatch):
    _, db = catalog
    conn = _as(db, monkeypatch, see_all=True)
    assert 'broken_label' not in _listed(conn)
    with pytest.raises(Exception):
        _count(conn, 'broken_label')


def test_no_query_reaches_the_unfiltered_listings_or_the_labels(catalog, monkeypatch):
    _, db = catalog
    conn = _as(db, monkeypatch, [])
    v = TableValidator(conn, {'tap_schema': 'tap_schema'})
    for name in ('aiab.tables', 'aiab.columns', 'aiab.access', 'tap_schema.tables_all', 'main.hops_private'):
        with pytest.raises(TableValidationError):
            v.validate([name])
    for sql in ("SET VARIABLE aiab_groups = ['hops_team']", "set variable aiab_all = true"):
        with pytest.raises(Exception):
            TableValidator.validate_statement(sql)


def test_a_change_of_label_makes_a_new_catalog(catalog, monkeypatch, tmp_path):
    base, db = catalog
    (base / 'hops_private' / '_access.json').write_text(json.dumps({'groups': ['cosmos']}))
    subprocess.run([sys.executable, str(TOOL), '--db', str(db), '--discover', str(base), '--require-column', 'hpx29',
                    '--no-index-check', '--if-changed'], check=True, capture_output=True, cwd=str(ROOT / 'tools'))
    conn = _as(db, monkeypatch, ['cosmos'])
    assert _count(conn, 'hops_private') == 30
    conn = _as(db, monkeypatch, ['hops_team'])
    assert _count(conn, 'hops_private') == 0


def test_dropping_a_removed_table_keeps_the_others_private(catalog, monkeypatch):
    base, db = catalog
    import shutil
    shutil.rmtree(base / 'open_cat')
    subprocess.run([sys.executable, str(TOOL), '--db', str(db), '--discover', str(base), '--require-column', 'hpx29',
                    '--drop-missing'], check=True, capture_output=True, cwd=str(ROOT / 'tools'))
    conn = _as(db, monkeypatch, [])
    assert _listed(conn) == [] and _count(conn, 'hops_private') == 0
    conn = _as(db, monkeypatch, ['hops_team'])
    assert _listed(conn) == ['hops_private'] and _count(conn, 'hops_private') == 30


def test_the_groups_are_plain_names_whatever_the_environment_says(tmp_path):
    conn = duckdb.connect()
    duckdbsupport.see_groups(conn, {'TAP_GROUPS': "hops_team,x'; DROP TABLE y; --,cosmos", 'TAP_SEE_ALL': 'yes'})
    assert conn.execute("SELECT getvariable('aiab_groups'), getvariable('aiab_all')").fetchone() == (['cosmos', 'hops_team'], False)


def _images(base, name, n, label=None):
    folder = base / name
    folder.mkdir()
    duckdb.connect().execute(
        f"COPY (SELECT range AS id, 10.0 AS ra, 20.0 AS dec, range::BIGINT AS hpx29, '{name}-' || range AS obs_publisher_did, "
        f"'{name}' AS obs_collection, 'o' || range AS obs_id, 'image' AS dataproduct_type, 2 AS calib_level, "
        f"'https://example.edu/' || range || '.fits' AS access_url, 'image/fits' AS access_format, 10.0 AS s_ra, 20.0 AS s_dec, "
        f"0.1 AS s_fov, 'POLYGON ICRS 9.9 19.9 10.1 19.9 10.1 20.1 9.9 20.1' AS s_region FROM range({n})) "
        f"TO '{folder}/p.parquet' (FORMAT parquet)")
    if label is not None:
        (folder / '_access.json').write_text(json.dumps(label))


def test_a_private_image_collection_leaves_obscore_and_its_description(tmp_path, monkeypatch):
    base = tmp_path / 'catalogs'
    base.mkdir()
    _images(base, 'open_images', 4)
    _images(base, 'secret_images', 3, {'groups': ['hops_team']})
    db = tmp_path / 'catalog.duckdb'
    _build(base, db)
    for groups, rows in ((None, 4), (['cosmos'], 4), (['hops_team'], 7)):
        conn = _as(db, monkeypatch, groups)
        cur = conn.cursor()
        cur.execute('SELECT count(*), count(DISTINCT obs_collection) FROM ivoa.obscore')
        assert cur.fetchone()[0] == rows
        cur.execute("SELECT description FROM tap_schema.tables WHERE table_name = 'ivoa.obscore'")
        about = cur.fetchone()[0]
        assert 'open_images' in about and 'secret_images' not in about


def _checked(conn, sql):
    """The tables of a query as TAP/tapquery.py checks them:  the old parser's, then the engine's."""
    from TAP.tablenames import TableNames
    tables = TableNames().extract_tables(sql)
    known = {t.lower() for t in tables}
    tables += [t for t in duckdbsupport.query_tables(conn, sql) if t.lower() not in known]
    TableValidator(conn, {'tap_schema': 'tap_schema'}).validate(tables)
    return tables


def test_a_subquery_after_order_group_or_having_is_checked_too(catalog, monkeypatch):
    # Security review of 12 December 2026, finding B1:  the old parser stops at ORDER BY, GROUP BY
    # and HAVING, and a quoted path is a table to the engine, so this read the private files whole.
    base, db = catalog
    conn = _as(db, monkeypatch, [])
    path = f'"{base}/hops_private/*.parquet"'
    for sql in (f'SELECT id FROM open_cat ORDER BY (SELECT count(*) FROM {path})',
                'SELECT id FROM open_cat ORDER BY (SELECT count(*) FROM aiab.access)',
                f'SELECT id FROM open_cat GROUP BY id HAVING count(*) < (SELECT count(*) FROM {path})',
                'SELECT id FROM open_cat ORDER BY (SELECT count(*) FROM hops_private)',
                'SELECT id FROM open_cat WHERE id IN (SELECT id FROM open_cat ORDER BY (SELECT 1 FROM aiab.columns))',
                'SELECT id FROM open_cat ORDER BY (SELECT count(*) FROM main.hops_private)'):
        with pytest.raises(TableValidationError):
            _checked(conn, sql)
    # Ordinary queries are as before.
    for sql in ('SELECT id FROM open_cat ORDER BY id', 'SELECT o.id FROM open_cat AS o GROUP BY o.id HAVING count(*) > 0',
                'SELECT * FROM tap_schema."tables"',
                'SELECT id FROM open_cat ORDER BY (SELECT max(id) FROM open_cat)'):
        _checked(conn, sql)
    # Its groups may name it anywhere.
    conn = _as(db, monkeypatch, ['hops_team'])
    _checked(conn, 'SELECT id FROM open_cat ORDER BY (SELECT count(*) FROM hops_private)')


def test_the_engine_reads_names_without_touching_a_path(catalog, monkeypatch):
    _, db = catalog
    conn = _as(db, monkeypatch, [])
    assert duckdbsupport.query_tables(conn, 'SELECT * FROM "https://example.invalid/x.parquet" AS "a b"') == \
        ['https://example.invalid/x.parquet']
    assert sorted(duckdbsupport.query_tables(conn, 'SELECT * FROM aiab."access" a JOIN tap_upload__t1 u ON 1=1')) == \
        ['aiab.access', 'tap_upload__t1']


# ---- security review of 12 December 2026, item 5 ---------------------------

def test_obscore_all_private_is_not_listed_or_named_to_others(tmp_path, monkeypatch):
    from TAP import sia
    base = tmp_path / 'catalogs'
    base.mkdir()
    _images(base, 'secret_images', 3, {'groups': ['hops_team']})
    db = tmp_path / 'catalog.duckdb'
    _build(base, db)
    assert sia.served({'db': str(db)}) == ['secret_images']          # the image search, links and cutouts know it
    assert sia.public({'db': str(db)}) == []                          # the capabilities do not name ObsCore
    cur = _as(db, monkeypatch).cursor()
    cur.execute("SELECT count(*) FROM tap_schema.tables WHERE table_name = 'ivoa.obscore'")
    assert cur.fetchone()[0] == 0
    cur.execute("SELECT count(*) FROM tap_schema.columns WHERE table_name = 'ivoa.obscore'")
    assert cur.fetchone()[0] == 0
    cur = _as(db, monkeypatch, ['hops_team']).cursor()
    cur.execute("SELECT count(*) FROM tap_schema.tables WHERE table_name = 'ivoa.obscore'")
    assert cur.fetchone()[0] == 1
    cur.execute('SELECT count(*) FROM ivoa.obscore')
    assert cur.fetchone()[0] == 3


def test_obscore_with_a_public_collection_is_named_and_its_widths_hide_the_private(tmp_path, monkeypatch):
    from TAP import sia
    base = tmp_path / 'catalogs'
    base.mkdir()
    _images(base, 'open_images', 4)
    _images(base, 'secret_images_with_a_much_longer_name_than_the_other', 3, {'groups': ['hops_team']})
    db = tmp_path / 'catalog.duckdb'
    _build(base, db)
    assert sia.public({'db': str(db)}) == ['open_images']
    cur = _as(db, monkeypatch).cursor()
    cur.execute("SELECT format FROM tap_schema.columns WHERE table_name = 'ivoa.obscore' AND column_name = 'obs_collection'")
    wide = int(cur.fetchone()[0].rstrip('s'))
    assert wide & (wide - 1) == 0                                     # a power of two:  not the private one's own width


def test_a_label_on_a_table_named_with_table_is_read(tmp_path, monkeypatch):
    base = tmp_path / 'catalogs'
    base.mkdir()
    _folder(base, 'named_private', 12, {'groups': ['hops_team']})
    db = tmp_path / 'catalog.duckdb'
    subprocess.run([sys.executable, str(TOOL), '--db', str(db), '--table', f'named_private={base}/named_private/*.parquet',
                    '--require-column', 'hpx29', '--no-index-check'], check=True, capture_output=True, cwd=str(ROOT / 'tools'))
    assert _listed(_as(db, monkeypatch)) == []
    assert 'named_private' in _listed(_as(db, monkeypatch, ['hops_team']))


def test_dropping_the_last_public_collection_hides_obscore_from_others(tmp_path, monkeypatch):
    import shutil
    from TAP import sia
    base = tmp_path / 'catalogs'
    base.mkdir()
    _images(base, 'open_images', 4)
    _images(base, 'secret_images', 3, {'groups': ['hops_team']})
    db = tmp_path / 'catalog.duckdb'
    _build(base, db)
    shutil.rmtree(base / 'open_images')
    subprocess.run([sys.executable, str(TOOL), '--db', str(db), '--discover', str(base), '--require-column', 'hpx29',
                    '--drop-missing'], check=True, capture_output=True, cwd=str(ROOT / 'tools'))
    assert sia.served({'db': str(db)}) == ['secret_images'] and sia.public({'db': str(db)}) == []
    cur = _as(db, monkeypatch).cursor()
    cur.execute("SELECT count(*) FROM tap_schema.tables WHERE table_name = 'ivoa.obscore'")
    assert cur.fetchone()[0] == 0
    cur = _as(db, monkeypatch, ['hops_team']).cursor()
    cur.execute('SELECT count(*) FROM ivoa.obscore')
    assert cur.fetchone()[0] == 3
