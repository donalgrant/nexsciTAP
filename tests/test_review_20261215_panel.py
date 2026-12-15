"""
The control panel's page and what feeds it (review of 15 December 2026).

Script in the panel's page is an administrator.  The page draws text that others wrote,
so three things are held here:

  * the page writes no value raw that it only takes for a number or a version;
  * the panel's function takes a record (TAPQ, TAPV, TAPC) only from a log line of the
    TAP container that starts with the word, with numbers where numbers belong;
  * the panel's distribution sends a Content-Security-Policy that allows no inline
    script, and the page has none.

The page's script is run in Node with stand-ins for the browser, as tests/test_door.py
runs the door.
"""
import importlib
import json
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / 'deploy' / 'panel' / 'site'
FUNCTIONS = ROOT / 'deploy' / 'panel' / 'functions'
STACK = ROOT / 'deploy' / 'panel' / 'stack.yaml'

X = '<img src=x onerror=alert(1)>'
node = pytest.mark.skipif(not shutil.which('node'), reason='needs Node to run the page\'s script')


def _script():
    """The page's script:  its own file, or (before 15 December) the block inside the page."""
    js = SITE / 'panel.js'
    if js.exists():
        return js.read_text()
    page = (SITE / 'index.html').read_text()
    return page[page.index('<script>') + len('<script>'):page.rindex('</script>')]


PRELUDE = r"""
const __api = %s;
const __posts = [];
const __timers = [];
let __confirm = true;
const __els = new Map();
const __el = (sel) => { if (!__els.has(sel)) __els.set(sel, {innerHTML: '', textContent: '', value: '', checked: false, hidden: false, files: [],
    dataset: {}, style: {}, id: '', className: '', disabled: false, scrollTop: 0, scrollHeight: 0,
    addEventListener() {}, scrollIntoView() {}, querySelector: (s) => __el(sel + ' ' + s), querySelectorAll: () => []}); return __els.get(sel); };
const __many = %s;
globalThis.document = {visibilityState: 'hidden', querySelector: (s) => __el(s),
    querySelectorAll: (s) => (__many[s] || []).map((d, i) => Object.assign(__el(s + '#' + i), {dataset: d}))};
globalThis.location = {hash: '#Status', search: '', pathname: '/', assign() {}};
globalThis.history = {replaceState() {}};
globalThis.window = {scrollTo() {}};
globalThis.sessionStorage = {getItem: () => null, setItem() {}, removeItem() {}};
globalThis.confirm = () => __confirm;
globalThis.prompt = () => null;
globalThis.setTimeout = (f) => { __timers.push(f); return 0; };
globalThis.clearTimeout = () => {};
globalThis.setInterval = () => 0;
globalThis.fetch = async (url, opts) => {
  if (opts && opts.method === 'POST') { __posts.push(JSON.parse(opts.body)); return {ok: true, status: 200, json: async () => ({})}; }
  const name = String(url).split('?')[0].replace('/api/', '');
  return {ok: true, status: 200, json: async () => (name in __api ? __api[name] : {})};
};
"""


def _run(tmp_path, api, tail, many=None):
    code = PRELUDE % (json.dumps(api), json.dumps(many or {})) + _script() + '\n;(async () => {\n' + tail + '\n})().catch((e) => { console.error(e); process.exit(1); });\n'
    path = tmp_path / 'page.js'
    path.write_text(code)
    done = subprocess.run(['node', str(path)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


STATUS = {'state': 'running', 'running': 1, 'desired': 1, 'taskCap': 3, 'canary': {'door': True, 'last': None, 'history': [], 'day': {}},
          'events': [], 'schedule': {}}


def _hostile():
    """An answer for each view with the hostile text wherever the page took a number or a version."""
    return {
        'config': {'signIn': False},
        'status': {'state': 'running', 'running': X, 'desired': X, 'taskCap': X, 'bannerMost': '300" ' + X,
                   'canary': {'door': True, 'last': {'ok': False, 'at': 1, 'ms': X, 'checks': [{'name': 'c', 'expected': 1, 'got': 2, 'ms': X, 'ok': False}]},
                              'history': [{'ok': True, 'at': 1, 'ms': '1" ' + X}], 'day': {'runs': X, 'failed': X, 'skipped': X}},
                   'events': [], 'schedule': {}, 'banner': {}},
        'load': {'series': {'requests': [], 'cpu': [], 'memory': [], 'responseP95': [], 'responseP50': [], 'errors5xx': [], 'gateway5xx': [], 'refused429': []},
                 'period': 300, 'limits': {},
                 'firewall': {'series': {'allowed': [], 'refused': [], 'overAddress': [], 'overAll': []}, 'mode': 'block', 'limit': 1000, 'overallLimit': 5000,
                              'canBlock': True, 'blocked': [], 'refusedAddresses': [], 'sampled': [{'address': '192.0.2.1', 'rule': 'r', 'count': X, 'uri': '/'}]}},
        'cost': {'days': [{'day': 'd', 'total': 1, 'parts': {}}], 'budgets': [], 'month': 1, 'scope': 's', 'at': 1},
        'activity': {'recorded': True, 'totals': {'queries': 1, 'async': 0, 'failed': 0, 'requests': 1, 'medianMs': X, 'p95Ms': X},
                     'perHour': [[1, X, X]], 'clients': [{'client': 'c', 'requests': 1, 'queries': 1, 'failed': 0, 'rows': 1, 'ms': X}],
                     'images': {'kinds': [{'what': 'Previews', 'n': 1, 'failed': 0, 'bytes': 0, 'read': 0, 'medianMs': X}], 'failed': []},
                     'failed': [], 'slow': [], 'recent': [{'t': 1, 'ms': X, 'client': 'c', 'q': 'select 1', 'rows': 1}]},
        'jobs': {'jobs': []},
        'datasets': {'tables': [{'table': 't', 'folder': 't', 'rows': 1, 'bytes': 1, 'files': 1, 'columns': 2, 'noDescription': X, 'noUnit': X,
                                 'checks': [{'name': 'n', 'status': X, 'detail': 'd'}]}],
                     'totalBytes': 0, 'bucket': 'b', 'prefix': 'p', 'incoming': [{'name': 'a.csv', 'key': 'k', 'files': X, 'bytes': 1}],
                     'staged': [{'folder': 'x', 'ok': True, 'rows': 1, 'bytes': 1, 'files': [], 'columns': [], 'noDescription': X, 'noUnit': X, 'ended': 1}]},
        'components': {'versions': {'nexsciTAP': X, 'duckdb': X, 'python': X, 'pyarrow': X, 'reported': 1}, 'upstream': [],
                       'images': [{'repo': 'aiab-tap', 'tags': [X], 'pushed': 1}],
                       'task': {'containers': [], 'definition': 't', 'cpu': 2048, 'memory': 16384}, 'stack': {'name': 's', 'allowed': []},
                       'builds': [{'number': X, 'started': 1, 'ended': 2, 'status': 'SUCCEEDED', 'commit': 'c'}], 'earlier': []},
        'people': {'configured': True, 'people': [], 'tokens': [], 'sessions': [],
                   'access': {'tables': [], 'groups': [{'name': 'g', 'people': [], 'tables': [], 'tokens': X, 'sessions': X, 'inPool': True}]},
                   'activity': [{'at': 1, 'who': 'w', 'addr': 'a', 'act': 'list', 'status': [500, X]}],
                   'backup': {'at': 1, 'tokens': X, 'missing': X, 'days': []}},
    }


@node
@pytest.mark.parametrize('tab', ['Status', 'Activity', 'Load', 'Datasets', 'Components', 'People'])
def test_the_page_writes_no_value_raw_that_it_takes_for_a_number(tmp_path, tab):
    out = _run(tmp_path, _hostile(), "tab = %s; console.log(JSON.stringify({html: await VIEW[tab](true)}));" % json.dumps(tab))
    html = out['html']
    assert len(html) > 200, html
    assert '<img' not in html, html[max(0, html.index('<img') - 200):html.index('<img') + 80]
    # ... and none of it closes an attribute's quotes
    assert not re.search(r'="[^"<>]*" <img', html)


@node
def test_a_time_is_a_number_s_text_or_escaped_text(tmp_path):
    out = _run(tmp_path, {'config': {'signIn': False}, 'status': STATUS},
               "console.log(JSON.stringify([ms(12), ms(1500), ms(25000), ms(null), ms('12'), ms(%s), ms({a: 1}), ms([%s])]));" % (json.dumps(X), json.dumps(X)))
    assert out[:5] == ['12 ms', '1.5 s', '25 s', '', '12 ms']
    assert all('<' not in s for s in out), out


@node
@pytest.mark.parametrize('what, tail, many, want', [
    ('show the notice', "bannerCard({banner: {message: 'old'}}); __timers.splice(0).forEach((f) => f()); __el('#btext').value = 'hello'; await __el('#bsave').onclick();", None,
     {'action': 'banner', 'message': 'hello'}),
    ('take the notice away', "bannerCard({banner: {message: 'old'}}); __timers.splice(0).forEach((f) => f()); await __el('#bclear').onclick();", None,
     {'action': 'banner', 'message': ''}),
    ('save the schedule', "scheduleCard({schedule: {}, taskCap: 3}); __timers.splice(0).forEach((f) => f()); await __el('#ssave').onclick();", None,
     {'action': 'schedule'}),
    ('serve a hidden table again', "wireDatasets({}); await __el('[data-unhide]#0').onclick({preventDefault() {}});", {'[data-unhide]': [{'unhide': 'tbl'}]},
     {'action': 'unhide', 'folder': 'tbl'}),
])
def test_these_controls_ask_first(tmp_path, what, tail, many, want):
    """The notice (shown to every user), the schedule (which can stop the service) and "Serve again" acted on one click."""
    run = ("await new Promise((r) => setImmediate(r)); __posts.length = 0; __confirm = %s;\n" + tail +
           "\nfor (let i = 0; i < 300 && !__posts.length; i++) await new Promise((r) => setImmediate(r));"
           "\nconsole.log(JSON.stringify(__posts.filter((p) => p.action !== 'settle')));")
    refused = _run(tmp_path, {'config': {'signIn': False}, 'status': STATUS}, run % 'false', many)
    assert refused == [], what + ':  it acted though the administrator said no'
    agreed = _run(tmp_path, {'config': {'signIn': False}, 'status': STATUS}, run % 'true', many)
    assert len(agreed) == 1 and all(agreed[0].get(k) == v for k, v in want.items()), agreed


def test_the_page_has_no_script_of_its_own_inside_it():
    page = (SITE / 'index.html').read_text()
    assert re.search(r'<script src="/panel\.js"></script>', page)
    assert not re.search(r'<script(?![^>]*\bsrc=)[^>]*>', page), 'an inline script, which the policy refuses'
    both = page + _script()
    assert not re.search(r'''[\s"']on[a-z]+\s*=\s*["'`$]''', both.replace('.on', ' .ON')), 'an event handler written as an attribute'
    assert 'javascript:' not in both


# ---- the records the panel's function reads from the service's log ----------

@pytest.fixture(scope='module')
def panel():
    saved = {k: sys.modules.get(k) for k in ('boto3', 'botocore', 'botocore.exceptions', 'panel')}
    boto3 = types.ModuleType('boto3')
    boto3.client = lambda *a, **k: None
    botocore = types.ModuleType('botocore')
    exceptions = types.ModuleType('botocore.exceptions')
    exceptions.ClientError = type('ClientError', (Exception,), {})
    sys.modules.update({'boto3': boto3, 'botocore': botocore, 'botocore.exceptions': exceptions})
    sys.modules.pop('panel', None)
    sys.path.insert(0, str(FUNCTIONS))
    try:
        yield importlib.import_module('panel')
    finally:
        sys.path.remove(str(FUNCTIONS))
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def test_a_request_record_is_read_as_the_service_writes_it(panel):
    line = 'TAPQ {"t":1797368420.123,"ms":12,"client":"c","m":"GET","path":"/sync","job":false,"bytes":512,"q":"select 1","phase":"COMPLETED","rows":1}'
    assert panel._record(line)['ms'] == 12
    assert panel._record('  ' + line + '\n')['rows'] == 1


def test_a_request_record_is_not_taken_from_the_middle_of_a_line(panel):
    forged = 'TAPQ {"t": 1797368420, "path": "/preview/image", "ms": 5, "client": "c"}'
    assert panel._record('INFO some.Logger - search asked: ' + forged) is None
    assert panel._record('127.0.0.1 - - [x] "GET /' + forged) is None
    # ... nor from a query's own text, inside a genuine record
    real = 'TAPQ ' + json.dumps({'t': 1, 'ms': 2, 'path': '/sync', 'q': 'select \'' + forged + '\''})
    assert panel._record(real)['ms'] == 2


@pytest.mark.parametrize('field', ['t', 'ms', 'rows', 'bytes', 'read'])
@pytest.mark.parametrize('bad', [X, [1], {'a': 1}, True, None, float('nan'), float('inf')])
def test_a_request_record_with_something_else_for_a_number_is_dropped(panel, field, bad):
    rec = {'t': 1797368420, 'ms': 5, 'path': '/preview/image', 'client': 'c'}
    assert panel._record('TAPQ ' + json.dumps(rec)) == rec
    rec[field] = bad
    assert panel._record('TAPQ ' + json.dumps(rec)) is None
    assert panel._record('TAPQ [1, 2]') is None


def test_a_record_is_the_tap_container_s(panel):
    line = 'TAPQ {"t":1,"ms":2,"path":"/sync"}'
    assert panel._record(line, 'task/tap/0123abcd')
    assert panel._record(line, None) and panel._record(line, 'some-other-layout')
    assert panel._record(line, 'task/firefly/0123abcd') is None
    assert panel._record(line, 'task/proxy/0123abcd') is None


def test_requests_read_from_the_log_leave_out_the_forged(panel, monkeypatch):
    good = {'t': 1797368420, 'ms': 5, 'path': '/sync', 'q': 'select 1'}
    events = [{'timestamp': 1797368420000, 'message': 'TAPQ ' + json.dumps(good), 'logStreamName': 'task/tap/aa', 'eventId': '1'},
              {'timestamp': 1797368421000, 'message': 'TAPQ ' + json.dumps(dict(good, ms=X)), 'logStreamName': 'task/tap/aa', 'eventId': '2'},
              {'timestamp': 1797368422000, 'message': 'x TAPQ ' + json.dumps(good), 'logStreamName': 'task/tap/aa', 'eventId': '3'},
              {'timestamp': 1797368423000, 'message': 'TAPQ ' + json.dumps(good), 'logStreamName': 'task/firefly/bb', 'eventId': '4'}]

    class Logs:
        def get_paginator(self, name):
            return self

        def paginate(self, **kw):
            return [{'events': events}]

    monkeypatch.setattr(panel, 'aws', lambda *a, **k: Logs())
    out, whole = panel._read_requests(1797368000, 1797369000, 1e12)
    assert whole and [key for _, _, key in out] == ['1']
    # ... so the views that add the times up do not fail on them (they did:  a string among numbers)
    assert panel.image_requests([r for _, r, _ in out])


def test_versions_are_short_plain_strings_from_a_line_that_starts_with_the_word(panel):
    real = {'timestamp': 1000, 'message': 'TAPV {"python":"3.12.4","nexsciTAP":"3.1.1","duckdb":"2.0.1","pyarrow":"26.0.1","astropy":"8.0.3"}', 'logStreamName': 'task/tap/aa'}
    assert panel.read_versions([real]) == {'python': '3.12.4', 'nexsciTAP': '3.1.1', 'duckdb': '2.0.1', 'pyarrow': '26.0.1', 'astropy': '8.0.3', 'reported': 1.0}
    # later lines that only hold the word:  a query's text in its own record, another container's line, a line with it in the middle
    later = [{'timestamp': 2000, 'message': 'TAPQ ' + json.dumps({'t': 2, 'ms': 1, 'q': "select 'TAPV {\"nexsciTAP\":\"9\"}'"}), 'logStreamName': 'task/tap/aa'},
             {'timestamp': 3000, 'message': 'TAPV {"nexsciTAP":"9.9"}', 'logStreamName': 'task/firefly/bb'},
             {'timestamp': 4000, 'message': 'x: TAPV {"nexsciTAP":"9.9"}', 'logStreamName': 'task/tap/aa'},
             {'timestamp': 5000, 'message': 'TAPV {not json', 'logStreamName': 'task/tap/aa'}]
    assert panel.read_versions([real] + later)['nexsciTAP'] == '3.1.1'
    # a value that is not a short plain string is left out, whoever wrote it
    odd = {'timestamp': 6000, 'message': 'TAPV ' + json.dumps({'nexsciTAP': X, 'duckdb': ['2'], 'python': '3' * 80, 'pyarrow': '26.0.1', 'a b': '1'}), 'logStreamName': 'task/tap/aa'}
    assert panel.read_versions([real, odd]) == {'pyarrow': '26.0.1', 'reported': 6.0}
    assert panel.read_versions([]) is None


def test_a_table_s_status_line_starts_with_its_word(panel):
    line = 'TAPC {"table":"fp_xsc","path":"s3://b/catalogs/fp_xsc/*.parquet","served":true,"why":"","warnings":[]}'
    assert panel.read_status(line, 'task/tap/aa')['table'] == 'fp_xsc'
    assert panel.read_status('  ' + line, None)['served'] is True
    assert panel.read_status('IO Error: ' + line, 'task/tap/aa') is None
    assert panel.read_status(line, 'task/firefly/aa') is None
    assert panel.read_status('TAPC {"table":["x"],"served":true}', 'task/tap/aa') is None
    assert panel.read_status('TAPC "text"', 'task/tap/aa') is None


# ---- the headers the panel's distribution sends ----------------------------

def _policy():
    text = STACK.read_text()
    assert 'AWS::CloudFront::ResponseHeadersPolicy' in text, 'the panel sends no security headers'
    block = text[text.index('  PageHeaders:'):]
    return text, block[:block.index('\n\n')]


def test_the_panel_sends_security_headers():
    text, block = _policy()
    csp = re.search(r'ContentSecurityPolicy: !Sub "([^"]+)"', block).group(1)
    parts = dict((p.split()[0], p.split()[1:]) for p in csp.split(';') if p.strip())
    assert parts['default-src'] == ["'none'"]
    assert parts['script-src'] == ["'self'"], 'script only from the panel\'s own files:  no inline script, no eval'
    assert parts['frame-ancestors'] == ["'none'"] and parts['base-uri'] == ["'none'"] and parts['form-action'] == ["'none'"]
    assert parts['object-src'] == ["'none'"] if 'object-src' in parts else True
    # the page asks its own API, Cognito's sign-in host for the token, and the bucket its uploads go to: all named from the stack's own values
    assert parts['connect-src'] == ["'self'", 'https://${UsersDomain}.auth.${AWS::Region}.amazoncognito.com', 'https://${Bucket}.s3.${AWS::Region}.amazonaws.com']
    assert "'unsafe-eval'" not in csp and '*' not in csp
    assert 'FrameOption: DENY' in block and 'ReferrerPolicy: no-referrer' in block
    assert 'ContentTypeOptions:' in block and 'StrictTransportSecurity:' in block
    # ... on the page and on the API's answers
    dist = text[text.index('  Distribution:'):text.index('\nOutputs:')]
    assert dist.count('ResponseHeadersPolicyId: !Ref PageHeaders') == 2
    assert dist.index('DefaultCacheBehavior:') < dist.index('ResponseHeadersPolicyId') < dist.index('CacheBehaviors:') < dist.rindex('ResponseHeadersPolicyId')


def test_what_the_page_calls_is_what_the_policy_allows():
    """A new host in the page's script needs a place in the policy (or the call fails in the browser, silently for the user)."""
    js = _script()
    hosts = set(re.findall(r'https://[^\s\'"`/]+', js))
    assert hosts == {'https://${CONFIG.host}'}, hosts
    assert "x.open('PUT', url)" in js           # the upload, to the address upload_slot signs:  the panel's own bucket, in its own region
    fn = (FUNCTIONS / 'panel.py').read_text()
    assert "endpoint_url=f'https://s3.{region}.amazonaws.com'" in fn and "'addressing_style': 'virtual'" in fn and "'Bucket': STATE_BUCKET" in fn
