"""
One conversion, one job:  the conversion task has the use of its own job's files and no others (15 December 2026).

The task reads other people's files.  Until now its role let it read every upload and every served catalog,
write anywhere in staging and add anywhere under images/, so a file made to take the task over could have
read a private catalog or changed another table's staged files.  Now a job is named as AWS names the task
that runs it ("<the role's id>:<the task's id>"), the task may write only under jobs/<job>/ of the panel's
bucket, and it may read only objects the panel has tagged for that job and listed in jobs/<job>/job.json.
The panel moves what the task leaves to where it belongs once the task has ended.

Three things are held here:  the task, run against a stand-in for S3 that allows what the role allows and
writes down every call;  the panel's part before and after (prepare_job, collect_job in
deploy/panel/functions/panel.py);  and the role itself, in the stack's template.
"""
from __future__ import annotations

import contextlib
import hashlib
import inspect
import io
import json
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_panel_rewrite import panel  # noqa: E402,F401  (the fixture that loads the function)
from test_review_20261215_ingest import csv_of, good  # noqa: E402,F401  (`good`:  a small table, converted)

import ingest_task  # noqa: E402  (tools/ is on the path by the import above)

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = (ROOT / 'deploy' / 'panel' / 'stack.yaml').read_text()
ROLE = 'AROATESTROLEID'
TAG = 'aiab-job'


# ---- stand-ins ------------------------------------------------------------------------

class World:
    """The two buckets, the conversion tasks and the function's second runs, as the panel's function meets them."""

    def __init__(self, panel):
        self.panel = panel
        self.o, self.tags = {}, {}              # (bucket, key) -> bytes;  (bucket, key) -> {tag: value}
        self.did, self.started, self.sent, self.tasks = [], [], [], {}
        self.failing_copies = 0

    def put(self, bucket, key, data=b'x', **tags):
        self.o[(bucket, key)] = data
        if tags:
            self.tags[(bucket, key)] = dict(tags)

    def keys(self, bucket, prefix=''):
        return sorted(k for b, k in self.o if b == bucket and k.startswith(prefix))

    def _there(self, bucket, key):
        if (bucket, key) not in self.o:
            e = self.panel.ClientError('NoSuchKey')
            e.response = {'Error': {'Code': 'NoSuchKey'}}
            raise e
        return self.o[(bucket, key)]

    # S3
    def get_object(self, Bucket, Key, **kw):
        body = self._there(Bucket, Key)
        return {'Body': io.BytesIO(body), 'ETag': hashlib.md5(body).hexdigest()}

    def head_object(self, Bucket, Key):
        return {'ContentLength': len(self._there(Bucket, Key))}

    def put_object(self, Bucket, Key, Body, **kw):
        self.did.append(('put', Bucket, Key))
        self.o[(Bucket, Key)] = Body

    def delete_object(self, Bucket, Key):
        self.did.append(('delete', Bucket, Key))
        self.o.pop((Bucket, Key), None)
        self.tags.pop((Bucket, Key), None)

    def get_object_tagging(self, Bucket, Key):
        self._there(Bucket, Key)
        return {'TagSet': [{'Key': k, 'Value': v} for k, v in self.tags.get((Bucket, Key), {}).items()]}

    def put_object_tagging(self, Bucket, Key, Tagging):
        self._there(Bucket, Key)
        self.did.append(('tag', Bucket, Key))
        self.tags[(Bucket, Key)] = {t['Key']: t['Value'] for t in Tagging['TagSet']}

    def get_paginator(self, name):
        assert name == 'list_objects_v2'
        world = self

        class Pages:
            def paginate(self, Bucket, Prefix):
                return [{'Contents': [{'Key': k, 'Size': len(world.o[(Bucket, k)]), 'ETag': '"e"',
                                       'LastModified': datetime.now(timezone.utc)} for k in world.keys(Bucket, Prefix)]}]
        return Pages()

    def copy(self, src, bucket, key, ExtraArgs=None):
        assert ExtraArgs == {'TaggingDirective': 'REPLACE'}, 'a copy never takes a tag along'
        if self.failing_copies:
            self.failing_copies -= 1
            raise RuntimeError('the copy was cut off')
        self.did.append(('copy', bucket, key))
        self.o[(bucket, key)] = self._there(src['Bucket'], src['Key'])

    # ECS
    def run_task(self, **kw):
        self.started.append(kw)
        return {'tasks': [{'taskArn': f'arn:aws:ecs:us-west-2:1:task/cluster/{len(self.started):032x}'}]}

    def describe_tasks(self, cluster, tasks):
        return {'tasks': [self.tasks.get(t, {'taskArn': t, 'lastStatus': 'RUNNING', 'containers': [{}]}) for t in tasks
                          if self.tasks.get(t) != 'gone']}

    def stopped(self, task, code, reason=''):
        self.tasks[task] = {'taskArn': task, 'lastStatus': 'STOPPED', 'containers': [{'exitCode': code}],
                            'stoppedAt': datetime.now(timezone.utc), 'stoppedReason': reason}

    # Lambda
    def invoke(self, FunctionName, InvocationType, Payload):
        assert InvocationType == 'Event'
        self.sent.append(json.loads(Payload))


class RoleS3:
    """S3 as the task's role lets the task use it (IngestTaskRole in the stack):  every call is written down, and one the role refuses is refused."""

    def __init__(self, world, job):
        self.w, self.job, self.did, self.refused = world, job, [], []

    def _own(self, bucket, key):
        return bucket == 'panel' and key.startswith(f'jobs/{self.job}/')

    def _no(self, what, bucket='', key=''):
        self.refused.append((what, bucket, key))
        raise PermissionError(f'AccessDenied: {what} {bucket}/{key}')

    def _read(self, bucket, key):
        self.did.append(('read', bucket, key))
        input_place = (bucket == 'panel' and key.startswith('upload/')) or (bucket == 'cat' and key.startswith('catalogs/'))
        tagged = input_place and self.w.tags.get((bucket, key), {}).get(TAG) == self.job
        if not (self._own(bucket, key) or tagged):
            self._no('GetObject', bucket, key)
        if (bucket, key) not in self.w.o:
            raise KeyError('NoSuchKey')
        return self.w.o[(bucket, key)]

    def _write(self, bucket, key, data):
        self.did.append(('write', bucket, key))
        if not self._own(bucket, key):
            self._no('PutObject', bucket, key)
        self.w.o[(bucket, key)] = data

    def get_object(self, Bucket, Key, Range=None):
        data = self._read(Bucket, Key)
        if Range:
            a, b = (int(x) for x in Range[len('bytes='):].split('-'))
            data = data[a:b + 1]
        return {'Body': io.BytesIO(data)}

    def head_object(self, Bucket, Key):
        return {'ContentLength': len(self._read(Bucket, Key))}

    def download_file(self, bucket, key, path):
        Path(path).write_bytes(self._read(bucket, key))

    def upload_file(self, path, bucket, key):
        self._write(bucket, key, Path(path).read_bytes())

    def put_object(self, Bucket, Key, Body, **kw):
        self._write(Bucket, Key, Body)

    def copy(self, src, bucket, key, ExtraArgs=None):
        assert ExtraArgs == {'TaggingDirective': 'REPLACE'}, 'the job tag is not copied, and copying one needs a permission the task lacks'
        self._write(bucket, key, self._read(src['Bucket'], src['Key']))

    def get_paginator(self, name):
        self._no('ListBucket')

    def delete_object(self, **kw):
        self._no('DeleteObject', kw.get('Bucket'), kw.get('Key'))


@pytest.fixture
def desk(panel, monkeypatch):  # noqa: F811
    """The panel's function with the world in memory."""
    w = World(panel)
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: w)
    monkeypatch.setattr(panel.boto3, 'client', lambda *a, **k: w, raising=False)
    for name, value in (('STATE_BUCKET', 'panel'), ('CATALOG_BUCKET', 'cat'), ('CATALOG_PREFIX', 'catalogs'), ('INGEST_ROLE_ID', ROLE),
                        ('SERVICE_URL', 'https://svc.example'), ('COLLECT_ASK_AGAIN', 0), ('stamp', lambda: '20261215T120000Z')):
        monkeypatch.setattr(panel, name, value)
    monkeypatch.setenv('AWS_LAMBDA_FUNCTION_NAME', 'the-panel')
    return panel, w


def second_runs(panel, w):
    """Make the second runs of the function that were asked for.  Returns what each answered."""
    out = []
    while w.sent:
        out.append(panel.handler(w.sent.pop(0), None))
    return out


def entry(panel, folder='t'):
    """The panel's note of the last conversion of a folder:  (the note, its task, its job)."""
    e = [i for i in panel.load_state('ingests')['list'] if i['folder'] == folder][-1]
    return e, e['task'], e['job']


def staged_report(w, folder='t'):
    return json.loads(w.o[('cat', f'staging/{folder}/_report.json')])


TASK_SETTINGS = ('MODE', 'NAME', 'JOB_BUCKET', 'JOB_ID', 'MANIFEST_WAIT', 'COLLECTION', 'CALIB_LEVEL', 'SKIP_BAD', 'RENAME', 'ROW_GROUP',
                 'DESCRIPTION', 'RA', 'DEC', 'TASK_MEMORY_MB', 'WORK', 'WORK_DIR', 'SRC_BUCKET', 'SRC_KEY', 'SRC_PREFIX', 'DEST_BUCKET',
                 'DEST_PREFIX', 'SCHEMA_KEY', 'SCHEMA_BUCKET', 'MAPPING_KEY', 'SERVICE_URL', 'IMAGES_PREFIX')


def run_the_task(panel, w, monkeypatch, work, folder='t'):
    """
    Run tools/ingest_task.py as the task the panel last started for a folder, with the settings the panel gave it and S3
    as its role allows.  It learns its name from AWS, as the real one does.  Returns (its exit status, its S3, its manifest).
    """
    _, task, job = entry(panel, folder)
    given = {e['name']: e['value'] for e in w.started[-1]['overrides']['containerOverrides'][0]['environment']}
    assert not {'SRC_KEY', 'SRC_PREFIX', 'SRC_BUCKET', 'DEST_BUCKET', 'DEST_PREFIX', 'SCHEMA_KEY', 'MAPPING_KEY'} & set(given), \
        'the task is told where nothing is:  its manifest says what it may read'
    s3 = RoleS3(w, job)
    manifest = json.loads(w.o[('panel', f'jobs/{job}/job.json')])

    def client(name):
        return types.SimpleNamespace(get_caller_identity=lambda: {'UserId': job}) if name == 'sts' else s3
    monkeypatch.setitem(sys.modules, 'boto3', types.SimpleNamespace(client=client))
    for name in TASK_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    for k, v in dict(given, WORK=str(work), MANIFEST_WAIT='1').items():
        monkeypatch.setenv(k, v)
    with pytest.raises(SystemExit) as done, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        ingest_task.main()
    w.stopped(task, done.value.code)
    return done.value.code, s3, manifest


def held_to_its_job(s3, manifest):
    """Everything the task read is in its manifest or its own folder, everything it wrote is in its own folder, and it asked for nothing else."""
    assert not s3.refused, s3.refused
    home = f'jobs/{s3.job}/'
    listed = {(i['bucket'], i['key']) for i in manifest['inputs']}
    for what, bucket, key in s3.did:
        if what == 'read':
            assert (bucket, key) in listed or (bucket, key) == ('panel', home + 'job.json'), f'read outside its manifest: {bucket}/{key}'
        else:
            assert bucket == 'panel' and key.startswith(home), f'written outside its own folder: {bucket}/{key}'
    assert any(d[0] == 'write' for d in s3.did)


def once(results):
    """Of the second runs asked for (every look at the conversions asks, until one has it), the first collected and the rest found nothing to do."""
    return bool(results) and results[0] == {'collected': True} and all(r == {'collected': False} for r in results[1:])


def collect(panel, w):
    """The panel notices that the task has ended, and collects (the Datasets view does the first;  a second run the other)."""
    panel.ingests()
    return second_runs(panel, w)


# ---- the whole way, in every mode:  the panel prepares, the task runs under its role, the panel collects ----

def test_a_conversion_reads_only_its_job_and_its_result_is_staged(desk, tmp_path, monkeypatch):
    panel, w = desk
    w.put('panel', 'upload/a/t.csv', csv_of(), owner='someone')                 # (a tag of somebody's, to be kept)
    w.put('panel', 'upload/a/cols.csv', b'column_name,unit,ucd,description\nid,,meta.id,A number\n')
    w.put('panel', 'upload/other/secret.csv', csv_of(10))
    w.put('cat', 'catalogs/private/part-00.parquet', b'private')
    w.put('cat', 'staging/t/part-99.parquet', b'of an earlier ingest')
    w.put('cat', 'staging/t/_report.json', json.dumps({'ok': True, 'rows': 1}).encode())

    out = panel.control({'action': 'ingest', 'name': 't', 'key': 'upload/a/t.csv', 'schemaKey': 'upload/a/cols.csv', 'description': 'A test'}, 'me')
    e, task, job = entry(panel)
    assert out == {'folder': 't', 'task': task.split('/')[-1]} and job == f"{ROLE}:{task.split('/')[-1]}"
    # At once, staging says the conversion is not finished:  the earlier report no longer says all is well.
    began = staged_report(w)
    assert began['ok'] is False and began['running'] is True and began['error'] and began['name'] == 't' and began['source'] == 'upload/a/t.csv'
    assert second_runs(panel, w) == [{'job': job, 'inputs': 2, 'error': None}]
    assert w.tags[('panel', 'upload/a/t.csv')] == {'owner': 'someone', TAG: job} and w.tags[('panel', 'upload/a/cols.csv')] == {TAG: job}
    assert ('panel', 'upload/other/secret.csv') not in w.tags and ('cat', 'catalogs/private/part-00.parquet') not in w.tags

    code, s3, manifest = run_the_task(panel, w, monkeypatch, tmp_path / 'w')
    assert code == 0
    held_to_its_job(s3, manifest)
    assert {(i['role'], i['key'], i['name']) for i in manifest['inputs']} == {('table', 'upload/a/t.csv', 't.csv'), ('schema', 'upload/a/cols.csv', 'cols.csv')}
    assert w.keys('panel', f'jobs/{job}/') == [f'jobs/{job}/job.json', f'jobs/{job}/out/_report.json', f'jobs/{job}/out/part-00.parquet']
    assert 'staging/t/part-99.parquet' in w.keys('cat') and staged_report(w)['running'], 'the task itself changed nothing in staging'

    # The panel sees the task has ended.  Until the result is collected the conversion still counts as running.
    assert panel.ingests()[0]['status'] == 'RUNNING' and panel.converting('t')
    with pytest.raises(panel.Refused):
        panel.start_move('publish', 't', 'me')
    assert once(second_runs(panel, w))
    assert w.keys('cat', 'staging/t/') == ['staging/t/_report.json', 'staging/t/part-00.parquet']
    report = staged_report(w)
    assert report['ok'] is True and 'running' not in report and report['rows'] == 3000 and report['source'] == 'upload/a/t.csv'
    assert report['description'] == 'A test' and 'jobs/' not in json.dumps(report)
    assert w.keys('panel', 'jobs/') == [], "the job's folder is removed"
    assert w.tags[('panel', 'upload/a/t.csv')] == {'owner': 'someone'} and not w.tags[('panel', 'upload/a/cols.csv')]
    done = panel.ingests()[0]
    assert done['status'] == 'STAGED' and done['ended'] and not panel.converting('t')
    assert [r['folder'] for r in panel.staged() if r.get('ok')] == ['t']


def test_a_folder_of_files_and_a_hats_tree_are_fetched_by_the_manifests_keys(desk, tmp_path, monkeypatch, good):  # noqa: F811
    panel, w = desk
    half = csv_of(2000).split(b'\n', 1)
    w.put('panel', 'upload/incoming/parts/a.csv', csv_of(1000))
    w.put('panel', 'upload/incoming/parts/b.csv', half[0] + b'\n' + b'\n'.join(half[1].split(b'\n')[1000:]))
    w.put('panel', 'upload/incoming/parts/notes.txt', b'not a table')
    panel.control({'action': 'ingest', 'name': 'parts', 'key': 'upload/incoming/parts/'}, 'me')
    second_runs(panel, w)
    code, s3, manifest = run_the_task(panel, w, monkeypatch, tmp_path / 'w1', 'parts')
    assert code == 0 and manifest['folder'] is True
    held_to_its_job(s3, manifest)
    assert collect(panel, w) == [{'collected': True}] and staged_report(w, 'parts')['rows'] == 2000

    k = 'upload/incoming/hats/'
    w.put('panel', k + 'properties', b'hats_col_ra=ra\nhats_col_dec=dec\n')
    w.put('panel', k + 'dataset/Norder=0/Dir=0/Npix=1.parquet', (good / 'part-00.parquet').read_bytes())
    w.put('panel', k + 'skymap.fits', b'not wanted')
    panel.control({'action': 'ingest', 'name': 'hats', 'key': k}, 'me')
    second_runs(panel, w)
    code, s3, manifest = run_the_task(panel, w, monkeypatch, tmp_path / 'w2', 'hats')
    assert code == 0, json.loads(w.o[('panel', f'jobs/{s3.job}/out/_report.json')]).get('error')
    held_to_its_job(s3, manifest)
    assert ('read', 'panel', k + 'skymap.fits') not in s3.did
    assert collect(panel, w) == [{'collected': True}] and staged_report(w, 'hats')['rows'] == 6000


@pytest.fixture
def served(desk, good):  # noqa: F811
    """A table that is served, catalogs/t/, beside a private one."""
    panel, w = desk
    w.put('cat', 'catalogs/t/part-00.parquet', (good / 'part-00.parquet').read_bytes())
    w.put('cat', 'catalogs/t/_access.json', b'{"groups": ["team"]}')
    w.put('cat', 'catalogs/private/part-00.parquet', (good / 'part-00.parquet').read_bytes())
    return panel, w


def test_a_rewrite_of_a_served_table_reads_only_that_tables_files(served, tmp_path, monkeypatch):
    panel, w = served
    panel.control({'action': 'describe', 'folder': 't', 'description': 'Described again',
                   'columns': [{'column_name': 'mag', 'unit': 'mag', 'ucd': 'phot.mag', 'description': 'A brightness'}]}, 'me')
    e, task, job = entry(panel)
    assert e['what'] == 'describe' and staged_report(w)['running'] and staged_report(w)['mode'] == 'describe'
    second_runs(panel, w)
    assert w.tags[('cat', 'catalogs/t/part-00.parquet')] == {TAG: job}
    assert ('cat', 'catalogs/t/_access.json') not in w.tags and ('cat', 'catalogs/private/part-00.parquet') not in w.tags
    code, s3, manifest = run_the_task(panel, w, monkeypatch, tmp_path / 'w')
    assert code == 0, json.loads(w.o[('panel', f'jobs/{job}/out/_report.json')]).get('error')
    held_to_its_job(s3, manifest)
    assert {(i['role'], i['bucket']) for i in manifest['inputs']} == {('table', 'cat'), ('schema', 'panel')}
    assert collect(panel, w) == [{'collected': True}]
    report = staged_report(w)
    assert report['ok'] and report['mode'] == 'describe' and report['rows'] == 6000 and report['source'] == 'catalogs/t/'
    assert next(c for c in report['columns'] if c['name'] == 'mag')['description'] == 'A brightness'
    assert w.keys('cat', 'staging/t/') == ['staging/t/_report.json', 'staging/t/part-00.parquet']
    assert not w.tags[('cat', 'catalogs/t/part-00.parquet')] and w.keys('panel', 'jobs/') == []
    assert w.keys('cat', 'catalogs/t/') == ['catalogs/t/_access.json', 'catalogs/t/part-00.parquet'], 'the served table is as it was'


def test_a_full_test_reads_the_served_files_and_leaves_one_report(served, tmp_path, monkeypatch):
    panel, w = served
    panel.control({'action': 'fulltest', 'folder': 't'}, 'me')
    e, task, job = entry(panel)
    assert e['what'] == 'check' and not w.keys('cat', 'staging/'), 'a full test says nothing in staging'
    second_runs(panel, w)
    code, s3, manifest = run_the_task(panel, w, monkeypatch, tmp_path / 'w')
    assert code == 0
    held_to_its_job(s3, manifest)
    assert [d for d in s3.did if d[0] == 'write'] == [('write', 'panel', f'jobs/{job}/out/_report.json')]
    assert collect(panel, w) == [{'collected': True}]
    full = panel.full_test('t')
    assert full['ok'] and full['mode'] == 'check' and full['rows'] == 6000 and full['searchTest']['cones'] == 25
    assert not w.keys('cat', 'staging/') and w.keys('panel', 'jobs/') == [] and not w.tags[('cat', 'catalogs/t/part-00.parquet')]
    said = [r for r in panel.load_state('record')['entries'] if r['action'] == 'full-test-result']
    assert [r['detail']['result'] for r in said] == ['passed'] and said[0]['detail']['table'] == 't'
    assert panel.ingests()[0]['status'] == 'STAGED'


def test_an_image_collections_files_reach_the_folder_the_panel_chose(desk, tmp_path, monkeypatch):
    pytest.importorskip('astropy.io.fits')
    from test_make_image_table import image
    panel, w = desk
    k = 'upload/incoming/pics/'
    for n in range(4):
        made = image(tmp_path / f'im{n}.fits', ra=80.0 + 0.02 * n, dec=-5.0 + 0.015 * n, TELESCOP='T')
        w.put('panel', k + ('deep/' if n == 3 else '') + f'im{n}.fits', made.read_bytes())
    w.put('panel', k + 'readme.txt', b'about these')
    w.put('panel', 'upload/m/mapping.json', json.dumps({'constants': {'target_name': 'A test field'}}).encode())

    panel.control({'action': 'ingest', 'kind': 'images', 'name': 'pics', 'key': k, 'mappingKey': 'upload/m/mapping.json', 'collection': 'PICS'}, 'me')
    e, task, job = entry(panel, 'pics')
    final = 'images/pics/20261215T120000Z/'
    assert e['images'] == final
    began = staged_report(w, 'pics')
    assert began['running'] and began['images'] == {'folder': final}, 'so that a discard can find whatever got there'
    second_runs(panel, w)
    code, s3, manifest = run_the_task(panel, w, monkeypatch, tmp_path / 'w', 'pics')
    assert code == 0, json.loads(w.o[('panel', f'jobs/{job}/out/_report.json')]).get('error')
    held_to_its_job(s3, manifest)
    assert manifest['images'] == {'folder': final, 'base': 'https://svc.example/data/pics/20261215T120000Z'}
    assert ('read', 'panel', k + 'readme.txt') not in s3.did
    assert w.keys('panel', f'jobs/{job}/images/') == [f'jobs/{job}/images/' + n for n in ('deep/im3.fits', 'im0.fits', 'im1.fits', 'im2.fits')]
    assert not w.keys('cat', 'images/'), 'the task put nothing where files are served from'
    assert not any(TAG in t for key, t in w.tags.items() if key[1].startswith('jobs/'))

    assert collect(panel, w) == [{'collected': True}]
    assert w.keys('cat', 'images/') == [final + n for n in ('deep/im3.fits', 'im0.fits', 'im1.fits', 'im2.fits')]
    assert w.o[('cat', final + 'im0.fits')] == w.o[('panel', k + 'im0.fits')]
    report = staged_report(w, 'pics')
    assert report['ok'] and report['rows'] == 4 and report['images']['folder'] == final and report['images']['files'] == 4
    assert report['checkFile']['url'].startswith('https://svc.example/data/pics/20261215T120000Z/')
    assert any(c['key'] == 'img_search' and c['status'] == 'pass' for c in report['checks'])
    assert w.keys('panel', 'jobs/') == [] and not any(TAG in t for t in w.tags.values())
    assert panel.image_folder(report) == final and panel.IMAGE_FOLDER.fullmatch(final)


# ---- the task and its manifest ----------------------------------------------------------

JOB = f'{ROLE}:0123abcd'


def _manifest(**more):
    return dict({'job': JOB, 'mode': 'convert', 'name': 't', 'source': 'upload/a/', 'folder': True,
                 'inputs': [{'role': 'table', 'bucket': 'panel', 'key': 'upload/a/t.csv', 'size': 5, 'name': 't.csv'}]}, **more)


@pytest.mark.parametrize('inputs', [
    [{'role': 'table', 'bucket': 'panel', 'key': 'upload/a/../b/t.csv', 'size': 5, 'name': '../b/t.csv'}],
    [{'role': 'table', 'bucket': 'panel', 'key': 'upload/a/../../state/ingests.json', 'size': 5, 'name': 'ingests.json'}],
    [{'role': 'table', 'bucket': 'panel', 'key': 'upload/a/t.csv', 'size': 5, 'name': 'other.csv'}],            # not the end of its key
    [{'role': 'table', 'bucket': 'panel', 'key': 'upload/a/x/t.csv', 'size': 5, 'name': 'x//t.csv'}],
    [{'role': 'table', 'bucket': 'panel', 'key': 'upload/a/t.csv', 'size': 5, 'name': 't.csv'},
     {'role': 'table', 'bucket': 'panel', 'key': 'upload/b/u.csv', 'size': 5, 'name': 'u.csv'}],                # two folders
    [{'role': 'table', 'bucket': 'panel', 'key': 'upload/a/t.csv', 'size': -1, 'name': 't.csv'}],
    [{'role': 'anything', 'bucket': 'panel', 'key': 'upload/a/t.csv', 'size': 5, 'name': 't.csv'}],
    [{'role': 'table', 'bucket': 'panel', 'key': 'upload/a/t.csv', 'size': 5, 'name': 't.csv'}] * 5001,
    'upload/a/t.csv',
])
def test_a_manifest_that_names_a_key_outside_its_folder_is_refused(inputs):
    with pytest.raises(RuntimeError):
        ingest_task.checked_manifest(_manifest(inputs=inputs), JOB)


def test_a_manifest_must_be_this_jobs_and_an_error_in_it_is_the_tasks_error():
    assert ingest_task.checked_manifest(_manifest(), JOB)['inputs'][0]['name'] == 't.csv'
    with pytest.raises(RuntimeError, match='another conversion'):
        ingest_task.checked_manifest(_manifest(), f'{ROLE}:ffff')
    with pytest.raises(RuntimeError, match='being read by another'):
        ingest_task.checked_manifest(_manifest(error='upload/a/t.csv is being read by another conversion or test.'), JOB)
    with pytest.raises(RuntimeError):
        ingest_task.checked_manifest(_manifest(images={'folder': 'images/t/x/'}), JOB)


def _alone(monkeypatch, s3, tmp_path, **env):
    """The task with no panel:  (its exit status, its report)."""
    monkeypatch.setitem(sys.modules, 'boto3', types.SimpleNamespace(client=lambda name: s3))
    for name in TASK_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    for k, v in dict(NAME='t', JOB_BUCKET='panel', JOB_ID=JOB, WORK=str(tmp_path / 'w'), **env).items():
        monkeypatch.setenv(k, v)
    with pytest.raises(SystemExit) as done, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        ingest_task.main()
    return done.value.code, json.loads(s3.w.o[('panel', f'jobs/{JOB}/out/_report.json')])


def test_the_task_waits_for_its_manifest_and_fetches_nothing_before_it(panel, tmp_path, monkeypatch):  # noqa: F811
    w = World(panel)
    w.put('panel', 'upload/a/t.csv', csv_of(), **{TAG: JOB})
    s3 = RoleS3(w, JOB)
    asked = []
    get = s3.get_object

    def get_object(Bucket, Key, Range=None):
        asked.append(Key)
        if len(asked) == 3:                 # the panel has now tagged the inputs, and says so
            w.put('panel', f'jobs/{JOB}/job.json', json.dumps(_manifest(source='upload/a/t.csv', folder=False, inputs=[
                {'role': 'table', 'bucket': 'panel', 'key': 'upload/a/t.csv', 'size': len(csv_of()), 'name': 't.csv'}])).encode())
        return get(Bucket, Key, Range)
    s3.get_object = get_object
    code, report = _alone(monkeypatch, s3, tmp_path, MODE='convert', MANIFEST_WAIT='20')
    assert code == 0 and report['ok'] and report['rows'] == 3000
    assert asked[:3] == [f'jobs/{JOB}/job.json'] * 3
    assert [d for d in s3.did if d[0] == 'read' and 'job.json' not in d[2]] == [('read', 'panel', 'upload/a/t.csv')]


def test_a_task_with_no_manifest_reads_nothing_and_says_so_in_its_own_folder(panel, tmp_path, monkeypatch):  # noqa: F811
    w = World(panel)
    w.put('panel', 'upload/a/t.csv', csv_of())
    s3 = RoleS3(w, JOB)
    code, report = _alone(monkeypatch, s3, tmp_path, MODE='convert', MANIFEST_WAIT='0.2')
    assert code == 1 and report['ok'] is False and 'did not say' in report['error']
    assert {d[2] for d in s3.did if d[0] == 'read'} == {f'jobs/{JOB}/job.json'}
    assert [d for d in s3.did if d[0] == 'write'] == [('write', 'panel', f'jobs/{JOB}/out/_report.json')]


def test_a_task_cannot_read_what_is_not_tagged_for_it_whatever_its_manifest_says(panel, tmp_path, monkeypatch):  # noqa: F811
    """The stand-in refuses as the role does;  a manifest that names another job's file gets the task nothing."""
    w = World(panel)
    w.put('panel', 'upload/a/t.csv', csv_of(), **{TAG: f'{ROLE}:another'})
    w.put('panel', f'jobs/{JOB}/job.json', json.dumps(_manifest(source='upload/a/t.csv', folder=False, inputs=[
        {'role': 'table', 'bucket': 'panel', 'key': 'upload/a/t.csv', 'size': 9, 'name': 't.csv'}])).encode())
    s3 = RoleS3(w, JOB)
    code, report = _alone(monkeypatch, s3, tmp_path, MODE='convert', MANIFEST_WAIT='1')
    assert code == 1 and 'AccessDenied' in report['error'] and s3.refused == [('GetObject', 'panel', 'upload/a/t.csv')]


# ---- the panel before the task:  tags, then the manifest -----------------------------------

def test_the_inputs_are_tagged_before_the_manifest_is_written_and_the_manifest_is_written_last(desk):
    panel, w = desk
    for n in range(40):
        w.put('panel', f'upload/incoming/many/part-{n:02d}.csv', b'ra,dec\n1,2\n')
    panel.control({'action': 'ingest', 'name': 'many', 'key': 'upload/incoming/many/'}, 'me')
    e, task, job = entry(panel, 'many')
    assert not [d for d in w.did if d[0] == 'tag'] and not w.keys('panel', 'jobs/'), 'the request itself leaves the tagging to a second run'
    assert w.sent[0]['prepare']['job'] == job
    w.did.clear()
    second_runs(panel, w)
    assert [d[0] for d in w.did] == ['tag'] * 40 + ['put'] and w.did[-1] == ('put', 'panel', f'jobs/{job}/job.json')
    manifest = json.loads(w.o[('panel', f'jobs/{job}/job.json')])
    assert manifest['job'] == job and manifest['mode'] == 'convert' and manifest['name'] == 'many' and manifest['folder'] is True
    assert manifest['source'] == 'upload/incoming/many/' and len(manifest['inputs']) == 40
    assert manifest['inputs'][7] == {'role': 'table', 'bucket': 'panel', 'key': 'upload/incoming/many/part-07.csv', 'size': 11,
                                     'name': 'part-07.csv', 'etag': 'e'}
    assert ingest_task.checked_manifest(manifest, job)
    # Made again (a second run is tried again when it fails), it changes nothing.
    w.did.clear()
    panel.prepare_job({'job': job, 'folder': 'many', 'env': {'MODE': 'convert', 'SRC_BUCKET': 'panel', 'SRC_KEY': 'upload/incoming/many/'}})
    assert [d[0] for d in w.did] == ['put']


def test_what_the_task_is_started_with(desk):
    panel, w = desk
    w.put('panel', 'upload/a/t.csv', b'ra,dec\n')
    panel.control({'action': 'ingest', 'name': 't', 'key': 'upload/a/t.csv', 'ra': 'RA (deg)', 'dec': 'Dec'}, 'me')
    given = {e['name']: e['value'] for e in w.started[0]['overrides']['containerOverrides'][0]['environment']}
    assert given == {'MODE': 'convert', 'NAME': 't', 'RA': 'RA (deg)', 'DEC': 'Dec', 'JOB_BUCKET': 'panel'}
    said = [r for r in panel.load_state('record')['entries'] if r['action'] == 'ingest'][0]['detail']
    assert said == {'table': 't', 'task': entry(panel)[1].split('/')[-1], 'source': 'upload/a/t.csv'}, 'the Record is as it was'


def test_too_many_files_or_none_are_refused_before_a_task_is_started(desk, monkeypatch):
    panel, w = desk
    monkeypatch.setattr(panel, 'INPUTS_MOST', 5)
    for n in range(7):
        w.put('panel', f'upload/incoming/many/part-{n}.csv', b'ra,dec\n')
    with pytest.raises(panel.Refused, match='more than 5 files'):
        panel.control({'action': 'ingest', 'name': 'many', 'key': 'upload/incoming/many/'}, 'me')
    w.put('cat', 'catalogs/empty/_access.json', b'{}')
    with pytest.raises(panel.Refused, match='nothing there'):
        panel.control({'action': 'fulltest', 'folder': 'empty'}, 'me')
    monkeypatch.setattr(panel, 'INGEST_ROLE_ID', '')
    w.put('panel', 'upload/a/t.csv', b'ra,dec\n')
    with pytest.raises(panel.Refused, match='role'):
        panel.control({'action': 'ingest', 'name': 't', 'key': 'upload/a/t.csv'}, 'me')
    assert not w.started and not w.sent and not w.tags and not (panel.load_state('ingests') or {}).get('list')


def test_a_file_another_running_job_reads_is_not_taken_from_it(desk):
    panel, w = desk
    w.put('panel', 'upload/a/t.csv', b'ra,dec\n')
    panel.control({'action': 'ingest', 'name': 'one', 'key': 'upload/a/t.csv'}, 'me')
    second_runs(panel, w)
    first = entry(panel, 'one')[2]
    panel.control({'action': 'ingest', 'name': 'two', 'key': 'upload/a/t.csv'}, 'me')
    second_runs(panel, w)
    second = entry(panel, 'two')[2]
    assert w.tags[('panel', 'upload/a/t.csv')] == {TAG: first}
    manifest = json.loads(w.o[('panel', f'jobs/{second}/job.json')])
    assert 'being read by another conversion' in manifest['error']
    with pytest.raises(RuntimeError, match='being read by another conversion'):
        ingest_task.checked_manifest(manifest, second)
    # A tag left by a job that is over is no claim.
    w.tags[('panel', 'upload/a/t.csv')] = {TAG: f'{ROLE}:long-gone'}
    assert panel.tag_inputs([{'bucket': 'panel', 'key': 'upload/a/t.csv'}], second) == 1
    assert w.tags[('panel', 'upload/a/t.csv')] == {TAG: second}


# ---- the panel after the task:  collecting ---------------------------------------------------

def started(panel, w, folder='t', what='ingest', **env):
    """A conversion started and prepared, its task still running:  (its task, its job)."""
    w.put('panel', 'upload/a/t.csv', b'ra,dec\n')
    w.put('cat', 'catalogs/t/part-00.parquet', b'served')
    spec = {'check': {'MODE': 'check', 'SRC_BUCKET': 'cat', 'SRC_PREFIX': 'catalogs/t/'},
            'describe': {'MODE': 'describe', 'SRC_BUCKET': 'cat', 'SRC_PREFIX': 'catalogs/t/', 'ROW_GROUP': 'auto'}}.get(
                what, {'MODE': 'convert', 'SRC_BUCKET': 'panel', 'SRC_KEY': 'upload/a/t.csv'})
    panel.run_ingest(folder, dict(spec, **env), 'me', what)
    second_runs(panel, w)
    return entry(panel, folder)[1:]


def leaves(w, job, files=(('part-00.parquet', b'new rows'),), **report):
    """What a task leaves in its job's folder."""
    for name, data in files:
        w.put('panel', f'jobs/{job}/out/{name}', data)
    w.put('panel', f'jobs/{job}/out/_report.json', json.dumps(dict(
        {'ok': True, 'name': 't', 'mode': 'convert', 'rows': 2, 'ended': 9.0, 'notes': [],
         'files': [{'name': n, 'bytes': len(d)} for n, d in files]}, **report)).encode())


def test_a_result_is_collected_once_with_its_report_last(desk):
    panel, w = desk
    task, job = started(panel, w)
    w.put('cat', 'staging/t/part-07.parquet', b'of an earlier ingest')
    leaves(w, job, files=(('part-00.parquet', b'new rows'), ('part-01.parquet', b'more')))
    w.stopped(task, 0)
    w.did.clear()
    assert collect(panel, w) == [{'collected': True}]
    staged = [d for d in w.did if d[1] == 'cat']
    assert staged[0] == ('delete', 'cat', 'staging/t/part-07.parquet')
    assert sorted(staged[1:3]) == [('copy', 'cat', 'staging/t/part-00.parquet'), ('copy', 'cat', 'staging/t/part-01.parquet')]
    assert staged[3:] == [('put', 'cat', 'staging/t/_report.json')], 'the report goes in last:  until then staging says "not finished"'
    assert w.keys('cat', 'staging/t/') == ['staging/t/_report.json', 'staging/t/part-00.parquet', 'staging/t/part-01.parquet']
    assert staged_report(w)['ok'] is True and w.keys('panel', 'jobs/') == [] and not w.tags.get(('panel', 'upload/a/t.csv'))
    assert [d for d in w.did if d[0] == 'delete'][-1] == ('delete', 'panel', f'jobs/{job}/job.json'), 'the list of what was tagged is the last thing removed'

    # Asked for again, by a view or by the timer, nothing more is done.
    w.did.clear()
    assert collect(panel, w) == [] and panel.collect_job(entry(panel)[0]['id']) == {'collected': False}
    assert not w.did and panel.ingests()[0]['status'] == 'STAGED'


def test_a_collection_that_dies_half_way_is_made_again_and_staging_never_looks_whole_meanwhile(desk):
    panel, w = desk
    task, job = started(panel, w)
    leaves(w, job, files=(('part-00.parquet', b'new rows'), ('part-01.parquet', b'more')))
    w.stopped(task, 0)
    w.failing_copies = 1
    out = collect(panel, w)
    assert out[0]['collected'] is False and 'cut off' in out[0]['error']
    assert staged_report(w)['running'] is True and staged_report(w)['ok'] is False, 'half a result is not a staged table'
    assert panel.ingests()[0]['status'] == 'RUNNING' and panel.converting('t') and w.keys('panel', f'jobs/{job}/out/')
    assert once(second_runs(panel, w)), 'the look above asked for it again'
    assert w.keys('cat', 'staging/t/') == ['staging/t/_report.json', 'staging/t/part-00.parquet', 'staging/t/part-01.parquet']
    assert staged_report(w)['ok'] is True and w.keys('panel', 'jobs/') == [] and panel.ingests()[0]['status'] == 'STAGED'


def test_while_one_run_collects_no_other_does_and_a_result_never_collected_is_given_up(desk, monkeypatch):
    panel, w = desk
    task, job = started(panel, w)
    leaves(w, job)
    w.stopped(task, 0)
    panel.ingests()
    ident = entry(panel)[0]['id']
    panel._note(ident, collecting=panel.time.time(), tries=1)          # a run has it
    w.did.clear()
    assert second_runs(panel, w) == [{'collected': False}] and not w.did
    assert panel.ingests()[0]['status'] == 'RUNNING' and not w.sent, 'and no other is asked for while it may be running'
    # Runs that died without a word:  after the last allowed, the conversion is called failed, and its folder is left to expire.
    panel._note(ident, collecting=1.0, tries=panel.COLLECT_TRIES)
    got = panel.ingests()[0]
    assert got['status'] == 'FAILED' and 'could not be collected' in got['reason'] and not w.sent and not panel.converting('t')


def test_an_older_reading_does_not_undo_a_collection(desk):
    """The list of conversions is written by the view that notices a task has ended and by the run that collects."""
    panel, w = desk
    task, job = started(panel, w)
    leaves(w, job)
    w.stopped(task, 0)
    assert collect(panel, w) == [{'collected': True}]
    w.tasks[task] = 'gone'
    assert panel.ingests()[0]['status'] == 'STAGED' and not w.sent


def test_a_task_that_died_is_called_failed_and_cleaned_up(desk):
    panel, w = desk
    task, job = started(panel, w)
    w.put('panel', f'jobs/{job}/out/part-00.parquet', b'half')
    w.put('cat', 'staging/t/part-07.parquet', b'of an earlier ingest')
    w.stopped(task, 137, 'OutOfMemoryError: Container killed due to memory usage')
    assert collect(panel, w) == [{'collected': True}]
    got = panel.ingests()[0]
    assert got['status'] == 'FAILED' and 'OutOfMemory' in got['reason'] and got['ended']
    assert w.keys('panel', 'jobs/') == [] and not w.tags.get(('panel', 'upload/a/t.csv'))
    assert staged_report(w)['running'] is True and staged_report(w)['ok'] is False, 'what staging says is what the page shows for a task stopped part way'
    assert w.keys('cat', 'staging/t/') == ['staging/t/_report.json', 'staging/t/part-07.parquet'], 'nothing of the dead task was staged'

    # One that vanished from AWS's list with nothing left is "lost", as before.
    task, job = started(panel, w, 'u')
    w.tasks[task] = 'gone'
    assert collect(panel, w) == [{'collected': True}]
    assert panel.ingests()[0]['status'] == 'GONE' and w.keys('panel', 'jobs/') == []


def test_a_task_that_failed_with_a_report_has_its_report_staged_and_nothing_else(desk):
    panel, w = desk
    task, job = started(panel, w)
    w.put('panel', f'jobs/{job}/images/a.fits', b'copied before the failure')
    leaves(w, job, ok=False, error='The index column does not match the positions.', images={'files': 1, 'folder': 'images/t/20261215T120000Z/'})
    w.stopped(task, 1)
    assert collect(panel, w) == [{'collected': True}]
    report = staged_report(w)
    assert report['ok'] is False and 'running' not in report and 'index column' in report['error'] and 'folder' not in report['images']
    assert w.keys('cat', 'staging/t/') == ['staging/t/_report.json'] and not w.keys('cat', 'images/')
    assert panel.ingests()[0]['status'] == 'FAILED' and w.keys('panel', 'jobs/') == []
    # A report that says all went well from a task that AWS says ended badly is not believed.
    task, job = started(panel, w, 'u')
    leaves(w, job)
    w.stopped(task, 1)
    collect(panel, w)
    assert staged_report(w, 'u')['ok'] is False and w.keys('cat', 'staging/u/') == ['staging/u/_report.json']


def test_what_a_task_leaves_is_its_word_and_only_a_tables_own_files_are_taken(desk):
    panel, w = desk
    w.put('cat', 'images/other/20261101T000000Z/a.fits', b"another table's")
    w.put('cat', 'catalogs/private/part-00.parquet', b'p', **{TAG: f'{ROLE}:another'})
    w.put('panel', 'upload/incoming/pics/a.fits', b'fits')
    panel.run_ingest('pics', {'MODE': 'images', 'SRC_BUCKET': 'panel', 'SRC_KEY': 'upload/incoming/pics/'}, 'me', 'ingest')
    second_runs(panel, w)
    _, task, job = entry(panel, 'pics')
    home, final = f'jobs/{job}/', 'images/pics/20261215T120000Z/'
    # A task taken over can leave what it likes in its own folder, its report and its manifest among it.
    leaves(w, job, images={'files': 1, 'images': 1, 'left_out': [], 'folder': 'images/other/20261101T000000Z/'})
    w.put('panel', home + 'out/_access.json', b'{"groups": []}')            # in staging it would become the table's label at a publish
    w.put('panel', home + 'out/sub/part-01.parquet', b'x')
    w.put('panel', home + "out/it's.parquet", b'x')
    w.put('panel', home + 'images/a.fits', b'fits')
    w.put('panel', home + 'images/../../catalogs/t/planted.fits', b'x')
    manifest = json.loads(w.o[('panel', home + 'job.json')])
    manifest['inputs'] += [{'bucket': 'cat', 'key': 'catalogs/private/part-00.parquet'}, {'bucket': 'cat', 'key': 'versions/t/v/a.parquet'}, 'junk']
    w.put('panel', home + 'job.json', json.dumps(manifest).encode())
    w.stopped(task, 0)
    assert collect(panel, w) == [{'collected': True}]
    assert w.keys('cat', 'staging/pics/') == ['staging/pics/_report.json', 'staging/pics/part-00.parquet']
    assert w.keys('cat', 'images/') == ['images/other/20261101T000000Z/a.fits', final + 'a.fits']
    assert not w.keys('cat', 'catalogs/t/') and w.keys('cat', 'catalogs/') == ['catalogs/private/part-00.parquet']
    assert staged_report(w, 'pics')['images']['folder'] == final, "where the files are is the panel's own note, not the report's"
    assert w.tags[('cat', 'catalogs/private/part-00.parquet')] == {TAG: f'{ROLE}:another'}, "another job's tag is not taken off"
    assert w.keys('panel', 'jobs/') == [] and not w.tags.get(('panel', 'upload/incoming/pics/a.fits'))


@pytest.mark.parametrize('spoil, says', [
    (lambda w, out: w.put('panel', out + 'part-01.parquet', b'not in the report'), 'not the files its report lists'),
    (lambda w, out: w.put('panel', out + 'part-00.parquet', b'of another size'), 'not the files its report lists'),
    (lambda w, out: w.o.pop(('panel', out + 'part-00.parquet')), 'not the files its report lists'),
    (lambda w, out: w.put('panel', out + '_report.json', b'[1, 2'), 'cannot be read'),
    (lambda w, out: w.put('panel', out + '_report.json', b' ' * 2_000_001), 'cannot be read'),
])
def test_files_that_are_not_the_ones_the_report_lists_are_not_staged(desk, spoil, says):
    panel, w = desk
    task, job = started(panel, w)
    leaves(w, job)
    spoil(w, f'jobs/{job}/out/')
    w.stopped(task, 0)
    assert collect(panel, w) == [{'collected': True}]
    assert staged_report(w)['ok'] is False and says in staged_report(w)['error']
    assert w.keys('cat', 'staging/t/') == ['staging/t/_report.json'] and panel.ingests()[0]['status'] == 'FAILED'
    assert w.keys('panel', 'jobs/') == []


def test_a_full_test_that_died_is_recorded_as_failed_and_the_last_report_stays(desk):
    panel, w = desk
    panel.save_state('fulltest/t/_report', {'ok': True, 'rows': 5})
    task, job = started(panel, w, what='check')
    assert w.tags[('cat', 'catalogs/t/part-00.parquet')] == {TAG: job} and not w.keys('cat', 'staging/')
    w.stopped(task, 137, 'killed')
    assert collect(panel, w) == [{'collected': True}]
    assert panel.full_test('t') == {'ok': True, 'rows': 5} and not w.keys('cat', 'staging/')
    said = [r['detail'] for r in panel.load_state('record')['entries'] if r['action'] == 'full-test-result']
    assert said == [{'table': 't', 'result': 'FAILED', 'why': 'The test stopped before it could report.'}]
    assert not w.tags[('cat', 'catalogs/t/part-00.parquet')] and w.keys('panel', 'jobs/') == []
    got = panel.ingests()[0]
    assert got['status'] == 'FAILED' and got['reason'] == 'killed'


def test_a_result_is_collected_with_nobody_looking_and_a_served_file_is_moved_without_its_tag(desk):
    panel, w = desk
    assert "ingests()" in inspect.getsource(panel.tick), "the timer looks at the conversions, so a result is collected within minutes"
    # A full test's tag is on the served files while it runs.  A publish, a hide or a removal then copies them:  never with the
    # tag, which the panel may not write in versions/ or hidden/ (World.copy refuses a copy that would take it along).
    task, job = started(panel, w, what='check')
    assert panel.copy_folder('catalogs/t/', 'hidden/t/') == ['part-00.parquet']
    assert ('cat', 'hidden/t/part-00.parquet') not in w.tags


# ---- the roles, in the stack's template ----------------------------------------------------

def _template():
    import yaml

    class Loader(yaml.SafeLoader):
        pass

    def tagged(loader, suffix, node):
        value = (loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode) else
                 loader.construct_sequence(node, deep=True) if isinstance(node, yaml.SequenceNode) else loader.construct_mapping(node, deep=True))
        return {suffix: value}
    Loader.add_multi_constructor('!', tagged)
    return yaml.load(TEMPLATE, Loader)


def _many(x):
    return x if isinstance(x, list) else [x]


def _text(x):
    """A resource or a value as the template writes it:  '${Bucket.Arn}/jobs/*'."""
    return x if isinstance(x, str) else x['Sub'] if 'Sub' in x else '${' + x['GetAtt'] + '}' if 'GetAtt' in x else json.dumps(x)


def _statements(role):
    out = []
    for policy in role['Properties'].get('Policies', []):
        for st in policy['PolicyDocument']['Statement']:
            if isinstance(st, dict) and 'If' in st:
                st = st['If'][1]
            out.append({'effect': st['Effect'], 'actions': _many(st['Action']), 'resources': [_text(r) for r in _many(st['Resource'])],
                        'condition': st.get('Condition')})
    return out


OWN = '${Bucket.Arn}/jobs/${!aws:userid}/*'          # in a !Sub, "${!" is how "${aws:userid}" is written to reach IAM as it stands


def test_the_tasks_role_is_held_to_its_own_job():
    role = _template()['Resources']['IngestTaskRole']
    assert 'ManagedPolicyArns' not in role['Properties'] and len(role['Properties']['Policies']) == 1
    # Without this line IAM reads "${aws:userid}" as those very characters, and the role would allow nothing (or, worse, a folder of that name).
    assert role['Properties']['Policies'][0]['PolicyDocument']['Version'] == '2012-10-17'
    statements = _statements(role)
    assert all(st['effect'] == 'Allow' for st in statements)
    actions = {a for st in statements for a in st['actions']}
    assert actions == {'s3:GetObject', 's3:PutObject', 's3:ListBucket'}, f'no delete, no tagging, nothing else: {actions}'
    seen = set()
    for st in statements:
        for action in st['actions']:
            if action == 's3:PutObject':
                assert st['resources'] == [OWN] and not st['condition'], 'it writes in its own folder and nowhere else'
            elif action == 's3:ListBucket':
                assert st['resources'] == ['${Bucket.Arn}'], 'the catalog bucket is not listed at all'
                assert st['condition'] == {'StringLike': {'s3:prefix': {'Sub': 'jobs/${!aws:userid}/*'}}}
            elif st['resources'] == [OWN]:
                assert not st['condition']
            else:           # every other read:  only an object tagged for this job
                assert st['condition'] == {'StringEquals': {'s3:ExistingObjectTag/aiab-job': '${aws:userid}'}}, st
                assert set(st['resources']) == {'${Bucket.Arn}/upload/*', 'arn:aws:s3:::${CatalogBucket}/${CatalogPrefix}/*'}
            seen.add(action)
            assert not any(r.endswith(':::*') or r == '*' for r in st['resources'])
    assert seen == actions
    block = TEMPLATE[TEMPLATE.index('  IngestTaskRole:'):TEMPLATE.index('  IngestSecurityGroup:')]
    for gone in ('staging/', 'images/', 'state/', 'DeleteObject'):
        assert gone not in block, f'the task no longer has anything to do with {gone}'


def test_the_stand_in_refuses_what_the_role_refuses(panel):  # noqa: F811
    """RoleS3 above is the role in Python:  the task's tests mean something only if the two say the same."""
    w = World(panel)
    w.put('panel', 'upload/a/mine.csv', b'x', **{TAG: JOB})
    w.put('panel', 'upload/a/theirs.csv', b'x', **{TAG: f'{ROLE}:another'})
    w.put('panel', 'upload/a/nobodys.csv', b'x')
    w.put('panel', 'state/ingests.json', b'{}', **{TAG: JOB})               # tagged or not, it is not among the places inputs are
    w.put('cat', 'catalogs/t/a.parquet', b'x', **{TAG: JOB})
    w.put('cat', 'staging/t/a.parquet', b'x', **{TAG: JOB})
    w.put('panel', f'jobs/{ROLE}:another/job.json', b'{}')
    w.put('panel', f'jobs/{JOB}/job.json', b'{}')
    s3 = RoleS3(w, JOB)
    for bucket, key in (('panel', 'upload/a/mine.csv'), ('cat', 'catalogs/t/a.parquet'), ('panel', f'jobs/{JOB}/job.json')):
        s3.get_object(Bucket=bucket, Key=key)
    for bucket, key in (('panel', 'upload/a/theirs.csv'), ('panel', 'upload/a/nobodys.csv'), ('panel', 'state/ingests.json'),
                        ('cat', 'staging/t/a.parquet'), ('panel', f'jobs/{ROLE}:another/job.json')):
        with pytest.raises(PermissionError):
            s3.get_object(Bucket=bucket, Key=key)
    s3.put_object(Bucket='panel', Key=f'jobs/{JOB}/out/x', Body=b'x')
    for bucket, key in (('cat', 'staging/t/x.parquet'), ('cat', 'images/t/x.fits'), ('panel', 'state/fulltest/t/_report.json'),
                        ('panel', f'jobs/{ROLE}:another/out/x'), ('panel', 'upload/a/mine.csv'), ('cat', 'catalogs/t/a.parquet')):
        with pytest.raises(PermissionError):
            s3.put_object(Bucket=bucket, Key=key, Body=b'x')
    with pytest.raises(PermissionError):
        s3.get_paginator('list_objects_v2')
    with pytest.raises(PermissionError):
        s3.delete_object(Bucket='panel', Key=f'jobs/{JOB}/out/x')


def test_the_panels_function_gains_what_preparing_and_collecting_need_and_no_more():
    t = _template()
    statements = _statements(t['Resources']['FunctionRole'])

    def where(action):
        return sorted(r for st in statements if action in st['actions'] for r in st['resources'])
    inputs = ['${Bucket.Arn}/upload/*', 'arn:aws:s3:::${CatalogBucket}/${CatalogPrefix}/*']
    assert where('s3:GetObjectTagging') == inputs and where('s3:PutObjectTagging') == inputs
    assert not [a for st in statements for a in st['actions'] if 'Tagging' in a and a not in ('s3:GetObjectTagging', 's3:PutObjectTagging')]
    assert '${Bucket.Arn}/jobs/*' in where('s3:GetObject') and '${Bucket.Arn}/jobs/*' in where('s3:PutObject')
    assert where('s3:DeleteObject') == sorted(['${Bucket.Arn}/jobs/*', 'arn:aws:s3:::${CatalogBucket}/images/*'] + [
        f'arn:aws:s3:::${{CatalogBucket}}/{area}/*' for area in ('${CatalogPrefix}', 'staging', 'hidden', 'versions')])
    assert 'arn:aws:s3:::${CatalogBucket}/images/*' in where('s3:PutObject')
    assert 'arn:aws:s3:::${CatalogBucket}/images/*' not in where('s3:GetObject'), 'it moves image files in;  it does not read them back'
    listed = [st['condition']['StringLike']['s3:prefix'] for st in statements
              if 's3:ListBucket' in st['actions'] and st['resources'] == ['${Bucket.Arn}']]
    assert 'jobs/*' in listed
    env = t['Resources']['Function']['Properties']['Environment']['Variables']
    assert env['INGEST_ROLE_ID'] == {'GetAtt': 'IngestTaskRole.RoleId'}
    rules = {r['Id']: r for r in t['Resources']['Bucket']['Properties']['LifecycleConfiguration']['Rules']}
    assert rules['jobs-are-temporary']['Prefix'] == 'jobs/' and rules['jobs-are-temporary']['ExpirationInDays'] == 7


def test_the_watch_functions_role_gains_nothing():
    """Its block is, to the character, the one of 15 December 2026 (commit f8a0618), and it is told nothing of the conversion task."""
    at = TEMPLATE.index('  WatchFunctionRole:')
    block = TEMPLATE[at:TEMPLATE.index('  WatchFunctionLogs:')]
    assert hashlib.sha256(block.encode()).hexdigest() == WATCH_ROLE_AS_IT_WAS
    for word in ('jobs/', 'Tagging', 'upload/', 'DeleteObject', 'aws:userid'):
        assert word not in block
    env = _template()['Resources']['WatchFunction']['Properties']['Environment']['Variables']
    assert sorted(env) == ['ALERT_TOPIC', 'LOG_BUCKET', 'SERVICE_STACK', 'STATE_BUCKET']


WATCH_ROLE_AS_IT_WAS = 'b33d0378878266e3225822299d22893a3bf88ec31e58e84eac370f9421bcdd0e'
