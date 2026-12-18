"""
The door (AccessFunction in deploy/fargate/stack.yaml), run as it is written, in Node,
with a stand-in for CloudFront's key-value store:  who it lets in, as whom, with the
switch for outside access (AUTH-DESIGN.md, phase 4) off and on.

CloudFront's own runtime is what counts, and auth-trial/door_cases.py tries the same
function there;  this keeps the logic from drifting between those trials.
"""
import hashlib
import json
import os
import shutil
import subprocess
import textwrap
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
STACK = os.path.join(HERE, '..', 'deploy', 'fargate', 'stack.yaml')

pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='needs Node to run the door')

GOOD = 'aiab_goodtoken0123456789abcdefghijklmnop'
OLD = 'aiab_oldtoken0123456789abcdefghijklmnopq'
SESSION = 'aiabs_goodsession0123456789abcdefghijklmn'


def _store():
    now = int(time.time())
    t = lambda tok: 't-' + hashlib.sha256(tok.encode()).hexdigest()
    s = lambda tok: 's-' + hashlib.sha256(tok.encode()).hexdigest()
    return {t(GOOD): json.dumps({'user': 'alice@example.edu', 'groups': ['hops_team'], 'until': now + 3600}),
            t(OLD): json.dumps({'user': 'alice@example.edu', 'groups': [], 'until': now - 10}),
            s(SESSION): json.dumps({'user': 'bob@example.edu', 'groups': ['cosmos'], 'until': now + 3600}),
            '44-1-1-1': str(now)}


def _run(outside, cases, tmp_path, store=None):
    text = open(STACK).read()
    code = text[text.index("      FunctionCode: !Sub |\n") + len("      FunctionCode: !Sub |\n"):text.index("  Distribution:")]
    code = (textwrap.dedent(code).replace('${ServiceTitle}', 'Archive in a Box pilot').replace('${HomeName}', 'Caltech').replace('${AllowedCidr1}', '134.4.0.0/16').replace('${AllowedCidr2}', '131.215.0.0/16')
            .replace('${PanelSecretHash}', '5038c7555dd6ff8eb15facee3767eb94693e70e7f55630269943676dca91b845').replace('${OutsideAccess}', outside).replace('${AccountDomainName}', 'aiab-account.ipac.caltech.edu'))
    assert '${' not in code
    code = code.replace("import cf from 'cloudfront';",
                        "const STORE = %s;\nconst cf = {kvs: () => ({get: async (k) => { if (k in STORE) return STORE[k]; throw new Error('not found'); }})};"
                        % json.dumps(dict(_store(), **(store or {}))))
    events = []
    for ip, uri, headers in cases:
        events.append({'viewer': {'ip': ip}, 'request': {
            'method': headers.get(':method', 'GET'), 'uri': uri, 'querystring': {},
            'headers': dict({'host': {'value': 'aiab.ipac.caltech.edu'}}, **{h: {'value': v} for h, v in headers.items() if not h.startswith(('cookie:', ':'))}),
            'cookies': {h[7:]: {'value': v} for h, v in headers.items() if h.startswith('cookie:')}}})
    code += '\nconst out = [];\nfor (const e of %s) { out.push(await handler(e)); }\nconsole.log(JSON.stringify(out));\n' % json.dumps(events)
    path = tmp_path / ('door_%s_%d.mjs' % (outside, len(store or {})))
    path.write_text(code)
    got = json.loads(subprocess.run(['node', str(path)], capture_output=True, text=True, check=True, timeout=30).stdout)
    said = []
    for r in got:
        if 'statusCode' in r:
            said.append((r['statusCode'], r.get('headers', {}).get('location', {}).get('value')))
        else:
            h = r['headers']
            assert 'authorization' not in h and not {'aiab_session', '__Host-aiab_session'} & set(r.get('cookies', {}))
            if h.get('x-viewer-ip', {}).get('value') == '127.0.0.1':
                assert 'x-portal-groups' not in h                      # the portal names its people only inside the task
            said.append(('in', h.get('x-user', {}).get('value'), h.get('x-groups', {}).get('value'), h.get('x-viewer-ip', {}).get('value')))
    return said


CASES = [
    ('134.4.64.176', '/TAP/sync', {}),                                       # 0 Caltech, nobody
    ('131.215.9.9', '/TAP/sync', {'authorization': 'Bearer ' + GOOD}),       # 1 Caltech, token
    ('131.215.9.9', '/TAP/sync', {'authorization': 'Bearer ' + OLD}),        # 2 Caltech, expired token
    ('8.8.8.8', '/TAP/sync', {}),                                            # 3 outside, nobody
    ('8.8.8.8', '/TAP/sync', {'authorization': 'Bearer ' + GOOD}),           # 4 outside, token
    ('8.8.8.8', '/TAP/sync', {'authorization': 'Bearer ' + OLD}),            # 5 outside, expired token
    ('8.8.8.8', '/firefly/', {'cookie:__Host-aiab_session': SESSION}),       # 6 outside, session
    ('8.8.8.8', '/firefly/', {}),                                            # 7 outside, nobody, a page
    ('8.8.8.8', '/TAP/capabilities', {}),                                    # 8 outside, capabilities
    ('8.8.8.8', '/account/', {}),                                            # 9 outside, the account page
    ('8.8.8.8', '/account/api', {}),                                         # 10 outside, its questions
    ('8.8.8.8', '/about/site.css', {}),                                      # 11 outside, its style
    ('8.8.8.8', '/', {}),                                                    # 12 outside, the front page
    ('8.8.8.8', '/firefly/x//evil.example', {}),                             # 13 outside, an odd path
    ('8.8.8.8', '/TAP/sync', {'x-user': 'alice@example.edu', 'x-groups': 'hops_team'}),  # 14 outside, forged
    ('8.8.8.8', '/firefly/', {'cookie:__Host-aiab_session': 'aiabs_nosuchsession0123456789abcdefgh'}),  # 15 stale session
    ('44.1.1.1', '/data/hops/a.fits', {}),                                   # 16 a task, a file
    ('8.8.8.8', '/data/hops/a.fits', {}),                                    # 17 outside, a file
    ('8.8.8.8', '/TAP/sync', {'x-panel-secret': 'panelsecret'}),             # 18 the panel
    # Security review of 12 December 2026:
    ('8.8.8.8', '/TAP/sync/capabilities', {}),                               # 19 a query dressed as capabilities
    ('8.8.8.8', '/account/../firefly/', {}),                                 # 20 dot segments past the list
    ('8.8.8.8', '/about/%2e%2e/TAP/sync', {}),                               # 21 the same, encoded
    ('44.1.1.1', '/data/hops/a.fits', {'cookie:__Host-aiab_session': SESSION}),  # 22 a task, carrying a session
    ('134.4.64.176', '/TAP/sync', {'cookie:aiab_session': SESSION}),         # 23 the old cookie's name, not read
    ('131.215.9.9', '/TAP/sync/capabilities', {'authorization': 'Bearer ' + OLD}),  # 24 the same inside, expired token
    ('44.1.1.1', '/data/hops/a.fits', {'authorization': 'Bearer victim@example.edu', 'x-portal-groups': 'hops_team'}),  # 25 a task naming someone
    # 13 December 2026:  "Prepare Download" fetches an image's picture from inside the task.
    ('44.1.1.1', '/preview/image', {'authorization': 'Bearer victim@example.edu'}),  # 26 a task, a picture
    ('8.8.8.8', '/preview/image', {}),                                       # 27 outside, a picture
    ('44.1.1.1', '/preview/other', {}),                                      # 28 a task, another path
    ('44.1.1.1', '/data/hops/a.fits', {':method': 'POST'}),                  # 29 a task, not a fetch
    ('44.1.1.1', '/preview/image', {':method': 'POST'}),                     # 30 the same, for a picture
    ('44.1.1.1', '/preview/image/', {}),                                     # 31 a task, nearly the path
    # 13 December 2026:  a request that changes something carries the session only from this service's own pages.
    ('131.215.9.9', '/TAP/async', {':method': 'POST', 'cookie:__Host-aiab_session': SESSION}),                                              # 32 a script or an old browser:  no Origin
    ('131.215.9.9', '/TAP/async', {':method': 'POST', 'cookie:__Host-aiab_session': SESSION, 'origin': 'https://aiab.ipac.caltech.edu'}),   # 33 its own page
    ('131.215.9.9', '/TAP/async', {':method': 'POST', 'cookie:__Host-aiab_session': SESSION, 'origin': 'https://evil.caltech.edu'}),        # 34 another site's page
    ('131.215.9.9', '/TAP/async', {':method': 'POST', 'cookie:__Host-aiab_session': SESSION, 'origin': 'null'}),                            # 35 a sandboxed page
    ('131.215.9.9', '/TAP/sync', {'cookie:__Host-aiab_session': SESSION, 'origin': 'https://evil.caltech.edu'}),                            # 36 a GET changes nothing
    ('131.215.9.9', '/account/session', {':method': 'POST', 'cookie:__Host-aiab_session': SESSION, 'origin': 'https://aiab-account.ipac.caltech.edu'}),  # 37 the account page's own host
    ('131.215.9.9', '/TAP/async', {':method': 'POST', 'authorization': 'Bearer ' + GOOD, 'origin': 'https://evil.caltech.edu'}),            # 38 a token is not a browser's to send
    ('131.215.9.9', '/TAP/async', {':method': 'DELETE', 'cookie:__Host-aiab_session': SESSION, 'origin': 'http://aiab.ipac.caltech.edu'}),  # 39 nearly its own
    # 16 December 2026:  the sign-in page fetches the notice, and a challenge opened the browser's own password box.
    ('8.8.8.8', '/workspace/banner.json', {}),                               # 40 outside, the notice
    ('8.8.8.8', '/workspace/banner.json/../TAP/x', {}),                      # 41 outside, past it
    ('8.8.8.8', '/workspace/TAP/banner.json', {}),                           # 42 outside, a job's file of that name
]


def test_with_the_switch_off_nothing_outside_gets_in(tmp_path):
    said = _run('off', CASES, tmp_path)
    assert said[0] == ('in', None, None, '134.4.64.176')
    assert said[1] == ('in', 'alice@example.edu', 'hops_team', '131.215.9.9')
    assert said[2][0] == 401
    for i in (3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 17, 19, 20, 21, 40, 41, 42):
        assert said[i] == (403, None), (i, said[i])
    assert said[16] == ('in', None, None, '127.0.0.1') and said[22] == ('in', None, None, '127.0.0.1')
    assert said[18] == ('in', None, None, 'panel')
    assert said[23] == ('in', None, None, '134.4.64.176') and said[24][0] == 401
    assert said[25] == ('in', None, None, '127.0.0.1')                # in as the portal, naming nobody
    assert said[26] == ('in', None, None, '127.0.0.1')
    for i in (27, 28, 29, 30, 31):
        assert said[i] == (403, None), (i, said[i])
    bob, nobody = ('in', 'bob@example.edu', 'cosmos', '131.215.9.9'), ('in', None, None, '131.215.9.9')
    assert said[32] == bob and said[33] == bob and said[36] == bob and said[37] == bob
    assert said[34] == nobody and said[35] == nobody and said[39] == nobody
    assert said[38] == ('in', 'alice@example.edu', 'hops_team', '131.215.9.9')


def test_with_the_switch_on_a_sign_in_lets_a_person_in_from_anywhere(tmp_path):
    said = _run('on', CASES, tmp_path)
    # Inside, nothing changed.
    assert said[0] == ('in', None, None, '134.4.64.176') and said[1][1] == 'alice@example.edu' and said[2][0] == 401
    # Outside, a good token or session is a person, counted by name, the address beside.
    assert said[4] == ('in', 'alice@example.edu', 'hops_team', '8.8.8.8')
    assert said[6] == ('in', 'bob@example.edu', 'cosmos', '8.8.8.8')
    # Without one:  a script is challenged, a browser sent to sign in and back.
    assert said[3] == (401, None) and said[5] == (401, None) and said[17] == (401, None)
    assert said[7] == (302, '/account/?return=%2Ffirefly%2F')
    assert said[15] == (302, '/account/?return=%2Ffirefly%2F')
    assert said[12] == (302, '/account/?return=%2F')
    # An odd path is refused outright, and never sent back anywhere but a plain path of this service.
    assert said[13] == (400, None)
    # Only the exact paths of capabilities and availability are open;  no dot segments past the list.
    assert said[19] == (401, None) and said[20] == (400, None) and said[21] == (400, None)
    assert said[22] == ('in', None, None, '127.0.0.1') and said[24][0] == 401 and said[25] == ('in', None, None, '127.0.0.1')
    # What a client reads before it knows to sign in, and the page where one signs in, are open.
    for i in (8, 9, 10, 11, 40):
        assert said[i] == ('in', None, None, '8.8.8.8'), (i, said[i])
    assert said[41] == (400, None) and said[42] == (401, None)
    # A name or groups a client writes itself are never believed.
    assert said[14] == (401, None)
    assert said[16] == ('in', None, None, '127.0.0.1') and said[18] == ('in', None, None, 'panel')
    assert said[26] == ('in', None, None, '127.0.0.1') and said[27] == (401, None) and said[28] == (401, None)
    assert said[29] == (401, None) and said[30] == (401, None) and said[31] == (401, None)


def test_the_switch_is_a_stack_setting_and_off_by_default():
    text = open(STACK).read()
    i = text.index('  OutsideAccess:')
    block = text[i:text.index('\n  ', i + 20)]
    assert "Default: 'off'" in text[i:i + 200] and "AllowedValues: ['off', 'on', 'panel']" in text[i:i + 200], block


# 17 December 2026:  the panel keeps more address ranges in the store, and may open the door to the
# outside until a time it keeps there, when the stack's setting is 'panel'.

def test_with_panel_and_nothing_kept_the_door_is_as_off(tmp_path):
    assert _run('panel', CASES, tmp_path) == _run('off', CASES, tmp_path)


def test_with_panel_and_a_time_to_come_the_door_is_as_on(tmp_path):
    later = str(int(time.time()) + 3600)
    assert _run('panel', CASES, tmp_path, {'a-open': later}) == _run('on', CASES, tmp_path)


def test_with_panel_and_a_time_gone_by_or_unreadable_the_door_is_shut(tmp_path):
    off = _run('off', CASES, tmp_path)
    assert _run('panel', CASES, tmp_path, {'a-open': str(int(time.time()) - 5)}) == off
    assert _run('panel', CASES, tmp_path, {'a-open': 'soon'}) == off


def test_a_time_kept_in_the_store_means_nothing_unless_the_stack_says_panel(tmp_path):
    later = str(int(time.time()) + 3600)
    assert _run('off', CASES, tmp_path, {'a-open': later}) == _run('off', CASES, tmp_path)


RANGES = [
    ('192.0.2.77', '/TAP/sync', {}),                                         # 0 in a kept range, nobody
    ('192.0.2.77', '/TAP/sync', {'authorization': 'Bearer ' + GOOD}),        # 1 the same, a token
    ('192.0.2.77', '/TAP/sync', {'authorization': 'Bearer ' + OLD}),         # 2 the same, an expired token
    ('198.51.100.9', '/TAP/sync', {}),                                       # 3 in a kept range written /33:  ignored
    ('203.0.113.200', '/TAP/sync', {}),                                      # 4 in a kept range of one address
    ('203.0.113.201', '/TAP/sync', {}),                                      # 5 beside it
    ('8.8.8.8', '/firefly/', {}),                                            # 6 outside every range
    ('192.0.2.77', '/TAP/sync', {'x-user': 'alice@example.edu'}),            # 7 a kept range, a forged name
]


def test_a_range_kept_in_the_store_is_let_in_as_caltech_is(tmp_path):
    kept = {'a-ranges': '192.0.2.0/24 198.51.100.0/33 nonsense 203.0.113.200/32'}
    said = _run('off', RANGES, tmp_path, kept)
    assert said[0] == ('in', None, None, '192.0.2.77')
    assert said[1] == ('in', 'alice@example.edu', 'hops_team', '192.0.2.77')
    assert said[2][0] == 401
    assert said[3] == (403, None)                     # "/33" would have been read as "/1"
    assert said[4] == ('in', None, None, '203.0.113.200') and said[5] == (403, None)
    assert said[6] == (403, None)
    assert said[7] == ('in', None, None, '192.0.2.77')
    # With none kept, the same addresses are outside.
    assert all(s == (403, None) for s in _run('off', RANGES, tmp_path)[:6] if s[0] != 'in')
    assert _run('off', RANGES, tmp_path)[0] == (403, None)


def test_spectra_outside_need_a_sign_in(tmp_path):
    said = _run('on', [('8.8.8.8', '/spectrum', {}), ('8.8.8.8', '/spectrum/', {}), ('8.8.8.8', '/lightcurve', {})], tmp_path)
    assert said == [(401, None), (401, None), (401, None)]            # a script is challenged, not sent to the account page
