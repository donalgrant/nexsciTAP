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


def blocked_addresses(text):
    return [a for a in (text or '').split(',') if a]


def firewall_rules(name, hours, end):
    """
    What AWS's rule sets on the web ACL matched in the period, one entry for
    each rule that matched anything: [{'set', 'rule', 'refused', 'counted'}],
    the busiest first.  CloudWatch has a metric only for a rule that has
    matched, so the rules are found by a search and not from a list.
    """
    period = max(300, int(hours * 3600))
    def search(i, what):
        return {'Id': i, 'ReturnData': True, 'Expression':
                "SEARCH('{AWS/WAFV2,ManagedRuleGroup,ManagedRuleGroupRule,WebACL} "
                f'WebACL="{name}" MetricName="{what}"\', \'Sum\', {period})'}
    r = aws('cloudwatch', FIREWALL_REGION).get_metric_data(
        MetricDataQueries=[search('refused', 'BlockedRequests'), search('counted', 'CountedRequests')],
        StartTime=end - timedelta(hours=hours), EndTime=end)
    return rule_totals(r['MetricDataResults'])


def rule_totals(results):
    """The search's results as rows.  A result's label is 'set rule metric' (CloudWatch's default for a search)."""
    rows = {}
    for res in results:
        words = (res.get('Label') or '').split()
        if len(words) < 2 or res.get('Id') not in ('refused', 'counted'):
            continue
        total = int(round(sum(res.get('Values') or [])))
        if total:
            row = rows.setdefault((words[0], words[1]), {'set': words[0].replace('AWSManagedRules', ''), 'rule': words[1],
                                                         'refused': 0, 'counted': 0})
            row[res['Id']] += total
    return sorted(rows.values(), key=lambda x: -(x['refused'] + x['counted']))


def stack_parameters():
    def make():
        st = aws('cloudformation').describe_stacks(StackName=STACK)['Stacks'][0]
        return {'params': {p['ParameterKey']: p.get('ParameterValue', '') for p in st.get('Parameters', [])},
                'status': st['StackStatus'], 'undone': undone(aws('cloudformation'), STACK, st['StackStatus']),
                'updated': (st.get('LastUpdatedTime') or st['CreationTime']).timestamp()}
    return stack_state(make)['params']


def undone(cf, stack, status):
    """Why a stack's last change was undone, if it was: CloudFormation's first complaint."""
    if 'ROLLBACK' not in status:
        return None
    try:
        events = cf.describe_stack_events(StackName=stack)['StackEvents'][:40]
        last = next((i for i, e in enumerate(events) if e['ResourceStatus'] == 'UPDATE_IN_PROGRESS'
                     and e.get('ResourceType') == 'AWS::CloudFormation::Stack'), len(events))
        why = [e.get('ResourceStatusReason') for e in events[:last] if e.get('ResourceStatusReason')
               and ('FAILED' in e['ResourceStatus'] or e['ResourceStatus'] == 'UPDATE_ROLLBACK_IN_PROGRESS')]
        return {'at': events[0]['Timestamp'].timestamp(), 'why': (why[-1] if why else '')[:400]}
    except Exception as e:
        print(f'undone: {e!r}')
        return {'at': time.time(), 'why': ''}


def stack_state(make=None, name='stack'):
    """A stack's settings and status, kept five minutes; looked at again every 15 s while it is being changed."""
    held = cached(name, 300, make)
    if not str(held.get('status', '')).endswith('_COMPLETE'):
        held = cached(name, 15, make)
    return held


QUERY_WORD = 'TAPQ'
VERSION_WORD = 'TAPV'


def log_events(pattern, since, limit=20000, stream_prefix=None):
    kw = {'logGroupName': LOG_GROUP, 'startTime': int(since * 1000), 'filterPattern': pattern}
    if stream_prefix:
        kw['logStreamNamePrefix'] = stream_prefix
    out, deadline = [], time.time() + 20
    for page in aws('logs').get_paginator('filter_log_events').paginate(**kw):
        out.extend(page['events'])
        if len(out) >= limit or time.time() > deadline:
            break
    return out


def _record(message):
    i = message.find(QUERY_WORD + ' {')
    if i < 0:
        return None
    try:
        return json.loads(message[i + len(QUERY_WORD) + 1:])
    except ValueError:
        return None


def _read_requests(start, end, deadline):
    """
    The request records logged from start up to end (seconds), each with the
    hour it was logged in, and whether the whole span was read before the
    deadline.
    """
    kw = {'logGroupName': LOG_GROUP, 'startTime': int(start * 1000), 'endTime': int(end * 1000) - 1,
          'filterPattern': f'"{QUERY_WORD}"'}
    out = []
    for page in aws('logs').get_paginator('filter_log_events').paginate(**kw):
        for e in page['events']:
            r = _record(e['message'])
            if r is not None:
                out.append((e['timestamp'] // 3600000, r, e.get('eventId') or f"{e['timestamp']}:{e['message']}"))
        if time.time() > deadline:
            return out, False
    return out, True


# The request log by the hour.  Reading a day of it from CloudWatch took 10 to
# 12 s on every look at Activity or Datasets (21 November 2026).  An hour that
# is over does not change, so it is read once, kept in the panel's bucket
# (state/tapq/<hour>.json) and held in memory while this copy of the function
# lives.  Only the hour in progress is read from CloudWatch each time.
_hours = {}
_live = {}
LIVE_OVERLAP = 180      # seconds read again each time, for lines that arrive late
HOUR_SETTLED = 600      # an hour is kept once it has been over this long: log lines arrive a little late
HOUR_BLOCK = 24         # hours read from CloudWatch in one go when several are missing
HOURS_HELD = 24 * 8


def query_records(hours, budget=20):
    """The service's request records of the last hours, oldest first."""
    from concurrent.futures import ThreadPoolExecutor
    at = time.time()
    since, deadline = at - hours * 3600, at + budget
    first, closed = int(since // 3600), int((at - HOUR_SETTLED) // 3600) - 1     # closed: the last hour that is kept

    need = [h for h in range(first, closed + 1) if h not in _hours]
    if need:
        with ThreadPoolExecutor(max_workers=16) as pool:
            for h, held in zip(need, pool.map(lambda h: load_state(f'tapq/{h}'), need)):
                if isinstance(held, list):
                    _hours[h] = held
    missing = [h for h in need if h not in _hours]
    while missing and time.time() < deadline:               # the newest first: they are the ones looked at
        block = [missing.pop()]
        while missing and len(block) < HOUR_BLOCK and missing[-1] == block[-1] - 1:
            block.append(missing.pop())
        got, whole = _read_requests(block[-1] * 3600, (block[0] + 1) * 3600, deadline)
        if not whole:
            break                                           # not kept: the next look reads it again
        for h in block:
            _hours[h] = [r for hour, r, _ in got if hour == h]
            try:
                save_state(f'tapq/{h}', _hours[h])
            except ClientError as e:
                print(f'query_records: hour {h} could not be kept: {e!r}')
    for h in [h for h in _hours if h < at // 3600 - HOURS_HELD]:
        del _hours[h]

    recs = []
    for h in range(first, closed + 1):
        recs.extend(_hours.get(h, ()))
    # The hours not yet kept: read whole the first time, and after that only
    # the last few minutes, added to what this copy of the function holds.
    start = (closed + 1) * 3600
    if _live.get('start') != start:
        _live.clear()
        _live.update(start=start, until=start, seen={})
    live, whole = _read_requests(max(start, _live['until'] - LIVE_OVERLAP), at + 60, max(deadline, time.time() + 8))
    for _, r, key in live:
        _live['seen'][key] = r
    if whole:
        _live['until'] = at
    recs.extend(sorted(_live['seen'].values(), key=lambda r: r.get('t', 0)))
    return [r for r in recs if r.get('t', since) >= since]


def is_query(r):
    """A record of a query being answered: a sync request, or an async job ending."""
    return 'q' in r and (r.get('job') or r.get('path') == '/sync')


# Requests for images, which are not queries:  where the path starts, and what the page calls them.
IMAGE_REQUESTS = (('/data/', 'Files'), ('/soda/sync', 'Cutouts'), ('/preview/image', 'Previews'),
                  ('/datalink/links', 'Links'))


def image_requests(recs):
    """
    What was asked of the image endpoints:  for each kind, how many, how many
    failed, the bytes sent, the bytes the service read to answer (from the
    bucket or from another archive), and the median time;  and the latest
    failures.  A search for images is a query and is counted with the queries.
    """
    kinds = {name: {'what': name, 'n': 0, 'failed': 0, 'bytes': 0, 'read': 0, 'ms': []} for _, name in IMAGE_REQUESTS}
    failed = []
    for r in recs:
        path = r.get('path') or ''
        name = next((n for start, n in IMAGE_REQUESTS if path.startswith(start)), None)
        if not name:
            continue
        k = kinds[name]
        k['n'] += 1
        k['bytes'] += r.get('bytes') or 0
        k['read'] += r.get('read') or 0
        k['ms'].append(r.get('ms', 0))
        if r.get('err'):
            k['failed'] += 1
            failed.append({'t': r.get('t'), 'ms': r.get('ms'), 'client': r.get('client'), 'path': path,
                           'q': r.get('q'), 'err': r.get('err')})
    for k in kinds.values():
        times = sorted(k.pop('ms'))
        k['medianMs'] = times[len(times) // 2] if times else None
    return {'kinds': [kinds[name] for _, name in IMAGE_REQUESTS],
            'failed': sorted(failed, key=lambda r: -(r['t'] or 0))[:15]}


def view_activity(params):
    hours = max(1, min(int(params.get('hours', '24')), 168))
    recs = query_records(hours)
    queries = [r for r in recs if is_query(r)]

    end = int(time.time() // 3600 + 1) * 3600
    buckets = {end - 3600 * (i + 1): {'ok': 0, 'failed': 0} for i in range(hours)}
    for r in queries:
        b = int(r['t'] // 3600) * 3600
        if b in buckets:
            buckets[b]['failed' if r.get('phase') == 'ERROR' else 'ok'] += 1

    clients = {}
    for r in recs:
        c = clients.setdefault(r.get('client', '?'), {'requests': 0, 'queries': 0, 'failed': 0, 'ms': 0, 'rows': 0})
        c['requests'] += 1
        if is_query(r):
            c['queries'] += 1
            c['ms'] += r.get('ms', 0)
            c['rows'] += r.get('rows', 0)
            c['failed'] += r.get('phase') == 'ERROR'

    def brief(r):
        return {k: r.get(k) for k in ('t', 'ms', 'client', 'path', 'job', 'phase', 'rows', 'fmt', 'q', 'err')}

    done = [r for r in queries if r.get('phase') == 'COMPLETED']
    times = sorted(r['ms'] for r in done)

    return {
        'hours': hours, 'recorded': bool(recs),
        'perHour': [[t, v['ok'], v['failed']] for t, v in sorted(buckets.items())],
        'totals': {'requests': len(recs), 'queries': len(queries),
                   'failed': sum(1 for r in queries if r.get('phase') == 'ERROR'),
                   'async': sum(1 for r in queries if r.get('job')),
                   'medianMs': times[len(times) // 2] if times else None,
                   'p95Ms': times[int(len(times) * 0.95)] if times else None},
        'clients': sorted(({'client': k, **v} for k, v in clients.items()),
                          key=lambda c: -c['requests'])[:15],
        'slow': [brief(r) for r in sorted(done, key=lambda r: -r['ms'])[:10]],
        'failed': [brief(r) for r in sorted((r for r in queries if r.get('phase') == 'ERROR'),
                                            key=lambda r: -r['t'])[:15]],
        'recent': [brief(r) for r in sorted(queries, key=lambda r: -r['t'])[:25]],
        'images': image_requests(recs),
    }


def catalog_folders():
    """What is in the catalog area of the bucket, by folder."""
    folders = {}
    prefix = CATALOG_PREFIX + '/'
    for page in aws('s3').get_paginator('list_objects_v2').paginate(Bucket=CATALOG_BUCKET, Prefix=prefix):
        for o in page.get('Contents', []):
            rest = o['Key'][len(prefix):]
            if '/' not in rest or not rest.endswith('.parquet'):
                continue
            f = folders.setdefault(rest.split('/')[0], {'files': 0, 'bytes': 0, 'modified': 0})
            f['files'] += 1
            f['bytes'] += o['Size']
            f['modified'] = max(f['modified'], o['LastModified'].timestamp())
    return folders


def table_folders(folders):
    """The stack's TABLES setting renames folders: 'allwise=allwise_k0_8/*.parquet'."""
    names = {}
    for item in (stack_parameters().get('Tables') or '').split(','):
        if '=' in item:
            name, path = item.split('=', 1)
            names[path.strip().split('/')[0]] = name.strip()
    return {names.get(folder, folder): folder for folder in folders}


STATUS_WORD = 'TAPC'


def discovery():
    """What the service last said of each folder it found: served or not and why, and warnings (its TAPC lines)."""
    held = load_state('discovery', {'tables': {}, 'cursor': 0})
    since = max(held.get('cursor', 0), time.time() - 14 * 86400)
    latest = since
    try:
        for e in log_events(f'"{STATUS_WORD}"', since, limit=5000):
            m, t = e['message'], e['timestamp'] / 1000
            i = m.find(STATUS_WORD + ' {')
            if i < 0 or t <= since:
                continue
            try:
                said = json.loads(m[i + len(STATUS_WORD) + 1:])
            except ValueError:
                continue
            said['at'] = t
            held['tables'][said.get('table', '?')] = said
            latest = max(latest, t)
    except ClientError as e:
        print(f'discovery: {e!r}')
        return held['tables']
    if latest > since:
        held['cursor'] = latest
        save_state('discovery', held)
    return held['tables']


def view_datasets(params):
    folders = catalog_folders()
    by_table = table_folders(folders)
    signature = json.dumps(sorted((k, v['files'], v['bytes'], v['modified']) for k, v in folders.items()))

    def describe():
        tables, _ = tap('SELECT table_name, description FROM TAP_SCHEMA.tables')
        columns, _ = tap('SELECT table_name, column_name, unit, description FROM TAP_SCHEMA.columns')
        out = {}
        for t in tables:
            name = t['table_name']
            if name.lower().startswith('tap_schema.'):
                continue
            cols = [c for c in columns if c['table_name'] == name]
            rows, _ = tap(f'SELECT count(*) AS n FROM {name}')
            out[name] = {
                'description': t.get('description', ''), 'columns': len(cols),
                'noUnit': sum(1 for c in cols if not (c.get('unit') or '').strip()),
                'noDescription': sum(1 for c in cols if not (c.get('description') or '').strip()),
                'rows': int(rows[0]['n']),
            }
        return {'signature': signature, 'tables': out}

    served, problem = {}, None
    held = load_state('datasets')
    # Kept for a day while the files are the same, unless a table in the bucket is missing from it:  then
    # it was asked before the service had taken the table up (up to five minutes after a publish or a
    # restore), and kept, it went on saying "not served yet" for a day (seen 13 December 2026).  Such a
    # description is good for five minutes only.
    whole = held and all(t in held.get('tables', {}) for t in by_table)
    if held and held.get('signature') == signature and time.time() - held.get('at', 0) < (86400 if whole else 300):
        served = held['tables']
    else:
        try:
            fresh = describe()
            fresh['at'] = time.time()
            save_state('datasets', fresh)
            served = fresh['tables']
        except ServiceError as e:
            problem = str(e)
            served = (held or {}).get('tables', {})

    # The rest are separate reads from the bucket and the log: made together, not one after another.
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(max_workers=12)
    later = {name: pool.submit(make) for name, make in (
        ('records', lambda: query_records(24)), ('found', discovery), ('canary', canary_state),
        ('verified', lambda: load_state('verify', {}).get('list', [])), ('staged', staged), ('ingests', ingests),
        ('hidden', lambda: area_folders('hidden/')), ('incoming', incoming), ('versions', versions), ('moves', moves))}

    use = {}
    try:
        names = sorted(set(by_table) | set(served), key=len, reverse=True)
        for r in later['records'].result():
            if not is_query(r):
                continue
            q = r['q'].lower()
            for name in names:
                if re.search(r'(?<![\w.])' + re.escape(name.lower()) + r'(?![\w])', q):
                    use[name] = use.get(name, 0) + 1
                    break
    except ClientError:
        pass

    found = later['found'].result()
    canary = later['canary'].result()
    verified = later['verified'].result()
    out, checks = [], []
    for name in sorted(set(by_table) | set(served)):
        folder = by_table.get(name)
        f = folders.get(folder, {})
        s = served.get(name, {})
        said = found.get(name) or {}
        fresh = said.get('at', 0) >= (f.get('modified') or 0)          # said of the files that are there now
        out.append({'table': name, 'folder': folder, 'files': f.get('files'), 'bytes': f.get('bytes'),
                    'modified': f.get('modified'), 'served': name in served if served else None,
                    'queries24h': use.get(name, 0),
                    'notServedWhy': said.get('why') if fresh and said.get('served') is False else None,
                    'warnings': said.get('warnings') if fresh and said.get('served') else None, **s})
        if folder:
            checks.append((out[-1], (name, folder, f, said if fresh else None, canary, verified)))
    for (row, _), found_checks in zip(checks, pool.map(lambda c: table_checks(*c[1]), checks)):
        row.update(found_checks)               # each table's checks are a few reads from the bucket
    return {'tables': out, 'problem': problem, 'bucket': CATALOG_BUCKET, 'prefix': CATALOG_PREFIX,
            'totalBytes': sum(f['bytes'] for f in folders.values()),
            'staged': later['staged'].result(), 'ingests': later['ingests'].result(),
            'hidden': later['hidden'].result(),
            'incoming': later['incoming'].result(), 'uploadArea': f's3://{STATE_BUCKET}/{INCOMING}',
            'versions': later['versions'].result(), 'moves': later['moves'].result(), 'access': _labels_or_none(), **_label_dates()}


def _label_dates():
    """{'accessUntil': {folder: date} of private tables with an end, 'accessEnded': {folder: date} of those whose period is over}."""
    try:
        full = labels(full=True)
    except Exception as e:
        print(f'label dates not read: {e!r}')
        return {}
    return {'accessUntil': {f: x['until'] for f, x in full.items() if x.get('until') and not x['ended']},
            'accessEnded': {f: x['until'] for f, x in full.items() if x['ended']}}


def _labels_or_none():
    try:
        return labels()
    except Exception as e:
        print(f'labels not read: {e!r}')
        return None


def view_cost(params):
    def make():
        ce = aws('ce', 'us-east-1')
        today = now().date()
        start = today - timedelta(days=14)
        r = ce.get_cost_and_usage(
            TimePeriod={'Start': start.isoformat(), 'End': (today + timedelta(days=1)).isoformat()},
            Granularity='DAILY', Metrics=['UnblendedCost'],
            GroupBy=[{'Type': 'DIMENSION', 'Key': 'SERVICE'}])
        days = []
        for d in r['ResultsByTime']:
            parts = {g['Keys'][0]: float(g['Metrics']['UnblendedCost']['Amount']) for g in d['Groups']}
            parts = {k: round(v, 4) for k, v in parts.items() if v >= 0.005}
            days.append({'day': d['TimePeriod']['Start'], 'total': round(sum(parts.values()), 2),
                         'parts': parts, 'estimated': d.get('Estimated', False)})

        month_start = today.replace(day=1)
        m = ce.get_cost_and_usage(
            TimePeriod={'Start': month_start.isoformat(), 'End': (today + timedelta(days=1)).isoformat()},
            Granularity='MONTHLY', Metrics=['UnblendedCost'])
        month = sum(float(x['Total']['UnblendedCost']['Amount']) for x in m['ResultsByTime'])

        forecast = None
        try:
            nxt = (month_start + timedelta(days=32)).replace(day=1)
            if today + timedelta(days=1) < nxt:
                f = ce.get_cost_forecast(
                    TimePeriod={'Start': (today + timedelta(days=1)).isoformat(), 'End': nxt.isoformat()},
                    Metric='UNBLENDED_COST', Granularity='MONTHLY')
                forecast = round(month + float(f['Total']['Amount']), 2)
        except ClientError:
            pass

        budgets = []
        try:
            account = aws('sts').get_caller_identity()['Account']
            for b in aws('budgets', 'us-east-1').describe_budgets(AccountId=account).get('Budgets', []):
                budgets.append({'name': b['BudgetName'], 'limit': float(b['BudgetLimit']['Amount']),
                                'unit': b['TimeUnit'],
                                'actual': float(b.get('CalculatedSpend', {}).get('ActualSpend', {}).get('Amount', 0))})
        except ClientError:
            pass

        return {'days': days, 'month': round(month, 2), 'forecast': forecast, 'budgets': budgets}

    # Each look at Cost Explorer is charged for, so a few a day.
    out = dict(cached('cost', 6 * 3600, make))
    out['scope'] = 'whole account'
    return out


def image_tags(repo):
    """The tags on the image now tagged 'live', and when it was pushed."""
    try:
        d = aws('ecr').describe_images(repositoryName=repo, imageIds=[{'imageTag': 'live'}])['imageDetails'][0]
        tags = [t for t in d.get('imageTags', []) if t != 'live']
        return {'repo': repo, 'tags': tags, 'pushed': d['imagePushedAt'].timestamp(), 'digest': d['imageDigest'][7:19]}
    except (ClientError, IndexError, KeyError):
        return {'repo': repo}


def earlier_images():
    """The service images that can be run again, newest first."""
    try:
        out = []
        for page in aws('ecr').get_paginator('describe_images').paginate(repositoryName=f'{ECR_PREFIX}-tap'):
            for d in page['imageDetails']:
                tags = d.get('imageTags', [])
                commit = [t for t in tags if t != 'live']
                if commit:
                    out.append({'tag': commit[0], 'pushed': d['imagePushedAt'].timestamp(), 'live': 'live' in tags})
        return sorted(out, key=lambda i: -i['pushed'])[:12]
    except ClientError:
        return []


def latest_release(repo):
    req = urllib.request.Request(f'https://api.github.com/repos/{repo}/releases/latest',
                                 headers={'User-Agent': 'aiab-panel', 'Accept': 'application/vnd.github+json'})
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.loads(r.read())
    return {'repo': repo, 'tag': d.get('tag_name'), 'published': d.get('published_at')}


def view_components(params):
    svc = ecs_service()
    td = aws('ecs').describe_task_definition(taskDefinition=svc['taskDefinition'])['taskDefinition']
    containers = [{'name': c['name'], 'image': c['image'].split('/')[-1]} for c in td['containerDefinitions']]

    # The service names its versions once, when a task starts; no task now
    # running started before the oldest deployment still in place.
    oldest = min(d['createdAt'].timestamp() for d in svc['deployments']) - 600

    def reported():
        found = None
        for e in reversed(log_events(f'"{VERSION_WORD}"', oldest)):
            i = e['message'].find(VERSION_WORD + ' {')
            if i >= 0:
                found = json.loads(e['message'][i + len(VERSION_WORD) + 1:])
                found['reported'] = e['timestamp'] / 1000
                break
        return {'versions': found, 'task': svc['taskDefinition']}

    versions = None
    try:
        held = cached('versions', 600, reported)
        if held.get('task') != svc['taskDefinition']:
            held = reported()
            held['at'] = time.time()
            save_state('versions', held)
        versions = held['versions']
    except (ClientError, ValueError):
        pass

    def upstream():
        out = []
        for repo in ('Caltech-IPAC/nexsciTAP', 'Caltech-IPAC/firefly', 'duckdb/duckdb'):
            try:
                out.append(latest_release(repo))
            except Exception as e:
                out.append({'repo': repo, 'error': str(e)[:120]})
        return {'releases': out}

    builds = []
    if BUILD_PROJECT:
        try:
            cb = aws('codebuild')
            ids = cb.list_builds_for_project(projectName=BUILD_PROJECT, sortOrder='DESCENDING')['ids'][:10]
            if ids:
                for b in cb.batch_get_builds(ids=ids)['builds']:
                    builds.append({'number': b.get('buildNumber'), 'status': b['buildStatus'],
                                   'started': b['startTime'].timestamp(),
                                   'ended': b['endTime'].timestamp() if b.get('endTime') else None,
                                   'commit': (b.get('resolvedSourceVersion') or '')[:7],
                                   'by': b.get('initiator', '')})
        except ClientError:
            pass

    stack_parameters()
    stack = load_state('stack', {})
    p = stack.get('params', {})

    return {
        'stack': {'name': STACK, 'status': stack.get('status'), 'updated': stack.get('updated'),
                  'sourceRepo': p.get('SourceRepo'), 'sourceRef': p.get('SourceRef'),
                  'allowed': [p.get('AllowedCidr1'), p.get('AllowedCidr2')]},
        'task': {'definition': td['taskDefinitionArn'].split('/')[-1], 'cpu': td.get('cpu'),
                 'memory': td.get('memory'), 'containers': containers},
        'images': [image_tags(f'{ECR_PREFIX}-{n}') for n in ('tap', 'proxy', 'firefly')],
        'earlier': earlier_images(),
        'versions': versions,
        'upstream': cached('upstream', 86400, upstream)['releases'],
        'builds': builds,
    }


def view_logs(params):
    minutes = max(1, min(int(params.get('minutes', '60')), 1440))
    container = params.get('container', '')
    text = params.get('q', '').strip()

    # Stream names are <prefix>/<container>/<task id>.
    kw = {'logGroupName': LOG_GROUP, 'startTime': int((time.time() - minutes * 60) * 1000)}
    if text:
        kw['filterPattern'] = '"' + text.replace('"', '') + '"'

    lines, deadline = [], time.time() + 15
    for page in aws('logs').get_paginator('filter_log_events').paginate(**kw):
        for e in page['events']:
            parts = e['logStreamName'].split('/')
            name = parts[1] if len(parts) > 2 else e['logStreamName']
            if container and name != container:
                continue
            lines.append({'at': e['timestamp'] / 1000, 'container': name,
                          'task': parts[-1][:8], 'message': e['message'][:2000]})
        if len(lines) > 5000 or time.time() > deadline:
            break
    return {'minutes': minutes, 'container': container, 'q': text, 'lines': lines[-400:], 'found': len(lines)}


# ---- controls -------------------------------------------------------------

class Refused(Exception):
    """A control that will not be carried out; the message is for the administrator."""


PAUSED_HEAD = (
    '<!doctype html><html lang="en"><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width,initial-scale=1"><title>Archive paused</title>'
    '<style>body{font:16px/1.5 sans-serif;max-width:34em;margin:18vh auto;padding:0 1.5em;color:#222}'
    'h1{font-size:1.4em}p{color:#555}.n{background:#fdecc8;color:#5c3b00;padding:.6em .9em}</style>'
    '<h1>This archive is paused</h1>')
PAUSED_TEXT = (
    '<p>The service is switched off to save cost, or is just starting.  '
    'Nothing is lost:  the catalogs and the results of earlier jobs are kept.</p>'
    '<p>If it is starting, it will answer within a few minutes.  Otherwise, ask its administrator to start it.</p>')
PAUSED_SHORT = '<p>The service is switched off or just starting.  Nothing is lost.</p>'
PAUSED_MOST = 1024          # the most a load balancer's fixed response may hold, in bytes
PAUSED_PAGE = PAUSED_HEAD + PAUSED_TEXT


def paused_page(message=''):
    """The page shown in standby, with the administrator's notice if there is one, within the load balancer's size."""
    if not message:
        return PAUSED_PAGE
    note = '<p class="n">' + html.escape(message, quote=False) + '</p>'
    for text in (PAUSED_TEXT, PAUSED_SHORT, ''):
        page = PAUSED_HEAD + note + text
        if len(page.encode()) <= PAUSED_MOST:
            return page
    room = PAUSED_MOST - len((PAUSED_HEAD + '<p class="n"></p>').encode())
    cut = html.escape(message, quote=False).encode()[:room].decode('utf-8', 'ignore')
    cut = cut[:cut.rindex('&')] if '&' in cut[-6:] else cut          # not half of an escaped character
    return PAUSED_HEAD + '<p class="n">' + cut + '</p>'


BANNER_KEY = CATALOG_PREFIX + '/_banner.json'       # beside the catalogs, where the service may read
BANNER_MOST = 300
BANNER_LEVELS = ('info', 'warn')


def banner():
    """The notice shown to the service's users: {'message', 'level', 'set', 'by'}, or None."""
    try:
        d = json.loads(aws('s3').get_object(Bucket=CATALOG_BUCKET, Key=BANNER_KEY)['Body'].read())
    except ClientError as e:
        if e.response['Error']['Code'] in ('NoSuchKey', '404'):
            return None
        raise
    except ValueError:
        return None
    return d if isinstance(d, dict) and d.get('message') else None


def banner_settings(body):
    """What is to be shown, from what was asked: {'message', 'level'}; an empty message is no notice."""
    message = ' '.join(str(body.get('message') or '').split())
    if len(message) > BANNER_MOST:
        raise Refused(f'A notice is at most {BANNER_MOST} characters;  this one has {len(message)}.')
    if any(ord(c) < 32 or ord(c) == 127 for c in message):
        raise Refused('A notice is plain text.')
    level = body.get('level') or 'info'
    if level not in BANNER_LEVELS:
        raise Refused('A notice is "info" or "warn".')
    return {'message': message, 'level': level}


def set_banner(body, who):
    """
    Show the service's users a notice, or take it away.  It is written beside
    the catalogs; the service looks every minute and its pages show what it
    found.  While the service is in standby the paused page carries it.
    """
    want = banner_settings(body)
    had = banner()
    if not want['message'] and not had:
        raise Refused('There is no notice to take away.')
    # An empty notice is written, not deleted: the service takes either as none.
    # Not who set it:  the service can read this object, and so, through a
    # query, could anyone.  The Record has the name.
    doc = dict(want, set=time.time())
    aws('s3').put_object(Bucket=CATALOG_BUCKET, Key=BANNER_KEY, Body=json.dumps(doc).encode(),
                         ContentType='application/json')
    record(who, 'banner', {'before': (had or {}).get('message', ''), 'after': want['message'], 'level': want['level']})
    paused = False
    try:
        paused = is_paused()
        if paused:
            set_paused(True, want['message'])
    except (ClientError, Refused) as e:
        print(f'banner: the paused page was not changed: {e!r}')
    return {'banner': doc if want['message'] else None, 'paused': paused}


DEFAULT_SCHEDULE = {'enabled': False, 'days': [0, 1, 2, 3, 4], 'start': '07:00', 'end': '19:00',
                    'tz': 'America/Los_Angeles', 'count': 1}


def record(who, action, detail):
    """Append to the record of controls used."""
    entry = {'at': time.time(), 'who': who, 'action': action, 'detail': detail}
    change_state('record', lambda d: {'entries': (d.get('entries', []) + [entry])[-2000:]}, {})


def view_record(params):
    return {'entries': list(reversed(load_state('record', {}).get('entries', [])))[:300]}


def rule_arn(max_age=3600):
    arn = service_resources(max_age).get('ListenerRule')
    if not arn:
        raise Refused("The service's load balancer rule could not be found.")
    return arn


