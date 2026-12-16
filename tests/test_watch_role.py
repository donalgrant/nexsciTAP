"""
The watch function has a role of its own (15 December 2026).

It does two small things for the daily review:  it makes the digest of the last day, and it keeps the
review's report.  Until now it ran under the panel function's role, so a flaw in it would have had every
power the panel has.  What a role lacks is found only by trying, so the first test here runs both jobs
against a stand-in for AWS and writes down every call they make;  the second holds the template's role
to exactly those calls.  A call added to either job without its permission fails here, not in the
morning's review.
"""
import importlib
import re
import sys
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parent.parent
PANEL = (ROOT / 'deploy' / 'panel' / 'stack.yaml').read_text()

# What the two jobs may ask of AWS:  the client, the call, and the template's word for it.
NEEDS = {
    ('s3', 'get_object'): 's3:GetObject',
    ('s3', 'put_object'): 's3:PutObject',
    ('logs', 'filter_log_events'): 'logs:FilterLogEvents',
    ('ecs', 'describe_services'): 'ecs:DescribeServices',
    ('sns', 'publish'): 'sns:Publish',
}


class _Aws:
    """Every call is written down;  a file that is not there is not there, and only the report may be written."""

    def __init__(self, service, calls):
        self.service, self.calls = service, calls

    def get_paginator(self, name):
        outer = self

        class Pages:
            def paginate(self, **kw):
                outer.calls.append((outer.service, name, kw))
                return [{'events': []}]
        return Pages()

    def __getattr__(self, name):
        def call(**kw):
            self.calls.append((self.service, name, kw))
            if (self.service, name) == ('s3', 'get_object'):
                raise ClientError({'Error': {'Code': 'NoSuchKey'}}, 'GetObject')
            if (self.service, name) == ('s3', 'put_object') and kw['Key'] != 'state/reports.json':
                raise ClientError({'Error': {'Code': 'AccessDenied'}}, 'PutObject')
            if (self.service, name) == ('ecs', 'describe_services'):
                return {'services': [{'desiredCount': 1, 'runningCount': 1, 'events': []}]}
            return {}
        return call


@pytest.fixture
def panel(monkeypatch):
    sys.path.insert(0, str(ROOT / 'deploy' / 'panel' / 'functions'))
    for k, v in {'SERVICE_STACK': 'svc', 'STATE_BUCKET': 'b', 'ALERT_TOPIC': 'arn:aws:sns:us-west-2:1:t', 'LOG_BUCKET': 'l',
                 'AWS_DEFAULT_REGION': 'us-west-2'}.items():
        monkeypatch.setenv(k, v)
    for k in ('PANEL_SECRET', 'SERVICE_URL', 'SIGN_IN_POOL'):
        monkeypatch.delenv(k, raising=False)
    sys.modules.pop('panel', None)
    module = importlib.import_module('panel')
    yield module
    sys.modules.pop('panel', None)
    sys.path.remove(str(ROOT / 'deploy' / 'panel' / 'functions'))


def _run(panel, monkeypatch):
    calls = []
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: _Aws(name, calls))
    digest = panel.watch_handler({'digest': {'hours': 24}}, None)
    kept = panel.watch_handler({'report': {'verdict': 'act', 'headline': 'x', 'findings': [{'title': 'y'}]}}, None)
    return digest, kept, calls


def test_both_jobs_run_with_only_the_settings_and_calls_the_role_has(panel, monkeypatch):
    digest, kept, calls = _run(panel, monkeypatch)
    assert digest['hours'] == 24 and digest['service']['tasksRunning'] == 1, digest
    assert kept['verdict'] == 'act', kept
    made = {(s, n) for s, n, _ in calls}
    assert made <= set(NEEDS), f'a call the watch role does not allow: {sorted(made - set(NEEDS))}'
    assert made == set(NEEDS), f'a permission no job uses: {sorted(set(NEEDS) - made)}'
    # Everything read or written is the panel's own state, and the one file that must be written is the report.
    keys = {(n, kw['Key']) for s, n, kw in calls if s == 's3'}
    assert all(k.startswith('state/') for _, k in keys), keys
    assert ('put_object', 'state/reports.json') in keys
    assert all(kw['logGroupName'] == '/ecs/svc' for s, n, kw in calls if s == 'logs')


def _role():
    at = PANEL.index('  WatchFunctionRole:')
    rest = PANEL[at:].split('\n')
    end = next(i for i, line in enumerate(rest[1:], 1) if re.match(r'  \S', line))
    return '\n'.join(rest[:end])


def test_the_watch_function_runs_under_its_own_role_without_the_panels_secret():
    at = PANEL.index('  WatchFunction:\n')
    block = PANEL[at:PANEL.index('  WatchFunctionLogs:')]
    assert 'Role: !GetAtt WatchFunctionRole.Arn' in block
    assert 'PANEL_SECRET' not in block and 'SIGN_IN' not in block and 'INGEST_' not in block and 'BUILD_PROJECT' not in block
    for needed in ('SERVICE_STACK', 'STATE_BUCKET', 'ALERT_TOPIC', 'LOG_BUCKET'):
        assert needed in block


def test_the_role_allows_what_the_two_jobs_do_and_nothing_else():
    role = _role()
    actions = set()
    for line in role.split('\n'):
        if 'Action:' in line and 'sts:AssumeRole' not in line:
            actions |= set(re.findall(r'[a-z0-9-]+:[A-Za-z*]+', line.split('Action:', 1)[1]))
    assert actions == set(NEEDS.values()) | {'s3:ListBucket'}, actions
    assert "Resource: '*'" not in role and 'Resource: "*"' not in role
    # The report is the one file it may write.
    assert re.search(r'Action: s3:PutObject\s*\n\s*Resource: !Sub \$\{Bucket\.Arn\}/state/reports\.json', role)
    assert re.search(r'Action: s3:GetObject\s*\n\s*Resource: !Sub \$\{Bucket\.Arn\}/state/\*', role)
    assert 'log-group:/ecs/${ServiceStack}:*' in role and 'service/${ServiceStack}/*' in role
    assert 'Resource: !Ref AlertTopic' in role
