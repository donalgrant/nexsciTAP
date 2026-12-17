"""The control panel and private tables (deploy/panel/functions/panel.py):  the label in a table's folder, set, kept and checked."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_panel_rewrite import panel  # noqa: E402,F401  (the fixture that loads the function)


class Bucket:
    """A stand-in for the catalog bucket:  keys to bytes."""

    def __init__(self, keys=()):
        self.objects = {k: b'x' for k in keys}

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise type('NoSuchKey', (Exception,), {})('NoSuchKey')
        body = self.objects[Key]
        return {'Body': type('B', (), {'read': lambda self: body})()}

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.objects[Key] = Body

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)

    def get_paginator(self, name):
        bucket = self

        class P:
            def paginate(self, Bucket, Prefix):
                yield {'Contents': [{'Key': k, 'Size': 1} for k in sorted(bucket.objects) if k.startswith(Prefix)]}
        return P()


@pytest.fixture
def bucket(panel, monkeypatch):
    b = Bucket(['catalogs/hops/a.parquet', 'catalogs/open/a.parquet'])
    rec = []
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: b)
    monkeypatch.setattr(panel, 'keys_under', lambda prefix, bucket=None: [{'Key': k} for k in sorted(b.objects) if k.startswith(prefix)])
    monkeypatch.setattr(panel, 'record', lambda who, action, detail: rec.append((action, detail)))
    state = {}          # the panel's own lists:  a change of access takes its folder as a move does

    def change_state(name, change, default=None, tries=12):
        new = change(state.get(name, default))
        if new is not None:
            state[name] = new
        return state.get(name, default)
    monkeypatch.setattr(panel, 'change_state', change_state)
    return panel, b, rec


def test_a_table_is_made_private_and_public_again(bucket):
    panel, b, rec = bucket
    out = panel.set_access('hops', 'hops_team, cosmos', 'me')
    assert out['groups'] == ['cosmos', 'hops_team']
    assert json.loads(b.objects['catalogs/hops/_access.json']) == {'groups': ['cosmos', 'hops_team']}
    assert panel.labels() == {'hops': ['cosmos', 'hops_team']} and panel.read_label('open') is None
    assert rec[-1] == ('access', {'table': 'hops', 'before': 'public', 'after': ['cosmos', 'hops_team']})
    panel.set_access('hops', '', 'me')
    assert 'catalogs/hops/_access.json' not in b.objects and panel.labels() == {}


@pytest.mark.parametrize('folder, groups', [('nosuch', 'a'), ('hops', 'bad name!'), ('hops', ' '.join(f'g{i}' for i in range(30)))])
def test_what_is_not_right_is_refused_and_nothing_written(bucket, folder, groups):
    panel, b, _ = bucket
    with pytest.raises(panel.Refused):
        panel.set_access(folder, groups, 'me')
    assert not any(k.endswith('_access.json') for k in b.objects)


def test_the_label_goes_with_a_folder_that_is_moved(bucket, monkeypatch):
    panel, b, _ = bucket
    panel.write_label('hops', ['hops_team'])
    copied = []
    monkeypatch.setattr(panel.boto3, 'client', lambda name: type('S3', (), {'copy': lambda self, src, bkt, key, **kw: copied.append(key)})(),
                        raising=False)
    names = panel.copy_folder('catalogs/hops/', 'hidden/hops/')
    assert sorted(names) == ['_access.json', 'a.parquet']


def _publish(panel, b, monkeypatch, staged, move_extra=None):
    """Run a publish of hops with these files staged;  returns the move's record."""
    for name in staged:
        b.objects[f'staging/hops/{name}'] = b'x' if name.endswith('.parquet') else json.dumps({'groups': ['from_staging']}).encode()

    def copy_folder(src, dst, src_bucket=None):
        names = []
        for k in [k for k in sorted(b.objects) if k.startswith(src)]:
            name = k[len(src):]
            if '/' not in name and (name.endswith('.parquet') or name == panel.ACCESS_FILE):
                b.objects[dst + name] = b.objects[k]
                names.append(name)
        return names

    def empty_folder(prefix, keep=()):
        for k in [k for k in list(b.objects) if k.startswith(prefix)]:
            if k[len(prefix):] not in keep:
                del b.objects[k]

    for name, fn in (('copy_folder', copy_folder), ('empty_folder', empty_folder), ('staged_report', lambda f: {'ok': True}),
                     ('with_images', lambda f, r: r), ('keep_checks', lambda *a: None), ('save_state', lambda *a: None),
                     ('change_state', lambda *a, **k: None), ('stamp', lambda: '20261212T000000Z')):
        monkeypatch.setattr(panel, name, fn)
    rec = []
    monkeypatch.setattr(panel, 'record', lambda who, action, detail: rec.append(detail))
    panel.do_move(dict({'id': '1', 'action': 'publish', 'folder': 'hops', 'who': 'me'}, **(move_extra or {})))
    return rec[-1]


def test_a_publish_keeps_who_may_see_the_table(bucket, monkeypatch):
    panel, b, _ = bucket
    panel.write_label('hops', ['hops_team'])
    _publish(panel, b, monkeypatch, ['b.parquet'])
    assert panel.read_label('hops') == ['hops_team'] and 'catalogs/hops/b.parquet' in b.objects
    assert 'catalogs/hops/a.parquet' not in b.objects
    # The replaced version keeps its label too.
    assert json.loads(b.objects['versions/hops/20261212T000000Z/_access.json']) == {'groups': ['hops_team']}


def test_a_publish_may_say_otherwise(bucket, monkeypatch):
    panel, b, _ = bucket
    panel.write_label('hops', ['hops_team'])
    detail = _publish(panel, b, monkeypatch, ['b.parquet'], {'access': None})
    assert panel.read_label('hops') is None and detail['access'] == 'public'


def test_a_new_table_may_be_published_private(bucket, monkeypatch):
    panel, b, _ = bucket
    del b.objects['catalogs/hops/a.parquet']
    _publish(panel, b, monkeypatch, ['b.parquet'], {'access': ['cosmos']})
    assert panel.read_label('hops') == ['cosmos']


def _service(panel, monkeypatch, open_ways=()):
    """A stand-in service with a private image table "hops" and a private catalog "cat":  shut to nobody, but for open_ways."""
    asked = []

    def tap(query, timeout=50, anonymous=False):
        asked.append(('tap', anonymous, query))
        if 'TAP_SCHEMA.tables' in query:
            return [{'table_name': 'open'}] + ([{'table_name': 'hops'}] if 'listing' in open_ways else []), 0.1
        if anonymous and 'ivoa.obscore' in query:
            return [{'n': '1' if 'obscore' in open_ways else '0'}], 0.1
        if 'TAP_SCHEMA.columns' in query:           # what tells an image collection from a catalog
            return [{'column_name': c} for c in (('obs_publisher_did', 'access_url') if "'hops'" in query else ('ra', 'dec'))], 0.1
        if 'FROM hops' in query:
            return [{'obs_publisher_did': 'ivo://aiab/H?a.fits#0', 'access_url': panel.SERVICE_URL + '/data/hops/t/a.fits', 's_ra': '1', 's_dec': '2'}], 0.1
        raise panel.ServiceError('The service returned an error document instead of a table.')      # cat has no such columns

    def service_get(path, params, n=65536, timeout=40, anonymous=False):
        asked.append(('get', anonymous, path))
        if path == '/TAP/sync':
            return (200, b'x\n1\n') if 'query' in open_ways else (403, b"<VOTABLE>Table 'hops' is not available for querying.</VOTABLE>")
        if path == '/TAP/search-all':
            return 200, b'{"tables":[{"table":"open","n":0}' + (b',{"table":"hops","n":0}' if 'everywhere' in open_ways else b'') + b']}'
        if path == '/TAP/coverage/mocs.csv':
            return 200, b'coverage,moc_url\n5,open.fits\n' + (b'5,hops.fits\n' if 'maps' in open_ways else b'')
        key = {'/datalink/links': 'links', '/soda/sync': 'cutout', '/preview/image': 'preview', '/sia/query': 'search'}.get(path, 'file')
        if key in open_ways:
            return 200, b'<TR><TD>#cutout /preview/image</TD></TR>'
        return (200, b'NotFoundFault') if key == 'links' else (200, b'<TABLE/>') if key == 'search' else (404, b'')
    monkeypatch.setattr(panel, 'tap', tap)
    monkeypatch.setattr(panel, 'service_get', service_get)
    monkeypatch.setattr(panel, 'table_folders', lambda folders: {f: f for f in folders})
    return asked


def test_the_canary_tries_every_way_into_a_private_table_as_nobody(panel, monkeypatch):
    asked = _service(panel, monkeypatch)
    out = panel.hidden_check(['hops', 'cat'])
    assert out['ok'] is True and out['got'] == 0 and out['tried'] == 12         # cat:  a query, the search of everything and the maps;  hops:  those and six more
    # Everything but the panel's own look for an image to ask for goes as nobody.
    assert all(anonymous for kind, anonymous, what in asked if kind == 'get')
    assert {what for kind, anonymous, what in asked if kind == 'get'} == {'/TAP/sync', '/TAP/search-all', '/TAP/coverage/mocs.csv', '/datalink/links', '/soda/sync', '/preview/image', '/sia/query', '/data/hops/t/a.fits'}
    for way, word in (('listing', 'listed'), ('query', 'a query on it'), ('everywhere', 'the search of every catalog'), ('maps', 'the maps of coverage'), ('links', 'its links'), ('cutout', 'a cutout'), ('preview', 'a preview'),
                      ('search', 'the image search'), ('obscore', 'ivoa.obscore'), ('file', 'its file')):
        _service(panel, monkeypatch, open_ways=(way,))
        out = panel.hidden_check(['hops', 'cat'])
        assert out['ok'] is False and word in out['error'], (way, out)


def test_the_canary_fails_when_a_private_table_cannot_be_tried(panel, monkeypatch):
    monkeypatch.setattr(panel, 'tap', lambda query, timeout=50, anonymous=False: ([{'table_name': 'open'}], 0.1))
    monkeypatch.setattr(panel, 'service_get', lambda path, params, n=65536, timeout=40, anonymous=False: (503, b'busy'))
    monkeypatch.setattr(panel, 'table_folders', lambda folders: {f: f for f in folders})
    out = panel.hidden_check(['hops'])
    assert out['ok'] is False and 'could not be tried' in out['error']


# ---- a proprietary period:  private until a date (13 December 2026) ----

def test_a_label_with_a_date_holds_until_that_day_and_is_public_from_it(bucket, monkeypatch):
    panel, b, _ = bucket
    b.objects['catalogs/hops/a.parquet'] = b'x'
    monkeypatch.setattr(panel, 'today', lambda: '2026-12-13')
    out = panel.set_access('hops', 'hops_team', 'me', '2027-06-01')
    assert out['groups'] == ['hops_team'] and out['until'] == '2027-06-01'
    assert json.loads(b.objects['catalogs/hops/_access.json']) == {'groups': ['hops_team'], 'until': '2027-06-01'}
    assert panel.read_label('hops') == ['hops_team'] and panel.labels() == {'hops': ['hops_team']}
    assert panel.labels(full=True) == {'hops': {'groups': ['hops_team'], 'until': '2027-06-01', 'ended': False}}
    assert panel._label_dates() == {'accessUntil': {'hops': '2027-06-01'}, 'accessEnded': {}}
    # The day before, still private;  on the day, public:  no label in force, so the canary's check of hidden tables leaves it out.
    monkeypatch.setattr(panel, 'today', lambda: '2027-05-31')
    assert panel.read_label('hops') == ['hops_team']
    monkeypatch.setattr(panel, 'today', lambda: '2027-06-01')
    assert panel.read_label('hops') is None and panel.labels() == {}
    assert panel._label_dates() == {'accessUntil': {}, 'accessEnded': {'hops': '2027-06-01'}}


@pytest.mark.parametrize('date', ['2026-12-13', '2026-12-12', '2027-13-01', '2027-02-30', 'June 2027', '20270601', '2037-01-01'])
def test_a_date_that_is_not_one_to_come_is_refused(bucket, monkeypatch, date):
    panel, b, _ = bucket
    b.objects['catalogs/hops/a.parquet'] = b'x'
    monkeypatch.setattr(panel, 'today', lambda: '2026-12-13')
    with pytest.raises(panel.Refused):
        panel.set_access('hops', 'hops_team', 'me', date)
    assert 'catalogs/hops/_access.json' not in b.objects


def test_a_date_needs_groups_and_no_date_is_no_end(bucket, monkeypatch):
    panel, b, _ = bucket
    b.objects['catalogs/hops/a.parquet'] = b'x'
    monkeypatch.setattr(panel, 'today', lambda: '2026-12-13')
    with pytest.raises(panel.Refused, match='needs groups'):
        panel.set_access('hops', '', 'me', '2027-06-01')
    panel.set_access('hops', 'hops_team', 'me', '2027-06-01')
    panel.set_access('hops', 'hops_team', 'me', '')                       # the date taken away:  private with no end
    assert json.loads(b.objects['catalogs/hops/_access.json']) == {'groups': ['hops_team']}


def test_a_publish_keeps_the_date_and_a_new_table_may_be_given_one(bucket, monkeypatch):
    panel, b, _ = bucket
    monkeypatch.setattr(panel, 'today', lambda: '2026-12-13')
    panel.write_label('hops', ['hops_team'], '2027-06-01')
    _publish(panel, b, monkeypatch, ['b.parquet'])
    assert json.loads(b.objects['catalogs/hops/_access.json']) == {'groups': ['hops_team'], 'until': '2027-06-01'}
    del b.objects['catalogs/hops/_access.json']
    del b.objects['catalogs/hops/b.parquet']
    detail = _publish(panel, b, monkeypatch, ['c.parquet'], {'access': ['cosmos'], 'until': '2028-01-01'})
    assert json.loads(b.objects['catalogs/hops/_access.json']) == {'groups': ['cosmos'], 'until': '2028-01-01'} and detail['until'] == '2028-01-01'
    # A table whose period has ended is public, and a publish over it leaves no label behind.
    monkeypatch.setattr(panel, 'today', lambda: '2028-01-01')
    _publish(panel, b, monkeypatch, ['d.parquet'])
    assert 'catalogs/hops/_access.json' not in b.objects
