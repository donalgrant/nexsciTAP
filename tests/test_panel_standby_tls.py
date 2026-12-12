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
    monkeypatch.setattr(panel, 'service_resources', lambda: resources)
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
