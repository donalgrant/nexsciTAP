# Copyright (c) 2020, Caltech IPAC.
# This code is released with a BSD 3-clause license. License information is at
#   https://github.com/Caltech-IPAC/nexsciTAP/blob/master/LICENSE

"""
The control panel's functions:  views (stage 1) and controls (stage 2).

One Lambda function answers every "/api/<view>" request of the panel page,
carries out the controls sent to "/api/control", and on a timer runs the
canary and keeps the standby schedule.

Views read the service's records.  Controls change four things and no
others:  how many tasks the service runs (none is standby), what the load
balancer answers while there are none, which image is tagged "live", and
whether a build is started.  An async job is stopped by asking the service
itself, as any TAP client may.  Every control used is written to a record.

Views:  status, load, activity, jobs, datasets, columns, ingestlog, cost,
components, logs, record.
Controls:  tasks, settle, schedule, rebuild, rollback, abort, and for
datasets (stage 3):  upload, ingest, describe, publish, discard, hide,
unhide, remove, restore.

Datasets move between five areas of the catalog bucket.  The service reads
only the first:

    catalogs/<folder>/            what the service serves
    staging/<folder>/             a converted table and its report, awaiting a decision
    hidden/<folder>/              a table taken out of the service, kept whole
    versions/<folder>/<when>/     what a folder held before it was replaced or removed

Uploads arrive in the panel's own bucket, under upload/, and are converted
by a one-off Fargate task (tools/ingest_task.py in the service's image).
The panel never deletes a served table:  "remove" moves it to versions/.

Environment:

    SERVICE_STACK   name of the service's CloudFormation stack (also its
                    ECS cluster and service, and "/ecs/<name>" its log group)
    SERVICE_URL     the service's public address, https://...
    PANEL_SECRET    value of the X-Panel-Secret header that lets these
                    functions through the service's access check
    CATALOG_BUCKET, CATALOG_PREFIX   where the catalogs are
    STATE_BUCKET    the panel's bucket
    ECR_PREFIX      image repositories are <prefix>-tap, -proxy, -firefly
    BUILD_PROJECT   the service's CodeBuild project
    TASK_CAP        most tasks the panel will ever ask for
    INGEST_CLUSTER, INGEST_TASKDEF, INGEST_SUBNETS, INGEST_SG, INGEST_LOGS
                    where and how the one-off conversion task runs
    SIGN_IN         "required" (the default) or "off"
    SIGN_IN_HOST, SIGN_IN_CLIENT, SIGN_IN_RETURN
                    the Cognito sign-in pages, the page's client id there,
                    and the panel address they return to

Watching (stage 4).  On each run of the timer a set of rules is checked
against the service's records (the watch_* functions), and a rule that
starts or stops failing sends a message to the alert topic.  A second
entry point, watch_handler, is a separate Lambda function with the same
code that does two things only:  hand out a digest of the last day and take
in a report on it.  It exists so that whoever reviews the logs each day can
be given the right to call it and nothing else.

Sign-in.  The page sends the browser to Cognito's sign-in pages, comes back
with an access token, and sends it with every request in the X-Panel-Token
header (the Authorization header is taken: CloudFront signs its requests to
this function with it).  Each request's token is checked by asking Cognito
whose it is, so a token that has expired, or whose user was removed or
signed out everywhere, stops working at once.  "/api/config", which tells
the page where to sign in, is the one request answered without a token.
"""

import copy
import csv
import hashlib
import html
import io
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import boto3
from botocore.exceptions import ClientError

STACK = os.environ.get('SERVICE_STACK', '')
SERVICE_URL = os.environ.get('SERVICE_URL', '').rstrip('/')
SECRET = os.environ.get('PANEL_SECRET', '')
CATALOG_BUCKET = os.environ.get('CATALOG_BUCKET', '')
CATALOG_PREFIX = os.environ.get('CATALOG_PREFIX', 'catalogs').strip('/')
STATE_BUCKET = os.environ.get('STATE_BUCKET', '')
ECR_PREFIX = os.environ.get('ECR_PREFIX', 'aiab')
BUILD_PROJECT = os.environ.get('BUILD_PROJECT', '')
TASK_CAP = int(os.environ.get('TASK_CAP', '3'))
LOG_GROUP = '/ecs/' + STACK
INGEST_CLUSTER = os.environ.get('INGEST_CLUSTER', '')
INGEST_TASKDEF = os.environ.get('INGEST_TASKDEF', '')
INGEST_SUBNETS = [x for x in os.environ.get('INGEST_SUBNETS', '').split(',') if x]
INGEST_SG = os.environ.get('INGEST_SG', '')
INGEST_LOGS = os.environ.get('INGEST_LOGS', '')
SIGN_IN = os.environ.get('SIGN_IN', 'required') != 'off'
SIGN_IN_HOST = os.environ.get('SIGN_IN_HOST', '')
SIGN_IN_CLIENT = os.environ.get('SIGN_IN_CLIENT', '')
SIGN_IN_POOL = os.environ.get('SIGN_IN_POOL', '')
SIGN_IN_RETURN = os.environ.get('SIGN_IN_RETURN', '')
ALERT_TOPIC = os.environ.get('ALERT_TOPIC', '')
LOG_BUCKET = os.environ.get('LOG_BUCKET', '')

HERE = os.path.dirname(os.path.abspath(__file__))

_clients = {}


def aws(name, region=None):
    key = (name, region)
    if key not in _clients:
        _clients[key] = boto3.client(name, region_name=region) if region else boto3.client(name)
    return _clients[key]


def now():
    return datetime.now(timezone.utc)


# ---- the panel's own state ------------------------------------------------

def load_state(name, default=None):
    try:
        body = aws('s3').get_object(Bucket=STATE_BUCKET, Key=f'state/{name}.json')['Body'].read()
        return json.loads(body)
    except (ClientError, ValueError):
        return default


def save_state(name, value):
    aws('s3').put_object(Bucket=STATE_BUCKET, Key=f'state/{name}.json',
                         Body=json.dumps(value).encode(), ContentType='application/json')


def change_state(name, change, default=None, tries=12):
    """
    Read a stored value, change it and store it, so that no other change made
    meanwhile is lost.  change(value) returns the new value, or None to leave
    it as it is.  The write goes through only if the stored object is still
    the one that was read; if another run of this function wrote first, read
    again and repeat.  (Every list here is one object that several runs append
    to.  Before this, six publishes started in 40 s lost the note of one's
    ending, on 20 November 2026.)  Returns the value as stored.
    """
    import random
    s3, key = aws('s3'), f'state/{name}.json'
    for attempt in range(tries):
        try:
            got = s3.get_object(Bucket=STATE_BUCKET, Key=key)
            value, guard = json.loads(got['Body'].read()), {'IfMatch': got['ETag']}
        except ValueError:
            value, guard = copy.deepcopy(default), {'IfMatch': got['ETag']}
        except ClientError as e:
            if (getattr(e, 'response', None) or {}).get('Error', {}).get('Code') not in ('NoSuchKey', '404'):
                raise
            value, guard = copy.deepcopy(default), {'IfNoneMatch': '*'}
        new = change(value)
        if new is None:
            return value
        try:
            s3.put_object(Bucket=STATE_BUCKET, Key=key, Body=json.dumps(new).encode(),
                          ContentType='application/json', **guard)
            return new
        except ClientError as e:
            code = (getattr(e, 'response', None) or {}).get('Error', {}).get('Code')
            if code not in ('PreconditionFailed', 'ConditionalRequestConflict', '412', '409'):
                raise
            time.sleep(random.uniform(0.02, 0.1) * (attempt + 1))
        except Exception as e:
            # An AWS library too old to know the condition: write as before, and say so in the log.
            if type(e).__name__ != 'ParamValidationError':
                raise
            print(f'change_state: conditional writes are not available here ({e!r}); {name} was written without one')
            save_state(name, new)
            return new
    raise RuntimeError(f'The stored {name} kept changing;  it could not be updated in {tries} tries.')


def cached(name, max_age, make):
    """A stored answer if it is young enough, else a new one, stored."""
    held = load_state(name)
    if held and time.time() - held.get('at', 0) < max_age:
        return held
    try:
        value = make()
    except Exception as e:
        if held:                    # an old answer beats none
            held['stale'] = str(e)[:300]
            return held
        raise
    value['at'] = time.time()
    save_state(name, value)
    return value


# ---- asking the service ---------------------------------------------------

class ServiceError(Exception):
    pass


def service(path, data=None, timeout=30):
    """A request to the service's TAP through the panel's door; (status, text).  POST when data is given."""
    if not SECRET:
        raise ServiceError('The panel has no way into the service yet (no panel secret set).')
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(SERVICE_URL + '/TAP' + path, data=body,
                                 headers={'X-Panel-Secret': SECRET, 'User-Agent': 'aiab-panel'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8', 'replace')
    except Exception as e:
        raise ServiceError(f'No answer from the service: {e}')


def tap(query, timeout=50, anonymous=False):
    """
    Run a sync query on the service through the panel's door; rows as dicts, seconds taken.
    The panel sees every table, private ones too;  anonymous, it asks as nobody in particular.
    """
    if not SECRET:
        raise ServiceError('The panel has no way into the service yet (no panel secret set).')

    url = SERVICE_URL + '/TAP/sync?' + urllib.parse.urlencode({'QUERY': query, 'FORMAT': 'csv'})
    headers = {'X-Panel-Secret': SECRET, 'User-Agent': 'aiab-panel'}
    if anonymous:
        headers['X-Panel-Anonymous'] = '1'
    req = urllib.request.Request(url, headers=headers)
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = r.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        if e.code == 403:
            raise ServiceError('The service refused the panel (403).  Its access check does not know the panel yet.')
        raise ServiceError(f'The service answered {e.code}.')
    except Exception as e:
        raise ServiceError(f'No answer from the service: {e}')
    took = time.time() - started

    if text.lstrip().startswith('<'):
        raise ServiceError('The service returned an error document instead of a table.')
    return list(csv.DictReader(io.StringIO(text))), took


def service_get(path, params, n=65536, timeout=40, anonymous=False):
    """(status, the first n bytes of the answer) for a GET on the service through the panel's door;  anonymous, as nobody in particular."""
    if not SECRET:
        raise ServiceError('The panel has no way into the service yet (no panel secret set).')
    url = SERVICE_URL + path + ('?' + urllib.parse.urlencode(params) if params else '')
    headers = {'X-Panel-Secret': SECRET, 'User-Agent': 'aiab-panel'}
    if anonymous:
        headers['X-Panel-Anonymous'] = '1'
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(n)
    except urllib.error.HTTPError as e:
        return e.code, e.read(n)
    except Exception as e:
        raise ServiceError(f'No answer from the service: {e}')


IMAGE_TABLES_ASKED = 2                  # collections whose image endpoints the canary tries on every run


def image_canary(table):
    """
    The image endpoints, tried on one image of a collection:  its links,
    a small cutout of it, a small preview of it, and the image search
    finding it.  The image is the collection's smallest file, so a run
    costs little.  A cutout and a first preview read the file where the
    table says it is, so a collection whose files are at another archive
    fails here when that archive does not answer, which is the point.
    {'ok', 'got' (how many of the four answered rightly), 'expected': 4, 'error'}.
    """
    if not re.fullmatch(r'\w+', table or ''):
        raise ServiceError('not a table name')
    # The smallest file that can be read in part.  A file compressed whole (gzip, fpack) is rightly refused a
    # cutout and a preview, so it is no test of them:  the smallest file of COSMOS is one, and the canary
    # failed on it (seen 11 December 2026).  A collection of nothing else is asked for its links and found.
    part = ("AND access_url NOT LIKE '%.gz' AND access_url NOT LIKE '%.fz' "
            "AND (access_format IS NULL OR access_format NOT IN ('application/gzip', 'application/x-fits-fpack')) ")
    packed = False
    rows, _ = tap(f'SELECT TOP 1 obs_publisher_did, s_ra, s_dec, s_fov FROM {table} '
                  f'WHERE s_region IS NOT NULL {part}ORDER BY access_estsize, obs_publisher_did', timeout=40)
    if not rows:
        packed = True
        rows, _ = tap(f'SELECT TOP 1 obs_publisher_did, s_ra, s_dec, s_fov FROM {table} '
                      'WHERE s_region IS NOT NULL ORDER BY access_estsize, obs_publisher_did', timeout=40)
    if not rows:
        raise ServiceError('the table has no image with a footprint')
    ident, lon, lat = rows[0]['obs_publisher_did'], float(rows[0]['s_ra']), float(rows[0]['s_dec'])
    radius = max(1e-4, min(0.002, float(rows[0]['s_fov'] or 0.02) / 10))
    asked = (
        ('links', '/datalink/links', {'ID': ident}, lambda b: b'#this' in b and b'#cutout' in b),
        ('cutout', '/soda/sync', {'ID': ident, 'CIRCLE': f'{lon!r} {lat!r} {radius!r}'}, lambda b: b.startswith(b'SIMPLE  =')),
        ('preview', '/preview/image', {'ID': ident, 'SIZE': '64'}, lambda b: b.startswith(b'\x89PNG')),
        ('image search', '/sia/query', {'POS': f'CIRCLE {lon!r} {lat!r} {radius!r}', 'ID': ident, 'MAXREC': '5'},
         lambda b: ident.encode() in b and b'<TR>' in b),
    )
    if packed:
        asked = (('links', '/datalink/links', {'ID': ident}, lambda b: b'#this' in b), asked[3])
    good, wrong = 0, []
    for name, path, params, right in asked:
        try:
            status, body = service_get(path, params)
            if status == 200 and right(body):
                good += 1
            else:
                wrong.append(f'{name}:  status {status}' + ('' if status != 200 else ', and not the answer expected'))
        except ServiceError as e:
            wrong.append(f'{name}:  {str(e)[:120]}')
    out = {'ok': not wrong, 'got': good, 'expected': len(asked)}
    if wrong:
        out['error'] = ';  '.join(wrong)[:300]
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None                     # a redirect is followed by hand, below, without the panel's secret


FILE_BLOCK = 2880                       # one FITS block:  what the canary reads of a file


def fetch_start(url, n, timeout=40):
    """
    The first n bytes of the file at an address a table gives, and the size
    of the whole file; (bytes, size or None).  The service answers for a
    file it holds with a redirect to the bucket, signed for the range asked
    for:  that is followed here, with the same range and nothing else, so
    the panel's secret goes to the service and nowhere beyond it.
    """
    if not re.match(r'https?://', url or ''):
        raise ServiceError('The address is not an http or https one.')
    opener = urllib.request.build_opener(_NoRedirect)
    for hop in range(4):
        headers = {'Range': f'bytes=0-{n - 1}', 'User-Agent': 'aiab-panel'}
        if hop == 0 and SECRET and SERVICE_URL and url.startswith(SERVICE_URL + '/'):
            headers['X-Panel-Secret'] = SECRET
        try:
            with opener.open(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
                data = r.read(n)
                total = r.headers.get('Content-Range', '').rsplit('/', 1)[-1] if r.status == 206 else r.headers.get('Content-Length', '')
                return data, int(total) if total.isdigit() else None
        except urllib.error.HTTPError as e:
            where = e.headers.get('Location') if e.code in (301, 302, 303, 307, 308) else None
            if not where:
                raise ServiceError(f'The address answered {e.code}.')
            url = urllib.parse.urljoin(url, where)
            if not re.match(r'https?://', url):
                raise ServiceError('The address redirects to something that is not http or https.')
        except ServiceError:
            raise
        except Exception as e:
            raise ServiceError(f'No answer from the address: {e}')
    raise ServiceError('The address redirects too many times.')


def file_seen(expect, whole=True):
    """
    Fetch the file an ingest chose (tools/ingest_task.py, check_file) by the
    address the table gives for it, and compare:  its size, and the SHA-256
    of its first bytes (as many as the ingest read) or, for the canary, of
    its first block.  What was seen, with 'ok'.
    """
    n = expect['bytes'] if whole else min(FILE_BLOCK, expect['bytes'])
    want = expect['sha256'] if whole else expect.get('head')
    try:
        data, size = fetch_start(expect['url'], n)
    except ServiceError as e:
        return {'ok': False, 'problem': str(e)[:200]}
    seen = {'size': size, 'read': len(data), 'same': hashlib.sha256(data).hexdigest() == want}
    seen['ok'] = bool(seen['same'] and size == expect['size'])
    return seen


def file_said(expect, seen):
    """A sentence on a file check."""
    name = expect.get('file') or expect['url'].rsplit('/', 1)[-1]
    if seen.get('problem'):
        return f"{name} could not be fetched:  {seen['problem']}"
    if seen.get('ok'):
        return (f"{name} was fetched by the address the table gives:  {expect['size']:,} bytes, and its first "
                f"{seen.get('read', 0):,} are the bytes the ingest read.")
    return (f"{name} is not the file the ingest read:  the ingest saw {expect['size']:,} bytes, the address gives "
            f"{(seen.get('size') or 0):,}, and its first {seen.get('read', 0):,} bytes " + ('agree.' if seen.get('same') else 'differ.'))


# ---- views ----------------------------------------------------------------

def ecs_service():
    r = aws('ecs').describe_services(cluster=STACK, services=[STACK])
    if not r['services']:
        raise RuntimeError(f'No ECS service named {STACK}')
    return r['services'][0]


def view_status(params):
    svc = ecs_service()
    canary = load_state('canary', {})
    last = canary.get('last')

    desired, running = svc['desiredCount'], svc['runningCount']
    if desired == 0:
        state = 'standby'
    elif running == 0:
        state = 'starting'          # asked for, not yet up; 'failing' is for a service that is up and wrong
    elif last and last.get('ok') is False and time.time() - last.get('at', 0) < 900:
        state = 'failing'
    else:
        state = 'running'

    deployments = [{
        'status': d['status'], 'rollout': d.get('rolloutState', ''), 'running': d['runningCount'],
        'desired': d['desiredCount'], 'created': d['createdAt'].timestamp(),
        'taskDefinition': d['taskDefinition'].split('/')[-1],
    } for d in svc.get('deployments', [])]

    events = [{'at': e['createdAt'].timestamp(), 'message': e['message']} for e in svc.get('events', [])[:8]]

    history = canary.get('history', [])
    day = [h for h in history if time.time() - h['at'] < 86400]

    paused = None
    try:
        paused = is_paused()
    except ClientError:
        pass
    if state == 'running' and paused:
        state = 'starting'          # a task is up, but users still get the paused page

    try:
        notice = banner()
    except Exception as e:
        print(f'banner: {e!r}')
        notice = {'error': str(e)[:200]}

    return {
        'state': state, 'desired': desired, 'running': running, 'pending': svc.get('pendingCount', 0),
        'banner': notice, 'bannerMost': BANNER_MOST,
        'taskCap': TASK_CAP, 'serviceUrl': SERVICE_URL, 'paused': paused,
        'schedule': load_state('schedule', dict(DEFAULT_SCHEDULE)), 'scheduleNow': scheduled_state(),
        'canaryTables': [{'table': k, **v} for k, v in sorted(load_state('canary_tables', {}).items())],
        'canary': {'last': last, 'history': history[-72:],
                   'day': {'runs': len(day), 'failed': sum(1 for h in day if h['ok'] is False),
                           'skipped': sum(1 for h in day if h['ok'] is None)},
                   'door': bool(SECRET)},
        'deployments': deployments, 'events': events,
    }


def metric(i, namespace, name, dims, stat, period):
    return {'Id': f'm{i}', 'ReturnData': True, 'MetricStat': {
        'Metric': {'Namespace': namespace, 'MetricName': name,
                   'Dimensions': [{'Name': k, 'Value': v} for k, v in dims.items()]},
        'Period': period, 'Stat': stat}}


def service_resources(max_age=3600):
    def make():
        out = {}
        pages = aws('cloudformation').get_paginator('list_stack_resources').paginate(StackName=STACK)
        for page in pages:
            for r in page['StackResourceSummaries']:
                out[r['LogicalResourceId']] = r['PhysicalResourceId']
        return {'ids': out}
    return cached('resources', max_age, make)['ids']


def view_load(params):
    hours = max(1, min(int(params.get('hours', '24')), 168))
    period = 300 if hours <= 24 else 3600
    ids = service_resources()

    lb = ids.get('LoadBalancer', '').split('loadbalancer/')[-1]
    tg = 'targetgroup/' + ids.get('TargetGroup', '').split('targetgroup/')[-1]
    ecs = {'ClusterName': STACK, 'ServiceName': STACK}
    alb = {'LoadBalancer': lb}

    want = [
        ('cpu', 'AWS/ECS', 'CPUUtilization', ecs, 'Average'),
        ('cpuMax', 'AWS/ECS', 'CPUUtilization', ecs, 'Maximum'),
        ('memory', 'AWS/ECS', 'MemoryUtilization', ecs, 'Average'),
        ('memoryMax', 'AWS/ECS', 'MemoryUtilization', ecs, 'Maximum'),
        ('requests', 'AWS/ApplicationELB', 'RequestCount', alb, 'Sum'),
        ('responseP50', 'AWS/ApplicationELB', 'TargetResponseTime', alb, 'p50'),
        ('responseP95', 'AWS/ApplicationELB', 'TargetResponseTime', alb, 'p95'),
        ('errors5xx', 'AWS/ApplicationELB', 'HTTPCode_Target_5XX_Count', alb, 'Sum'),
        ('gateway5xx', 'AWS/ApplicationELB', 'HTTPCode_ELB_5XX_Count', alb, 'Sum'),
        ('refused429', 'AWS/ApplicationELB', 'HTTPCode_Target_4XX_Count', alb, 'Sum'),
        ('healthy', 'AWS/ApplicationELB', 'HealthyHostCount', {'LoadBalancer': lb, 'TargetGroup': tg}, 'Minimum'),
    ]

    end = now().replace(second=0, microsecond=0)
    r = aws('cloudwatch').get_metric_data(
        MetricDataQueries=[metric(i, ns, name, dims, stat, period) for i, (_, ns, name, dims, stat) in enumerate(want)],
        StartTime=end - timedelta(hours=hours), EndTime=end, ScanBy='TimestampAscending')

    series = {}
    for res in r['MetricDataResults']:
        key = want[int(res['Id'][1:])][0]
        series[key] = [[t.timestamp(), round(v, 4)] for t, v in zip(res['Timestamps'], res['Values'])]

    work = None
    fs = ids.get('WorkFileSystem')
    if fs:
        try:
            d = aws('efs').describe_file_systems(FileSystemId=fs)['FileSystems'][0]
            work = {'bytes': d['SizeInBytes']['Value']}
        except ClientError:
            pass

    params_now = stack_parameters()
    try:
        sent = volume_sent(params_now)
    except Exception as e:
        print(f'volume sent: {e!r}')
        sent = {'error': str(e)[:200]}
    return {'hours': hours, 'period': period, 'series': series, 'workArea': work, 'sent': sent,
            'firewall': firewall(hours, period, end),
            'limitsStatus': (load_state('stack') or {}).get('status'),
            'limitsUndone': (load_state('stack') or {}).get('undone'),
            'limits': {k: params_now.get(k) for k in
                       ('ClientLimit', 'AsyncLimit', 'AsyncClientLimit', 'TotalLimit', 'FireflyLimit', 'FireflyAsyncLimit', 'FireflyUserLimit', 'FireflyUserAsyncLimit',
                        'QueryMemory', 'QueryTimeout', 'MaxRecLimit', 'DownloadLimit', 'FireflyDownloadLimit',
                        'TotalDownloadLimit', 'ResultSize', 'ProcessMemory', 'WorkAreaAlarmGB', 'CutoutSize', 'PreviewSize')}}


SHARED_CLIENT = '127.0.0.1'         # Firefly, asking from inside the task for all of its users
VOLUME_COUNTED = 4096               # the service leaves smaller answers out of a client's count (TAP/volume.py)


def size_bytes(text):
    """'20GB' as a number of bytes; 0 for no cap or anything unreadable."""
    m = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(KB|MB|GB|TB)?', str(text or '').strip().upper())
    return int(float(m.group(1)) * {None: 1, 'KB': 1e3, 'MB': 1e6, 'GB': 1e9, 'TB': 1e12}[m.group(2)]) if m else 0


def volume_sent(settings, records=None):
    """
    What each client was sent in the last day, against the cap on it:
    {'cap', 'sharedCap', 'clients': [{'client', 'bytes', 'cap', 'share'}]},
    the most first.  Added up from the service's request records, leaving out
    the small answers the service leaves out, so it is close to the
    service's own count and not that count itself, which is kept in the
    work area where the panel cannot read.
    """
    cap, shared = size_bytes(settings.get('DownloadLimit')), size_bytes(settings.get('FireflyDownloadLimit'))
    since = time.time() - 86400
    totals = {}
    for r in (query_records(24) if records is None else records):
        n = r.get('bytes') or 0
        if n >= VOLUME_COUNTED and r.get('t', 0) >= since:
            c = r.get('client', '?')
            totals[c] = totals.get(c, 0) + n
    rows = []
    for c, n in sorted(totals.items(), key=lambda kv: -kv[1])[:15]:
        limit = shared if c == SHARED_CLIENT else cap
        rows.append({'client': 'Firefly (all its users)' if c == SHARED_CLIENT else c, 'bytes': n, 'cap': limit,
                     'share': round(n / limit, 4) if limit else None})
    return {'cap': cap, 'sharedCap': shared, 'clients': rows}


FIREWALL_REGION = 'us-east-1'       # the only region CloudFront reads web ACLs from


def firewall_name():
    """The web ACL in front of the service, from the service stack's WebAclArn; '' if it has none."""
    arn = stack_parameters().get('WebAclArn') or ''
    parts = arn.split('/')
    return parts[-2] if len(parts) >= 3 and ':wafv2:' in arn else ''


def firewall(hours, period, end):
    """
    The rate limit in front of the service (deploy/fargate/waf.yaml): its
    settings and what it let through, refused and counted.  None when the
    service has no web ACL; an 'error' when it has one that cannot be read,
    which must not take the rest of the Load view with it.
    """
    name = firewall_name()
    if not name:
        return None
    out = {'name': name}
    try:
        def make():
            # The web ACL and its stack have the same name (the template names it so).
            st = aws('cloudformation', FIREWALL_REGION).describe_stacks(StackName=name)['Stacks'][0]
            return {'params': {p['ParameterKey']: p.get('ParameterValue', '') for p in st.get('Parameters', [])},
                    'status': st['StackStatus'],
                    'undone': undone(aws('cloudformation', FIREWALL_REGION), name, st['StackStatus'])}
        held = stack_state(make, 'firewall')
        settings = held['params']
        out.update(status=held.get('status'), undone=held.get('undone'), limit=int(settings.get('RateLimit') or 0), overallLimit=int(settings.get('OverallLimit') or 0),
                   mode=settings.get('Mode') or '', managed=settings.get('ManagedRules') or '',
                   overallMode=settings.get('OverallMode') or '')
        want = [('allowed', 'AllowedRequests', 'ALL'), ('refused', 'BlockedRequests', f'{name}-PerAddress'),
                ('overAddress', 'CountedRequests', f'{name}-PerAddress'), ('overAll', 'CountedRequests', f'{name}-Overall')]
        r = aws('cloudwatch', FIREWALL_REGION).get_metric_data(
            MetricDataQueries=[metric(i, 'AWS/WAFV2', m, {'WebACL': name, 'Rule': rule}, 'Sum', period)
                               for i, (_, m, rule) in enumerate(want)],
            StartTime=end - timedelta(hours=hours), EndTime=end, ScanBy='TimestampAscending')
        out['series'] = {want[int(res['Id'][1:])][0]: [[t.timestamp(), round(v, 4)] for t, v in zip(res['Timestamps'], res['Values'])]
                         for res in r['MetricDataResults']}
    except Exception as e:
        print(f'firewall: {e!r}')
        out['error'] = str(e)[:200]
        return out
    out['blocked'] = blocked_addresses(settings.get('BlockedAddresses'))
    out['canBlock'] = 'BlockedAddresses' in settings
    out['refusedAddresses'] = refused_by_firewall(load_state('watch', {}))
    try:
        out['sampled'] = sampled_refusals(name)
    except Exception as e:
        print(f'firewall samples: {e!r}')
        out['sampledError'] = str(e)[:200]
    try:
        out['rules'] = firewall_rules(name, hours, end)
    except Exception as e:                  # the rate limit's numbers are still worth showing
        print(f'firewall rules: {e!r}')
        out['rulesError'] = str(e)[:200]
    return out


def firewall_lately(minutes):
    """
    What the firewall's rate rules did in the last minutes: {'refused',
    'overAll', 'who'}, or None when the service has no firewall.  'who' is
    the addresses among its sampled refusals, the busiest first, which may
    be empty: the samples are a courtesy of AWS's, not a count.
    """
    name = firewall_name()
    if not name:
        return None
    end = now().replace(second=0, microsecond=0)
    want = [('refused', 'BlockedRequests', f'{name}-PerAddress'), ('overAll', 'CountedRequests', f'{name}-Overall')]
    r = aws('cloudwatch', FIREWALL_REGION).get_metric_data(
        MetricDataQueries=[metric(i, 'AWS/WAFV2', m, {'WebACL': name, 'Rule': rule}, 'Sum', 300)
                           for i, (_, m, rule) in enumerate(want)],
        StartTime=end - timedelta(minutes=minutes), EndTime=end)
    out = {want[int(res['Id'][1:])][0]: int(sum(res['Values'])) for res in r['MetricDataResults']}
    out['who'] = []
    if out.get('refused'):
        try:
            rows = sampled_refusals(name, ['PerAddress'], minutes)
            out['who'] = [x['address'] for x in rows]
        except Exception as e:
            print(f'firewall samples: {e!r}')
    return out


def firewall_verdict(seen):
    """(failing?, what was seen) for the firewall's rule."""
    refused, over = seen.get('refused', 0), seen.get('overAll', 0)
    parts = []
    if refused:
        who = seen.get('who') or []
        parts.append(f'{refused} requests refused for their rate in the last 15 minutes'
                     + (f', from {", ".join(who[:3])}' if who else ''))
    if over:
        parts.append(f'{over} requests counted over the overall mark')
    return bool(parts), ';  '.join(parts) or 'nothing refused for its rate'


FIREWALL_RULES = ('Blocked', 'PerAddress', 'BadReputation', 'KnownBadInputs', 'Common')
SAMPLE_WINDOW = 180         # minutes: as far back as AWS keeps samples


def web_acl_arn():
    return stack_parameters().get('WebAclArn') or ''


def sampled_refusals(name, rules=FIREWALL_RULES, minutes=SAMPLE_WINDOW):
    """
    Whom the firewall refused in the last minutes (three hours at most), by
    its samples: [{'address', 'rule', 'count', 'last', 'uri'}], the most
    sampled first.  AWS keeps up to 500 samples for a rule, so the counts
    say who and why, not how many.
    """
    from concurrent.futures import ThreadPoolExecutor
    waf = aws('wafv2', FIREWALL_REGION)
    end = now()
    window = {'StartTime': end - timedelta(minutes=min(minutes, SAMPLE_WINDOW)), 'EndTime': end}

    def one(rule):
        try:
            return rule, waf.get_sampled_requests(WebAclArn=web_acl_arn(), RuleMetricName=f'{name}-{rule}',
                                                  Scope='CLOUDFRONT', TimeWindow=window, MaxItems=500).get('SampledRequests', [])
        except ClientError as e:
            print(f'firewall samples of {rule}: {e!r}')
            return rule, []
    rows = {}
    with ThreadPoolExecutor(max_workers=len(rules)) as pool:
        for rule, samples in pool.map(one, rules):
            for x in samples:
                if x.get('Action') != 'BLOCK':
                    continue
                req = x.get('Request') or {}
                within = x.get('RuleNameWithinRuleGroup') or ''
                key = (req.get('ClientIP', '?'), rule + (': ' + within.split('#')[-1] if within else ''))
                row = rows.setdefault(key, {'address': key[0], 'rule': key[1], 'count': 0, 'last': 0, 'uri': ''})
                row['count'] += 1
                at = x['Timestamp'].timestamp() if x.get('Timestamp') else 0
                if at >= row['last']:
                    row['last'], row['uri'] = at, (req.get('URI') or '')[:80]
    return sorted(rows.values(), key=lambda x: -x['count'])[:40]


