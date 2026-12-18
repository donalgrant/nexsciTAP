"""
The proxy's statement of who Firefly's viewer is:  made by njs/statement.js for a request
from outside the task and for no other, passed on by Firefly's adapter, and believed by the
TAP server in place of the portal's own word (TAP/statement.py;  15 December 2026).

There is no nginx here.  Its "map" blocks are few and simple, so they are read from the
template and worked out below as nginx does;  nginx itself is asked the same while the
image is built (deploy/fargate/njs/check.sh).  tests/test_private_matrix.py has what each
kind of statement lets its bearer see.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from email.message import Message
from pathlib import Path

import pytest
import requests

from TAP import statement
from tests._helpers import STATEMENT_KEY, viewer_statement
from tests.test_forkserver import STUBS, TESTS_DIR, _free_port, _serve

FARGATE = Path(__file__).resolve().parent.parent / 'deploy' / 'fargate'
CONF = (FARGATE / 'nginx.conf.template').read_text()
KEY = STATEMENT_KEY.encode()
NOW = 1797400000

needs_node = pytest.mark.skipif(not shutil.which('node'), reason='needs Node to run the script')

# The kernel's list in a Fargate task:  the loopback, the task's own address and the one by which it
# reaches its credentials.  10.0.1.9 is in it as a route and not as an address of the task's.
FIB_TRIE = """Main:
  +-- 0.0.0.0/0 3 0 5
     |-- 0.0.0.0
        /0 universe UNICAST
        +-- 10.0.1.0/28 2 0 2
           |-- 10.0.1.0
              /24 link UNICAST
           |-- 10.0.1.5
              /32 host LOCAL
           |-- 10.0.1.9
              /32 link UNICAST
        |-- 10.0.1.255
           /32 link BROADCAST
Local:
  +-- 0.0.0.0/0 3 0 5
     +-- 127.0.0.0/8 2 0 2
        +-- 127.0.0.0/31 1 0 0
           |-- 127.0.0.0
              /8 host LOCAL
           |-- 127.0.0.1
              /32 host LOCAL
        |-- 127.255.255.255
           /32 link BROADCAST
     |-- 10.0.1.5
        /32 host LOCAL
     |-- 169.254.172.2
        /32 host LOCAL
"""


def _own_addresses(tmp_path, trie=FIB_TRIE):
    (tmp_path / 'fib_trie').write_text(trie)
    r = subprocess.run(['sh', str(FARGATE / 'own-addresses.sh')], capture_output=True, text=True,
                       env=dict(os.environ, NGINX_CONF_D=str(tmp_path), FIB_TRIE=str(tmp_path / 'fib_trie')))
    out = tmp_path / '00-own-addresses.conf'
    return r, out.read_text() if out.exists() else ''


# ---- nginx's "map", as much of it as the configuration uses ---------------

class Proxy:
    """The variables of one request, worked out from the maps as nginx works them out."""

    def __init__(self, text, **variables):
        self.known, self.maps = variables, {}
        text = re.sub(r'(?m)(^|\s)#.*$', '', text)
        token = r'"(?:[^"\\]|\\.)*"|\'[^\']*\'|[^\s;{}]+'
        for source, name, body in re.findall(rf'(?s)\bmap\s+({token})\s+\$(\w+)\s*\{{((?:\s*(?:{token})\s+(?:{token})\s*;)*)\s*\}}', text):
            assert name not in self.maps, name
            self.maps[name] = (source.strip('"'), [(k.strip('"\''), v.strip('"\'')) for k, v in re.findall(rf'({token})\s+({token})\s*;', body)])

    def fill(self, text, said=None):
        return re.sub(r'\$(\w+)', lambda m: said[m.group(1)] if said and m.group(1) in said else self[m.group(1)], text)

    def __getitem__(self, name):
        if name in self.known:
            return self.known[name]
        if name not in self.maps:
            assert name.startswith('http_'), name           # a header that was not sent
            return ''
        source, rows = self.maps[name]
        value = self.fill(source)
        # The plain ones first, then the patterns in their order, then the default:  nginx's own rule.
        for key, result in rows:
            if key != 'default' and not key.startswith('~') and key.lower() == value.lower():
                return self.fill(result)
        for key, result in rows:
            if key.startswith('~'):
                hit = re.search(key[1:].replace('(?<', '(?P<'), value)
                if hit:
                    return self.fill(result, hit.groupdict())
        return self.fill(dict(rows).get('default', ''))


def _headers_to(location):
    """The headers a location sets on what it passes on."""
    block = CONF[CONF.index('    location %s {' % location):]
    return dict(re.findall(r'(?m)^\s+proxy_set_header (\S+) "?([^";]*)"?;', block[:block.index('\n    }')]))


def _arrives(tmp_path, remote, server, **sent):
    headers = {'http_' + k.lower(): v for k, v in sent.items()}
    _, own = _own_addresses(tmp_path)
    return Proxy(own + CONF, remote_addr=remote, server_addr=server, statement_key=STATEMENT_KEY, **headers)


# A program in the task reaches port 80 by one of the task's own addresses and comes from one of them.
INSIDE = [(a, b) for a in ('127.0.0.1', '127.0.0.2', '10.0.1.5', '169.254.172.2') for b in ('127.0.0.1', '10.0.1.5', '169.254.172.2')]
LIES = {'X_Viewer_IP': '131.215.1.1', 'X_User': 'alice@example.edu', 'X_Groups': 'g', 'X_Panel_Anonymous': '1', 'X_Forwarded_User': 'alice@example.edu',
        'X_Forwarded_Groups': 'g', 'X_Forwarded_Statement': 'v1;x', 'X_Origin_Secret': 'known'}


def _sign(calls, tmp_path):
    """statement() of the proxy's script, for each list of arguments, run in Node."""
    (tmp_path / 'statement.mjs').write_text((FARGATE / 'njs' / 'statement.js').read_text())
    (tmp_path / 'run.mjs').write_text("import s from './statement.mjs';\nconst calls = %s;\n"
                                      "console.log(JSON.stringify(calls.map(c => s.statement.apply(null, c.map(x => x === null ? undefined : x)))));\n"
                                      % json.dumps(calls))
    return json.loads(subprocess.run(['node', str(tmp_path / 'run.mjs')], capture_output=True, text=True, check=True, timeout=30).stdout)


def _made_for(proxy, tmp_path):
    """make(r), the function nginx calls, on this request's variables."""
    v = {k: proxy[k] for k in ('statement_key', 'from_inside', 'portal_user', 'portal_groups')}
    (tmp_path / 'statement.mjs').write_text((FARGATE / 'njs' / 'statement.js').read_text())
    (tmp_path / 'make.mjs').write_text("import s from './statement.mjs';\nconsole.log(JSON.stringify(s.make({variables: %s})));\n" % json.dumps(v))
    return json.loads(subprocess.run(['node', str(tmp_path / 'make.mjs')], capture_output=True, text=True, check=True, timeout=30).stdout)


# ---- inside or outside -------------------------------------------------------

@pytest.mark.parametrize('remote, server', INSIDE)
def test_a_program_in_the_task_is_never_taken_for_the_load_balancer(tmp_path, remote, server):
    """By any address of the task's, saying whatever it likes:  it is not believed, and nothing is signed for it."""
    for said in ('131.215.1.1', 'panel', ''):
        p = _arrives(tmp_path, remote, server, **dict(LIES, X_Viewer_IP=said))
        assert p['from_inside'] == 'inside'
        for name in ('viewer_ip', 'door_user', 'door_groups', 'door_anonymous', 'portal_user', 'portal_groups'):
            assert p[name] == '', (name, said)
    if shutil.which('node'):
        p.known['http_x_viewer_ip'] = '131.215.1.1'
        assert _made_for(p, tmp_path) == ''
        assert _sign([[STATEMENT_KEY, 'inside', 'alice@example.edu', 'g', NOW]], tmp_path) == ['']


@needs_node
def test_what_comes_from_the_load_balancer_is_signed_for_whom_the_door_named(tmp_path):
    account = _arrives(tmp_path, '10.0.1.77', '10.0.1.5', X_Viewer_IP='131.215.1.1', X_User='alice@example.edu', X_Groups='g,other')
    assert account['from_inside'] == 'outside' and account['viewer_ip'] == '131.215.1.1'
    assert statement.read([_made_for(account, tmp_path)], KEY, time.time()) == ('alice@example.edu', 'g,other')
    # One with no account:  the address, and no groups, whatever is said of them.
    address = _arrives(tmp_path, '10.0.1.9', '10.0.1.5', X_Viewer_IP='131.215.1.1', X_Groups='g')
    assert statement.read([_made_for(address, tmp_path)], KEY, time.time()) == ('131.215.1.1', '')
    # An address that only looks like the task's own is another's.
    for remote in ('10.0.1.55', '110.0.1.5', '10.0.145.5', '128.0.0.1'):
        assert _arrives(tmp_path, remote, '10.0.1.5')['from_inside'] == 'outside', remote


def test_a_proxy_that_cannot_tell_does_not_start(tmp_path):
    r, conf = _own_addresses(tmp_path)
    assert r.returncode == 0 and 'own-addresses: 3 addresses' in r.stdout and conf.startswith('map "$remote_addr|$server_addr" $from_inside {')
    (tmp_path / '00-own-addresses.conf').unlink()
    for trie in ('', 'Main:\n', FIB_TRIE.replace('127.0.0.1\n', '127.0.0.9\n')):
        r, conf = _own_addresses(tmp_path, trie)
        assert r.returncode != 0 and conf == '' and 'own-addresses' in r.stderr
    docker = (FARGATE / 'Dockerfile.proxy').read_text()
    assert 'COPY own-addresses.sh /docker-entrypoint.d/29-aiab-own-addresses.sh' in docker
    assert not re.search(r'map \$remote_addr', CONF)                # nothing judges by the one address any more


# ---- what is passed to whom -------------------------------------------------

def test_the_statement_goes_to_firefly_and_only_firefly_hands_one_on(tmp_path):
    to_firefly = _headers_to('/firefly')
    assert to_firefly['X-Forwarded-Statement'] == '$viewer_statement'          # always written:  a viewer's own is overwritten
    assert to_firefly['X-Origin-Secret'] == ''
    assert 'js_set $viewer_statement statement.make;' in CONF
    blocks = [b for b in CONF.split('location ') if 'proxy_pass http://127.0.0.1:8081;' in b]
    assert len(blocks) >= 8
    for b in blocks:
        assert 'proxy_set_header X-Portal-Statement $inside_portal_statement;' in b, b[:40]
    sent = {'X_Portal_Statement': 'v1;a', 'X_Portal_Groups': 'g', 'Authorization': 'Bearer alice@example.edu'}
    outside, inside = _arrives(tmp_path, '10.0.1.77', '10.0.1.5', **sent), _arrives(tmp_path, '127.0.0.1', '127.0.0.1', **sent)
    for name, value in (('inside_portal_statement', 'v1;a'), ('inside_portal_groups', 'g'), ('inside_authorization', 'Bearer alice@example.edu')):
        assert outside[name] == '' and inside[name] == value
    # The account page's own host (account-host.sh) takes none from anyone.
    subprocess.run(['sh', str(FARGATE / 'account-host.sh')], check=True, capture_output=True,
                   env=dict(os.environ, NGINX_CONF_D=str(tmp_path), ACCOUNT_HOST='acct.example.org', PUBLIC_HOST='svc.example.org'))
    conf = (tmp_path / '00-account-host.conf').read_text()
    for header, value in (('X-Portal-Statement', '""'), ('X-Portal-Groups', '""'), ('Authorization', '""'), ('X-User', '$door_user'),
                          ('X-Groups', '$door_groups'), ('X-Panel-Anonymous', '$door_anonymous'), ('X-Viewer-IP', '$viewer_ip')):
        assert conf.count(f'proxy_set_header {header} {value};') == conf.count('proxy_pass http://127.0.0.1:8081;') == 3, header      # the API, the notice, the brand


def test_the_adapter_passes_it_on_as_it_is():
    adapter = (FARGATE / 'firefly-adapter' / 'aiab' / 'PortalUserAdapter.java').read_text()
    body = adapter[adapter.index('public void setAuthCredential'):]
    inside = body[body.index('requireAuthCredential(inputs.getRequestUrl(), HOSTS)'):]
    assert 'String statement = told(STATEMENT_IN);' in inside and 'if (!statement.isEmpty()) {' in inside
    assert 'inputs.setHeader(STATEMENT_OUT, statement);' in inside
    assert '"x-forwarded-statement"' in adapter and '"X-Portal-Statement"' in adapter


def test_the_key_is_made_for_the_two_containers_that_need_it(tmp_path):
    stack = (FARGATE / 'stack.yaml').read_text()
    tap, firefly, proxy = (stack[stack.index(f'        - Name: {a}\n'):stack.index(b)] for a, b in (
        ('tap', '        - Name: firefly\n'), ('firefly', '        - Name: proxy\n'), ('proxy', '\n  Service:\n')))
    for c in (tap, proxy):
        assert '{Name: VIEWER_KEY_FILE, Value: /handshake/viewer-key}' in c and 'ContainerPath: /handshake' in c
    assert 'handshake' not in firefly and 'VIEWER_KEY' not in firefly
    # The entry point writes it as it writes the secret, for the server's user to read nothing of, and another value.
    entry = (FARGATE.parent / 'ec2' / 'tap-entrypoint.sh').read_text()
    part = entry[entry.index('if [ -n "${PROXY_SECRET_FILE:-}" ]; then'):entry.index('# One pre-loaded process that forks')]
    env = dict(os.environ, PROXY_SECRET_FILE=str(tmp_path / 'proxy-secret'), VIEWER_KEY_FILE=str(tmp_path / 'viewer-key'),
               PATH=os.path.dirname(sys.executable) + os.pathsep + os.environ['PATH'])
    subprocess.run(['bash', '-euc', part], env=env, check=True)
    secret, key = (tmp_path / 'proxy-secret').read_text().strip(), (tmp_path / 'viewer-key').read_text().strip()
    assert secret != key and statement.KEY.fullmatch(key)
    assert (tmp_path / 'viewer-key').stat().st_mode & 0o777 == (tmp_path / 'proxy-secret').stat().st_mode & 0o777 == 0o600
    # The proxy's script gives it to nginx, or stops;  it is not said.
    def start(**named):
        return subprocess.run(['sh', str(FARGATE / 'proxy-secret.sh')], capture_output=True, text=True,
                              env=dict({k: v for k, v in env.items() if not k.endswith('_FILE')}, NGINX_CONF_D=str(tmp_path), **named))
    out = tmp_path / '00-statement-key.conf'
    r = start(VIEWER_KEY_FILE=str(tmp_path / 'viewer-key'))
    assert r.returncode == 0 and key not in r.stdout + r.stderr
    assert out.read_text() == 'map $host $statement_key { default "%s"; }\n' % key and out.stat().st_mode & 0o077 == 0
    assert start().returncode == 0 and out.read_text() == 'map $host $statement_key { default ""; }\n'
    (tmp_path / 'short').write_text('short\n')
    for bad in ('none', 'short'):
        assert start(VIEWER_KEY_FILE=str(tmp_path / bad)).returncode != 0


# ---- the two ends agree -----------------------------------------------------

NAMES = ['alice@example.edu', 'a.b+c_d-e@sub.example.edu', '131.215.1.1', 'panel', 'x' * 52 + '@example.edu', 'A@B.C', '..@x']
GROUPS = ['', 'g', 'g,other_2,a-b', ',', 'g,,h', ','.join('g' * 39 + str(i) for i in range(10)), ','.join(['g' * 40] * 16)]


@needs_node
def test_the_signer_and_the_reader_agree(tmp_path):
    asked = [(n, g) for n in NAMES for g in GROUPS]
    made = _sign([[STATEMENT_KEY, 'outside', n, g, NOW + 0.5] for n, g in asked], tmp_path)
    for (name, groups), said in zip(asked, made):
        assert statement.read([said], KEY, NOW) == (name, groups)
        assert said == viewer_statement(name, groups, until=(NOW // 3600 + 3) * 3600)         # the tests' own maker too
    assert len(set(made)) == len(made)


@needs_node
def test_the_signer_refuses_what_could_be_read_two_ways(tmp_path):
    names = ['', None, 'a;b@example.edu', 'alice@example.edu;g', 'alice@example.edu\n', ' alice@example.edu', 'al ice@example.edu', 'alice%40example.edu',
             'alicé@example.edu', 'alice@example.edu,bob@example.edu', 'a@b.c\u0000', '"a"@b.c', 'x' * 65]
    groups = ['g;h', 'g h', 'g\n', 'g;9999999999;', 'gé', 'g%2Ch', 'g.h', 'g' * 1001]
    calls = ([[STATEMENT_KEY, 'outside', n, 'g', NOW] for n in names] + [[STATEMENT_KEY, 'outside', 'alice@example.edu', g, NOW] for g in groups]
             + [['', 'outside', 'alice@example.edu', 'g', NOW], [None, 'outside', 'alice@example.edu', 'g', NOW]]
             + [[STATEMENT_KEY, w, 'alice@example.edu', 'g', NOW] for w in ('inside', '', None, 'outside ')])
    assert _sign(calls, tmp_path) == [''] * len(calls)
    # With no groups known it is still the person's, who then sees what anybody sees.
    assert statement.read(_sign([[STATEMENT_KEY, 'outside', 'alice@example.edu', None, NOW]], tmp_path), KEY, NOW) == ('alice@example.edu', '')


@needs_node
def test_a_statement_is_the_same_for_an_hour_and_good_for_two_more(tmp_path):
    hour = NOW // 3600 * 3600
    at = [hour, hour + 1, hour + 3599.9, hour + 3600]
    made = _sign([[STATEMENT_KEY, 'outside', 'alice@example.edu', 'g', t] for t in at], tmp_path)
    assert made[0] == made[1] == made[2] != made[3]
    for t, said in zip(at, made):
        statement.read([said], KEY, t)
        statement.read([said], KEY, t + 2 * 3600)
        with pytest.raises(statement.NotBelieved):
            statement.read([said], KEY, t + 3 * 3600)


def test_the_reader_is_strict():
    until = (NOW // 3600 + 3) * 3600
    good = viewer_statement('alice@example.edu', 'g', until=until)
    assert statement.read([good], KEY, NOW) == ('alice@example.edu', 'g')
    mac = good.rsplit(';', 1)[1]
    wrong = {
        'without': [[]],
        'more than one': [[good, good], [good, viewer_statement('bob@example.edu', '', until=until)]],
        'not well formed': [[x] for x in ('', 'v1', good + ' ', ' ' + good, good + '\n', good + ';', good.upper(), good.replace('v1', 'v2'), good[:-1], good + '0',
                                          good + ', ' + good, good.replace(';', ';;', 1), good.replace('@', '%40'), good.replace('alice', 'alicé'),
                                          good.replace(str(until), '0' + str(until)), good.replace(str(until), '1e10'), good.replace(str(until), '+' + str(until)),
                                          viewer_statement('alice;g', '', until=until), viewer_statement('a b@c.d', '', until=until),
                                          viewer_statement('alice@example.edu', 'g h', until=until), good.replace(';g;', ';g;g;'))],
        'not': [[x] for x in (good.replace('alice', 'bob'), good.replace(';g;', ';h;'), good.replace(str(until), str(until + 3600)),
                              good.replace(mac, '0' * 64), viewer_statement('alice@example.edu', 'g', until=until, key='k' * 40))],
        'expired': [[viewer_statement('alice@example.edu', 'g', until=t)] for t in (NOW, NOW - 1, 1000000000)],
        'too far': [[viewer_statement('alice@example.edu', 'g', until=t)] for t in (NOW + 3 * 3600 + 61, 9999999999)],
    }
    for why, tries in wrong.items():
        for sent in tries:
            with pytest.raises(statement.NotBelieved) as e:
                statement.read(sent, KEY, NOW)
            assert why in str(e.value) and 'alice' not in str(e.value) and mac not in str(e.value), sent


# ---- the server -------------------------------------------------------------

def _asked(headers, key=KEY):
    """(client, the user it is for, TAP_GROUPS, TAP_SEE_ALL) for a request with these headers, given as pairs."""
    from TAP import forkserver
    h = forkserver.Handler.__new__(forkserver.Handler)
    h.headers = Message()
    for k, v in headers:
        h.headers[k] = v
    h.client_address, h.client_header, h.user_header, h.viewer_key = ('127.0.0.1', 0), 'X-Viewer-IP', 'X-User', key
    h.shared_clients, h.unlimited_clients, h.total_exempt = {'127.0.0.1'}, set(), {'health'}
    return h._client(), forkserver._FOR, os.environ.get('TAP_GROUPS'), os.environ.get('TAP_SEE_ALL')


def test_with_a_key_the_statement_alone_names_a_person(monkeypatch, capsys):
    monkeypatch.delenv('TAP_GROUPS', raising=False)
    monkeypatch.delenv('TAP_SEE_ALL', raising=False)
    said = viewer_statement('alice@example.edu', 'g')
    bare = [('Authorization', 'Bearer alice@example.edu'), ('X-Portal-Groups', 'g')]
    nobody = ('127.0.0.1', '', None, None)
    assert _asked([('X-Portal-Statement', said)]) == ('127.0.0.1', 'alice@example.edu', 'g', None)
    assert _asked([('X-Portal-Statement', viewer_statement('bob@example.edu', 'h'))] + bare) == ('127.0.0.1', 'bob@example.edu', 'h', None)
    assert 'nobody' not in capsys.readouterr().err
    assert _asked(bare) == nobody
    assert _asked(bare + [('X-Portal-Statement', said)] * 2) == nobody
    assert _asked(bare + [('X-Portal-Statement', said.replace('alice', 'carol'))]) == nobody
    err = capsys.readouterr().err
    assert err.count("taken as nobody's") == 3 and 'without a statement' in err and 'carol' not in err and said[-64:] not in err
    # What a name and a group may be is judged after, as before.
    assert _asked([('X-Portal-Statement', viewer_statement('131.215.1.1', 'g'))]) == ('127.0.0.1', '131.215.1.1', None, None)
    for rule in ('127.0.0.1', 'health'):
        assert _asked([('X-Portal-Statement', viewer_statement(rule, 'g'))])[1:3] == ('', None)
    assert _asked([('X-Portal-Statement', viewer_statement('alice@example.edu', 'g,,' + 'h' * 41))])[2] == 'g'
    assert _asked([('X-Portal-Statement', viewer_statement('panel', 'g'))]) == ('127.0.0.1', 'panel', None, None)
    # From anyone but the portal it is nothing.
    assert _asked([('X-Portal-Statement', said), ('X-Viewer-IP', '131.215.1.1')]) == ('131.215.1.1', '', None, None)
    # Without a key, as before the statement was there.
    assert _asked(bare, key=b'') == ('127.0.0.1', 'alice@example.edu', 'g', None)
    assert _asked([('X-Portal-Statement', said)], key=b'') == nobody


def test_a_named_key_that_cannot_be_read_stops_the_server(fixture_root: Path):
    with_key = lambda f: dict(os.environ, VIEWER_KEY_FILE=str(f), PYTHONPATH=os.pathsep.join([str(TESTS_DIR.parent), str(STUBS)]))
    (fixture_root / 'short-key').write_text('short\n')
    proc, _, _ = _serve(fixture_root, 'keyless')
    proc.terminate()
    proc.wait(timeout=10)
    for name in ('no-such-key', 'short-key'):
        r = subprocess.run([sys.executable, '-m', 'TAP.forkserver', '--conf', str(fixture_root / 'TAP-keyless.conf'), '--port', str(_free_port())],
                           env=with_key(fixture_root / name), cwd=str(fixture_root), capture_output=True, text=True, timeout=60)
        assert r.returncode != 0 and name in r.stderr


def test_a_job_is_a_persons_by_the_statement_alone_and_the_log_says_so_once(fixture_root: Path, capfd):
    key = fixture_root / 'viewer-key'
    key.write_text(STATEMENT_KEY + '\n')
    proc, base, workdir = _serve(fixture_root, 'stated', 'CLIENT_HEADER=X-Client\nUSER_HEADER=X-Owner\nSHARED_CLIENTS=firefly\n',
                                 environ={'VIEWER_KEY_FILE': str(key)})
    try:
        bare = {'X-Client': 'firefly', 'Authorization': 'Bearer alice@example.edu'}
        alice = dict(bare, **{'X-Portal-Statement': viewer_statement('alice@example.edu')})
        bob = dict(bare, **{'X-Portal-Statement': viewer_statement('bob@example.edu')})
        ask = {'query': 'select l0filename from data_l0', 'format': 'ipac', 'phase': 'RUN'}
        r = requests.post(base + '/TAP/async', data=ask, headers=alice, allow_redirects=False, timeout=30)
        job = r.headers['Location'].rstrip('/').split('/')[-1]
        assert (workdir / 'TAP' / job / '.owner').read_text().strip() == 'alice@example.edu'
        for _ in range(100):
            if requests.get(f'{base}/TAP/async/{job}/phase', headers=alice, timeout=10).text.strip() in ('COMPLETED', 'ERROR'):
                break
            time.sleep(0.1)
        assert requests.get(f'{base}/TAP/async/{job}/results/result', headers=alice, timeout=10).status_code == 200
        for who in (bare, bob, dict(alice, **{'X-Portal-Statement': viewer_statement('alice@example.edu', until=int(time.time()) - 1)})):
            for path in ('', '/phase', '/results/result'):
                assert requests.get(f'{base}/TAP/async/{job}{path}', headers=who, timeout=10).status_code == 404
        # At the door she is the same person.
        assert requests.get(f'{base}/TAP/async/{job}/results/result', headers={'X-Client': '10.1.1.1', 'X-Owner': 'alice@example.edu'}, timeout=10).status_code == 200
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    err = capfd.readouterr().err
    assert err.count("taken as nobody's") == 1, err[-2000:]
    assert STATEMENT_KEY not in err and alice['X-Portal-Statement'][-64:] not in err
