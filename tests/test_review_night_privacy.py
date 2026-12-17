"""
The privacy of tables, as GitHub Copilot's second round of reviews found it wanting (donalgrant/nexsciTAP#8,
#19, #20, #21), taken up on the night of 14 December 2026.  Each test failed on the code before its fix.
"""
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_panel_rewrite import panel  # noqa: E402,F401
from test_panel_access import Bucket  # noqa: E402
from test_private_tables import _folder, _as, _count, _listed  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / 'tools' / 'make_duckdb_catalog.py'


# ---- the catalog builder -----------------------------------------------------

def _make(db, *args):
    return subprocess.run([sys.executable, str(TOOL), '--db', str(db), '--require-column', 'hpx29', '--no-index-check', *args],
                          capture_output=True, text=True, cwd=str(ROOT / 'tools'))


def test_a_named_tables_label_is_its_own_folders(tmp_path, monkeypatch):
    """A table named 'alias' over the folder 'secret' took the label of a folder called 'alias', if there was one."""
    base = tmp_path / 'catalogs'
    base.mkdir()
    _folder(base, 'secret', 30, {'groups': ['team']})
    _folder(base, 'alias', 5, {'groups': ['other']})
    db = tmp_path / 'catalog.duckdb'
    done = _make(db, '--discover', str(base), '--table', f'alias={base}/secret/*.parquet')
    assert done.returncode == 0, done.stderr[-600:]
    assert 'alias' not in _listed(_as(db, monkeypatch, groups=['other']))
    assert _count(_as(db, monkeypatch, groups=['team']), 'alias') == 30


def test_a_named_table_whose_label_cannot_be_read_is_left_out_and_the_rest_are_served(tmp_path, monkeypatch):
    """It stopped the whole run, so the catalog in force stayed:  the one in which the table was public."""
    base = tmp_path / 'catalogs'
    base.mkdir()
    _folder(base, 'open_cat', 20)
    other = tmp_path / 'named'
    other.mkdir()
    _folder(other, 'was_public', 10, 'not json')
    db = tmp_path / 'catalog.duckdb'
    done = _make(db, '--discover', str(base), '--table', f'was_public={other}/was_public/*.parquet')
    assert done.returncode == 0, done.stderr[-600:]
    assert 'was_public' in done.stderr and 'not served' in done.stderr
    conn = _as(db, monkeypatch, see_all=True)
    assert _listed(conn) == ['open_cat']


# ---- the panel:  one change to a folder at a time ----------------------------

@pytest.fixture
def desk(panel, monkeypatch):
    """The panel with its bucket and its lists in memory."""
    b, state, rec = Bucket(['catalogs/hops/a.parquet', 'staging/hops/a.parquet']), {}, []
    b.objects['staging/hops/_report.json'] = json.dumps({'ok': True, 'rows': 5, 'ended': 100}).encode()

    def change_state(name, change, default=None, tries=12):
        import copy
        new = change(copy.deepcopy(state.get(name, default)))
        if new is not None:
            state[name] = new
        return state.get(name, default)

    def copy(self, src, bkt, key, **kw):
        b.objects[key] = b.objects[src['Key']]
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: b)
    monkeypatch.setattr(panel.boto3, 'client', lambda name: type('S3', (), {'copy': copy})(), raising=False)
    monkeypatch.setattr(panel, 'keys_under', lambda prefix, bucket=None: [{'Key': k, 'Size': 1} for k in sorted(b.objects) if k.startswith(prefix)])
    monkeypatch.setattr(panel, 'load_state', lambda name, default=None: state.get(name, default))
    monkeypatch.setattr(panel, 'save_state', lambda name, value: state.__setitem__(name, value))
    monkeypatch.setattr(panel, 'change_state', change_state)
    monkeypatch.setattr(panel, 'record', lambda who, action, detail: rec.append((action, detail)))
    for name, fn in (('with_images', lambda f, r: r), ('keep_checks', lambda *a: None), ('stamp', lambda: '20261215T000000Z'),
                     ('drop_image_files', lambda *a: 0), ('table_of', lambda f: f), ('canary_table', lambda *a, **k: None),
                     ('compare_with_served', lambda f, r: None), ('ingests', lambda: []),
                     # (a conversion's own files, which tests/test_ingest_jobs.py is about, are left out of these)
                     ('job_inputs', lambda env: []), ('say_running', lambda *a, **k: None), ('second_run', lambda p: None)):
        monkeypatch.setattr(panel, name, fn)
    monkeypatch.setattr(panel, 'INGEST_ROLE_ID', 'AROATEST')
    return panel, b, state, rec


def _running(folder, action='publish'):
    return {'id': '1', 'action': action, 'folder': folder, 'who': 'x', 'started': time.time(), 'status': 'RUNNING'}


def test_who_may_see_a_table_is_not_changed_while_it_is_being_moved(desk):
    """A publish reads the label and writes it back;  a change made between the two was undone, and reported as made."""
    panel, b, state, rec = desk
    state['moves'] = {'list': [_running('hops')]}
    with pytest.raises(panel.Refused):
        panel.set_access('hops', 'team', 'me')
    assert 'catalogs/hops/_access.json' not in b.objects
    state['moves']['list'][0]['status'] = 'DONE'
    assert panel.set_access('hops', 'team', 'me')['groups'] == ['team']
    assert json.loads(b.objects['catalogs/hops/_access.json']) == {'groups': ['team']}
    assert all(m['status'] != 'RUNNING' for m in state['moves']['list']), 'the change let go of the folder'


def test_a_table_is_not_moved_while_who_may_see_it_is_being_changed(desk, monkeypatch):
    panel, b, state, rec = desk
    tried = []

    def write_label(folder, groups, until=None):
        with pytest.raises(panel.Refused):                       # in the middle of the change
            panel.start_move('hide', 'hops', 'someone')
        tried.append(folder)
    monkeypatch.setattr(panel, 'write_label', write_label)
    panel.set_access('hops', 'team', 'me')
    assert tried == ['hops']


def test_a_change_of_access_is_not_shown_as_a_move(desk):
    panel, b, state, rec = desk
    panel.set_access('hops', 'team', 'me')
    assert panel.moves() == []


def test_no_conversion_starts_into_a_folder_that_is_being_published(desk, monkeypatch):
    """A conversion empties and rewrites staging;  started during a publish, its half-written files were what got served."""
    panel, b, state, rec = desk
    state['moves'] = {'list': [_running('hops')]}
    started = []
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: type('E', (), {'run_task': lambda self, **k: started.append(k) or {'tasks': [{'taskArn': 'arn:x/1'}]}})())
    with pytest.raises(panel.Refused):
        panel.run_ingest('hops', {}, 'me', 'ingest')
    assert not started


def test_nothing_is_published_while_its_conversion_runs(desk, monkeypatch):
    panel, b, state, rec = desk
    state['ingests'] = {'list': [{'folder': 'hops', 'task': 'arn:x/1', 'started': time.time(), 'status': 'RUNNING', 'what': 'ingest'}]}
    monkeypatch.setattr(panel, 'staged', lambda: [{'folder': 'hops', 'ok': True, 'rows': 5}])
    with pytest.raises(panel.Refused):
        panel.start_move('publish', 'hops', 'me')


def test_what_is_published_is_what_was_checked(desk, monkeypatch):
    """The move is given the report it was started for;  staging made again since then is not published."""
    panel, b, state, rec = desk
    monkeypatch.setattr(panel, 'staged', lambda: [dict(json.loads(b.objects['staging/hops/_report.json']), folder='hops')])
    sent = []
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: b if name == 's3' else type('L', (), {'invoke': lambda self, **k: sent.append(json.loads(k['Payload']))})())
    monkeypatch.setenv('AWS_LAMBDA_FUNCTION_NAME', 'panel')
    panel.start_move('publish', 'hops', 'me')
    move = sent[0]['move']
    assert move.get('report'), 'the move says which staged report it is for'
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: b)
    # Another conversion has since written staging again.
    b.objects['staging/hops/_report.json'] = json.dumps({'ok': True, 'rows': 7, 'ended': 200}).encode()
    b.objects['staging/hops/b.parquet'] = b'new'
    assert panel.do_move(move)['status'] == 'FAILED'
    assert 'catalogs/hops/b.parquet' not in b.objects, 'nothing of the other conversion was served'
    assert 'staging/hops/b.parquet' in b.objects, 'and its staging is left for it'


def test_two_conversions_of_one_folder_cannot_both_start(desk, monkeypatch):
    """The place was taken only after the task had started, so two requests at once both found it free."""
    panel, b, state, rec = desk
    started = []

    class Ecs:
        def run_task(self, **k):
            # A second request arrives while this one is starting its task.
            if not started:
                started.append(1)
                with pytest.raises(panel.Refused):
                    panel.run_ingest('hops', {}, 'other', 'ingest')
            else:
                started.append(2)
            return {'tasks': [{'taskArn': 'arn:aws:ecs:x:1:task/c/abc'}]}
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: Ecs())
    assert panel.run_ingest('hops', {}, 'me', 'ingest')['task'] == 'abc'
    assert started == [1]
    held = state['ingests']['list']
    assert len(held) == 1 and held[0]['task'].endswith('/abc')


def test_a_conversion_that_cannot_start_gives_its_place_back(desk, monkeypatch):
    panel, b, state, rec = desk
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: type('E', (), {'run_task': lambda self, **k: {'tasks': [], 'failures': [{'reason': 'no'}]}})())
    with pytest.raises(panel.Refused):
        panel.run_ingest('hops', {}, 'me', 'ingest')
    assert state['ingests']['list'] == []


# ---- the canary's look at private tables --------------------------------------

def test_labels_that_cannot_be_read_fail_the_canary(panel, monkeypatch):
    """The canary left its private check out, and passed on the public ones alone."""
    monkeypatch.setattr(panel, 'load_state', lambda name, default=None: default)

    def broken(full=False):
        raise RuntimeError('AccessDenied')
    monkeypatch.setattr(panel, 'labels', broken)
    private = [c for c in panel.canary_checks() if c['name'] == 'private tables hidden']
    assert len(private) == 1 and private[0].get('problem')
    out = panel.hidden_problem(private[0]['problem'])
    assert out['ok'] is False and 'AccessDenied' in out['error']


def test_a_private_table_is_looked_for_by_the_name_the_service_gives_it(panel, monkeypatch):
    """Labels are by folder, and the service may name a folder's table otherwise:  the leak of 'allwise' was not seen."""
    monkeypatch.setattr(panel, 'table_folders', lambda folders: {{'allwise_k0_8': 'allwise'}.get(f, f): f for f in folders})
    monkeypatch.setattr(panel, 'tap', lambda q, timeout=40, anonymous=False: ([{'table_name': 'allwise'}, {'table_name': 'open'}], 0.01))
    asked = []
    monkeypatch.setattr(panel, 'hidden_ways', lambda table: asked.append(table) or [('a query on it', True)])
    out = panel.hidden_check(['allwise_k0_8'])
    assert out['ok'] is False and 'allwise' in out['error']
    assert asked == ['allwise']


def test_a_failed_look_at_an_image_collection_is_not_taken_for_no_images(panel, monkeypatch):
    """Any failure of the panel's own question passed for 'not an image collection', and the image ways went untried."""
    monkeypatch.setattr(panel, 'service_get', lambda path, *a, **k: (200, b'{"tables":[]}') if path in ('/TAP/search-all', '/TAP/coverage/mocs.csv')
                        else (403, b'The table x is not available for querying'))

    def tap(q, timeout=40, anonymous=False):
        if 'TAP_SCHEMA.columns' in q:
            return [{'column_name': 'obs_publisher_did'}, {'column_name': 'access_url'}, {'column_name': 's_ra'}], 0.01
        raise panel.ServiceError('timed out')
    monkeypatch.setattr(panel, 'tap', tap)
    with pytest.raises(panel.ServiceError):
        panel.hidden_ways('secret_images')

    def plain(q, timeout=40, anonymous=False):
        assert 'TAP_SCHEMA.columns' in q, 'a table with no image columns is asked nothing more'
        return [{'column_name': 'ra'}, {'column_name': 'dec'}], 0.01
    monkeypatch.setattr(panel, 'tap', plain)
    assert panel.hidden_ways('secret_table') == [('a query on it', True), ('the search of every catalog', True), ('the maps of coverage', True)]
