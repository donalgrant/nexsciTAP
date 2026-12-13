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


def handler(event, context=None):
    if not TOKEN_STORE:
        raise RuntimeError('No store named (TOKEN_STORE).')
    what = event.get('do') if isinstance(event, dict) else None
    if what == 'address':
        ips = running_addresses()
        gone = write_addresses(kvs(), TOKEN_STORE, ips) if ips else []
        return {'written': ips, 'removed': gone}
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
