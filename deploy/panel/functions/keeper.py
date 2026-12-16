"""
The store keeper:  the one writer of the door's key-value store besides the panel.

The door (CloudFront's AccessFunction) reads one key-value store, which
holds the access tokens ("t-"), the browsers' sessions ("s-") and the
public addresses of the service's tasks.  Until 12 December 2026 the TAP
task wrote it directly, for the account page and for its own address, so
code running in the task could have made a token for anyone (security
review of 12 December 2026, item 3:  an IAM policy cannot name keys).
Now the task may only call this function, which writes:

    {"do": "address"}
        The public addresses of the service's running tasks, found from ECS
        and EC2, not from the caller;  addresses not written for an hour go.
        Returns {"written": [addresses], "removed": [keys]}.

    {"do": "account", "token": <the account page's Cognito access token>, "asked": {...}}
        One request of the account page (TAP/account.py, keep()):  Cognito
        vouches for the token here, and the person may touch only their own
        tokens and sessions.  Returns {"status", "body", "user", "mfa",
        "note", "cookie"}.  Its action "handoff" makes a code good once and for
        a minute, which the service's host redeems (below):  the account page
        has a host of its own (security review of 12 December 2026, item 2).

    {"do": "redeem", "code": <a handoff code>}
        The code becomes the person's browser session, once;  returns as
        "account" does, the cookie for the service's host to set.

And, called by the service's CloudFront distribution alone (its function URL,
signed by the distribution's origin access control;  security review of 12
December 2026, item 3's remainder), the account page's own two addresses, so
that the page's sign-in and its handoff codes never pass through the TAP task:

    POST /account/api       the page's JSON request, with its Cognito token in
                            X-Account-Token:  as "account" above.
    POST /account/session   from the account host's page only (its Origin):
                            a handoff code becomes the cookie of the service's
                            host, or "end" clears it.  OPTIONS answers CORS.

The distribution names the account host to it in X-Account-Host (an origin
header no viewer can set);  without one, /account/session does not exist.

The service's task is given a second function of this same code,
address_handler, which does "address" and refuses everything else:  with the
account page's requests coming here from CloudFront, its address is all the
task needs written, and a task that could still ask for "redeem" could turn a
sign-in code it had seen into that person's session.

It is packaged with copies of TAP/account.py, tools/access_token.py and
deploy/ec2/register_address.py (deploy/panel/deploy.sh).
"""
import json
import os
import re
import time

TOKEN_STORE = os.environ.get('TOKEN_STORE', '')
SERVICE_STACK = os.environ.get('SERVICE_STACK', '')
STALE = 3600                    # an address not written for this long is removed
ADDRESS = re.compile(r'\d+(-\d+){3}')

_clients = {}


def client(name, **kw):
    if name not in _clients:
        import boto3
        _clients[name] = boto3.client(name, **kw)
    return _clients[name]


def kvs():
    return client('cloudfront-keyvaluestore', region_name='us-east-1')


def running_addresses(cfn=None, ecs=None, ec2=None):
    """The public IPv4 addresses of the service's running tasks."""
    cfn, ecs, ec2 = cfn or client('cloudformation'), ecs or client('ecs'), ec2 or client('ec2')
    def physical(logical):
        return cfn.describe_stack_resource(StackName=SERVICE_STACK, LogicalResourceId=logical)[
            'StackResourceDetail']['PhysicalResourceId']
    cluster, service = physical('Cluster'), physical('Service')
    arns = ecs.list_tasks(cluster=cluster, serviceName=service.split('/')[-1], desiredStatus='RUNNING').get('taskArns', [])
    if not arns:
        return []
    enis = [d['value'] for t in ecs.describe_tasks(cluster=cluster, tasks=arns).get('tasks', [])
            for a in t.get('attachments', []) if a.get('type') == 'ElasticNetworkInterface'
            for d in a.get('details', []) if d.get('name') == 'networkInterfaceId']
    if not enis:
        return []
    found = ec2.describe_network_interfaces(NetworkInterfaceIds=enis).get('NetworkInterfaces', [])
    return sorted({n['Association']['PublicIp'] for n in found if n.get('Association', {}).get('PublicIp')})


def write_addresses(store, arn, ips, now=None):
    """Write these addresses with the time, and remove addresses long unwritten.  Returns what was removed."""
    import access_token
    now = int(now or time.time())
    mine = {ip.replace('.', '-') for ip in ips}
    stale = []
    more = {}
    while True:
        page = store.list_keys(KvsARN=arn, **more)
        stale += [i['Key'] for i in page.get('Items', [])
                  if ADDRESS.fullmatch(i['Key']) and i['Key'] not in mine
                  and not (i['Value'].isdigit() and now - int(i['Value']) < STALE)]
        if not page.get('NextToken'):
            break
        more = {'NextToken': page['NextToken']}
    access_token.change(store, arn, puts=[(k, str(now)) for k in sorted(mine)], deletes=stale[:40])
    return stale[:40]


def _record(where, act, status, user='', addr=''):
    """One line a request, for whoever watches:  the person, the address, never a token or code."""
    print(json.dumps({'keeper': where, 'act': act, 'status': status, 'user': user, 'addr': addr},
                     separators=(',', ':')))


def http(event):
    """A request of the account page, from the service's distribution (its function URL)."""
    import base64
    import account
    from urllib.parse import parse_qsl
    head = {str(k).lower(): v for k, v in (event.get('headers') or {}).items()}
    method = (event.get('requestContext') or {}).get('http', {}).get('method', '')
    path = event.get('rawPath', '')
    body = event.get('body') or ''
    if event.get('isBase64Encoded'):
        body = base64.b64decode(body).decode('latin-1')
    addr = re.sub(r'[^0-9A-Za-z.:-]', '', head.get('x-viewer-ip', ''))[:64]

    def answer(status, out, cookie=None, more=None):
        r = {'statusCode': status, 'body': json.dumps(out),
             'headers': dict({'Content-Type': 'application/json', 'Cache-Control': 'no-store'}, **(more or {}))}
        if cookie:
            r['cookies'] = [cookie]
        return r

    if path == '/account/api':
        if method != 'POST':
            return answer(405, {'error': 'POST only.'})
        if not 0 < len(body) <= 16384:
            return answer(400, {'error': 'The page sent nothing this service can read.'})
        try:
            asked = json.loads(body)
        except ValueError:
            return answer(400, {'error': 'The page sent nothing this service can read.'})
        asked = asked if isinstance(asked, dict) else {}
        out = account.keep(head.get(account.HEADER.lower(), ''), asked, kvs(), TOKEN_STORE)
        _record('api', str(asked.get('action', ''))[:20], out['status'], out.get('user') or '', addr)
        return answer(out['status'], out['body'], out.get('cookie'))

    if path == '/account/session':
        host = re.sub(r'[^A-Za-z0-9.-]', '', head.get('x-account-host', ''))
        if not host:
            return answer(404, {'error': 'Not found.'})
        origin = f'https://{host}'
        cors = {'Vary': 'Origin'}
        if head.get('origin') == origin:
            cors.update({'Access-Control-Allow-Origin': origin, 'Access-Control-Allow-Credentials': 'true'})
        if method == 'OPTIONS':
            # The page sends x-amz-content-sha256, which CloudFront's signing for this function
            # needs (an origin access control does not hash a body), so the browser asks first.
            if head.get('origin') != origin:
                return answer(403, {'error': 'Only the account page may ask this.'}, more=cors)
            cors.update({'Access-Control-Allow-Methods': 'POST', 'Access-Control-Max-Age': '600',
                         'Access-Control-Allow-Headers': 'content-type, x-amz-content-sha256'})
            return answer(204, {}, more=cors)
        if method != 'POST':
            return answer(405, {'error': 'POST only.'}, more=cors)
        if head.get('origin') != origin:
            _record('session', 'origin', 403, '', addr)
            return answer(403, {'error': 'Only the account page may ask this.'}, more=cors)
        if not 0 < len(body) <= 1024:
            return answer(400, {'error': 'Nothing this service can read.'}, more=cors)
        asked = dict(parse_qsl(body))
        if asked.get('end') == '1':
            _record('session', 'end', 200, '', addr)
            return answer(200, {'ended': True}, account.cookie(None), cors)
        out = account.redeemed(kvs(), TOKEN_STORE, asked.get('code', ''))
        _record('session', 'redeem', out['status'], out.get('user') or '', addr)
        return answer(out['status'], out['body'], out.get('cookie'), cors)

    return answer(404, {'error': 'Not found.'})


def keep_addresses():
    ips = running_addresses()
    gone = write_addresses(kvs(), TOKEN_STORE, ips) if ips else []
    return {'written': ips, 'removed': gone}


def address_handler(event, context=None):
    """The function the service's task may call (AddressKeeper in the panel's stack):  its address, and nothing else."""
    if not TOKEN_STORE:
        raise RuntimeError('No store named (TOKEN_STORE).')
    if not isinstance(event, dict) or event.get('do') != 'address':
        raise ValueError('Only the address of a running task is written here.')
    return keep_addresses()


def handler(event, context=None):
    if not TOKEN_STORE:
        raise RuntimeError('No store named (TOKEN_STORE).')
    if isinstance(event, dict) and 'requestContext' in event and 'rawPath' in event:
        try:
            return http(event)
        except Exception as e:
            print(json.dumps({'keeper': 'http', 'error': repr(e)[:300]}))
            return {'statusCode': 503, 'headers': {'Content-Type': 'application/json', 'Cache-Control': 'no-store'},
                    'body': json.dumps({'error': 'The tokens could not be reached.  Try again shortly.'})}
    what = event.get('do') if isinstance(event, dict) else None
    if what == 'address':
        return keep_addresses()
    if what == 'account':
        import account
        token = event.get('token') if isinstance(event.get('token'), str) else ''
        asked = event.get('asked') if isinstance(event.get('asked'), dict) else {}
        out = account.keep(token, asked, kvs(), TOKEN_STORE)
        if out['status'] >= 500:
            print(json.dumps({'keeper': 'account', 'status': out['status']}))
        return out
    if what == 'redeem':
        import account
        out = account.redeemed(kvs(), TOKEN_STORE, event.get('code'))
        print(json.dumps({'keeper': 'redeem', 'status': out['status']}))
        return out
    raise ValueError('Not something the store keeper does.')
