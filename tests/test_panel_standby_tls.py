"""The control panel's standby with HTTPS between CloudFront and the load balancer:  both rules change together."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_panel_rewrite import panel  # noqa: E402,F401  (the fixture that loads the function)


class Elb:
    def __init__(self, arns):
        self.rules = {a: [{'Type': 'forward', 'TargetGroupArn': 'tg'}] for a in arns}

    def describe_rules(self, RuleArns):
        return {'Rules': [{'RuleArn': a, 'Actions': self.rules[a]} for a in RuleArns]}

    def modify_rule(self, RuleArn, Actions):
        self.rules[RuleArn] = Actions


def _with(panel, monkeypatch, resources):
    elb = Elb([v for k, v in resources.items() if k.endswith('ListenerRule')])
    monkeypatch.setattr(panel, 'service_resources', lambda max_age=3600: resources)
    monkeypatch.setattr(panel, 'aws', lambda name: elb)
    return elb


def test_standby_changes_the_https_rule_with_the_plain_one(panel, monkeypatch):
    elb = _with(panel, monkeypatch, {'ListenerRule': 'r80', 'TlsListenerRule': 'r443', 'TargetGroup': 'tg'})
    panel.set_paused(True, 'Back on Monday.')
    assert all(a[0]['Type'] == 'fixed-response' for a in elb.rules.values()) and panel.is_paused()
    panel.set_paused(False)
    assert all(a == [{'Type': 'forward', 'TargetGroupArn': 'tg'}] for a in elb.rules.values()) and not panel.is_paused()
    # Paused on either is paused:  a half-changed pair is not taken for a service that answers.
    elb.rules['r443'] = [{'Type': 'fixed-response'}]
    assert panel.is_paused()


def test_without_https_there_is_one_rule_as_before(panel, monkeypatch):
    elb = _with(panel, monkeypatch, {'ListenerRule': 'r80', 'TargetGroup': 'tg'})
    panel.set_paused(True, '')
    assert list(elb.rules) == ['r80'] and elb.rules['r80'][0]['Type'] == 'fixed-response'


def test_the_rules_are_read_from_the_stack_as_it_is_now(panel, monkeypatch):
    # The list of the stack's resources is kept for an hour.  A standby soon after a stack update
    # that added the HTTPS rule used the kept list and paused the plain rule alone (13 December 2026).
    asked = []

    def cached(name, max_age, make):
        asked.append((name, max_age))
        return {'ids': {'ListenerRule': 'r80', 'TlsListenerRule': 'r443', 'TargetGroup': 'tg'}}
    monkeypatch.setattr(panel, 'cached', cached)
    assert panel.rule_arns() == ['r80', 'r443']
    assert asked and all(name == 'resources' and max_age <= 60 for name, max_age in asked)
    # Anything else may go on using the kept list.
    del asked[:]
    panel.service_resources()
    assert asked == [('resources', 3600)]
