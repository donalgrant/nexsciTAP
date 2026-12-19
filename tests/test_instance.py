"""tools/instance.py:  an instance's description file, and what it sets of each stack (INSTANCES-DESIGN.md)."""
import copy
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'tools'))
import instance  # noqa: E402


def _pilot():
    return json.load(open(os.path.join(ROOT, 'instances', 'pilot.json')))


def test_every_instance_file_is_as_an_instances_must_be():
    names = [f[:-5] for f in os.listdir(os.path.join(ROOT, 'instances')) if f.endswith('.json')]
    assert 'pilot' in names and 'demo' in names
    for n in names:
        d = instance.load(n)
        assert d['name'] == n


def test_the_pilot_keeps_its_own_stack_names_and_a_new_instance_gets_derived_ones():
    assert instance.stacks_of(instance.load('pilot')) == {
        'people': 'aiab-people', 'firewall': 'aiab-waf', 'service': 'aiab-fargate', 'panel': 'aiab-panel'}
    assert instance.stacks_of(instance.load('demo')) == {
        'people': 'aiab-demo-people', 'firewall': 'aiab-demo-firewall', 'service': 'aiab-demo-service', 'panel': 'aiab-demo-panel'}


@pytest.mark.parametrize('change, said', [
    (lambda d: d.update(name='Pilot'), 'name'),
    (lambda d: d.update(name='a' * 30), 'name'),
    (lambda d: d.update(title='<script>'), 'title'),
    (lambda d: d.update(account='12345'), 'account'),
    (lambda d: d.update(allowedRanges=['134.4.0.0/33', '131.215.0.0/16']), 'allowedRanges'),
    (lambda d: d.update(allowedRanges=['134.4.0.0/16']), 'exactly two'),
    (lambda d: d.update(outsideAccess='yes'), 'outsideAccess'),
    (lambda d: d['domain'].update(service='aiab ipac'), 'domain.service'),
    (lambda d: d['domain']['certificates'].update(service='arn:aws:acm:us-east-1:111111111111:certificate/ab-12'), 'another account'),
    (lambda d: d['network'].update(subnets='subnet-1'), 'network'),
    (lambda d: d.pop('bucket'), 'no bucket'),
])
def test_a_wrong_file_is_refused_with_the_reason(change, said):
    d = _pilot()
    change(d)
    with pytest.raises(instance.Wrong, match=said):
        instance.checked(d)


def test_each_instance_runs_its_own_tag_and_names_its_own_firewall():
    for n in ('pilot', 'demo'):
        s = instance.settings(instance.load(n))
        for image in ('TapImage', 'ProxyImage', 'FireflyImage'):
            assert s['service'][image].endswith(f':at-{n}')
        assert s['panel']['Instance'] == n
        assert s['panel']['FirewallStack'] == instance.stacks_of(instance.load(n))['firewall']
        assert s['panel']['ServiceStack'] == instance.stacks_of(instance.load(n))['service']


def test_a_plan_names_only_what_the_file_sets_and_the_template_takes(monkeypatch):
    d = instance.load('pilot')
    want = instance.settings(d)['service']
    have = dict(want, ClientLimit='6', QueryMemory='1GB', ServiceTitle='Something else')
    # Limits are the stack's own:  never in a plan.  A setting the template no longer takes is left out.
    assert instance.differences(d, 'service', have) == {'ServiceTitle': ('Something else', d['title'])}
    keys = instance.template_keys(os.path.join(ROOT, instance.TEMPLATES['service']))
    monkeypatch.setattr(instance, 'template_keys', lambda path: keys - {'ServiceTitle'})
    assert instance.differences(d, 'service', have) == {}


def test_the_templates_take_every_setting_the_file_sets():
    for n in ('pilot', 'demo'):
        for part, want in instance.settings(instance.load(n)).items():
            keys = instance.template_keys(os.path.join(ROOT, instance.TEMPLATES[part]))
            assert set(want) <= keys, (part, set(want) - keys)


def test_the_panel_may_touch_only_its_own_firewall():
    text = open(os.path.join(ROOT, 'deploy', 'panel', 'stack.yaml')).read()
    assert 'aiab-waf*/' not in text
    assert text.count('${FirewallStack}') >= 5


def test_the_pilot_is_never_deleted_by_the_tool(monkeypatch):
    monkeypatch.setattr(instance, 'same_account', lambda d: None)
    with pytest.raises(instance.Wrong, match='pilot'):
        instance.delete(instance.load('pilot'))


def test_each_instance_has_its_own_canary_seed_or_the_pilots():
    import importlib
    funcs = os.path.join(ROOT, 'deploy', 'panel', 'functions')
    for n in ('pilot', 'demo'):
        own = os.path.join(funcs, f'canary-{n}.json')
        seed = json.load(open(own if os.path.exists(own) else os.path.join(funcs, 'canary.json')))
        assert seed['checks'] and all({'name', 'query', 'expected'} <= set(c) for c in seed['checks'])
    assert 'gaia_bright' in open(os.path.join(funcs, 'canary-demo.json')).read()


def test_a_change_set_keeps_the_stacks_own_tags(monkeypatch):
    """CloudFormation replaces a stack's tags with a change set's:  the tool sends the stack's own."""
    calls = []

    def fake(*args, region=None, check=True):
        calls.append(args)
        if args[:2] == ('cloudformation', 'describe-stacks'):
            return {'Stacks': [{'Tags': [{'Key': 'Project', 'Value': 'archive-in-a-box'},
                                         {'Key': 'aiab:instance', 'Value': 'demo'}],
                                'Parameters': [{'ParameterKey': 'ServiceTitle', 'ParameterValue': 'old'}],
                                'StackStatus': 'UPDATE_COMPLETE'}]}
        if args[:2] == ('cloudformation', 'describe-change-set'):
            return {'Changes': []}
        return {}
    monkeypatch.setattr(instance, 'aws', fake)
    monkeypatch.setattr(instance.subprocess, 'run', lambda *a, **k: None)
    d = instance.load('demo')
    instance.apply(d, 'service', {'ServiceTitle': ('old', 'new')}, yes=True)
    made = next(c for c in calls if c[:2] == ('cloudformation', 'create-change-set'))
    tags = list(made[made.index('--tags') + 1:])
    assert tags == ['Key=Project,Value=archive-in-a-box', 'Key=aiab:instance,Value=demo']
    assert instance.tags_of(d, 'x', 'us-west-2') == tags


def test_update_sends_the_panel_to_its_deploy_script(monkeypatch, capsys):
    """The panel's template must be packaged before a change set:  update prints the deploy command for it."""
    applied = []
    monkeypatch.setattr(instance, 'plan', lambda d, quiet=False: {'service': {'ServiceTitle': ('a', 'b')},
                                                                  'panel': {'ServiceTitle': ('a', 'b')}})
    monkeypatch.setattr(instance, 'apply', lambda d, part, diff, yes: applied.append(part))
    monkeypatch.setattr(instance, 'same_account', lambda d: None)
    assert instance.main(['instance.py', 'update', 'demo']) == 0
    assert applied == ['service']
    out = capsys.readouterr().out
    assert "STACK='aiab-demo-panel'" in out and "SERVICE_TITLE='Palomar Observatory Archive'" in out
    assert 'deploy/panel/deploy.sh 134.4.0.0/16,131.215.0.0/16' in out
