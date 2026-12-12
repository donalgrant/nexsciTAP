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
    monkeypatch.setattr(panel.boto3, 'client', lambda name: type('S3', (), {'copy': lambda self, src, bkt, key: copied.append(key)})(),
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


def test_the_canary_asks_as_nobody_and_fails_on_a_private_table_it_sees(panel, monkeypatch):
    asked = []

    def tap(query, timeout=50, anonymous=False):
        asked.append(anonymous)
        return [{'table_name': 'open'}, {'table_name': 'leaky'}], 0.1
    monkeypatch.setattr(panel, 'tap', tap)
    assert panel.hidden_check(['hops'])['ok'] is True
    out = panel.hidden_check(['hops', 'leaky'])
    assert out['ok'] is False and 'leaky' in out['error'] and asked == [True, True]
