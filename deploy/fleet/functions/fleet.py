"""
The fleet view of Archive in a Box (INSTANCES-DESIGN.md, phase 5):  every instance on one page, for IPAC.

It only reads.  For each instance named in the fleet bucket's instances.json (written by the fleet's
deploy.sh from the fork's instances/*.json), it asks AWS whether the service runs, which release it runs,
the instance's own panel's state (its alert rules, canary, schedule and tables, as that panel last saw
them), and CloudWatch for its requests and running hours over the last week.  Nothing here may change an
instance:  its role has no right to.

Requests:  GET /api/config (open:  how to sign in), GET /api/fleet (signed in).
"""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import boto3
from botocore.exceptions import ClientError

FLEET_BUCKET = os.environ.get('FLEET_BUCKET', '')
SIGN_IN = os.environ.get('SIGN_IN', 'required') == 'required'
SIGN_IN_POOL = os.environ.get('SIGN_IN_POOL', '')
SIGN_IN_CLIENT = os.environ.get('SIGN_IN_CLIENT', '')
SIGN_IN_HOST = os.environ.get('SIGN_IN_HOST', '')
SIGN_IN_RETURN = os.environ.get('SIGN_IN_RETURN', '')
IMAGE_PREFIX = os.environ.get('IMAGE_PREFIX', 'aiab')

DAYS = 7
# Fargate in us-west-2, Linux on x86, by the hour (AWS's list price, December 2026).
VCPU_HOUR = 0.04048
GB_HOUR = 0.004445
# What an instance costs whether or not its task runs:  load balancer, firewall, the rest (the notes'
# figure for the demo, 18 December 2026).  An estimate, and said to be one.
STANDING_A_MONTH = 30.0
SEEN_FOR = 60            # seconds an answer is kept

_clients = {}
_kept = {'at': 0, 'answer': None}
_known = {}


def aws(service, region=None):
    key = (service, region)
    if key not in _clients:
        _clients[key] = boto3.client(service, region_name=region) if region else boto3.client(service)
    return _clients[key]


def respond(code, body):
    return {'statusCode': code, 'headers': {'Content-Type': 'application/json', 'Cache-Control': 'no-store'},
            'body': json.dumps(body, default=str)}


# ---------------------------------------------------------------- sign-in (as the panel's)

def token_claims(token):
    import base64
    try:
        part = token.split('.')[1]
        d = json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def ours(claims, pool=None, client=None):
    """A token of the fleet's own pool, made for the fleet's page.  Cognito's GetUser answers for a token
    of any pool in any account, so this check comes first (the panel's lesson of 23 November 2026)."""
    pool = SIGN_IN_POOL if pool is None else pool
    client = SIGN_IN_CLIENT if client is None else client
    if not pool or not client:
        return False
    region = pool.split('_')[0]
    return (claims.get('iss') == f'https://cognito-idp.{region}.amazonaws.com/{pool}'
            and claims.get('client_id') == client and claims.get('token_use') == 'access')


def signed_in(headers):
    token = headers.get('x-fleet-token', '')
    if not token or len(token) > 4096:
        return None
    held = _known.get(token)
    if held and time.time() - held[1] < 120 and time.time() < held[2]:
        return held[0]
    claims = token_claims(token)
    if not ours(claims):
        return None
    try:
        user = aws('cognito-idp').get_user(AccessToken=token)
    except ClientError:
        _known.pop(token, None)
        return None
    attrs = {a['Name']: a['Value'] for a in user.get('UserAttributes', [])}
    who = attrs.get('email') or user.get('Username') or 'someone'
    if len(_known) > 200:
        _known.clear()
    try:
        ends = float(claims.get('exp') or 0)
    except (TypeError, ValueError):
        ends = 0
    _known[token] = (who, time.time(), ends)
    return who


# ---------------------------------------------------------------- what is read, and how it is summed

def alerts_of(watch):
    """The panel's alert rules that are not ok:  [(rule, state, detail)]."""
    out = []
    for name, r in ((watch or {}).get('rules') or {}).items():
        if isinstance(r, dict) and r.get('state') not in (None, 'ok'):
            out.append({'rule': name, 'state': r.get('state'), 'detail': str(r.get('detail', ''))[:200]})
    return out


def canary_of(canary):
    last = (canary or {}).get('last') or {}
    if not last:
        return None
    if last.get('skipped'):
        return {'ok': None, 'at': last.get('at'), 'skipped': str(last['skipped'])[:60], 'checks': 0, 'failed': []}
    checks = last.get('checks') or []
    failed = [c.get('name') for c in checks if isinstance(c, dict) and not c.get('ok')]
    return {'ok': bool(last.get('ok')), 'at': last.get('at'), 'checks': len(checks), 'failed': failed[:5]}


def tables_of(datasets):
    """How many tables the panel last saw served, and their rows (those it knows);  None if it has not looked."""
    if not datasets:
        return None
    tables = datasets.get('tables') or {}
    rows = 0
    for t in tables.values():
        try:
            rows += int((t or {}).get('rows') or 0)
        except (TypeError, ValueError):
            pass
    return {'tables': len(tables), 'rows': rows, 'at': (datasets or {}).get('at')}


def running_hours(points):
    """Hours in which the service had a task, from ECS's CPU figure by the hour (a figure exists only
    for an hour in which a task ran)."""
    return sum(1 for p in points if (p or 0) > 0)


def task_rate(cpu_units, memory_mb):
    """Dollars an hour for one task of that size."""
    return float(cpu_units) / 1024 * VCPU_HOUR + float(memory_mb) / 1024 * GB_HOUR


def estimate(hours, tasks_rate, days=DAYS):
    return round(hours * tasks_rate + STANDING_A_MONTH * days / 30.4, 2)


# ---------------------------------------------------------------- one instance

def _state(bucket, name):
    try:
        return json.loads(aws('s3').get_object(Bucket=bucket, Key=f'state/{name}.json')['Body'].read())
    except (ClientError, ValueError):
        return None


def _outputs(stack, region):
    s = aws('cloudformation', region).describe_stacks(StackName=stack)['Stacks'][0]
    return {o['OutputKey']: o['OutputValue'] for o in s.get('Outputs', [])}


def _resource(stack, lid, region):
    return aws('cloudformation', region).describe_stack_resource(
        StackName=stack, LogicalResourceId=lid)['StackResourceDetail']['PhysicalResourceId']


def _release(name, region):
    ecr = aws('ecr', region)
    got = ecr.batch_get_image(repositoryName=f'{IMAGE_PREFIX}-tap', imageIds=[{'imageTag': f'at-{name}'}]).get('images') or []
    if not got:
        return None
    tags = ecr.describe_images(repositoryName=f'{IMAGE_PREFIX}-tap',
                               imageIds=[{'imageDigest': got[0]['imageId']['imageDigest']}])['imageDetails'][0].get('imageTags', [])
    return next((t for t in tags if len(t) == 7 and all(c in '0123456789abcdef' for c in t)), '?')


def _metrics(region, cluster, service, distribution, now):
    start = now - timedelta(days=DAYS)
    out = {'requests': None, 'byDay': [], 'hours': None}
    if distribution:
        r = aws('cloudwatch', 'us-east-1').get_metric_data(
            MetricDataQueries=[{'Id': 'r', 'MetricStat': {'Metric': {'Namespace': 'AWS/CloudFront', 'MetricName': 'Requests',
                                'Dimensions': [{'Name': 'DistributionId', 'Value': distribution}, {'Name': 'Region', 'Value': 'Global'}]},
                                'Period': 86400, 'Stat': 'Sum'}}],
            StartTime=start, EndTime=now)['MetricDataResults'][0]
        days = sorted(zip(r['Timestamps'], r['Values']))
        out['byDay'] = [{'day': t.strftime('%Y-%m-%d'), 'requests': int(v)} for t, v in days]
        out['requests'] = int(sum(v for _, v in days))
    r = aws('cloudwatch', region).get_metric_data(
        MetricDataQueries=[{'Id': 'c', 'MetricStat': {'Metric': {'Namespace': 'AWS/ECS', 'MetricName': 'CPUUtilization',
                            'Dimensions': [{'Name': 'ClusterName', 'Value': cluster}, {'Name': 'ServiceName', 'Value': service}]},
                            'Period': 3600, 'Stat': 'SampleCount'}}],
        StartTime=start, EndTime=now)['MetricDataResults'][0]
    out['hours'] = running_hours(r['Values'])
    return out


def instance_line(d, account, now=None):
    now = now or datetime.now(timezone.utc)
    region = d.get('region', 'us-west-2')
    line = {'instance': d['name'], 'title': d.get('title', d['name']), 'region': region, 'problems': []}
    if d.get('account') and d['account'] != account:
        line['state'] = 'elsewhere'
        line['problems'].append(f"in account {d['account']}, which this view does not read yet")
        return line
    st = d['stacks']

    def part(what, fn):
        try:
            return fn()
        except Exception as e:
            line['problems'].append(f'{what}:  {type(e).__name__}:  {str(e)[:160]}')
            return None

    svc_out = part('service stack', lambda: _outputs(st['service'], region))
    if svc_out is None:
        line['state'] = 'not made'
        return line
    line['service'] = (svc_out.get('TapUrl') or '').rsplit('/TAP', 1)[0] + '/'
    pan_out = part('panel stack', lambda: _outputs(st['panel'], region)) or {}
    line['panel'] = pan_out.get('PanelUrl')

    cluster = part('cluster', lambda: _resource(st['service'], 'Cluster', region))
    # The stack gives the service's ARN;  ECS and its metrics name it by its last part.
    service = part('service', lambda: (_resource(st['service'], 'Service', region) or '').split('/')[-1] or None)
    distribution = part('distribution', lambda: _resource(st['service'], 'Distribution', region))
    rate = None
    if cluster and service:
        s = part('ECS', lambda: aws('ecs', region).describe_services(cluster=cluster, services=[service])['services'][0])
        if s:
            line['tasks'] = {'running': s['runningCount'], 'desired': s['desiredCount']}
            line['state'] = 'running' if s['desiredCount'] else 'standby'
            td = part('task definition', lambda: aws('ecs', region).describe_task_definition(
                taskDefinition=s['taskDefinition'])['taskDefinition'])
            if td:
                rate = task_rate(td.get('cpu') or 0, td.get('memory') or 0)
                line['task'] = {'cpu': int(td.get('cpu') or 0), 'memoryMB': int(td.get('memory') or 0)}
    line.setdefault('state', 'unknown')
    line['release'] = part('release', lambda: _release(d['name'], region))

    bucket = pan_out.get('Bucket')
    if bucket:
        line['alerts'] = alerts_of(part('alerts', lambda: _state(bucket, 'watch')))
        line['canary'] = canary_of(part('canary', lambda: _state(bucket, 'canary')))
        sched = part('schedule', lambda: _state(bucket, 'schedule')) or {}
        line['schedule'] = ({'on': True, 'days': sched.get('days'), 'start': sched.get('start'), 'end': sched.get('end'),
                             'tz': sched.get('tz')} if sched.get('enabled') else {'on': False})
        line['data'] = tables_of(part('tables', lambda: _state(bucket, 'datasets')))
    else:
        line['problems'].append('no panel bucket:  its alerts, canary and tables are not known')

    if cluster and service:
        m = part('metrics', lambda: _metrics(region, cluster, service, distribution, now))
        if m:
            line.update(m)
            if rate is not None and m['hours'] is not None:
                line['cost'] = {'estimate': estimate(m['hours'], rate), 'runningHours': m['hours'],
                                'taskPerHour': round(rate, 4), 'standingPerMonth': STANDING_A_MONTH}
    return line


# ---------------------------------------------------------------- the fleet

def instances():
    body = aws('s3').get_object(Bucket=FLEET_BUCKET, Key='instances.json')['Body'].read()
    d = json.loads(body)
    return d.get('instances', []) if isinstance(d, dict) else d


def releases(lines, most=12):
    """The latest releases built, and which instances run each."""
    s3 = aws('s3')
    keys = []
    for page in s3.get_paginator('list_objects_v2').paginate(Bucket=FLEET_BUCKET, Prefix='releases/'):
        keys += page.get('Contents', [])
    keys.sort(key=lambda o: o['LastModified'], reverse=True)
    out = []
    for o in keys[:most]:
        try:
            r = json.loads(s3.get_object(Bucket=FLEET_BUCKET, Key=o['Key'])['Body'].read())
        except (ClientError, ValueError):
            continue
        tag = r.get('release') or o['Key'].rsplit('/', 1)[-1].removesuffix('.json')
        out.append({'release': tag, 'built': r.get('built') or o['LastModified'].isoformat(), 'firefly': r.get('firefly'),
                    'runBy': [l['instance'] for l in lines if l.get('release') == tag]})
    return out


def account_cost(now):
    """What the whole account spent in the last week, by Cost Explorer (each call costs a cent, so kept six
    hours).  All instances and the account's other work together:  the tag that would split it by instance
    is not active in billing."""
    kept = None
    try:
        kept = json.loads(aws('s3').get_object(Bucket=FLEET_BUCKET, Key='state/cost.json')['Body'].read())
        if time.time() - kept.get('at', 0) < 6 * 3600:
            return kept
    except (ClientError, ValueError):
        pass
    start, end = (now - timedelta(days=DAYS)).strftime('%Y-%m-%d'), now.strftime('%Y-%m-%d')
    try:
        r = aws('ce', 'us-east-1').get_cost_and_usage(TimePeriod={'Start': start, 'End': end}, Granularity='DAILY',
                                                       Metrics=['UnblendedCost'])
    except ClientError as e:
        return kept or {'error': str(e)[:200]}
    total = sum(float(d['Total']['UnblendedCost']['Amount']) for d in r['ResultsByTime'])
    out = {'from': start, 'to': end, 'total': round(total, 2), 'at': time.time()}
    try:
        aws('s3').put_object(Bucket=FLEET_BUCKET, Key='state/cost.json', Body=json.dumps(out).encode())
    except ClientError:
        pass
    return out


def fleet():
    if _kept['answer'] and time.time() - _kept['at'] < SEEN_FOR:
        return _kept['answer']
    now = datetime.now(timezone.utc)
    account = aws('sts').get_caller_identity()['Account']
    named = instances()
    with ThreadPoolExecutor(max_workers=8) as pool:
        lines = list(pool.map(lambda d: instance_line(d, account, now), named))
    answer = {'instances': lines, 'releases': releases(lines), 'account': account,
              'accountCost': account_cost(now), 'days': DAYS, 'asOf': time.time()}
    _kept.update(at=time.time(), answer=answer)
    return answer


def handler(event, context):
    http = event.get('requestContext', {}).get('http', {})
    headers = {k.lower(): v for k, v in (event.get('headers') or {}).items()}
    name = event.get('rawPath', '').rstrip('/').split('/')[-1]
    if name == 'config':
        return respond(200, {'signIn': SIGN_IN, 'host': SIGN_IN_HOST, 'client': SIGN_IN_CLIENT, 'returnTo': SIGN_IN_RETURN})
    user = None
    if SIGN_IN:
        user = signed_in(headers)
        if not user:
            return respond(401, {'error': 'Sign in to see the fleet.'})
    if http.get('method', 'GET') != 'GET':
        return respond(405, {'error': 'The fleet view only reads.'})
    if name != 'fleet':
        return respond(404, {'error': f'Nothing named {name!r}'})
    try:
        out = dict(fleet())
        out['user'] = user
        return respond(200, out)
    except Exception as e:
        print(f'fleet failed: {e!r}')
        return respond(500, {'error': f'{type(e).__name__}: {e}'[:500]})
