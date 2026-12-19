#!/usr/bin/env python3
"""
One instance of Archive in a Box, from its description file (INSTANCES-DESIGN.md).

    instance.py check   NAME            the file read and checked;  nothing asked of AWS
    instance.py plan    NAME            each stack's change set from the file, nothing applied
    instance.py update  NAME            the same, applied once read (asks, or YES=1)
    instance.py status  [NAME ...]      every instance (or those named):  running, release, its pages
    instance.py release NAME RELEASE    the instance moved to a release (tools/rebuild.sh --run)
    instance.py create  NAME            a new instance's four stacks, in order (asks;  billable)
    instance.py delete  NAME            its stacks, after its name is typed;  bucket and people kept

NAME is a file instances/NAME.json in the fork (or a path to one).  The file names everything that
makes the instance itself;  its limits are its stacks' own, changed from its panel, and a plan never
touches them.  Every command refuses an account that is not the file's.  The profile is AIAB_PROFILE,
or ipac-mgr.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTANCES = os.path.join(ROOT, 'instances')
PROFILE = os.environ.get('AIAB_PROFILE', 'ipac-mgr')
NAME = re.compile(r'[a-z][a-z0-9-]{1,20}')
CIDR = re.compile(r'(25[0-5]|2[0-4]\d|1?\d?\d)(\.(25[0-5]|2[0-4]\d|1?\d?\d)){3}/(3[0-2]|[12]?\d)')
HOST = re.compile(r'([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}')
TITLE = re.compile(r'[A-Za-z0-9 .,()&-]{1,60}')


class Wrong(Exception):
    pass


# ---------------------------------------------------------------- the file

def load(name):
    path = name if name.endswith('.json') else os.path.join(INSTANCES, name + '.json')
    try:
        with open(path) as f:
            d = json.load(f)
    except (OSError, ValueError) as e:
        raise Wrong(f'{path}:  {e}')
    return checked(d)


def stacks_of(d):
    """The four stacks' names:  the file's own, or aiab-<name>-<part>."""
    given = d.get('stacks') or {}
    return {part: given.get(part) or f"aiab-{d['name']}-{part}" for part in ('people', 'firewall', 'service', 'panel')}


def checked(d):
    """The file, refused with the reason if anything in it is not as an instance's must be."""
    problems = []
    need = lambda k: d.get(k) or problems.append(f'no {k}')
    for k in ('name', 'title', 'account', 'region', 'bucket', 'allowedRanges', 'adminRanges', 'network', 'domain'):
        need(k)
    if problems:
        raise Wrong('; '.join(problems))
    if not NAME.fullmatch(d['name']):
        problems.append(f"name {d['name']!r}:  a lowercase letter, then letters, digits or -, at most 21")
    for k in ('title', 'panelTitle'):
        if d.get(k) and not TITLE.fullmatch(d[k]):
            problems.append(f'{k}:  letters, digits, spaces and . , ( ) & - only, at most 60')
    if d.get('homeName') and not re.fullmatch(r'[A-Za-z0-9 .&-]{1,40}', d['homeName']):
        problems.append('homeName:  plain words, at most 40')
    if not re.fullmatch(r'\d{12}', str(d['account'])):
        problems.append('account:  twelve digits')
    for k in ('allowedRanges', 'adminRanges'):
        rs = d[k]
        if not isinstance(rs, list) or not rs or not all(isinstance(r, str) and CIDR.fullmatch(r) for r in rs):
            problems.append(f'{k}:  a list of address ranges written a.b.c.d/n')
    if len(d['allowedRanges']) != 2:
        problems.append('allowedRanges:  exactly two (the service stack takes AllowedCidr1 and 2;  more are let in from the panel)')
    if d.get('outsideAccess', 'off') not in ('off', 'on', 'panel'):
        problems.append('outsideAccess:  off, on or panel')
    dom = d['domain']
    for k in ('service', 'admin', 'account'):
        if dom.get(k) and not HOST.fullmatch(dom[k]):
            problems.append(f'domain.{k}:  a host name')
    for k, arn in (dom.get('certificates') or {}).items():
        if not re.fullmatch(r'arn:aws:acm:[a-z0-9-]+:\d{12}:certificate/[0-9a-f-]+', arn or ''):
            problems.append(f'domain.certificates.{k}:  a certificate ARN')
        elif arn.split(':')[4] != str(d['account']):
            problems.append(f'domain.certificates.{k}:  in another account')
    if not re.fullmatch(r'[a-z0-9][a-z0-9.-]{2,62}', d['bucket']):
        problems.append('bucket:  an S3 bucket name')
    net = d['network']
    if not re.fullmatch(r'vpc-[0-9a-f]+', net.get('vpc', '')) or not re.fullmatch(r'subnet-[0-9a-f]+(,subnet-[0-9a-f]+)+', net.get('subnets', '')):
        problems.append('network:  a vpc and two or more subnets, separated by commas')
    if problems:
        raise Wrong('; '.join(problems))
    return d


def settings(d):
    """What the file sets of each stack, by part.  Anything not here (limits, secrets, the store
    keeper and the like) is the stack's own and is kept as it is."""
    st = stacks_of(d)
    dom, certs = d['domain'], d['domain'].get('certificates') or {}
    service = {
        'ServiceTitle': d['title'], 'HomeName': d.get('homeName', 'Caltech'),
        'CatalogBucket': d['bucket'], 'VpcId': d['network']['vpc'], 'SubnetIds': d['network']['subnets'],
        'AllowedCidr1': d['allowedRanges'][0], 'AllowedCidr2': d['allowedRanges'][1],
        'OutsideAccess': d.get('outsideAccess', 'off'),
        'DomainName': dom.get('service', ''), 'AccountDomainName': dom.get('account', ''),
        'OriginDomainName': dom.get('origin', ''),
        'CertificateArn': certs.get('service', ''), 'OriginCertificateArn': certs.get('origin', ''),
        'PublicOriginCertificateArn': certs.get('publicOrigin', ''),
        'Tables': d.get('tables', ''),
    }
    for image in ('Tap', 'Proxy', 'Firefly'):
        repo = {'Tap': 'tap', 'Proxy': 'proxy', 'Firefly': 'firefly'}[image]
        service[image + 'Image'] = f"{d['account']}.dkr.ecr.{d['region']}.amazonaws.com/aiab-{repo}:at-{d['name']}"
    panel = {
        'Instance': d['name'], 'ServiceStack': st['service'], 'FirewallStack': st['firewall'],
        'ServiceTitle': d.get('panelTitle', d['title']), 'HomeName': d.get('homeName', 'Caltech'),
        'CatalogBucket': d['bucket'], 'VpcId': d['network']['vpc'], 'SubnetIds': d['network']['subnets'],
        'AdminCidr': ','.join(d['adminRanges']),
        'DomainName': dom.get('admin', ''), 'CertificateArn': certs.get('admin', ''),
        'ServiceUrl': 'https://' + dom['service'] if dom.get('service') else '',
    }
    people = {'ServiceName': dom.get('service', ''), 'AccountName': dom.get('account') or dom.get('service', '')}
    if not dom.get('service'):
        # No host name yet:  the people's pool and the panel go on naming the service by CloudFront's own
        # address, which only the stacks know (as the demo did from 18 December 2026).
        people = {}
        panel.pop('ServiceUrl')
    return {'service': service, 'panel': panel, 'people': people, 'firewall': {}}


# ---------------------------------------------------------------- AWS

def aws(*args, region=None, check=True):
    cmd = ['aws', *args, '--profile', PROFILE, '--output', 'json']
    if region:
        cmd += ['--region', region]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if check and r.returncode:
        raise Wrong(f"aws {' '.join(args[:2])}:  {r.stderr.strip()[-400:]}")
    return json.loads(r.stdout) if r.stdout.strip() else {}


def same_account(d):
    got = aws('sts', 'get-caller-identity')['Account']
    if got != str(d['account']):
        raise Wrong(f"the profile {PROFILE} is in account {got}, not this instance's {d['account']}")


def region_of(d, part):
    return 'us-east-1' if part == 'firewall' else d['region']


def parameters(stack, region):
    r = aws('cloudformation', 'describe-stacks', '--stack-name', stack, region=region, check=False)
    if not r.get('Stacks'):
        return None
    return {p['ParameterKey']: p.get('ParameterValue', '') for p in r['Stacks'][0].get('Parameters', [])}


def panel_command(d):
    """The command that deploys the instance's panel with the file's settings (deploy/panel/deploy.sh)."""
    st, p = stacks_of(d), settings(d)['panel']
    env = {'AWS_PROFILE': PROFILE, 'AWS_REGION': d['region'], 'STACK': st['panel'], 'SERVICE_STACK': st['service'],
           'PEOPLE_STACK': st['people'], 'CATALOG_BUCKET': d['bucket'], 'INSTANCE': d['name'],
           'PROJECT_TAG': 'archive-in-a-box-pilot' if d['name'] == 'pilot' else 'archive-in-a-box',
           'FIREWALL_STACK': st['firewall'], 'SERVICE_TITLE': p['ServiceTitle'], 'HOME_NAME': p['HomeName']}
    if p.get('DomainName'):
        env['DOMAIN_NAME'], env['CERTIFICATE_ARN'] = p['DomainName'], p['CertificateArn']
    return ' '.join(f"{k}='{v}'" for k, v in env.items()) + f" deploy/panel/deploy.sh {p['AdminCidr']}"


def tags_of(d, stack, region):
    """The tags a change set must carry:  the stack's own, as they are, with aiab:instance=<name> added if it
    lacks it.  CloudFormation replaces a stack's tags with whatever a change set names, so a fixed list
    here would take away an instance's own (found by the tutorial's writer, 18 December 2026, before any
    update was run)."""
    r = aws('cloudformation', 'describe-stacks', '--stack-name', stack, region=region, check=False)
    tags = {t['Key']: t['Value'] for t in ((r.get('Stacks') or [{}])[0].get('Tags') or [])}
    tags.setdefault('aiab:instance', d['name'])
    tags.setdefault('Project', 'archive-in-a-box')
    return [f'Key={k},Value={v}' for k, v in sorted(tags.items())]


def template_keys(path):
    """The parameters a template takes (by reading its Parameters section:  no YAML library needed)."""
    text = open(path).read()
    block = text[text.index('\nParameters:\n') + 13:]
    block = block[:re.search(r'\n[A-Za-z]', block).start()]
    return set(re.findall(r'^  ([A-Za-z0-9]+):\s*$', block, re.M))


TEMPLATES = {'service': 'deploy/fargate/stack.yaml', 'panel': 'deploy/panel/stack.yaml',
             'people': 'deploy/people/stack.yaml', 'firewall': 'deploy/fargate/waf.yaml'}


def differences(d, part, have):
    """What the file would change of a stack as it stands:  {setting: (now, wanted)}.  Settings the
    template does not take are left out (so an older template is not asked for new ones)."""
    want = settings(d)[part]
    keys = template_keys(os.path.join(ROOT, TEMPLATES[part]))
    return {k: (have.get(k), v) for k, v in want.items() if k in keys and have.get(k, '') != v}


def plan(d, quiet=False):
    """Each stack's differences from the file.  None for a stack that does not exist."""
    same_account(d)
    out = {}
    for part, stack in stacks_of(d).items():
        have = parameters(stack, region_of(d, part))
        out[part] = None if have is None else differences(d, part, have)
    if not quiet:
        for part, diff in out.items():
            stack = stacks_of(d)[part]
            if diff is None:
                print(f'{part:9} {stack}:  not made yet')
            elif not diff:
                print(f'{part:9} {stack}:  as the file says')
            else:
                print(f'{part:9} {stack}:')
                for k, (now, want) in diff.items():
                    print(f'            {k}:  {now!r} -> {want!r}')
    return out


def apply(d, part, changes, yes):
    """One stack updated through a change set, read before it is applied:  every other setting kept,
    as tools/stack-set.sh does."""
    stack, region = stacks_of(d)[part], region_of(d, part)
    have = parameters(stack, region)
    keys = template_keys(os.path.join(ROOT, TEMPLATES[part]))
    params = [{'ParameterKey': k, 'ParameterValue': changes[k][1]} if k in changes else
              {'ParameterKey': k, 'UsePreviousValue': True} for k in sorted(keys) if k in have or k in changes]
    name = f'instance-{int(time.time())}'
    template = os.path.join(ROOT, TEMPLATES[part])
    body = ['--template-body', 'file://' + template]
    if os.path.getsize(template) > 51200:
        # Over CloudFormation's limit for a template sent whole:  by way of the instance's bucket, under
        # templates/, which the service does not read (as tools/stack-set.sh does).
        key = f'templates/{stack}-{time.strftime("%Y%m%d-%H%M%S")}.yaml'
        aws('s3', 'cp', '--quiet', template, f"s3://{d['bucket']}/{key}")
        body = ['--template-url', f"https://{d['bucket']}.s3.{d['region']}.amazonaws.com/{key}"]
    with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
        json.dump(params, f)
    aws('cloudformation', 'create-change-set', '--stack-name', stack, '--change-set-name', name, *body,
        '--parameters', 'file://' + f.name, '--capabilities', 'CAPABILITY_IAM', 'CAPABILITY_NAMED_IAM',
        '--tags', *tags_of(d, stack, region), region=region)
    subprocess.run(['aws', 'cloudformation', 'wait', 'change-set-create-complete', '--stack-name', stack,
                    '--change-set-name', name, '--profile', PROFILE, '--region', region], capture_output=True)
    cs = aws('cloudformation', 'describe-change-set', '--stack-name', stack, '--change-set-name', name, region=region)
    for c in cs.get('Changes', []):
        rc = c['ResourceChange']
        print(f"  {rc['Action']:7} {rc['LogicalResourceId']:28} replace={rc.get('Replacement', '-')}")
    if not yes and input(f'Apply to {stack}? [y/N] ').strip().lower() != 'y':
        aws('cloudformation', 'delete-change-set', '--stack-name', stack, '--change-set-name', name, region=region)
        print('  not applied')
        return
    aws('cloudformation', 'execute-change-set', '--stack-name', stack, '--change-set-name', name, region=region)
    subprocess.run(['aws', 'cloudformation', 'wait', 'stack-update-complete', '--stack-name', stack,
                    '--profile', PROFILE, '--region', region], capture_output=True)
    print('  ' + aws('cloudformation', 'describe-stacks', '--stack-name', stack, region=region)['Stacks'][0]['StackStatus'])


def status(d):
    same_account(d)
    st = stacks_of(d)
    svc = parameters(st['service'], d['region'])
    line = {'instance': d['name'], 'title': d['title']}
    if svc is None:
        line['state'] = 'not made'
        return line
    cluster = aws('cloudformation', 'describe-stack-resource', '--stack-name', st['service'],
                  '--logical-resource-id', 'Cluster', region=d['region'])['StackResourceDetail']['PhysicalResourceId']
    service = aws('cloudformation', 'describe-stack-resource', '--stack-name', st['service'],
                  '--logical-resource-id', 'Service', region=d['region'])['StackResourceDetail']['PhysicalResourceId']
    s = aws('ecs', 'describe-services', '--cluster', cluster, '--services', service, region=d['region'])['services'][0]
    line['tasks'] = f"{s['runningCount']}/{s['desiredCount']}"
    line['state'] = 'running' if s['desiredCount'] else 'standby'
    img = aws('ecr', 'batch-get-image', '--repository-name', 'aiab-tap', '--image-ids', f"imageTag=at-{d['name']}",
              region=d['region'], check=False).get('images') or []
    if img:
        digest = img[0]['imageId']['imageDigest']
        tags = aws('ecr', 'describe-images', '--repository-name', 'aiab-tap', '--image-ids',
                   f'imageDigest={digest}', region=d['region'])['imageDetails'][0].get('imageTags', [])
        line['release'] = next((t for t in tags if re.fullmatch(r'[0-9a-f]{7}', t)), '?')
    # Where each answers now (its own name once it has one, else CloudFront's), from the stacks themselves.
    out = lambda stack, key: next((o['OutputValue'] for o in (aws('cloudformation', 'describe-stacks', '--stack-name', stack,
                                   region=d['region'], check=False).get('Stacks') or [{}])[0].get('Outputs', [])
                                   if o['OutputKey'] == key), '')
    line['service'] = out(st['service'], 'TapUrl').rsplit('/TAP', 1)[0] + '/'
    line['panel'] = out(st['panel'], 'PanelUrl')
    return line


def run_release(d, release, yes):
    """The instance's tag at-<name> moved to a release on the three repositories, then its service
    restarted (unless in standby).  Every other instance is untouched:  each runs its own tag."""
    same_account(d)
    at, region = f"at-{d['name']}", d['region']
    moves = (('aiab-tap', release), ('aiab-proxy', release), ('aiab-firefly', f'2026.4.1-aiab-{release}'))
    if d['name'] == 'pilot' or yes or input(f"Move {d['name']} to release {release}? [y/N] ").strip().lower() == 'y':
        for repo, tag in moves:
            got = aws('ecr', 'batch-get-image', '--repository-name', repo, '--image-ids', f'imageTag={tag}',
                      region=region).get('images') or []
            if not got:
                raise Wrong(f'{repo}:{tag} is not there:  build the release first (tools/rebuild.sh --release-only)')
            r = subprocess.run(['aws', 'ecr', 'put-image', '--repository-name', repo, '--image-tag', at,
                                '--image-manifest', got[0]['imageManifest'], '--profile', PROFILE, '--region', region],
                               capture_output=True, text=True)
            if r.returncode and 'ImageAlreadyExistsException' not in r.stderr:
                raise Wrong(f'{repo}:  {r.stderr.strip()[-300:]}')
            print(f'  {repo}:{at} -> {tag}')
        line = status(d)
        if line.get('state') == 'running':
            st = stacks_of(d)['service']
            res = lambda lid: aws('cloudformation', 'describe-stack-resource', '--stack-name', st,
                                  '--logical-resource-id', lid, region=region)['StackResourceDetail']['PhysicalResourceId']
            aws('ecs', 'update-service', '--cluster', res('Cluster'), '--service', res('Service'),
                '--force-new-deployment', region=region)
            print('  restarting')
        else:
            print('  in standby:  it starts on the release')


def create(d, yes):
    """A new instance:  its bucket and four stacks, in order.  Each step asks (or YES=1).  Billable."""
    same_account(d)
    st = stacks_of(d)
    if parameters(st['service'], d['region']) is not None:
        raise Wrong(f"{st['service']} exists:  this is an update, not a create")
    steps = [
        f"the bucket {d['bucket']} (versioned, private, 30 days of old versions)",
        f"{st['people']} (its people's pool;  kept if the instance is deleted)",
        f"{st['firewall']} in us-east-1 (about 11 dollars a month)",
        f"{st['service']} (the task, load balancer and distribution:  about 18 dollars a month and 2.80 a running day)",
        f"{st['panel']} (its control panel and its administrators' pool)",
    ]
    print(f"To make the instance {d['name']} ({d['title']}) in account {d['account']}:")
    for s in steps:
        print('  ' + s)
    if not yes and input('Make it? [y/N] ').strip().lower() != 'y':
        print('Nothing made.')
        return
    raise Wrong('create is written as far as its plan;  its steps run with deploy/*/deploy.sh until phase 4 '
                '(INSTANCES-DESIGN.md), which is billable and waits on David Imel')


def delete(d):
    same_account(d)
    if d['name'] == 'pilot':
        raise Wrong('the pilot is not deleted by this tool')
    typed = input(f"Type the instance's name to delete its stacks ({d['name']}):  ").strip()
    if typed != d['name']:
        print('Nothing deleted.')
        return
    for part in ('panel', 'service', 'firewall'):
        stack = stacks_of(d)[part]
        aws('cloudformation', 'delete-stack', '--stack-name', stack, region=region_of(d, part), check=False)
        print(f'  {stack}:  deletion asked')
    print(f"Kept:  {stacks_of(d)['people']} (its pool has deletion protection) and the bucket {d['bucket']}.")


def main(argv):
    if len(argv) < 2 or argv[1] not in ('check', 'plan', 'update', 'status', 'release', 'create', 'delete'):
        print(__doc__)
        return 2
    cmd, rest = argv[1], argv[2:]
    yes = os.environ.get('YES') == '1'
    try:
        if cmd == 'status':
            names = rest or sorted(f[:-5] for f in os.listdir(INSTANCES) if f.endswith('.json'))
            for n in names:
                print(json.dumps(status(load(n))))
            return 0
        if not rest:
            raise Wrong('which instance?')
        d = load(rest[0])
        if cmd == 'check':
            print(f"{d['name']}:  the file is as an instance's must be")
            for part, s in stacks_of(d).items():
                print(f'  {part:9} {s}')
        elif cmd == 'plan':
            diff = plan(d)
            return 1 if any(v for v in diff.values()) else 0
        elif cmd == 'update':
            for part, diff in plan(d).items():
                if diff and part == 'panel':
                    # The panel's template names its functions' folder, which must be packaged first:  a change
                    # set made from it as it is fails.  Its deploy script packages it (found 18 December 2026).
                    print('  The panel is changed by its deploy script, which packages its code:\n    ' + panel_command(d))
                elif diff:
                    apply(d, part, diff, yes)
        elif cmd == 'release':
            if len(rest) < 2 or not re.fullmatch(r'[0-9a-f]{7,40}', rest[1]):
                raise Wrong('which release (a commit, 7 or more hex digits)?')
            run_release(d, rest[1][:7], yes)
        elif cmd == 'create':
            create(d, yes)
        elif cmd == 'delete':
            delete(d)
    except Wrong as e:
        print(f'instance.py:  {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
