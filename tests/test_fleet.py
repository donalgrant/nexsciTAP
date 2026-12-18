"""The fleet view (deploy/fleet/functions/fleet.py):  what it reads, how it sums it, who may see it, and
that its role can change nothing."""
import base64
import json
import os
import sys
from datetime import datetime, timezone

import pytest
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'deploy', 'fleet', 'functions'))
import fleet  # noqa: E402

POOL, CLIENT = 'us-west-2_Fleet123', 'fleetclient'


def tok(claims):
    part = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
    return f'x.{part}.y'


def test_only_a_token_of_the_fleets_own_pool_and_client_counts():
    good = {'iss': f'https://cognito-idp.us-west-2.amazonaws.com/{POOL}', 'client_id': CLIENT, 'token_use': 'access'}
    assert fleet.ours(good, POOL, CLIENT)
    assert not fleet.ours(dict(good, iss='https://cognito-idp.us-west-2.amazonaws.com/us-west-2_Other'), POOL, CLIENT)
    assert not fleet.ours(dict(good, client_id='panel'), POOL, CLIENT)
    assert not fleet.ours(dict(good, token_use='id'), POOL, CLIENT)
    assert not fleet.ours(good, '', CLIENT)


def test_sums():
    watch = {'rules': {'canary': {'state': 'ok'}, 'errors': {'state': 'alert', 'detail': '9 server errors'}}}
    assert fleet.alerts_of(watch) == [{'rule': 'errors', 'state': 'alert', 'detail': '9 server errors'}]
    assert fleet.alerts_of({}) == []
    c = fleet.canary_of({'last': {'ok': False, 'at': 5, 'checks': [{'name': 'a', 'ok': True}, {'name': 'b', 'ok': False}]}})
    assert c == {'ok': False, 'at': 5, 'checks': 2, 'failed': ['b']}
    assert fleet.canary_of({}) is None
    assert fleet.canary_of({'last': {'ok': None, 'checks': [], 'skipped': 'standby', 'at': 3}})['skipped'] == 'standby'
    assert fleet.tables_of(None) is None
    t = fleet.tables_of({'tables': {'a': {'rows': '10'}, 'b': {'rows': ''}, 'c': {}}, 'at': 7})
    assert t == {'tables': 3, 'rows': 10, 'at': 7}
    assert fleet.running_hours([0, 5, 3, 0, 1]) == 3
    # The pilot's task, 2 vCPU and 16 GB:  about 3.65 dollars a running day.
    assert round(fleet.task_rate(2048, 16384) * 24, 2) == 3.65
    assert fleet.estimate(0, 0.15, days=7) == round(30 * 7 / 30.4, 2)


class Fake:
    """Answers each AWS call from a table, and writes down every call made."""
    def __init__(self, service, calls, answers):
        self.service, self.calls, self.answers = service, calls, answers

    def __getattr__(self, op):
        def call(**kw):
            self.calls.append((self.service, op))
            got = self.answers.get((self.service, op))
            if callable(got):
                return got(**kw)
            if got is None:
                raise fleet.ClientError({'Error': {'Code': 'NoSuchKey', 'Message': op}}, op)
            return got
        return call


@pytest.fixture
def aws(monkeypatch):
    calls, answers = [], {}
    monkeypatch.setattr(fleet, '_clients', {})
    monkeypatch.setattr(fleet, 'aws', lambda service, region=None: Fake(service, calls, answers))
    return calls, answers


def test_one_instance_read_from_its_stacks_panel_and_metrics(aws):
    calls, answers = aws
    outputs = {'aiab-demo-service': {'TapUrl': 'https://d1.cloudfront.net/TAP'},
               'aiab-demo-panel': {'PanelUrl': 'https://d2.cloudfront.net/', 'Bucket': 'aiab-demo-panel-bucket-x'}}
    answers[('cloudformation', 'describe_stacks')] = lambda StackName: {'Stacks': [{'Outputs': [
        {'OutputKey': k, 'OutputValue': v} for k, v in outputs[StackName].items()]}]}
    answers[('cloudformation', 'describe_stack_resource')] = lambda StackName, LogicalResourceId: {
        'StackResourceDetail': {'PhysicalResourceId': f'{LogicalResourceId.lower()}-id'}}
    answers[('ecs', 'describe_services')] = lambda cluster, services: services == ['service-id'] and {'services': [{'runningCount': 0, 'desiredCount': 0, 'taskDefinition': 'td'}]}
    answers[('ecs', 'describe_task_definition')] = {'taskDefinition': {'cpu': '2048', 'memory': '16384'}}
    answers[('ecr', 'batch_get_image')] = {'images': [{'imageId': {'imageDigest': 'sha256:1'}}]}
    answers[('ecr', 'describe_images')] = {'imageDetails': [{'imageTags': ['at-demo', '2bf5a53', 'live']}]}
    state = {'watch': {'rules': {'canary': {'state': 'ok'}}}, 'canary': {'last': {'ok': True, 'at': 1, 'checks': []}},
             'schedule': {'enabled': False}, 'datasets': {'tables': {'g': {'rows': '12119'}}}}
    answers[('s3', 'get_object')] = lambda Bucket, Key: {'Body': type('B', (), {'read': lambda self: json.dumps(
        state[Key.split('/')[-1][:-5]]).encode()})()}
    when = [datetime(2026, 12, 12, tzinfo=timezone.utc), datetime(2026, 12, 13, tzinfo=timezone.utc)]
    answers[('cloudwatch', 'get_metric_data')] = lambda **kw: {'MetricDataResults': [
        {'Timestamps': when, 'Values': [10.0, 5.0]} if kw['MetricDataQueries'][0]['Id'] == 'r' else {'Timestamps': [], 'Values': [2, 2, 2]}]}
    d = {'name': 'demo', 'title': 'Archive in a Box demonstration', 'account': '111', 'region': 'us-west-2',
         'stacks': {'service': 'aiab-demo-service', 'panel': 'aiab-demo-panel'}}
    line = fleet.instance_line(d, '111')
    assert line['state'] == 'standby' and line['release'] == '2bf5a53'
    assert line['service'] == 'https://d1.cloudfront.net/' and line['panel'] == 'https://d2.cloudfront.net/'
    assert line['alerts'] == [] and line['canary']['ok'] and line['schedule'] == {'on': False}
    assert line['data']['rows'] == 12119 and line['requests'] == 15 and line['hours'] == 3
    assert line['cost']['runningHours'] == 3 and line['problems'] == []
    # It only read:  no call that changes anything.
    assert all(op.startswith(('describe', 'get', 'batch_get', 'list')) for _, op in calls)


def test_an_instance_in_another_account_is_named_and_not_read(aws):
    calls, _ = aws
    line = fleet.instance_line({'name': 'far', 'account': '222', 'stacks': {}}, '111')
    assert line['state'] == 'elsewhere' and calls == []


def test_a_missing_service_stack_is_not_made(aws):
    line = fleet.instance_line({'name': 'new', 'account': '111', 'stacks': {'service': 's', 'panel': 'p'}}, '111')
    assert line['state'] == 'not made' and line['problems']


def test_who_may_ask(monkeypatch):
    monkeypatch.setattr(fleet, 'SIGN_IN', True)
    ev = lambda path, method='GET', headers=None: {'rawPath': path, 'headers': headers or {}, 'requestContext': {'http': {'method': method}}}
    assert fleet.handler(ev('/api/config'), None)['statusCode'] == 200
    assert fleet.handler(ev('/api/fleet'), None)['statusCode'] == 401
    forged = tok({'iss': 'https://cognito-idp.us-west-2.amazonaws.com/us-west-2_Mine', 'client_id': 'x', 'token_use': 'access'})
    assert fleet.handler(ev('/api/fleet', headers={'X-Fleet-Token': forged}), None)['statusCode'] == 401
    monkeypatch.setattr(fleet, 'signed_in', lambda h: 'someone@ipac.caltech.edu')
    assert fleet.handler(ev('/api/fleet', 'POST'), None)['statusCode'] == 405


def test_the_views_role_can_change_nothing():
    class L(yaml.SafeLoader):
        pass
    L.add_multi_constructor('!', lambda loader, suffix, node: loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode)
                            else loader.construct_mapping(node) if isinstance(node, yaml.MappingNode) else loader.construct_scalar(node))
    t = yaml.load(open(os.path.join(ROOT, 'deploy', 'fleet', 'stack.yaml')), Loader=L)
    stmts = t['Resources']['ViewRole']['Properties']['Policies'][0]['PolicyDocument']['Statement']
    actions = [a for s in stmts for a in (s['Action'] if isinstance(s['Action'], list) else [s['Action']])]
    allowed_writes = {'logs:CreateLogStream', 'logs:PutLogEvents', 's3:PutObject'}
    for a in actions:
        verb = a.split(':')[1]
        assert verb.startswith(('Describe', 'Get', 'BatchGet', 'List')) or a in allowed_writes, a
    put = [s for s in stmts if 's3:PutObject' in (s['Action'] if isinstance(s['Action'], list) else [s['Action']])]
    assert len(put) == 1 and str(put[0]['Resource']).endswith('/state/cost.json')
