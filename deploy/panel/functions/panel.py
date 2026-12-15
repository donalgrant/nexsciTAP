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


def rule_arns():
    """
    Every rule that passes CloudFront's requests on:  the plain-HTTP one, and the HTTPS
    one when the service's stack has it (OriginDomainName, OriginCertificateArn).
    Standby changes them together, whichever CloudFront is using.

    The stack is asked what it has now, not the list kept for an hour:  a stack update that
    adds the HTTPS rule, or takes it away, must be known to the next standby.  (Seen
    13 December 2026:  a standby six minutes after HTTPS was switched on paused the plain rule
    alone, so CloudFront, by then on the HTTPS one, got the load balancer's bare 503 and not
    the paused page.  Redeploying the panel does not clear the kept list:  it is in the bucket.)
    """
    tls = service_resources(60).get('TlsListenerRule')
    return [rule_arn(60)] + ([tls] if tls else [])


def is_paused():
    """Is the load balancer answering with the paused page instead of the service?"""
    rules = aws('elbv2').describe_rules(RuleArns=rule_arns())['Rules']
    return any(a['Type'] == 'fixed-response' for rule in rules for a in rule['Actions'])


def set_paused(on, message=None):
    if on:
        if message is None:
            try:
                message = (banner() or {}).get('message', '')
            except Exception as e:              # the page matters more than the notice on it
                print(f'paused page: no notice read: {e!r}')
                message = ''
        actions = [{'Type': 'fixed-response', 'FixedResponseConfig': {
            'StatusCode': '503', 'ContentType': 'text/html', 'MessageBody': paused_page(message)}}]
    else:
        actions = [{'Type': 'forward', 'TargetGroupArn': service_resources()['TargetGroup']}]
    for arn in rule_arns():
        aws('elbv2').modify_rule(RuleArn=arn, Actions=actions)


def healthy_tasks():
    r = aws('elbv2').describe_target_health(TargetGroupArn=service_resources()['TargetGroup'])
    return sum(1 for t in r['TargetHealthDescriptions'] if t['TargetHealth']['State'] == 'healthy')


def settle():
    """Once a task answers again, give users the service back instead of the paused page."""
    svc = ecs_service()
    # A task of the new start must be running: for a short while after
    # standby begins, the task being stopped still counts as healthy.
    if svc['desiredCount'] > 0 and svc['runningCount'] > 0 and is_paused() and healthy_tasks() > 0:
        set_paused(False)
        save_state('gaveback', {'at': time.time()})
        return True
    return False


def just_given_back():
    """The load balancer takes some seconds to act on a changed rule (20 s seen); don't judge the service in them."""
    return time.time() - (load_state('gaveback') or {}).get('at', 0) < 90


def set_tasks(count, who, why='asked'):
    if not 0 <= count <= TASK_CAP:
        raise Refused(f'The panel runs between 0 and {TASK_CAP} tasks.')
    before = ecs_service()['desiredCount']
    if count == before:
        return {'tasks': count, 'changed': False}

    if count == 0:
        set_paused(True)        # first, so that no user meets a bare gateway error
    aws('ecs').update_service(cluster=STACK, service=STACK, desiredCount=count)
    record(who, 'standby' if count == 0 else ('wake' if before == 0 else 'tasks'),
           {'before': before, 'after': count, 'why': why})
    return {'tasks': count, 'changed': True, 'before': before}


def scheduled_state(at=None):
    """'run' or 'standby' by the schedule, or None when there is no schedule in force."""
    sch = load_state('schedule', DEFAULT_SCHEDULE)
    if not sch.get('enabled'):
        return None
    try:
        from zoneinfo import ZoneInfo
        local = (at or now()).astimezone(ZoneInfo(sch.get('tz', 'UTC')))
    except Exception:
        return None
    hhmm = local.strftime('%H:%M')
    inside = local.weekday() in sch.get('days', []) and sch['start'] <= hhmm < sch['end']
    return 'run' if inside else 'standby'


def keep_schedule():
    """
    Called by the timer.  The schedule acts on its edges only:  when the
    scheduled state changes, it is applied once.  What the administrator
    sets by hand in between stands until the next edge.
    """
    want = scheduled_state()
    if want is None:
        return None
    sch = load_state('schedule', DEFAULT_SCHEDULE)
    if sch.get('applied') == want:
        return None
    set_tasks(0 if want == 'standby' else max(1, min(int(sch.get('count', 1)), TASK_CAP)), 'schedule', 'schedule')
    sch['applied'] = want
    save_state('schedule', sch)
    return want


def set_schedule(body, who):
    sch = dict(DEFAULT_SCHEDULE)
    sch['enabled'] = bool(body.get('enabled'))
    days = sorted({int(d) for d in body.get('days', []) if 0 <= int(d) <= 6})
    start, end = str(body.get('start', '')), str(body.get('end', ''))
    for v in (start, end):
        if not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', v):
            raise Refused('Times are written HH:MM, 00:00 to 23:59.')
    if not start < end:
        raise Refused('The service must start before it stops, on the same day.')
    if sch['enabled'] and not days:
        raise Refused('Choose at least one day for the service to run.')
    tz = str(body.get('tz') or DEFAULT_SCHEDULE['tz'])
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(tz)
    except Exception:
        raise Refused(f'Unknown time zone {tz!r}.')
    count = int(body.get('count', 1))
    if not 1 <= count <= TASK_CAP:
        raise Refused(f'The schedule runs between 1 and {TASK_CAP} tasks.')

    sch.update(days=days, start=start, end=end, tz=tz, count=count)
    before = load_state('schedule', dict(DEFAULT_SCHEDULE))
    # Start from the state the schedule calls for now, so that saving it
    # changes nothing by itself; the next edge is the first to act.
    save_state('schedule', sch)
    sch['applied'] = scheduled_state()
    save_state('schedule', sch)
    record(who, 'schedule', {'before': {k: before.get(k) for k in DEFAULT_SCHEDULE},
                             'after': {k: sch.get(k) for k in DEFAULT_SCHEDULE}})
    return {'schedule': sch}


def start_build(who):
    cb = aws('codebuild')
    ids = cb.list_builds_for_project(projectName=BUILD_PROJECT, sortOrder='DESCENDING')['ids'][:1]
    if ids and cb.batch_get_builds(ids=ids)['builds'][0]['buildStatus'] == 'IN_PROGRESS':
        raise Refused('A build is already running.  One at a time.')
    b = cb.start_build(projectName=BUILD_PROJECT)['build']
    record(who, 'rebuild', {'build': b.get('buildNumber')})
    return {'build': b.get('buildNumber')}


def roll_back(tag, who):
    """Run an earlier image: move the 'live' tag to it and restart the tasks."""
    if not re.fullmatch(r'[0-9a-f]{7,40}', tag or ''):
        raise Refused('Name the image by its commit tag.')
    ecr = aws('ecr')
    before = (image_tags(f'{ECR_PREFIX}-tap').get('tags') or ['?'])[0]
    moved = []
    for repo in (f'{ECR_PREFIX}-tap', f'{ECR_PREFIX}-proxy'):
        got = ecr.batch_get_image(repositoryName=repo, imageIds=[{'imageTag': tag}],
                                  acceptedMediaTypes=['application/vnd.docker.distribution.manifest.v2+json',
                                                      'application/vnd.oci.image.manifest.v1+json',
                                                      'application/vnd.oci.image.index.v1+json',
                                                      'application/vnd.docker.distribution.manifest.list.v2+json'])
        if not got.get('images'):
            raise Refused(f'There is no image tagged {tag} in {repo}.')
        image = got['images'][0]
        try:
            ecr.put_image(repositoryName=repo, imageManifest=image['imageManifest'],
                          imageManifestMediaType=image.get('imageManifestMediaType'), imageTag='live')
            moved.append(repo)
        except ClientError as e:
            if e.response['Error']['Code'] != 'ImageAlreadyExistsException':
                raise
    restarted = False
    if ecs_service()['desiredCount'] > 0:
        aws('ecs').update_service(cluster=STACK, service=STACK, forceNewDeployment=True)
        restarted = True
    record(who, 'rollback', {'before': before, 'after': tag, 'moved': moved, 'restarted': restarted})
    return {'live': tag, 'moved': moved, 'restarted': restarted}


# ---- limits ---------------------------------------------------------------
#
# The limits are settings of two stacks: the service's, and the firewall's
# in us-east-1.  The stacks stay their owners.  A change from the panel asks
# CloudFormation to update the stack with its own template and every other
# setting as it is, which is what tools/stack-set.sh does by hand; nothing
# drifts.  CloudFormation acts with this function's permissions, which cover
# a new task definition, the service's restart on it, and the web ACL.

def _whole(low, high):
    def check(v):
        s = str(v).strip().replace(',', '')
        if not re.fullmatch(r'\d{1,9}', s) or not low <= int(s) <= high:
            raise ValueError(f'a whole number from {low:,} to {high:,}')
        return str(int(s))
    return check


def _memory(v):
    m = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(MB|GB)', str(v).strip().upper())
    mb = float(m.group(1)) * (1000 if m.group(2) == 'GB' else 1) if m else 0
    if not 200 <= mb <= 3000:
        raise ValueError('a size from 200MB to 3GB, written like 800MB or 1.5GB')
    return f'{m.group(1)}{m.group(2)}'


def _process_memory(v):
    """What one request's process may hold: 0 (no limit) or 500MB to 8GB."""
    t = str(v).strip().upper().replace(' ', '')
    if t == '0':
        return '0'
    m = re.fullmatch(r'(\d+(?:\.\d+)?)(MB|GB)', t)
    mb = float(m.group(1)) * (1000 if m.group(2) == 'GB' else 1) if m else 0
    if not 500 <= mb <= 8000:
        raise ValueError('0 for no limit, or a size from 500MB to 8GB, written like 2GB')
    return f'{m.group(1)}{m.group(2)}'


# Settings of the service's stack that change no task definition: nothing restarts.
NO_RESTART = ('WorkAreaAlarmGB',)


def _volume(v):
    """A daily volume: 0 (no cap) or a size from 1MB up, written like 500MB, 20GB or 1.5TB."""
    t = str(v).strip().upper().replace(' ', '')
    if t in ('0', ''):
        return '0'
    m = re.fullmatch(r'(\d{1,6}(?:\.\d{1,3})?)(MB|GB|TB)', t)
    if not m or float(m.group(1)) * {'MB': 1, 'GB': 1000, 'TB': 1000000}[m.group(2)] < 1:
        raise ValueError('0 for no cap, or a size written like 500MB, 20GB or 1.5TB')
    return f'{m.group(1)}{m.group(2)}'


def _result_size(v):
    """The most one result may be: 0 (no limit) or 10MB to 100GB."""
    t = _volume(v)
    if t != '0' and (t.endswith('TB') or not 10 <= float(t[:-2]) * (1000 if t.endswith('GB') else 1) <= 100000):
        raise ValueError('0 for no limit, or a size from 10MB to 100GB')
    return t


def _image_size(v):
    """What is read of an image for one cutout or preview: 1MB to 16GB."""
    t = _volume(v)
    if t == '0' or t.endswith('TB') or not 1 <= float(t[:-2]) * (1000 if t.endswith('GB') else 1) <= 16000:
        raise ValueError('a size from 1MB to 16GB')
    return t


BLOCKED_MOST = 50


def _address(text):
    """One IPv4 address or range as the firewall holds it ('192.0.2.7/32'); ValueError if it is not one."""
    import ipaddress
    t = str(text or '').strip()
    try:
        net = ipaddress.ip_network(t if '/' in t else t + '/32', strict=False)
    except ValueError:
        raise ValueError('an IPv4 address, or a range written like 192.0.2.0/24')
    if net.version != 4:
        raise ValueError('an IPv4 address (the service takes requests over IPv4 only)')
    if net.prefixlen < 16:
        raise ValueError('a single address or a range no wider than /16')
    return str(net)


def _addresses(v):
    seen = []
    for a in blocked_addresses(str(v or '').replace(' ', '')):
        a = _address(a)
        if a not in seen:
            seen.append(a)
    if len(seen) > BLOCKED_MOST:
        raise ValueError(f'at most {BLOCKED_MOST} addresses')
    return ','.join(sorted(seen))


def block_address(body, who):
    """Refuse an address at the firewall, or stop refusing it: the firewall's BlockedAddresses setting, changed like a limit."""
    try:
        address = _address(body.get('address'))
    except ValueError as e:
        raise Refused(f'The address must be {e}.')
    name = firewall_name()
    if not name:
        raise Refused('The service has no firewall to block an address at.')
    st = aws('cloudformation', FIREWALL_REGION).describe_stacks(StackName=name)['Stacks'][0]
    now_ = {p['ParameterKey']: p.get('ParameterValue', '') for p in st.get('Parameters', [])}
    if 'BlockedAddresses' not in now_:
        raise Refused("The firewall's stack has no list of blocked addresses yet.  Deploy deploy/fargate/waf.yaml again first.")
    have = blocked_addresses(now_['BlockedAddresses'])
    if body.get('on', True):
        if address in have:
            raise Refused(f'{address} is blocked already.')
        want = have + [address]
    else:
        if address not in have:
            raise Refused(f'{address} is not blocked.')
        want = [a for a in have if a != address]
    out = change_limits({'changes': {'BlockedAddresses': ','.join(want)}}, who)
    return dict(out, address=address, blocked=bool(body.get('on', True)))


def _mode(v):
    if str(v).strip().lower() not in ('count', 'block'):
        raise ValueError('"block" or "count"')
    return str(v).strip().lower()


LIMITS = {
    # setting: (which stack, what it must be, what it is)
    'ClientLimit': ('service', _whole(0, 100), 'requests in progress, one client, per task'),
    'AsyncClientLimit': ('service', _whole(0, 100), 'async jobs running, one client'),
    'AsyncLimit': ('service', _whole(0, 100), 'async jobs running, in all'),
    'FireflyLimit': ('service', _whole(0, 100), "requests in progress, all of Firefly's users, per task"),
    'FireflyAsyncLimit': ('service', _whole(0, 100), "async jobs running, all of Firefly's users"),
    'FireflyUserLimit': ('service', _whole(0, 100), "requests in progress, one of Firefly's users, per task"),
    'FireflyUserAsyncLimit': ('service', _whole(0, 100), "async jobs running, one of Firefly's users"),
    'QueryMemory': ('service', _memory, 'memory, one query'),
    'QueryTimeout': ('service', _whole(10, 3600), 'seconds, one query'),
    'MaxRecLimit': ('service', _whole(1000, 50000000), 'rows, one result'),
    'DownloadLimit': ('service', _volume, 'volume sent to one client in a day'),
    'FireflyDownloadLimit': ('service', _volume, "volume sent to all of Firefly's users in a day"),
    'TotalDownloadLimit': ('service', _volume, 'volume sent to all clients together in a day'),
    'ResultSize': ('service', _result_size, 'the most one result may be'),
    'CutoutSize': ('service', _image_size, 'the most of an image read for one cutout'),
    'PreviewSize': ('service', _image_size, 'the most of an image read for one preview'),
    'ProcessMemory': ('service', _process_memory, "memory, one request's process"),
    'WorkAreaAlarmGB': ('service', _whole(1, 1000), 'gigabytes in the work area that raise an alarm'),
    'RateLimit': ('firewall', _whole(10, 1000000), 'requests in five minutes, one address'),
    'OverallLimit': ('firewall', _whole(10, 10000000), 'requests in five minutes, all addresses'),
    'OverallMode': ('firewall', _mode, 'whether the firewall refuses or only counts past the overall limit'),
    'Mode': ('firewall', _mode, 'whether the firewall refuses or only counts'),
    'ManagedRules': ('firewall', _mode, "whether AWS's rule sets refuse or only count"),
    'BlockedAddresses': ('firewall', _addresses, 'addresses the firewall refuses outright'),
    'TotalLimit': ('service', _whole(0, 14), 'requests in progress, all clients together, per task'),
}


def limit_changes(asked, now):
    """
    What is to change, by stack: {'service': {setting: (old, new)}, 'firewall': {...}}.
    asked is {setting: value}; now is {'service': {setting: value}, 'firewall': {...}}.
    A value that is what the stack already has is not a change.
    """
    out = {}
    if not isinstance(asked, dict) or not asked:
        raise Refused('No limit was sent.')
    for key, value in asked.items():
        if key not in LIMITS:
            raise Refused(f'{key!r} is not a limit that is changed from here.')
        where, check, what = LIMITS[key]
        try:
            new = check(value)
        except ValueError as e:
            raise Refused(f'{key} ({what}) must be {e}.')
        if where not in now:
            raise Refused('The service has no firewall whose limit could be changed.')
        old = str(now[where].get(key, ''))
        if new != old:
            out.setdefault(where, {})[key] = (old, new)
    limit = lambda k: int(out.get('service', {}).get(k, (0, now.get('service', {}).get(k) or 0))[1])     # noqa: E731
    if 'service' in out and 0 < limit('AsyncLimit') < limit('AsyncClientLimit'):
        raise Refused('One client cannot be allowed more async jobs than there may be in all.')
    return out


def change_limits(body, who):
    cf = {'service': (aws('cloudformation'), STACK)}
    name = firewall_name()
    if name:
        cf['firewall'] = (aws('cloudformation', FIREWALL_REGION), name)
    stacks = {where: c.describe_stacks(StackName=n)['Stacks'][0] for where, (c, n) in cf.items()}
    now = {where: {p['ParameterKey']: p.get('ParameterValue', '') for p in st.get('Parameters', [])}
           for where, st in stacks.items()}
    changes = limit_changes(body.get('changes'), now)
    if not changes:
        raise Refused('Those are the limits in force already.')

    notes = []
    for where in changes:
        status = stacks[where]['StackStatus']
        if status not in ('CREATE_COMPLETE', 'UPDATE_COMPLETE', 'UPDATE_ROLLBACK_COMPLETE'):
            raise Refused(f"The {where}'s settings are being changed now ({status}).  Wait for that to finish.")
    restarts = any(k not in NO_RESTART for k in changes.get('service', {}))
    if restarts:
        svc = ecs_service()
        if svc['desiredCount'] == 0:
            raise Refused('The service is in standby.  Start it first:  a change of its limits restarts it, '
                          'and would start it now.')
        if len(svc.get('deployments', [])) > 1:
            raise Refused('The service is restarting now.  Wait for that to finish.')
        stack_count = int(now['service'].get('DesiredCount') or 1)
        if svc['desiredCount'] != stack_count:
            notes.append(f"The number of tasks returns to {stack_count}, the stack's own setting;  it was {svc['desiredCount']}.")

    for where, change in changes.items():
        c, n = cf[where]
        c.update_stack(
            StackName=n, UsePreviousTemplate=True,
            Parameters=[{'ParameterKey': k, 'ParameterValue': change[k][1]} if k in change
                        else {'ParameterKey': k, 'UsePreviousValue': True} for k in now[where]],
            Capabilities=['CAPABILITY_IAM', 'CAPABILITY_NAMED_IAM'], Tags=stacks[where].get('Tags', []))
        record(who, 'limits', {'of': where, **{k: f'{old} to {new}' for k, (old, new) in change.items()}})
        # What is held of the stack is out of date from this moment: mark it so, to be read again.
        # (Overwritten, not deleted: this function may not delete from its bucket.)
        save_state('stack' if where == 'service' else 'firewall',
                   {'at': 0, 'status': 'UPDATE_IN_PROGRESS', 'updated': time.time(),
                    'params': dict(now[where], **{k: v[1] for k, v in change.items()})})
    return {'changed': {where: {k: list(v) for k, v in change.items()} for where, change in changes.items()},
            'restarts': restarts, 'notes': notes}


JOB_ID = re.compile(r'tap_[A-Za-z0-9_]+')


def view_jobs(params):
    """Async jobs that started and have not been seen to end, checked against the service."""
    hours = max(1, min(int(params.get('hours', '6')), 48))
    jobs = {}
    for r in sorted(query_records(hours), key=lambda r: r.get('t', 0)):
        jid = r.get('id')
        if not jid or not JOB_ID.fullmatch(jid):
            continue
        j = jobs.setdefault(jid, {'id': jid, 'client': r.get('client'), 'started': r.get('t'), 'q': '', 'ended': False})
        if r.get('q') and not j['q']:
            j['q'] = r['q']
        if r.get('job') or r.get('m') == 'DELETE':
            j['ended'] = True

    running, problem = [], None
    for j in [j for j in jobs.values() if not j['ended'] and j['q']][-25:]:
        try:
            code, text = service(f"/async/{j['id']}/phase", timeout=10)
        except ServiceError as e:
            problem = str(e)
            break
        j['phase'] = text.strip() if code == 200 else f'({code})'
        if j['phase'] in ('EXECUTING', 'QUEUED', 'PENDING'):
            running.append(j)
    return {'hours': hours, 'jobs': running, 'problem': problem}


def abort_job(jid, who):
    if not JOB_ID.fullmatch(jid or ''):
        raise Refused('That is not a job id.')
    code, text = service(f'/async/{jid}/phase', {'PHASE': 'ABORT'}, timeout=20)
    _, phase = service(f'/async/{jid}/phase', timeout=10)
    record(who, 'abort', {'job': jid, 'answer': code, 'phase': phase.strip()[:20]})
    return {'job': jid, 'phase': phase.strip()[:20]}


def control(body, who):
    action = body.get('action')
    if action == 'tasks':
        return set_tasks(int(body.get('count', -1)), who)
    if action == 'people':
        return people_control(body, who)
    if action == 'settle':
        return {'settled': settle()}
    if action == 'schedule':
        return set_schedule(body, who)
    if action == 'rebuild':
        return start_build(who)
    if action == 'rollback':
        return roll_back(body.get('tag'), who)
    if action == 'abort':
        return abort_job(body.get('id'), who)
    if action == 'limits':
        return change_limits(body, who)
    if action == 'block':
        return block_address(body, who)
    if action == 'banner':
        return set_banner(body, who)
    if action == 'upload':
        return upload_slot(body)
    if action == 'ingest':
        return start_ingest(body, who)
    if action == 'describe':
        return start_describe(body, who)
    if action == 'fulltest':
        return start_full_test(body.get('folder'), who)
    if action == 'ask':
        return ask_again(body.get('folder'), who)
    if action in ('publish', 'discard', 'hide', 'unhide', 'remove', 'restore'):
        return start_move(action, body.get('folder'), who, confirm=body.get('confirm'), version=body.get('version'),
                          access=body.get('access'), until=body.get('until'))
    if action == 'access':
        return set_access(body.get('folder'), body.get('groups'), who, body.get('until'))
    raise Refused(f'No control named {action!r}.')


# ---- datasets: ingest, publish, hide, remove (stage 3) --------------------

FOLDER = re.compile(r'[a-z][a-z0-9_]{0,62}')
RESERVED = {'tap_schema', 'staging', 'hidden', 'versions', 'catalogs', 'upload', 'incoming'}
AREAS = ('staging/', 'hidden/', 'versions/')


def folder_name(name):
    name = str(name or '').strip()
    if not FOLDER.fullmatch(name) or name in RESERVED:
        raise Refused('A table name starts with a letter and has only lower-case letters, digits and "_".')
    return name


def keys_under(prefix, bucket=None):
    out = []
    for page in aws('s3').get_paginator('list_objects_v2').paginate(Bucket=bucket or CATALOG_BUCKET, Prefix=prefix):
        out.extend(page.get('Contents', []))
    return out


def area_folders(prefix):
    """Folders of Parquet files directly under a prefix: name -> files, bytes, modified."""
    folders = {}
    for o in keys_under(prefix):
        rest = o['Key'][len(prefix):]
        if rest.count('/') != 1 or not rest.endswith('.parquet'):
            continue
        f = folders.setdefault(rest.split('/')[0], {'files': 0, 'bytes': 0, 'modified': 0})
        f['files'] += 1
        f['bytes'] += o['Size']
        f['modified'] = max(f['modified'], o['LastModified'].timestamp())
    return [{'folder': k, **v} for k, v in sorted(folders.items())]


def versions():
    out = {}
    for o in keys_under('versions/'):
        parts = o['Key'].split('/')
        if len(parts) != 4 or not parts[3].endswith('.parquet'):
            continue
        v = out.setdefault(parts[1], {}).setdefault(parts[2], {'version': parts[2], 'files': 0, 'bytes': 0})
        v['files'] += 1
        v['bytes'] += o['Size']
    return {k: sorted(v.values(), key=lambda x: x['version'], reverse=True) for k, v in out.items()}


def staged():
    """Every folder in staging with its report."""
    out = []
    seen = set()
    for o in keys_under('staging/'):
        parts = o['Key'].split('/')
        if len(parts) != 3 or parts[1] in seen or parts[2] != '_report.json':
            continue
        seen.add(parts[1])
        try:
            report = json.loads(aws('s3').get_object(Bucket=CATALOG_BUCKET, Key=o['Key'])['Body'].read())
        except (ClientError, ValueError) as e:
            report = {'ok': False, 'error': f'The report could not be read: {e}'}
        report['folder'] = parts[1]
        report['replaces'] = bool(keys_under(f'{CATALOG_PREFIX}/{parts[1]}/')[:1])
        if report['replaces'] and report.get('ok'):
            report['compare'] = compare_with_served(parts[1], report)
        if not report.get('ok') and image_checks(report):
            report['checks'] = image_checks(report)     # a collection that failed:  which check, and on which files
        if report.get('ok'):
            report['checks'] = file_checks(report, report) + [
                replaced_check(report.get('compare'), report['replaces'], report.get('ended'))] + [
                {'key': k, 'name': n, 'status': 'na', 'detail': 'Made after publishing.'}
                for k, n in LATER_CHECKS + ((FILE_CHECK,) if check_file_of(report) else ())]
        out.append(report)
    return out


NOT_THE_TABLES_OWN = {'hpx29', 'aiab_x', 'aiab_y', 'aiab_z'}        # added on conversion and by the service


def table_of(folder):
    """The name the service gives a folder's table."""
    for name, f in table_folders({folder: {}}).items():
        if f == folder:
            return name
    return folder


def compare_with_served(folder, report):
    """What publishing this staged table would change, against the one served now."""
    key = f"{folder}:{report.get('ended')}"
    held = load_state('compare', {})
    if held.get('key') == key:
        return held['value']
    table = table_of(folder)
    try:
        rows, _ = tap(f'SELECT count(*) AS n FROM {table}')
        cols, _ = tap(f"SELECT column_name FROM TAP_SCHEMA.columns WHERE table_name = '{table}'")
    except ServiceError as e:
        return {'problem': str(e)}
    before = {c['column_name'] for c in cols} - NOT_THE_TABLES_OWN
    after = {c['name'] for c in report.get('columns', [])} - NOT_THE_TABLES_OWN
    was, now_ = int(rows[0]['n']), int(report.get('rows') or 0)
    value = {'rowsBefore': was, 'rowsAfter': now_, 'added': sorted(after - before), 'removed': sorted(before - after),
             'warn': bool(before - after) or now_ < 0.9 * was}
    save_state('compare', {'key': key, 'value': value})
    return value


def ingests():
    """The conversion tasks the panel has started, newest first, with how each stands now."""
    held = load_state('ingests', {}).get('list', [])
    live = [i for i in held if i.get('status') in ('PROVISIONING', 'PENDING', 'RUNNING', 'STARTING')]
    if live:
        try:
            got = aws('ecs').describe_tasks(cluster=INGEST_CLUSTER, tasks=[i['task'] for i in live])
            by_arn = {t['taskArn']: t for t in got.get('tasks', [])}
            for i in live:
                t = by_arn.get(i['task'])
                if not t:
                    i['status'] = 'GONE'
                    continue
                if t['lastStatus'] == 'STOPPED':
                    code = (t.get('containers') or [{}])[0].get('exitCode')
                    i['status'] = 'STAGED' if code == 0 else 'FAILED'
                    i['ended'] = (t.get('stoppedAt') or now()).timestamp()
                    if i.get('what') == 'check':
                        said = full_test(i['folder']) or {}
                        record('panel', 'full-test-result', {'table': i['folder'], 'result': 'passed' if code == 0 else 'FAILED',
                                                             'why': said.get('error')})
                    if code != 0:
                        i['reason'] = t.get('stoppedReason') or (t.get('containers') or [{}])[0].get('reason') or ''
                else:
                    i['status'] = 'STARTING' if t['lastStatus'] in ('PROVISIONING', 'PENDING', 'ACTIVATING') else 'RUNNING'
            learned = {i['task']: i for i in live}
            held = change_state('ingests', lambda d: {'list': [learned.get(i['task'], i) for i in d.get('list', [])][-50:]},
                                {})['list']
        except ClientError as e:
            print(f'ingests: {e!r}')
    return list(reversed(held))[:15]


INCOMING = 'upload/incoming/'


def incoming():
    """
    Files an administrator copied to the bucket by hand, for tables too large
    to send from a browser: single files, and folders of files that are one table.
    """
    files, folders = [], {}
    for o in keys_under(INCOMING, STATE_BUCKET):
        rest = o['Key'][len(INCOMING):]
        if not rest or rest.endswith('/'):
            continue
        if '/' not in rest:
            files.append({'key': o['Key'], 'name': rest, 'bytes': o['Size'], 'modified': o['LastModified'].timestamp()})
        else:                       # a folder, with whatever folders it holds (an image collection has them)
            f = folders.setdefault(rest.split('/')[0], {'files': 0, 'bytes': 0, 'modified': 0})
            f['files'] += 1
            f['bytes'] += o['Size']
            f['modified'] = max(f['modified'], o['LastModified'].timestamp())
    return files + [{'key': f'{INCOMING}{k}/', 'name': k + '/', **v} for k, v in sorted(folders.items())]


def upload_slot(body):
    """Somewhere to put a file, and a link good for an hour that lets the browser put it there."""
    import secrets
    name = os.path.basename(str(body.get('filename') or 'table'))
    name = re.sub(r'[^A-Za-z0-9._-]', '_', name)[:120] or 'table'
    key = f"upload/{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{secrets.token_hex(5)}/{name}"
    # Signed for the bucket's own region: a link to the general S3 address
    # is answered with a redirect for a new bucket, which an upload cannot follow.
    from botocore.config import Config
    region = os.environ['AWS_REGION']
    signer = boto3.client('s3', region_name=region, endpoint_url=f'https://s3.{region}.amazonaws.com',
                          config=Config(signature_version='s3v4', s3={'addressing_style': 'virtual'}))
    url = signer.generate_presigned_url('put_object', Params={'Bucket': STATE_BUCKET, 'Key': key}, ExpiresIn=3600)
    return {'key': key, 'url': url}


def run_ingest(folder, env, who, what):
    held = load_state('ingests', {}).get('list', [])
    ingests()
    held = load_state('ingests', {}).get('list', [])
    if any(i['folder'] == folder and i.get('status') in ('STARTING', 'RUNNING') for i in held):
        raise Refused(f'A conversion or a test of {folder} is already running.')

    env = dict({'DEST_BUCKET': CATALOG_BUCKET, 'DEST_PREFIX': f'staging/{folder}/'}, **env, NAME=folder)
    r = aws('ecs').run_task(
        cluster=INGEST_CLUSTER, taskDefinition=INGEST_TASKDEF, launchType='FARGATE', count=1,
        networkConfiguration={'awsvpcConfiguration': {
            'subnets': INGEST_SUBNETS, 'securityGroups': [INGEST_SG], 'assignPublicIp': 'ENABLED'}},
        overrides={'containerOverrides': [{'name': 'ingest', 'environment': [
            {'name': k, 'value': str(v)} for k, v in env.items() if v not in (None, '')]}]},
        propagateTags='TASK_DEFINITION')
    if not r.get('tasks'):
        raise Refused('The conversion task could not be started: ' + json.dumps(r.get('failures', []))[:300])
    task = r['tasks'][0]['taskArn']
    started = {'folder': folder, 'task': task, 'started': time.time(), 'status': 'STARTING', 'what': what}
    change_state('ingests', lambda d: {'list': (d.get('list', []) + [started])[-50:]}, {})
    record(who, what, {'table': folder, 'task': task.split('/')[-1], 'source': env.get('SRC_KEY') or env.get('SRC_PREFIX'),
                       **{k: env[k] for k in ('RENAME', 'ROW_GROUP') if env.get(k)}})
    return {'folder': folder, 'task': task.split('/')[-1]}


def start_ingest(body, who):
    folder = folder_name(body.get('name'))
    key = str(body.get('key') or '')
    if not key.startswith('upload/') or '..' in key:
        raise Refused('Upload the file first.')
    if key.endswith('/'):
        if not key.startswith(INCOMING) or not keys_under(key, STATE_BUCKET)[:1]:
            raise Refused('That folder is not in the incoming area.')
    else:
        try:
            aws('s3').head_object(Bucket=STATE_BUCKET, Key=key)
        except ClientError:
            raise Refused('The uploaded file is not there.  Upload it again.')
    schema = str(body.get('schemaKey') or '')
    if schema and (not schema.startswith('upload/') or '..' in schema):
        raise Refused('The column list was not uploaded.')
    # A heading is whatever the table's author wrote, "RA (deg)" for one.  It reaches the
    # converter as one argument, never through a shell; a leading "-" would read as an option.
    col = re.compile(r'[^\x00-\x1f\x7f-][^\x00-\x1f\x7f]{0,63}')
    ra, dec = str(body.get('ra') or 'ra').strip(), str(body.get('dec') or 'dec').strip()
    if not col.fullmatch(ra) or not col.fullmatch(dec):
        raise Refused('The names of the two position columns must be 1 to 64 characters and must not start with "-".')
    if body.get('kind') == 'images':
        # A collection of FITS images:  a folder of them in the incoming area, or an uploaded list of addresses.
        mapping = str(body.get('mappingKey') or '')
        if mapping and (not mapping.startswith('upload/') or '..' in mapping):
            raise Refused('The mapping file was not uploaded.')
        collection = str(body.get('collection') or folder).strip()
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.\-]{0,62}', collection):
            raise Refused('The collection name must be 1 to 63 letters, digits, ".", "_" or "-".')
        level = str(body.get('calibLevel', 2))
        if level not in ('0', '1', '2', '3', '4'):
            raise Refused('The calibration level is 0 to 4.')
        before = staged_report(folder)
        started = run_ingest(folder, {'MODE': 'images', 'SRC_BUCKET': STATE_BUCKET, 'SRC_KEY': key, 'MAPPING_KEY': mapping,
                                      'COLLECTION': collection, 'CALIB_LEVEL': level, 'SERVICE_URL': SERVICE_URL,
                                      'SKIP_BAD': '1' if body.get('skipBad') else '',
                                      'DESCRIPTION': str(body.get('description') or '')[:500]}, who, 'ingest')
        # This ingest replaces what is staged under the name:  the files an earlier one copied go with it.
        try:
            gone = drop_image_files(folder, before)
            if gone:
                record(who, 'discard', {'table': folder, 'imageFiles': gone, 'why': 'replaced by a new ingest'})
        except Exception as e:
            print(f'image files of the earlier staging not removed: {e!r}')
        return started
    return run_ingest(folder, {'MODE': 'convert', 'SRC_BUCKET': STATE_BUCKET, 'SRC_KEY': key, 'SCHEMA_KEY': schema,
                               'DESCRIPTION': str(body.get('description') or '')[:500], 'RA': ra, 'DEC': dec},
                      who, 'ingest')


