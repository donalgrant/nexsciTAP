"""The control panel's rewrite of a served table: what it will and will not pass to the conversion task."""
import importlib
import sys
import types
from pathlib import Path

import pytest

FUNCTIONS = Path(__file__).resolve().parent.parent / 'deploy' / 'panel' / 'functions'


@pytest.fixture(scope='module')
def panel():
    # The function finds the AWS library in Lambda; stand-ins are enough to load it here.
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


def test_nothing_asked_changes_nothing(panel):
    assert panel.rewrite_settings({}) == {}
    assert panel.rewrite_settings({'rename': [{'from': 'z', 'to': 'z'}], 'rowGroup': ''}) == {}


def test_renames_and_row_groups_reach_the_task(panel):
    got = panel.rewrite_settings({'rename': [{'from': 'z_in', 'to': 'z'}, {'from': 'Mass (Msun)', 'to': 'mass_msun'}],
                                  'rowGroup': 'auto'})
    assert got == {'RENAME': 'z_in=z,Mass (Msun)=mass_msun', 'ROW_GROUP': 'auto'}
    assert panel.rewrite_settings({'rowGroup': 20480}) == {'ROW_GROUP': '20480'}


@pytest.mark.parametrize('body', [
    {'rename': [{'from': 'ra', 'to': 'alpha'}]},            # the searches depend on it
    {'rename': [{'from': 'hpx29', 'to': 'cell'}]},
    {'rename': [{'from': 'aiab_x', 'to': 'x'}]},
    {'rename': [{'from': 'z_in', 'to': 'dec'}]},            # a name the service uses
    {'rename': [{'from': 'z_in', 'to': 'aiab_z'}]},
    {'rename': [{'from': 'z_in', 'to': 'Z'}]},              # not a name the service can list
    {'rename': [{'from': 'z_in', 'to': '--help'}]},
    {'rename': [{'from': 'a,b', 'to': 'c'}]},               # would read as two renames
    {'rename': [{'from': 'a=b', 'to': 'c'}]},
    {'rename': [{'from': 'a', 'to': 'c'}, {'from': 'b', 'to': 'c'}]},
    {'rowGroup': 'all'},
    {'rowGroup': 5},
    {'rowGroup': 50000000},
])
def test_what_is_refused(panel, body):
    with pytest.raises(panel.Refused):
        panel.rewrite_settings(body)


def test_a_move_whose_ending_was_lost_is_not_in_progress(panel, monkeypatch):
    """The list of moves is shared; a move marked running beyond the function's time limit is not running."""
    import time
    now = time.time()
    held = [{'id': '1', 'action': 'publish', 'folder': 'old', 'started': now - 90000, 'status': 'DONE'},
            {'id': '2', 'action': 'publish', 'folder': 'lost', 'started': now - 7000, 'status': 'RUNNING'},
            {'id': '3', 'action': 'publish', 'folder': 'busy', 'started': now - 30, 'status': 'RUNNING'},
            {'id': '4', 'action': 'hide', 'folder': 'done', 'started': now - 60, 'status': 'DONE'}]
    monkeypatch.setattr(panel, 'load_state', lambda name, default=None: {'list': held})
    got = {m['folder']: m['status'] for m in panel.moves()}
    assert got == {'lost': 'UNKNOWN', 'busy': 'RUNNING', 'done': 'DONE'}
    assert held[1]['status'] == 'RUNNING'           # what is stored is not changed by reading it


class _FakeS3:
    """Enough of S3 to store objects and to refuse a write whose condition no longer holds."""

    def __init__(self, error):
        import threading
        self.objects, self.version, self.lock, self.error, self.refused = {}, 0, threading.Lock(), error, 0

    def _fail(self, code):
        e = self.error(code)
        e.response = {'Error': {'Code': code}}
        return e

    def get_object(self, Bucket, Key):
        import io
        import threading
        with self.lock:
            if Key not in self.objects:
                raise self._fail('NoSuchKey')
            body, tag = self.objects[Key]
        threading.Event().wait(0.002)   # let another thread in between the read and the write
        return {'Body': io.BytesIO(body), 'ETag': tag}

    def put_object(self, Bucket, Key, Body, ContentType=None, IfMatch=None, IfNoneMatch=None):
        with self.lock:
            have = self.objects.get(Key)
            if (IfNoneMatch == '*' and have) or (IfMatch and (not have or have[1] != IfMatch)):
                self.refused += 1
                raise self._fail('PreconditionFailed')
            self.version += 1
            self.objects[Key] = (Body, f'"{self.version}"')


def test_changes_made_at_the_same_moment_are_all_kept(panel, monkeypatch):
    """Forty appends from eight threads to one stored list: every one is there afterward."""
    import threading
    s3 = _FakeS3(panel.ClientError)
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: s3)
    monkeypatch.setattr(panel.time, 'sleep', lambda s: None)

    def work(k):
        for i in range(5):
            panel.change_state('moves', lambda d: {'list': d.get('list', []) + [f'{k}-{i}']}, {}, tries=200)
    threads = [threading.Thread(target=work, args=(k,)) for k in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    kept = panel.load_state('moves')['list']
    assert sorted(kept) == sorted(f'{k}-{i}' for k in range(8) for i in range(5))
    assert s3.refused > 0                # the test did make writes collide

    # A change that decides to write nothing writes nothing, and a refusal inside it comes out.
    before = s3.version
    assert panel.change_state('moves', lambda d: None, {})['list'] == kept
    with pytest.raises(panel.Refused):
        panel.change_state('moves', lambda d: (_ for _ in ()).throw(panel.Refused('no')), {})
    assert s3.version == before


def test_the_firewall_is_found_from_the_service_stack(panel, monkeypatch):
    """Its name comes from the WebAclArn setting; a service without one has no firewall to show."""
    arn = 'arn:aws:wafv2:us-east-1:024489621410:global/webacl/aiab-waf/06cd6333-737e-4f93-b64c-3129b1789224'
    monkeypatch.setattr(panel, 'stack_parameters', lambda: {'WebAclArn': arn})
    assert panel.firewall_name() == 'aiab-waf'
    for none in ({}, {'WebAclArn': ''}, {'WebAclArn': 'not-an-arn'}):
        monkeypatch.setattr(panel, 'stack_parameters', lambda none=none: none)
        assert panel.firewall_name() == ''
        assert panel.firewall(24, 300, panel.now()) is None

    # One that cannot be read says so, and does not stop the rest of the view.
    monkeypatch.setattr(panel, 'stack_parameters', lambda: {'WebAclArn': arn})
    monkeypatch.setattr(panel, 'cached', lambda *a: (_ for _ in ()).throw(RuntimeError('no access')))
    got = panel.firewall(24, 300, panel.now())
    assert got['name'] == 'aiab-waf' and 'no access' in got['error'] and 'series' not in got


def test_what_the_rule_sets_matched(panel):
    """One row for each rule that matched, refused and counted side by side, the busiest first."""
    results = [{'Id': 'refused', 'Label': 'AWSManagedRulesAmazonIpReputationList AWSManagedReconnaissanceList BlockedRequests', 'Values': [10.0, 2.0]},
               {'Id': 'refused', 'Label': 'AWSManagedRulesCommonRuleSet NoUserAgent_HEADER BlockedRequests', 'Values': [3.0]},
               {'Id': 'counted', 'Label': 'AWSManagedRulesCommonRuleSet NoUserAgent_HEADER CountedRequests', 'Values': [40.0]},
               {'Id': 'counted', 'Label': 'AWSManagedRulesCommonRuleSet SizeRestrictions_BODY CountedRequests', 'Values': []},
               {'Id': 'counted', 'Label': '', 'Values': [5.0]}, {'Id': 'other', 'Label': 'a b c', 'Values': [5.0]}]
    assert panel.rule_totals(results) == [
        {'set': 'CommonRuleSet', 'rule': 'NoUserAgent_HEADER', 'refused': 3, 'counted': 40},
        {'set': 'AmazonIpReputationList', 'rule': 'AWSManagedReconnaissanceList', 'refused': 12, 'counted': 0}]
    assert panel.rule_totals([]) == []


def test_the_rule_sets_can_be_set_to_count(panel):
    now = {'service': {}, 'firewall': {'RateLimit': '1000', 'Mode': 'block', 'ManagedRules': 'block'}}
    assert panel.limit_changes({'ManagedRules': 'count'}, now) == {'firewall': {'ManagedRules': ('block', 'count')}}
    with pytest.raises(panel.Refused):
        panel.limit_changes({'ManagedRules': 'off'}, now)


NOW = {'service': {'ClientLimit': '6', 'AsyncLimit': '8', 'AsyncClientLimit': '3', 'QueryMemory': '1GB',
                   'QueryTimeout': '300', 'MaxRecLimit': '2000000', 'DesiredCount': '1', 'PanelSecret': 'x'},
       'firewall': {'RateLimit': '1000', 'OverallLimit': '5000', 'Mode': 'block'}}


def test_a_change_of_limits_goes_to_the_stack_that_holds_it(panel):
    got = panel.limit_changes({'ClientLimit': 8, 'QueryMemory': '1.5gb', 'RateLimit': '2,000', 'Mode': 'count',
                               'AsyncLimit': '8', 'MaxRecLimit': 2000000}, NOW)
    assert got == {'service': {'ClientLimit': ('6', '8'), 'QueryMemory': ('1GB', '1.5GB')},
                   'firewall': {'RateLimit': ('1000', '2000'), 'Mode': ('block', 'count')}}
    assert panel.limit_changes({'ClientLimit': '6', 'Mode': 'block'}, NOW) == {}      # as they are: no change


@pytest.mark.parametrize('asked', [
    {}, None, {'DesiredCount': 3}, {'PanelSecret': 'mine'}, {'TapImage': 'evil'},      # not limits
    {'ClientLimit': -1}, {'ClientLimit': '6; rm'}, {'ClientLimit': 1000}, {'ClientLimit': 2.5},
    {'QueryMemory': '8GB'}, {'QueryMemory': '100MB'}, {'QueryMemory': 'lots'}, {'QueryMemory': '1GB --x'},
    {'QueryTimeout': 5}, {'MaxRecLimit': 10}, {'RateLimit': 5}, {'Mode': 'off'},
    {'AsyncClientLimit': 9},                                # more for one client than for all (8)
    {'AsyncLimit': 2},                                      # fewer in all than one client may have (3)
])
def test_limits_that_are_refused(panel, asked):
    with pytest.raises(panel.Refused):
        panel.limit_changes(asked, NOW)


def test_limits_without_a_firewall(panel):
    with pytest.raises(panel.Refused):
        panel.limit_changes({'RateLimit': 500}, {'service': NOW['service']})
    assert panel.limit_changes({'AsyncLimit': 0, 'AsyncClientLimit': 50}, NOW)       # 0 is no limit in all


def test_the_download_caps_are_limits(panel):
    now = {'service': dict(NOW['service'], DownloadLimit='20GB', FireflyDownloadLimit='50GB'), 'firewall': NOW['firewall']}
    assert panel.limit_changes({'DownloadLimit': '30 gb', 'FireflyDownloadLimit': '50GB'}, now) == \
        {'service': {'DownloadLimit': ('20GB', '30GB')}}
    assert panel.limit_changes({'DownloadLimit': 0, 'FireflyDownloadLimit': '1.5tb'}, now) == \
        {'service': {'DownloadLimit': ('20GB', '0'), 'FireflyDownloadLimit': ('50GB', '1.5TB')}}
    for bad in ('20', 'lots', '20GB; x', '-1GB', '0.0001MB', '20PB'):
        with pytest.raises(panel.Refused):
            panel.limit_changes({'DownloadLimit': bad}, now)


def test_the_request_log_is_read_once_an_hour(panel, monkeypatch):
    """An hour that is over is read from CloudWatch once, kept, and not read again."""
    import json
    import time
    at = time.time()
    this_hour = int(at // 3600)
    lines = [(h * 3600 + 30, {'t': h * 3600 + 30, 'path': '/sync', 'n': h}) for h in range(this_hour - 30, this_hour + 1)
             if h * 3600 + 30 < at]
    asked, kept = [], {}

    class Logs:
        def get_paginator(self, name):
            return self

        def paginate(self, **kw):
            asked.append((kw['startTime'] // 3600000, (kw['endTime'] + 1) // 3600000))
            got = [{'timestamp': int(t * 1000), 'message': 'x TAPQ ' + json.dumps(r)}
                   for t, r in lines if kw['startTime'] <= t * 1000 <= kw['endTime']]
            return [{'events': got[:3]}, {'events': got[3:]}]

    monkeypatch.setattr(panel, 'aws', lambda *a, **k: Logs())
    monkeypatch.setattr(panel, 'load_state', lambda name, default=None: kept.get(name, default))
    monkeypatch.setattr(panel, 'save_state', lambda name, value: kept.__setitem__(name, json.loads(json.dumps(value))))
    monkeypatch.setattr(panel, '_hours', {})
    monkeypatch.setattr(panel, '_live', {})

    first = panel.query_records(24)
    assert [r['n'] for r in first] == sorted(r['n'] for r in first)             # oldest first
    assert {r['n'] for r in first} == {r['n'] for t, r in lines if t >= at - 24 * 3600}
    assert len(asked) > 1 and len(kept) >= 22                                   # the closed hours are kept
    assert f'tapq/{this_hour}' not in kept                                      # the hour in progress is not

    asked.clear()
    assert panel.query_records(24) == first
    assert len(asked) == 1 and asked[0][0] >= this_hour - 1                     # only the open end is read again
    lines.append((at - 1, {'t': at - 1, 'path': '/sync', 'n': this_hour + 1}))  # a request made since
    assert panel.query_records(24) == first + [lines[-1][1]]
    first = first + [lines[-1][1]]

    asked.clear()
    monkeypatch.setattr(panel, '_hours', {})                                    # a new copy of the function
    monkeypatch.setattr(panel, '_live', {})
    assert panel.query_records(24) == first
    assert len(asked) == 1                                                      # the kept hours came from the bucket
    assert len(panel.query_records(3)) < len(first)


def test_a_door_log_file_is_dated_by_its_name(panel):
    """CloudFront's files arrive in no order, so they are told apart by the hour in their names, not by name order."""
    from datetime import datetime, timezone
    now = datetime(2026, 11, 22, 3, 0, tzinfo=timezone.utc).timestamp()
    assert panel.door_log_age('service/E2LMXJ9HJKEQ7L.2026-11-22-01.c40486de.gz', now) == 2 * 3600
    assert panel.door_log_age('service/E2LMXJ9HJKEQ7L.2026-11-19-03.ffd77748.gz', now) == 3 * 86400
    assert panel.door_log_age('service/something-else', now) == float('inf')


def test_a_new_name_needs_no_quotes(panel):
    """A rename from the panel is held to the converter's rule: a letter first, and not a word ADQL reserves."""
    pytest.importorskip('duckdb')
    sys.path.insert(0, str(FUNCTIONS.parent.parent.parent / 'tools'))
    try:
        import make_parquet_catalog
    finally:
        sys.path.pop(0)
    assert panel.ADQL_RESERVED == make_parquet_catalog.ADQL_RESERVED
    for bad in ('_planets', '__row', 'size', 'date'):
        with pytest.raises(panel.Refused):
            panel.rewrite_settings({'rename': [{'from': 'a', 'to': bad}]})
    assert panel.rewrite_settings({'rename': [{'from': '_planets', 'to': 'n_planets'}, {'from': 'size', 'to': 'size_'}]}) \
        == {'RENAME': '_planets=n_planets,size=size_'}


# ---- the notice to users, blocking an address, and what the firewall refused ----

def test_the_paused_page_fits_with_any_notice(panel):
    assert panel.paused_page() == panel.PAUSED_PAGE
    for message in ('Back at 3 pm.', 'x' * 300, '<b>&</b>' * 37, 'é' * 300, '&' * 300):
        page = panel.paused_page(message)
        assert len(page.encode()) <= panel.PAUSED_MOST
        assert 'This archive is paused' in page and '<b>' not in page
        assert not page.rstrip('</p>').endswith('&am')
    assert 'Back at 3 pm.' in panel.paused_page('Back at 3 pm.')
    assert '&lt;script&gt;' in panel.paused_page('<script>')


def test_a_notice_is_short_plain_text(panel):
    assert panel.banner_settings({'message': '  Down   on\nThursday. ', 'level': 'warn'}) == {'message': 'Down on Thursday.', 'level': 'warn'}
    assert panel.banner_settings({}) == {'message': '', 'level': 'info'}
    for body in ({'message': 'x' * 301}, {'message': 'a', 'level': 'loud'}, {'message': 'a\x07b'}):
        with pytest.raises(panel.Refused):
            panel.banner_settings(body)


def test_an_address_to_block(panel):
    assert panel._address('192.0.2.7') == '192.0.2.7/32'
    assert panel._address(' 192.0.2.77/24 ') == '192.0.2.0/24'
    for bad in ('', 'example.org', '2001:db8::1', '10.0.0.0/8', '300.1.1.1', '1.2.3.4/33'):
        with pytest.raises(ValueError):
            panel._address(bad)
    assert panel._addresses('192.0.2.9, 192.0.2.7/32,192.0.2.9') == '192.0.2.7/32,192.0.2.9/32'
    assert panel._addresses('') == ''
    assert panel.LIMITS['BlockedAddresses'][0] == 'firewall'
    got = panel.limit_changes({'BlockedAddresses': '192.0.2.7'}, {'firewall': {'BlockedAddresses': ''}, 'service': {}})
    assert got == {'firewall': {'BlockedAddresses': ('', '192.0.2.7/32')}}


def test_a_refusal_by_the_firewall_in_the_door_log(panel):
    row = {'sc-status': '429', 'x-edge-result-type': 'Error', 'time-taken': '0.001'}
    assert panel.by_firewall(row)
    assert panel.by_firewall(dict(row, **{'sc-status': '403'}))
    assert not panel.by_firewall(dict(row, **{'time-taken': '0.212'}))             # the service's own refusal
    assert not panel.by_firewall(dict(row, **{'x-edge-result-type': 'FunctionGeneratedResponse'}))      # the door's
    assert not panel.by_firewall(dict(row, **{'sc-status': '200'}))
    assert not panel.by_firewall(dict(row, **{'time-taken': '-'}))
    hour = str(int(panel.time.time() // 3600) * 3600)
    watch = {'hours': {hour: {'walled': {'192.0.2.7': {'429': 40, '403': 2}, '192.0.2.9': {'403': 5}}},
                       '0': {'walled': {'192.0.2.1': {'429': 999}}}}}
    assert panel.refused_by_firewall(watch) == [
        {'address': '192.0.2.7', 'refused': 42, 'rate': 40, 'last': int(hour)},
        {'address': '192.0.2.9', 'refused': 5, 'rate': 0, 'last': int(hour)}]


def test_the_firewall_rule(panel):
    assert panel.firewall_verdict({'refused': 0, 'overAll': 0}) == (False, 'nothing refused for its rate')
    bad, said = panel.firewall_verdict({'refused': 31, 'overAll': 0, 'who': ['192.0.2.7']})
    assert bad and '31 requests refused' in said and '192.0.2.7' in said
    bad, said = panel.firewall_verdict({'refused': 0, 'overAll': 12})
    assert bad and 'overall mark' in said
    assert 'firewall' in panel.RULES


def test_what_each_client_was_sent(panel):
    t = panel.time.time()
    records = [{'t': t - 60, 'client': '192.0.2.7', 'bytes': 5_000_000_000}, {'t': t - 90, 'client': '192.0.2.7', 'bytes': 3000},
               {'t': t - 100, 'client': '127.0.0.1', 'bytes': 10_000_000_000}, {'t': t - 90000, 'client': '192.0.2.7', 'bytes': 10 ** 12},
               {'t': t - 5, 'client': '192.0.2.9'}]
    got = panel.volume_sent({'DownloadLimit': '20GB', 'FireflyDownloadLimit': '50GB'}, records)
    assert got['cap'] == 20_000_000_000 and got['sharedCap'] == 50_000_000_000
    assert got['clients'] == [
        {'client': 'Firefly (all its users)', 'bytes': 10_000_000_000, 'cap': 50_000_000_000, 'share': 0.2},
        {'client': '192.0.2.7', 'bytes': 5_000_000_000, 'cap': 20_000_000_000, 'share': 0.25}]
    assert panel.volume_sent({'DownloadLimit': '0'}, records)['clients'][1]['share'] is None
    assert panel.size_bytes('1.5TB') == 1_500_000_000_000 and panel.size_bytes('0') == 0 and panel.size_bytes('x') == 0


def test_only_a_token_of_the_panels_own_pool_signs_in(panel, monkeypatch):
    """Cognito's GetUser answers for a token of any pool; the panel must not."""
    import base64
    import json

    def token(**claims):
        body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
        return 'e30.' + body + '.sig'
    monkeypatch.setattr(panel, 'SIGN_IN_POOL', 'us-west-2_Ours')
    monkeypatch.setattr(panel, 'SIGN_IN_CLIENT', 'client1')
    asked = []

    class Cognito:
        def get_user(self, AccessToken):
            asked.append(AccessToken)
            return {'Username': 'u', 'UserAttributes': [{'Name': 'email', 'Value': 'a@example.org'}]}
    monkeypatch.setattr(panel, 'aws', lambda *a, **k: Cognito())
    good = dict(iss='https://cognito-idp.us-west-2.amazonaws.com/us-west-2_Ours', client_id='client1', token_use='access')
    assert panel.signed_in({'x-panel-token': token(**good)}) == 'a@example.org'
    for change in ({'iss': 'https://cognito-idp.us-west-2.amazonaws.com/us-west-2_Theirs'}, {'client_id': 'other'},
                   {'token_use': 'id'}, {'iss': 'https://evil.example/us-west-2_Ours'}):
        panel._known.clear()
        n = len(asked)
        assert panel.signed_in({'x-panel-token': token(**dict(good, **change))}) is None
        assert len(asked) == n, 'a foreign token is refused before Cognito is asked'
    for junk in ('', 'nonsense', 'a.b.c', 'a.' + 'x' * 5000 + '.c'):
        assert panel.signed_in({'x-panel-token': junk}) is None
    monkeypatch.setattr(panel, 'SIGN_IN_POOL', '')
    panel._known.clear()
    assert panel.signed_in({'x-panel-token': token(**good)}) is None, 'no pool named: nobody signs in'


def test_the_limits_of_24_november(panel):
    """The overall volume, a result's size and the firewall's overall mode are limits the panel may change."""
    assert panel.LIMITS['TotalDownloadLimit'][0] == 'service' and panel.LIMITS['OverallMode'][0] == 'firewall'
    assert panel._result_size('4GB') == '4GB' and panel._result_size('0') == '0'
    for bad in ('5MB', '1TB', '200GB', 'lots'):
        try:
            panel._result_size(bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_process_memory_and_the_work_area_alarm_are_limits(panel):
    assert panel._process_memory('2GB') == '2GB' and panel._process_memory('0') == '0' and panel._process_memory('1.5gb') == '1.5GB'
    for bad in ('100MB', '9GB', '2', 'much'):
        with pytest.raises(ValueError):
            panel._process_memory(bad)
    check = panel.LIMITS['WorkAreaAlarmGB'][1]
    assert check('50') == '50'
    with pytest.raises(ValueError):
        check('0')
    # The alarm's threshold changes no task definition.
    assert 'WorkAreaAlarmGB' in panel.NO_RESTART and 'ProcessMemory' not in panel.NO_RESTART


def test_the_checks_on_image_files_are_kept_and_shown_first(panel):
    """An image collection's ingest checks its FITS files;  the panel keeps those checks with the report and
    lists them before the checks on the table."""
    report = {'ok': True, 'ended': 1000.0, 'files': [{'name': 'p.parquet'}],
              'searchTest': {'sorted': True, 'indexWrong': 0, 'indexChecked': 6, 'cones': 6, 'rowsFound': 17},
              'checks': [{'key': 'img_fits', 'name': 'Each file is FITS', 'status': 'pass', 'detail': 'x'},
                         {'key': 'img_whole', 'name': 'Each file is whole', 'status': 'warn', 'detail': '1 failed.'},
                         {'key': 'sorted', 'name': 'Rows are in index order', 'status': 'pass', 'detail': 'y'}]}
    kept = panel.slim(report)
    assert 'checks' not in kept and [c['key'] for c in kept['imageChecks']] == ['img_fits', 'img_whole']
    for source in (report, kept):
        got = panel.file_checks(source, source)
        assert [c['key'] for c in got[:3]] == ['img_fits', 'img_whole', 'sorted']
        assert got[1]['status'] == 'warn' and got[0]['by'] == 'at ingest' and got[0]['at'] == 1000.0
    assert panel.image_checks({'checks': [{'key': 'sorted'}]}) == [] and 'imageChecks' not in panel.slim({'ok': True})


def test_an_image_ingest_is_held_to_its_fields(panel, monkeypatch):
    started = {}
    monkeypatch.setattr(panel, 'run_ingest', lambda folder, env, who, what: started.update(env, folder=folder) or {'folder': folder})
    monkeypatch.setattr(panel, 'keys_under', lambda prefix, bucket=None: [{'Key': prefix + 'a.fits'}])
    monkeypatch.setattr(panel, 'staged_report', lambda folder: None)
    ok = {'kind': 'images', 'name': 'my_images', 'key': 'upload/incoming/my_images/', 'collection': 'HOPS', 'calibLevel': 3,
          'skipBad': True, 'mappingKey': 'upload/x/mapping.json'}
    panel.start_ingest(dict(ok), 'someone')
    assert started['MODE'] == 'images' and started['COLLECTION'] == 'HOPS' and started['CALIB_LEVEL'] == '3'
    assert started['SKIP_BAD'] == '1' and started['MAPPING_KEY'] == 'upload/x/mapping.json' and started['folder'] == 'my_images'
    for bad in ({'collection': 'two words'}, {'calibLevel': 7}, {'mappingKey': 'elsewhere/m.json'}, {'key': 'upload/../state/x/'}):
        with pytest.raises(panel.Refused):
            panel.start_ingest(dict(ok, **bad), 'someone')


# ---- image collections after publishing:  a file fetched and compared, and a discarded ingest's files ----

@pytest.fixture
def file_server(panel, monkeypatch):
    """A stand-in for the service's /data/ route and for the bucket it redirects to;  it notes what each was sent."""
    # (The panel asks public addresses only;  this stand-in, on this machine, is let pass for one.)
    monkeypatch.setattr(panel, '_public_addresses', lambda host, port: ['127.0.0.1'])
    import hashlib
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    content = bytes(range(256)) * 40                    # 10,240 bytes
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            seen.append((self.path, dict(self.headers)))
            if self.path.startswith('/data/'):
                if self.path.endswith('missing.fits'):
                    return self.send_error(404)
                self.send_response(302)
                self.send_header('Location', f'http://127.0.0.1:{self.server.server_port}/bucket' + self.path[5:] + '?signed=1')
                self.send_header('Content-Length', '0')
                return self.end_headers()
            a, b = (int(x) for x in self.headers['Range'][6:].split('-'))
            body = (content if 'other' not in self.path else content[::-1])[a:b + 1]
            self.send_response(206)
            self.send_header('Content-Range', f'bytes {a}-{a + len(body) - 1}/{len(content)}')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{server.server_port}'

    def expect(name='t/20261211T000000Z/a.fits', n=len(content)):
        return {'url': f'{base}/data/{name}', 'file': name.rsplit('/', 1)[-1], 'size': len(content), 'bytes': n,
                'sha256': hashlib.sha256(content[:n]).hexdigest(), 'head': hashlib.sha256(content[:2880]).hexdigest()}
    try:
        yield types.SimpleNamespace(base=base, seen=seen, expect=expect, content=content)
    finally:
        server.shutdown()


def test_a_file_is_fetched_by_its_address_and_compared(panel, monkeypatch, file_server):
    monkeypatch.setattr(panel, 'SERVICE_URL', file_server.base)
    monkeypatch.setattr(panel, 'SECRET', 'the-secret')
    want = file_server.expect()
    got = panel.file_seen(want)
    assert got == {'size': 10240, 'read': 10240, 'same': True, 'ok': True}
    # The service is shown the panel's secret;  the bucket it redirects to is not, and is asked for the same range.
    (first, to_service), (second, to_bucket) = file_server.seen
    assert first.startswith('/data/') and to_service['X-Panel-Secret'] == 'the-secret'
    assert second.startswith('/bucket/') and 'X-Panel-Secret' not in to_bucket and to_bucket['Range'] == to_service['Range'] == 'bytes=0-10239'
    assert 'are the bytes the ingest read' in panel.file_said(want, got)

    # The canary reads one block.
    del file_server.seen[:]
    assert panel.file_seen(want, whole=False)['ok'] and file_server.seen[1][1]['Range'] == 'bytes=0-2879'

    # Another file at the address, a file of another size, a file that is gone.
    other = panel.file_seen(file_server.expect('t/20261211T000000Z/other.fits'))
    assert other['ok'] is False and other['same'] is False and 'differ' in panel.file_said(want, other)
    assert panel.file_seen(dict(want, size=99))['ok'] is False
    gone = panel.file_seen(file_server.expect('t/20261211T000000Z/missing.fits'))
    assert gone['ok'] is False and '404' in gone['problem'] and 'could not be fetched' in panel.file_said(want, gone)

    # An address that is not the service's is never shown the secret;  one that is no web address is not asked.
    del file_server.seen[:]
    monkeypatch.setattr(panel, 'SERVICE_URL', 'https://service.example')
    assert panel.file_seen(want)['ok'] and all('X-Panel-Secret' not in h for _, h in file_server.seen)
    assert panel.file_seen(dict(want, url='file:///etc/passwd'))['ok'] is False


def test_a_publish_is_verified_with_the_file_and_the_canary_goes_on_asking(panel, monkeypatch, file_server):
    states, noted, said = {}, {}, []
    want = file_server.expect()
    states['verify'] = {'list': [{'folder': 'my_images', 'since': panel.time.time(), 'status': 'WAITING',
                                  'expect': {'rows': 6, 'cone': None, 'file': want}}]}
    monkeypatch.setattr(panel, 'load_state', lambda name, default=None: states.get(name, default))
    monkeypatch.setattr(panel, 'change_state', lambda name, change, default=None: states.__setitem__(name, change(states.get(name, default))))
    monkeypatch.setattr(panel, 'table_of', lambda folder: folder)
    monkeypatch.setattr(panel, 'tap', lambda q, timeout=50: ([{'n': '6'}], 0.1))
    monkeypatch.setattr(panel, 'record', lambda who, action, detail: said.append(detail))
    monkeypatch.setattr(panel, 'canary_table', lambda table, **change: noted.update(change))
    assert panel.verify_published() == {'my_images': 'VERIFIED'}
    assert states['verify']['list'][0]['seen']['file']['ok'] and 'fetched by the address' in said[0]['file']
    assert noted['fileCheck'] == {'name': 'file, my_images', 'expected': 10240,
                                  'file': {k: want[k] for k in ('url', 'file', 'size', 'bytes', 'head')}}

    # The canary's question, asked:  right, and then with the file changed under it.
    monkeypatch.setattr(panel, 'ecs_service', lambda: {'desiredCount': 1, 'runningCount': 1})
    monkeypatch.setattr(panel, 'is_paused', lambda: False)
    monkeypatch.setattr(panel, 'just_given_back', lambda: False)
    monkeypatch.setattr(panel, 'SECRET', 'the-secret')
    monkeypatch.setattr(panel, 'save_state', lambda name, value: states.__setitem__(name, value))
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: types.SimpleNamespace(put_metric_data=lambda **k: None))
    monkeypatch.setattr(panel, 'canary_checks', lambda: [noted['fileCheck']])
    ran = panel.run_canary()
    assert ran['ok'] and ran['checks'][0]['got'] == 10240 and ran['checks'][0]['expected'] == 10240
    monkeypatch.setattr(panel, 'canary_checks', lambda: [dict(noted['fileCheck'], file=dict(noted['fileCheck']['file'], head='0' * 64))])
    ran = panel.run_canary()
    assert ran['ok'] is False and 'first block' in ran['checks'][0]['error']

    # A file that does not match keeps the publish waiting, and fails it in the end.
    states['verify'] = {'list': [{'folder': 'my_images', 'since': panel.time.time() - panel.VERIFY_WAIT - 5, 'status': 'WAITING',
                                  'expect': {'rows': 6, 'cone': None, 'file': dict(want, size=7)}}]}
    monkeypatch.setattr(panel, 'announce', lambda subject, text: said.append(text))
    assert panel.verify_published() == {'my_images': 'FAILED'} and 'is not the file the ingest read' in said[-1]


def test_the_canary_asks_about_files_after_its_queries(panel, monkeypatch):
    held = {'my_images': {'on': True, 'check': {'name': 'cone, my_images', 'expected': 1, 'query': 'q'},
                          'fileCheck': {'name': 'file, my_images', 'expected': 5, 'file': {}}},
            'hidden_images': {'on': False, 'check': None, 'fileCheck': {'name': 'file, hidden_images', 'expected': 5, 'file': {}}}}
    monkeypatch.setattr(panel, 'load_state', lambda name, default=None: held)
    monkeypatch.setattr(panel, 'labels', lambda full=False: {})        # (labels that cannot be read are a check of their own)
    names = [c['name'] for c in panel.canary_checks()]
    assert names[-3:] == ['cone, my_images', 'file, my_images', 'images, my_images'] and 'file, hidden_images' not in names
    assert 'images, hidden_images' not in names


def test_the_canary_tries_the_image_endpoints_on_one_image(panel, monkeypatch):
    asked = []
    answers = {'/datalink/links': (200, b'<TD>#this</TD> ... <TD>#cutout</TD>'), '/soda/sync': (200, b'SIMPLE  =                    T'),
               '/preview/image': (200, b'\x89PNG\r\n'), '/sia/query': (200, b'<TR><TD>ivo://c/a#0</TD></TR>')}

    def tap(query, timeout=50):
        asked.append(query)
        return [{'obs_publisher_did': 'ivo://c/a#0', 's_ra': '150.5', 's_dec': '-20.25', 's_fov': '0.3'}], 0.1

    def get(path, params, n=65536, timeout=40):
        asked.append((path, params))
        return answers[path]
    monkeypatch.setattr(panel, 'tap', tap)
    monkeypatch.setattr(panel, 'service_get', get)
    assert panel.image_canary('my_images') == {'ok': True, 'got': 4, 'expected': 4}
    assert 'FROM my_images' in asked[0] and 'ORDER BY access_estsize' in asked[0]               # the smallest file
    assert "NOT LIKE '%.gz'" in asked[0]                         # ... that can be read in part
    assert asked[2] == ('/soda/sync', {'ID': 'ivo://c/a#0', 'CIRCLE': '150.5 -20.25 0.002'})
    assert asked[3][1]['SIZE'] == '64' and asked[4][1]['POS'] == 'CIRCLE 150.5 -20.25 0.002'
    # One that does not answer, and one that answers something else, are both named.
    answers['/soda/sync'] = (502, b'the archive did not answer')
    answers['/preview/image'] = (200, b'<html>not a picture')
    seen = panel.image_canary('my_images')
    assert not seen['ok'] and seen['got'] == 2 and 'cutout:  status 502' in seen['error'] and 'preview:  status 200, and not' in seen['error']
    with pytest.raises(panel.ServiceError):
        panel.image_canary('my_images; drop')
    # In a run of the canary it is one check, and its failure fails the run.
    monkeypatch.setattr(panel, 'canary_checks', lambda: [{'name': 'images, my_images', 'images': 'my_images'}])
    monkeypatch.setattr(panel, 'ecs_service', lambda: {'desiredCount': 1, 'runningCount': 1})
    monkeypatch.setattr(panel, 'is_paused', lambda: False)
    monkeypatch.setattr(panel, 'just_given_back', lambda: False)
    monkeypatch.setattr(panel, 'SECRET', 'x')
    monkeypatch.setattr(panel, 'load_state', lambda name, default=None: default)
    monkeypatch.setattr(panel, 'save_state', lambda name, value: None)
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: types.SimpleNamespace(put_metric_data=lambda **k: None))
    ran = panel.run_canary()
    assert ran['ok'] is False and ran['checks'][0]['name'] == 'images, my_images' and ran['checks'][0]['got'] == 2


def test_a_discarded_ingests_image_files_are_deleted_and_no_others(panel, monkeypatch):
    mine = 'images/my_images/20261211T015605Z/'
    bucket = {mine + 'a.fits': 10, mine + 'sub/b.fits': 20, 'images/my_images/20261101T000000Z/a.fits': 30}
    deleted, states = [], {}
    monkeypatch.setattr(panel, 'keys_under', lambda prefix, bucket_=None: [{'Key': k, 'Size': v} for k, v in bucket.items() if k.startswith(prefix)])
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: types.SimpleNamespace(delete_object=lambda Bucket, Key: deleted.append(Key)))
    monkeypatch.setattr(panel, 'versions', lambda: {'my_images': [{'version': '20261201T000000Z'}]})
    monkeypatch.setattr(panel, 'load_state', lambda name, default=None: states.get(name, default))
    monkeypatch.setattr(panel, 'state_or_none', lambda name: states.get(name))
    report = {'ok': True, 'images': {'folder': mine}}

    # Not a folder of one ingest of this table:  nothing is touched.
    for where in ('images/my_images/', 'images/', 'catalogs/my_images/20261211T015605Z/', 'images/other/20261211T015605Z/',
                  'images/my_images/20261211T015605Z/../', '', None):
        assert panel.drop_image_files('my_images', {'images': {'folder': where}}) is None
    assert panel.drop_image_files('my_images', {'ok': True}) is None and panel.drop_image_files('my_images', None) is None
    # The served table, or a kept version of it, was made with these files:  they stay.
    for name in ('checks/my_images', 'checks/my_images@20261201T000000Z'):
        states[name] = {'ingest': {'images': {'folder': mine}}}
        assert panel.drop_image_files('my_images', report) is None
        del states[name]
    assert deleted == []
    states['checks/my_images'] = {'ingest': {'images': {'folder': 'images/my_images/20261101T000000Z/'}}}
    assert panel.drop_image_files('my_images', report) == {'folder': mine, 'files': 2, 'bytes': 30}
    assert sorted(deleted) == [mine + 'a.fits', mine + 'sub/b.fits']


def test_discarding_and_ingesting_again_both_clear_the_copied_files(panel, monkeypatch):
    dropped, states, emptied = [], {'moves': {'list': []}}, []
    monkeypatch.setattr(panel, 'staged_report', lambda folder: {'ok': False, 'images': {'folder': f'images/{folder}/20261211T015605Z/'}})
    monkeypatch.setattr(panel, 'drop_image_files', lambda folder, report: dropped.append((folder, report['images']['folder'])) or {'files': 6})
    monkeypatch.setattr(panel, 'empty_folder', lambda prefix, keep=(): emptied.append(prefix))
    monkeypatch.setattr(panel, 'change_state', lambda name, change, default=None: states.__setitem__(name, change(states.get(name, default))))
    monkeypatch.setattr(panel, 'record', lambda who, action, detail: states.setdefault('record', []).append((action, detail)))
    assert panel.do_move({'id': '1', 'action': 'discard', 'folder': 'my_images', 'who': 'someone'}) == {'status': 'DONE'}
    assert emptied == ['staging/my_images/'] and dropped == [('my_images', 'images/my_images/20261211T015605Z/')]
    assert states['record'][0] == ('discard', {'table': 'my_images', 'imageFiles': {'files': 6}})

    monkeypatch.setattr(panel, 'run_ingest', lambda folder, env, who, what: {'folder': folder})
    monkeypatch.setattr(panel, 'keys_under', lambda prefix, bucket=None: [{'Key': prefix + 'a.fits'}])
    panel.start_ingest({'kind': 'images', 'name': 'my_images', 'key': 'upload/incoming/my_images/'}, 'someone')
    assert len(dropped) == 2 and states['record'][1][1]['why'] == 'replaced by a new ingest'


def test_a_rewrite_of_an_image_table_keeps_what_was_said_of_its_files(panel, monkeypatch):
    was = {'ingest': {'checkFile': {'url': 'u', 'size': 1, 'bytes': 1, 'sha256': 'x'}, 'images': {'folder': 'images/t/20261211T015605Z/'}}}
    monkeypatch.setattr(panel, 'load_state', lambda name, default=None: was if name == 'checks/t' else default)
    assert panel.check_file_of(panel.with_images('t', {'mode': 'describe'})) == was['ingest']['checkFile']
    assert panel.with_images('t', {'mode': 'describe'})['images'] == was['ingest']['images']
    assert 'checkFile' not in panel.with_images('t', {'mode': 'convert'})        # a new table is not that collection
    assert panel.check_file_of({'checkFile': {'url': 'u'}}) is None


def test_image_requests_are_counted_by_kind_and_their_failures_listed(panel):
    recs = [{'t': 1, 'ms': 900, 'client': 'a', 'path': '/soda/sync', 'q': 'ID=x&CIRCLE=1 2 3', 'bytes': 1000, 'read': 5000},
            {'t': 2, 'ms': 100, 'client': 'a', 'path': '/soda/sync', 'q': 'ID=y', 'bytes': 0, 'err': 'No image has that ID.'},
            {'t': 3, 'ms': 20, 'client': 'b', 'path': '/preview/image', 'q': 'ID=x', 'bytes': 300},
            {'t': 4, 'ms': 5, 'client': 'b', 'path': '/data/t/20261211T000000Z/f.fits', 'bytes': 7},
            {'t': 5, 'ms': 50, 'client': 'b', 'path': '/sync', 'q': 'select 1', 'phase': 'COMPLETED'}]
    got = panel.image_requests(recs)
    kinds = {k['what']: k for k in got['kinds']}
    assert [k['what'] for k in got['kinds']] == ['Files', 'Cutouts', 'Previews', 'Links']
    assert (kinds['Cutouts']['n'], kinds['Cutouts']['failed'], kinds['Cutouts']['bytes'], kinds['Cutouts']['read']) == (2, 1, 1000, 5000)
    assert kinds['Cutouts']['medianMs'] == 900 and kinds['Links']['medianMs'] is None
    assert kinds['Files']['n'] == 1 and kinds['Previews']['bytes'] == 300
    assert [f['err'] for f in got['failed']] == ['No image has that ID.']


def test_the_image_limits_are_sizes_within_bounds(panel):
    assert panel.limit_changes({'CutoutSize': '512mb', 'PreviewSize': '4GB'}, {'service': {'CutoutSize': '256MB', 'PreviewSize': '2GB'}}) \
        == {'service': {'CutoutSize': ('256MB', '512MB'), 'PreviewSize': ('2GB', '4GB')}}
    for bad in ('0', '100GB', '1TB', 'lots', '0.5MB'):
        with pytest.raises(panel.Refused):
            panel.limit_changes({'CutoutSize': bad}, {'service': {'CutoutSize': '256MB'}})


def test_a_collection_of_compressed_files_is_asked_only_what_it_can_answer(panel, monkeypatch):
    asked = []

    def tap(query, timeout=50):
        asked.append(query)
        return ([] if "NOT LIKE '%.gz'" in query else [{'obs_publisher_did': 'ivo://c/z#0', 's_ra': '1', 's_dec': '2', 's_fov': '0.3'}]), 0.1

    def get(path, params, n=65536, timeout=40):
        asked.append(path)
        return {'/datalink/links': (200, b'<TD>#this</TD>'), '/sia/query': (200, b'<TR><TD>ivo://c/z#0</TD></TR>')}[path]
    monkeypatch.setattr(panel, 'tap', tap)
    monkeypatch.setattr(panel, 'service_get', get)
    assert panel.image_canary('zipped') == {'ok': True, 'got': 2, 'expected': 2}
    assert asked[2:] == ['/datalink/links', '/sia/query']
