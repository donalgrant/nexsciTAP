"""
The tap container has a role of its own (15 December 2026).

A task's role belongs to all its containers.  Firefly, beside the TAP server, fetches any address its
users give it, so the task's role is left with the work area and the right to take a second role,
DataRole, with a secret only the tap container is handed.  Here:  what the two stack templates say;  the
script that takes the role (deploy/ec2/data_credentials.py);  boto3 and DuckDB using what it leaves;
the entry point, run in bash with stand-ins;  and the store keeper's second function, which writes
addresses and nothing else.  What AWS makes of the templates is for the live stacks to show.

The keys and secrets here are made up.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import stat
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'deploy' / 'ec2'))
sys.path.insert(0, str(ROOT / 'deploy' / 'panel' / 'functions'))
import data_credentials as dc  # noqa: E402

SERVICE = (ROOT / 'deploy' / 'fargate' / 'stack.yaml').read_text()
PANEL = (ROOT / 'deploy' / 'panel' / 'stack.yaml').read_text()
ENTRY = (ROOT / 'deploy' / 'ec2' / 'tap-entrypoint.sh').read_text()

ROLE = 'arn:aws:iam::123456789012:role/svc-DataRole-ABC'
SECRET = 'MadeUpExternalId0123456789'
URI = '/v2/credentials/made-up-task-id'


# ---- the templates ------------------------------------------------------------------------

def _template(text):
    yaml = pytest.importorskip('yaml')

    class Loader(yaml.SafeLoader):
        pass

    def tagged(loader, suffix, node):
        value = (loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode) else
                 loader.construct_sequence(node, deep=True) if isinstance(node, yaml.SequenceNode) else
                 loader.construct_mapping(node, deep=True))
        return {'!' + suffix: value}
    Loader.add_multi_constructor('!', tagged)
    return yaml.load(text, Loader)


def _settled(x, **conditions):
    """The template's value with its !If's decided;  a condition not named here is an error."""
    if isinstance(x, dict):
        if set(x) == {'!If'}:
            name, yes, no = x['!If']
            return _settled(yes if conditions[name] else no, **conditions)
        return {k: _settled(v, **conditions) for k, v in x.items()}
    if isinstance(x, list):
        out = [_settled(v, **conditions) for v in x]
        return [v for v in out if v != {'!Ref': 'AWS::NoValue'}]
    return x


def _statements(role, **conditions):
    p = _settled(role['Properties'], **conditions)
    assert 'ManagedPolicyArns' not in p
    return [st for policy in p['Policies'] for st in policy['PolicyDocument']['Statement']]


def _actions(statements):
    return {a for st in statements for a in (st['Action'] if isinstance(st['Action'], list) else [st['Action']])}


@pytest.fixture(scope='module')
def service():
    return _template(SERVICE)


@pytest.fixture(scope='module')
def panel():
    return _template(PANEL)


@pytest.mark.parametrize('keeper', [True, False])
def test_the_tasks_own_role_mounts_the_work_area_and_may_take_the_data_role(service, keeper):
    assert service['Parameters']['TaskRoleReads']['Default'] == 'no'
    assert service['Conditions']['TaskRoleReads'] == {'!Equals': [{'!Ref': 'TaskRoleReads'}, 'yes']}
    sts = _statements(service['Resources']['TaskRole'], TaskRoleReads=False, HaveKeeper=keeper)
    assert _actions(sts) == {'elasticfilesystem:ClientMount', 'elasticfilesystem:ClientWrite', 'sts:AssumeRole'}
    take, = [st for st in sts if st['Action'] == 'sts:AssumeRole']
    assert take['Resource'] == {'!Sub': 'arn:aws:iam::${AWS::AccountId}:role/${AWS::StackName}-DataRole-*'}


@pytest.mark.parametrize('keeper', [True, False])
def test_the_data_role_has_what_the_tasks_role_had_and_the_change_over_gives_back_the_same(service, keeper):
    data = _statements(service['Resources']['DataRole'], HaveKeeper=keeper)
    store = ({'lambda:InvokeFunction'} if keeper else
             {'cloudfront-keyvaluestore:DescribeKeyValueStore', 'cloudfront-keyvaluestore:ListKeys', 'cloudfront-keyvaluestore:UpdateKeys'})
    assert _actions(data) == {'s3:ListBucket', 's3:GetObject'} | store
    assert not any(st['Resource'] == '*' for st in data)
    both = _statements(service['Resources']['TaskRole'], TaskRoleReads=True, HaveKeeper=keeper)
    assert [st for st in both if st in data] == data            # written twice in the template, and the same


def test_only_the_tasks_role_takes_the_data_role_and_only_with_the_secret(service):
    trust, = service['Resources']['DataRole']['Properties']['AssumeRolePolicyDocument']['Statement']
    assert trust == {'Effect': 'Allow', 'Principal': {'AWS': {'!GetAtt': 'TaskRole.Arn'}}, 'Action': 'sts:AssumeRole',
                     'Condition': {'StringEquals': {'sts:ExternalId': {'!Sub': '{{resolve:secretsmanager:${DataRoleSecret}}}'}}}}
    made = service['Resources']['DataRoleSecret']['Properties']['GenerateSecretString']
    assert made == {'PasswordLength': 48, 'ExcludePunctuation': True, 'IncludeSpace': False}


def test_the_secret_goes_to_the_tap_container_and_to_no_other(service):
    containers = {c['Name']: c for c in service['Resources']['TaskDefinition']['Properties']['ContainerDefinitions']}
    assert containers['tap']['Secrets'] == [{'Name': 'DATA_ROLE_EXTERNAL_ID', 'ValueFrom': {'!Ref': 'DataRoleSecret'}}]
    assert {'Name': 'DATA_ROLE_ARN', 'Value': {'!GetAtt': 'DataRole.Arn'}} in containers['tap']['Environment']
    assert 'DATA_ROLE_EXTERNAL_ID' not in [e['Name'] for e in containers['tap']['Environment']]
    assert set(containers) == {'tap', 'firefly', 'proxy'}
    for name in ('firefly', 'proxy'):
        assert 'DataRole' not in json.dumps(containers[name]) and 'DATA_ROLE' not in json.dumps(containers[name])
    # ECS may read it to hand it over;  no role a container has may.
    role = service['Resources']['ExecutionRole']['Properties']
    readable = [st['Resource'] for p in role['Policies'] for st in p['PolicyDocument']['Statement'] if st['Action'] == 'secretsmanager:GetSecretValue']
    assert {'!Ref': 'DataRoleSecret'} in readable
    assert SERVICE.count('DataRoleSecret') == 4          # the policy above, the trust, its own name, and the container


@pytest.mark.parametrize('name, then', [
    ('firefly', ['python3', './entrypoint.py']),
    ('proxy', ['/docker-entrypoint.sh', 'nginx', '-g', 'daemon off;'])])
def test_the_containers_that_need_no_keys_never_have_their_address(service, name, then):
    """Started as ECS would, the first program of the container has nothing that leads to the task's keys."""
    tasks = service['Resources']['TaskDefinition']['Properties']['ContainerDefinitions']
    c = [c for c in tasks if c['Name'] == name][0]
    line = c['EntryPoint'] + c.get('Command', [])
    assert line[0] == '/usr/bin/env' and line[-len(then):] == then
    assert 'HealthCheck' not in c       # ECS would start it here with the whole environment, every few seconds
    # env itself, with what it would start replaced by a look at what it was given.
    given = {'PATH': os.environ['PATH'], 'KEPT': 'yes', 'ADMIN_PASSWORD': 'kept too',
             'AWS_CONTAINER_CREDENTIALS_RELATIVE_URI': URI, 'AWS_CONTAINER_CREDENTIALS_FULL_URI': 'http://x' + URI,
             'ECS_CONTAINER_METADATA_URI': 'http://x/v3/y', 'ECS_CONTAINER_METADATA_URI_V4': 'http://x/v4/y',
             'ECS_AGENT_URI': 'http://x/api/y'}
    out = subprocess.run(line[:-len(then)] + [sys.executable, '-c', 'import json, os; print(json.dumps(dict(os.environ)))'],
                         env=given, capture_output=True, text=True, check=True).stdout
    left = json.loads(out)
    assert left['KEPT'] == 'yes' and left['ADMIN_PASSWORD'] == 'kept too'
    assert not [k for k in left if k.startswith(('AWS_CONTAINER', 'ECS_'))]
    assert URI not in out


def test_firefly_is_asked_after_from_the_tap_container(service):
    """So a Firefly that has stopped still makes the task unwell, and the proxy still waits for both."""
    cs = {c['Name']: c for c in service['Resources']['TaskDefinition']['Properties']['ContainerDefinitions']}
    asks = ' '.join(cs['tap']['HealthCheck']['Command'])
    assert ':8081/TAP/availability' in asks and ':8080/firefly/healthz' in asks
    code = re.search(r'python -c "(.*)"', asks, re.S).group(1)
    compile(code, 'health', 'exec')
    waits = sum(int(t) for t in re.findall(r'timeout=(\d+)', code))
    assert waits < cs['tap']['HealthCheck']['Timeout']
    assert {'ContainerName': 'tap', 'Condition': 'HEALTHY'} in cs['proxy']['DependsOn']


def test_the_work_area_is_mounted_with_the_tasks_role_and_takes_no_one_without(service):
    """The other half:  with no keys the file system refuses, because it has a policy and the mount names the role."""
    r = service['Resources']
    work = [v for v in r['TaskDefinition']['Properties']['Volumes'] if v['Name'] == 'work'][0]['EFSVolumeConfiguration']
    assert work['AuthorizationConfig']['IAM'] == 'ENABLED'
    policy = r['WorkFileSystem']['Properties']['FileSystemPolicy']['Statement']
    assert policy and all(st['Effect'] == 'Deny' for st in policy)      # an Allow here could let in a client with no keys


def test_nothing_in_the_service_template_waits_on_itself(service):
    """The two roles name each other;  CloudFormation refuses a circle."""
    names = set(service['Resources'])

    def named(x):
        if isinstance(x, dict):
            for k, v in x.items():
                if k == '!Ref':
                    yield v
                elif k == '!GetAtt':
                    yield v.split('.')[0]
                elif k == '!Sub':
                    yield from (w.split('.')[0] for w in re.findall(r'\$\{([A-Za-z0-9:.]+)\}', v if isinstance(v, str) else v[0]))
                elif k == 'DependsOn':
                    yield from ([v] if isinstance(v, str) else [w for w in v if isinstance(w, str)])
                else:
                    yield from named(v)
        elif isinstance(x, list):
            for v in x:
                yield from named(v)
    needs = {n: {m for m in named(service['Resources'][n]) if m in names} for n in names}
    assert 'DataRole' in needs['TaskDefinition'] and 'TaskRole' in needs['DataRole'] and 'DataRole' not in needs['TaskRole']
    while needs:
        free = [n for n, m in needs.items() if not m]
        assert free, f'a circle among {sorted(needs)}'
        needs = {n: m - set(free) for n, m in needs.items() if n not in free}


def test_outside_access_waits_for_the_change_over_to_be_finished(service):
    asserted = [a['Assert'] for a in service['Rules']['OutsideAccessHasItsConditions']['Assertions']]
    assert {'!Equals': [{'!Ref': 'TaskRoleReads'}, 'no']} in asserted


def test_the_panel_may_read_the_role_it_will_meet_and_not_the_secret(panel):
    statements = [st for p in panel['Resources']['FunctionRole']['Properties']['Policies'] for st in p['PolicyDocument']['Statement']]
    by = {st['Sid']: st for st in statements if 'Sid' in st}
    data = {'!Sub': 'arn:aws:iam::${AWS::AccountId}:role/${ServiceStack}-DataRole-*'}
    assert by['LimitsTaskRoles']['Action'] == 'iam:GetRole' and data in by['LimitsTaskRoles']['Resource']
    assert data not in by['LimitsPassTaskRoles']['Resource']
    assert 'secretsmanager:' not in PANEL


# ---- taking the role ----------------------------------------------------------------------

class Sts:
    """STS, which refuses the first few times.  Its refusal names everything that must not be repeated."""

    def __init__(self, failures=0, minutes=60, n=1):
        self.failures, self.minutes, self.n, self.asked = failures, minutes, n, []

    def assume_role(self, **kw):
        self.asked.append(kw)
        if self.failures:
            self.failures -= 1
            e = RuntimeError(f'refused {kw} {URI} KEY-{self.n}')
            e.response = {'Error': {'Code': 'AccessDenied', 'Message': str(kw)}}
            raise e
        pacific = datetime.timezone(datetime.timedelta(hours=-8))
        until = datetime.datetime.now(pacific) + datetime.timedelta(minutes=self.minutes)
        return {'Credentials': {'AccessKeyId': f'KEY-{self.n}', 'SecretAccessKey': f"sec'ret-{self.n}",
                                'SessionToken': f'TOKEN-{self.n}', 'Expiration': until}}


ENV = {'DATA_ROLE_ARN': ROLE, 'DATA_ROLE_EXTERNAL_ID': SECRET, 'AWS_REGION': 'us-west-2'}


def _take(target, sts, wait=None, environ=ENV):
    t = [0.0]

    def sleep(s):
        t[0] += s
    argv = [str(target)] + ([str(wait)] if wait is not None else [])
    return dc.main(argv, environ=environ, client=lambda region: sts, sleep=sleep, clock=lambda: t[0])


def _quiet(capfd):
    said = capfd.readouterr()
    for private in (SECRET, URI, 'KEY-', 'TOKEN-', "sec'ret", ROLE):
        assert private not in said.out + said.err
    return said.out + said.err


def test_the_credentials_are_left_whole_private_and_as_botocore_reads_them(tmp_path, capfd):
    target, sts = tmp_path / 'c.json', Sts()
    assert _take(target, sts) == 0
    assert sts.asked == [{'RoleArn': ROLE, 'RoleSessionName': 'tap', 'ExternalId': SECRET, 'DurationSeconds': 3600}]
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    found = json.loads(target.read_text())
    until = datetime.datetime.strptime(found.pop('Expiration'), '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc)
    assert 3500 < (until - datetime.datetime.now(datetime.timezone.utc)).total_seconds() <= 3600
    assert found == {'Version': 1, 'AccessKeyId': 'KEY-1', 'SecretAccessKey': "sec'ret-1", 'SessionToken': 'TOKEN-1'}
    assert os.listdir(tmp_path) == ['c.json'] and _quiet(capfd) == ''


def test_at_the_start_it_tries_for_a_while_and_then_gives_up_with_the_reason(tmp_path, capfd):
    target = tmp_path / 'c.json'
    assert _take(target, Sts(failures=4), wait=60) == 0 and target.exists()
    assert _quiet(capfd).count('RuntimeError (AccessDenied)') == 1          # said once, not at each try
    target.unlink()
    sts = Sts(failures=1000)
    assert _take(target, sts, wait=60) == 1
    assert 18 <= len(sts.asked) <= 22 and not os.listdir(tmp_path)
    assert 'data role: not taken: RuntimeError (AccessDenied)\n' in _quiet(capfd)


def test_a_later_failure_keeps_the_last_credentials(tmp_path, capfd, monkeypatch):
    target = tmp_path / 'c.json'
    assert _take(target, Sts()) == 0
    before = target.read_bytes()
    sts = Sts(failures=1, n=2)
    assert _take(target, sts) == 1 and len(sts.asked) == 1 and target.read_bytes() == before
    # And one that comes as the file is written:  the old one stands, and no half of the new is left.
    monkeypatch.setattr(dc.os, 'replace', lambda a, b: (_ for _ in ()).throw(OSError(28, 'No space')))
    assert _take(target, Sts(n=3)) == 1
    assert target.read_bytes() == before and os.listdir(tmp_path) == ['c.json']
    _quiet(capfd)


def test_one_setting_without_the_other_asks_nothing(tmp_path, capfd):
    for missing in ('DATA_ROLE_ARN', 'DATA_ROLE_EXTERNAL_ID'):
        sts = Sts()
        assert _take(tmp_path / 'c.json', sts, wait=60, environ={k: v for k, v in ENV.items() if k != missing}) == 1
        assert not sts.asked
    _quiet(capfd)


def test_the_role_is_taken_with_the_tasks_own_credentials_and_no_others(monkeypatch, tmp_path):
    """Whatever a file or the environment says:  credentials of the data role must not be used to take it again."""
    pytest.importorskip('boto3')
    from botocore import credentials
    config = tmp_path / 'config'
    config.write_text('[default]\naws_access_key_id = FILE\naws_secret_access_key = x\n')
    monkeypatch.setenv('AWS_CONFIG_FILE', str(config))
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'ENVIRONMENT')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'x')
    monkeypatch.delenv('AWS_CONTAINER_CREDENTIALS_RELATIVE_URI', raising=False)
    with pytest.raises(LookupError):
        dc.sts_client('us-west-2')
    asked = []
    monkeypatch.setenv('AWS_CONTAINER_CREDENTIALS_RELATIVE_URI', URI)
    monkeypatch.setattr(credentials.ContainerMetadataFetcher, 'retrieve_full_uri', lambda self, uri, headers=None: asked.append(uri) or {
        'AccessKeyId': 'TASK', 'SecretAccessKey': 'x', 'Token': 'y', 'Expiration': '2099-01-01T00:00:00Z'})
    sts = dc.sts_client('us-west-2')
    assert sts._request_signer._credentials.access_key == 'TASK' and asked == ['http://169.254.170.2' + URI]
    assert sts.meta.endpoint_url == 'https://sts.us-west-2.amazonaws.com'


def test_root_goes_down_to_the_services_user_before_it_writes(tmp_path, monkeypatch):
    done = []
    monkeypatch.setattr(dc.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(dc.pwd, 'getpwnam', lambda u: types.SimpleNamespace(pw_uid=33, pw_gid=34))
    monkeypatch.setattr(dc.os, 'initgroups', lambda u, g: done.append(('groups', u, g)))
    monkeypatch.setattr(dc.os, 'setgid', lambda g: done.append(('gid', g)))
    monkeypatch.setattr(dc.os, 'setuid', lambda u: done.append(('uid', u)))
    monkeypatch.setattr(dc, 'write', lambda target, found: done.append('written'))
    assert _take(tmp_path / 'c.json', Sts()) == 0
    assert done == [('groups', 'www-data', 34), ('gid', 34), ('uid', 33), 'written']


# ---- boto3 uses what was left -------------------------------------------------------------

@pytest.fixture
def container(tmp_path, monkeypatch):
    """The container's configuration, its file in a scratch folder, and the container's own role still on offer."""
    pytest.importorskip('boto3')
    from botocore import credentials
    target = tmp_path / 'data-credentials.json'
    text = (ROOT / 'deploy' / 'ec2' / 'aws-config').read_text()
    assert text.count('/var/lib/tap/data-credentials.json') == 1 and '/var/lib/tap/data-credentials.json' in ENTRY
    config = tmp_path / 'aws-config'
    config.write_text(text.replace('/var/lib/tap/data-credentials.json', str(target)))
    for k in ('AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN', 'AWS_PROFILE', 'AWS_DEFAULT_PROFILE'):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('AWS_CONFIG_FILE', str(config))
    monkeypatch.setenv('AWS_CONTAINER_CREDENTIALS_RELATIVE_URI', URI)
    monkeypatch.setattr(credentials.ContainerMetadataFetcher, 'retrieve_full_uri', lambda self, uri, headers=None: {
        'AccessKeyId': 'TASK', 'SecretAccessKey': 'x', 'Token': 'y', 'Expiration': '2099-01-01T00:00:00Z'})
    return target


def test_every_client_uses_the_file_and_not_the_containers_role(container):
    import boto3
    assert _take(container, Sts()) == 0
    creds = boto3.session.Session().get_credentials()
    assert creds.method == 'custom-process'
    assert tuple(creds.get_frozen_credentials())[:3] == ('KEY-1', "sec'ret-1", 'TOKEN-1')


def test_a_client_kept_for_hours_takes_up_the_new_credentials(container):
    import boto3
    _take(container, Sts(minutes=12))               # under botocore's fifteen minutes:  it looks again when next used
    s3 = boto3.session.Session().client('s3', region_name='us-west-2')
    assert 'KEY-1' in s3.generate_presigned_url('get_object', Params={'Bucket': 'b', 'Key': 'k'})
    _take(container, Sts(n=2))
    assert 'KEY-2' in s3.generate_presigned_url('get_object', Params={'Bucket': 'b', 'Key': 'k'})
    container.unlink()                              # fresh ones are not asked for again
    assert 'KEY-2' in s3.generate_presigned_url('get_object', Params={'Bucket': 'b', 'Key': 'k'})


def test_with_no_file_it_fails_and_does_not_go_on_to_the_containers_role(container):
    import boto3
    from botocore.exceptions import CredentialRetrievalError
    with pytest.raises(CredentialRetrievalError):
        boto3.session.Session().get_credentials()


# ---- the engine's secret ------------------------------------------------------------------

@pytest.fixture
def refresh_secret():
    pytest.importorskip('duckdb')
    import refresh_secret as module
    return module


AWKWARD = {'AccessKeyId': "A'; DROP", 'SecretAccessKey': "it''s \\ 'quoted'", 'SessionToken': "t'ok/en+=="}


def _unquoted(statement):
    """The strings of a statement, read back as SQL reads them."""
    return [s.replace("''", "'") for s in re.findall(r"'((?:[^']|'')*)'", statement)]


def test_the_engines_statement_quotes_what_it_is_given(refresh_secret):
    got = refresh_secret.statement('us-west-2', AWKWARD)
    assert _unquoted(got) == [AWKWARD['AccessKeyId'], AWKWARD['SecretAccessKey'], AWKWARD['SessionToken'], 'us-west-2']
    assert 'credential_chain' not in got
    assert refresh_secret.statement('us-west-2') == (
        "CREATE OR REPLACE PERSISTENT SECRET catalog_s3 (TYPE s3, PROVIDER credential_chain, REGION 'us-west-2')")


def test_the_engine_keeps_the_keys_it_is_given(refresh_secret, tmp_path, monkeypatch):
    import duckdb
    extensions = Path.home() / '.duckdb' / 'extensions'
    if not list(extensions.glob(f'v{duckdb.__version__}/*/httpfs.duckdb_extension')):
        pytest.skip('the engine\'s httpfs extension is not on this machine')
    (tmp_path / 'c.json').write_text(json.dumps(AWKWARD))
    monkeypatch.setattr(refresh_secret, 'EXTENSIONS', str(extensions))
    monkeypatch.setattr(sys, 'argv', ['refresh_secret.py', str(tmp_path / 'secrets'), 'us-west-2', str(tmp_path / 'c.json')])
    refresh_secret.main()
    kept, = (tmp_path / 'secrets').iterdir()
    assert kept.name == 'catalog_s3.duckdb_secret' and stat.S_IMODE(kept.stat().st_mode) == 0o600
    raw = kept.read_bytes()
    for v in AWKWARD.values():
        assert v.encode() in raw
    # As a query's connection reads it (s3_init.sql):  httpfs alone, no "aws" extension.
    con = duckdb.connect()
    con.execute(f"SET extension_directory='{extensions}'")
    con.execute(f"SET secret_directory='{tmp_path / 'secrets'}'")
    con.execute('LOAD httpfs')
    assert con.execute('SELECT name, provider, persistent FROM duckdb_secrets()').fetchall() == [('catalog_s3', 'config', True)]


def test_a_refusal_by_the_engine_repeats_no_key(refresh_secret, tmp_path, monkeypatch, capfd):
    class Engine:
        def execute(self, sql):
            if 'CREATE' in sql:
                raise RuntimeError(f'Parser Error near: {sql}')
    monkeypatch.setattr(refresh_secret.duckdb, 'connect', lambda: Engine())
    (tmp_path / 'c.json').write_text(json.dumps({'AccessKeyId': 'KEY-1', 'SecretAccessKey': "sec'ret", 'SessionToken': 'TOKEN-1'}))
    monkeypatch.setattr(sys, 'argv', ['x', str(tmp_path / 'secrets'), 'us-west-2', str(tmp_path / 'c.json')])
    with pytest.raises(SystemExit) as e:
        refresh_secret.main()
    assert 'RuntimeError' in str(e.value) and 'KEY-1' not in str(e.value) and 'TOKEN' not in str(e.value)
    _quiet(capfd)


# ---- the entry point ----------------------------------------------------------------------

STANDIN = '''#!/bin/bash
# Writes down how it was called and with what environment, then plays its part.
{ echo "CALLED $(basename "$0") $*"; env; } > "$NOTES/$(basename "$0")-$$-$RANDOM"
'''
PLAYS = {
    'python': '''case "$*" in
  *data_credentials.py*) [ -e "$NOTES/../refuse" ] && exit 1
      echo '{}' > "$3" ;;
esac
exit 0''',
    'setpriv': 'shift 5; exec "$@"',
    'sed': '[ "$1" = -i ] && exit 0; exec /usr/bin/sed "$@"',
    'sleep': '''# Each loop goes round once or not at all.
[ "$1" = 300 ] && [ ! -e "$NOTES/../slept" ] && { : > "$NOTES/../slept"; exit 0; }
exit 1''',
    'chown': 'exit 0',
    'find': 'exit 0',
}


def _start(tmp_path, **environ):
    """Run the entry point with stand-ins for its commands.  Returns (exit status, what it said, the calls)."""
    home = tmp_path / 'c'
    for d in ('bin', 'notes', 'opt-tap', 'var', 'nexsci', 'work'):
        (home / d).mkdir(parents=True)
    for name, play in PLAYS.items():
        p = home / 'bin' / name
        p.write_text(STANDIN + play + '\n')
        p.chmod(0o755)
    text = ENTRY
    for there, here in (('/var/lib/tap', 'var'), ('/opt/tap', 'opt-tap'), ('/opt/nexsciTAP', 'nexsci'), ('/work', 'work')):
        text = text.replace(there, str(home / here))
    (home / 'opt-tap' / 'TAP.conf.template').write_text('x\n')
    (home / 'entry.sh').write_text(text)
    if environ.pop('refuse', None):
        (home / 'refuse').touch()
    env = dict({'PATH': f"{home / 'bin'}:/usr/bin:/bin", 'NOTES': str(home / 'notes'), 'PUBLIC_URL': 'http://h',
                'CATALOG_PREFIX': 's3://b/catalogs/', 'STORE_KEEPER': 'arn:keeper', 'AWS_CONTAINER_CREDENTIALS_RELATIVE_URI': URI}, **environ)
    # (The loops hold the pipe, so this waits for them too.)
    r = subprocess.run(['/bin/bash', str(home / 'entry.sh')], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
    calls = []
    for f in (home / 'notes').iterdir():
        head, _, rest = f.read_text().partition('\n')
        calls.append((head.replace(str(home) + '/', '').split(' ', 1)[1], rest))
    return r.returncode, r.stdout, calls


def _of(calls, word, who='python'):
    return [(c, e) for c, e in calls if c.startswith(who + ' ') and word in c]


def test_the_server_and_all_else_run_without_the_secret_or_the_tasks_credentials(tmp_path):
    status, said, calls = _start(tmp_path, DATA_ROLE_ARN=ROLE, DATA_ROLE_EXTERNAL_ID=SECRET)
    assert status == 0, said
    assert SECRET not in said and URI not in said and not any(SECRET in c or URI in c for c, _ in calls)
    taken = _of(calls, 'data_credentials.py')
    assert sorted(c for c, _ in taken) == ['python -I opt-tap/data_credentials.py var/data-credentials.json',
                                           'python -I opt-tap/data_credentials.py var/data-credentials.json 60']
    for _, env in taken:                    # as root, with nothing of the service's user's in reach, and not with the role's own file
        assert f'DATA_ROLE_EXTERNAL_ID={SECRET}' in env and f'DATA_ROLE_ARN={ROLE}' in env and URI in env
        assert '\nHOME=/root\n' in '\n' + env and 'AWS_CONFIG_FILE=/dev/null' in env
    assert not _of(calls, 'data_credentials.py', 'setpriv')
    assert len(_of(calls, 'TAP.forkserver')) == 1
    for word, times in (('refresh_secret.py', 2), ('make_duckdb_catalog.py', 1), ('banner.py', 1), ('register_address.py', 1), ('TAP.forkserver', 1)):
        assert len(_of(calls, word)) == times, word
    for call, env in calls:
        if call.split()[0] in ('python', 'setpriv') and 'data_credentials.py' not in call:
            assert SECRET not in env and URI not in env and 'DATA_ROLE' not in env, call
            assert 'RELATIVE_URI' not in env and re.search(r'^AWS_CONFIG_FILE=.*/opt-tap/aws-config$', env, re.M), call
    assert all(c.endswith(' var/data-credentials.json') for c, _ in _of(calls, 'refresh_secret.py'))


def test_without_the_settings_everything_is_as_it_was(tmp_path):
    status, said, calls = _start(tmp_path)
    assert status == 0, said
    assert not _of(calls, 'data_credentials.py')
    assert [c for c, _ in _of(calls, 'refresh_secret.py')] == ['python opt-tap/refresh_secret.py var/secrets us-west-2'] * 2
    (_, env), = _of(calls, 'TAP.forkserver')
    assert URI in env and 'AWS_CONFIG_FILE' not in env


@pytest.mark.parametrize('one', [{'DATA_ROLE_ARN': ROLE}, {'DATA_ROLE_EXTERNAL_ID': SECRET}])
def test_one_setting_without_the_other_stops_the_start(tmp_path, one):
    status, said, calls = _start(tmp_path, **one)
    assert status == 1 and 'set both, or neither' in said and SECRET not in said
    assert not [c for c, _ in calls if c.startswith('python')]


def test_a_role_that_cannot_be_taken_stops_the_start(tmp_path):
    status, said, calls = _start(tmp_path, refuse=True, DATA_ROLE_ARN=ROLE, DATA_ROLE_EXTERNAL_ID=SECRET)
    assert status == 1 and 'could not be taken' in said and SECRET not in said
    assert not _of(calls, 'TAP.forkserver') and not _of(calls, 'refresh_secret.py')


def test_the_image_carries_the_script_and_the_configuration():
    docker = (ROOT / 'deploy' / 'ec2' / 'Dockerfile.tap').read_text()
    for name in ('data_credentials.py', 'aws-config'):
        assert f'COPY nexsciTAP/deploy/ec2/{name} /opt/tap/{name}' in docker and f'/opt/tap/{name}' in ENTRY
    assert 'AWS_CONFIG_FILE' not in docker              # the conversion task runs this image too, with its own role
    # The table list is made with the same stored secret the queries use.
    init = (ROOT / 'deploy' / 'ec2' / 's3_init.sql').read_text()
    assert "SET secret_directory='/var/lib/tap/secrets'" in init and 'CREATE' not in init
    assert 'INIT_SQL_FILE=/opt/tap/s3_init.sql' in (ROOT / 'deploy' / 'ec2' / 'TAP.conf.template').read_text()


# ---- the store keeper, for addresses only -------------------------------------------------

@pytest.fixture
def keeper(monkeypatch):
    import keeper as k
    monkeypatch.setattr(k, 'TOKEN_STORE', 'arn')
    monkeypatch.setattr(k, 'kvs', lambda: 'the store')
    monkeypatch.setattr(k, 'running_addresses', lambda: ['3.4.5.6'])
    monkeypatch.setattr(k, 'write_addresses', lambda store, arn, ips: ['1-2-3-4'])
    return k


def test_the_tasks_keeper_writes_addresses_and_refuses_everything_else(keeper):
    assert keeper.address_handler({'do': 'address'}) == {'written': ['3.4.5.6'], 'removed': ['1-2-3-4']}
    assert keeper.handler({'do': 'address'}) == {'written': ['3.4.5.6'], 'removed': ['1-2-3-4']}
    for asked in ({'do': 'account', 'token': 'x', 'asked': {'action': 'list'}}, {'do': 'redeem', 'code': 'x'}, {'do': None}, {}, None, 'address',
                  {'requestContext': {'http': {'method': 'POST'}}, 'rawPath': '/account/session', 'body': 'code=x', 'headers': {}}):
        with pytest.raises(ValueError):
            keeper.address_handler(asked)


def test_the_tasks_keeper_in_the_template(panel):
    r = panel['Resources']
    made = r['AddressKeeper']['Properties']
    assert made['Handler'] == 'keeper.address_handler' and made['Role'] == {'!GetAtt': 'AddressKeeperRole.Arn'}
    assert set(made['Environment']['Variables']) == {'TOKEN_STORE', 'SERVICE_STACK'}
    for name, x in r.items():               # no function URL, and nobody else is let call it
        if x['Type'] in ('AWS::Lambda::Url', 'AWS::Lambda::Permission'):
            assert 'AddressKeeper' not in json.dumps(x), name
    mine, full = (_statements(r[n]) for n in ('AddressKeeperRole', 'KeeperRole'))
    assert _actions(mine) == _actions(full) - {'cloudfront-keyvaluestore:GetKey', 'logs:CreateLogGroup'}
    assert panel['Outputs']['AddressKeeper']['Value'] == {'!GetAtt': 'AddressKeeper.Arn'}
