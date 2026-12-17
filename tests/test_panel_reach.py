"""
Who may reach the service, from the control panel (David Imel, 17 December 2026:  "Yes, build it").
Address ranges let in as Caltech's are, and outside access opened for a time, both kept in the door's
store so that they change in a minute with no stack update (AccessFunction, deploy/fargate/stack.yaml;
the door itself is tried in tests/test_door.py and in CloudFront by auth-trial/door_cases.py).
"""
import copy
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_panel_people import KVS  # noqa: E402
from test_panel_rewrite import panel  # noqa: E402,F401

JPL = '128.149.0.0/16'


@pytest.fixture
def reach(panel, monkeypatch):
    kvs, state, rec, told = KVS(), {}, [], []
    params = {'AllowedCidr1': '134.4.0.0/16', 'AllowedCidr2': '131.215.0.0/16', 'OutsideAccess': 'panel'}
    monkeypatch.setattr(panel, 'TOKEN_STORE', 'arn:store')
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: kvs)
    monkeypatch.setattr(panel, 'stack_parameters', lambda: params)
    monkeypatch.setattr(panel, 'load_state', lambda name, default=None: copy.deepcopy(state.get(name, default)))

    def change(name, f, default=None, tries=12):
        new = f(copy.deepcopy(state.get(name, default)))
        if new is not None:
            state[name] = new
        return copy.deepcopy(state.get(name, default))
    monkeypatch.setattr(panel, 'change_state', change)
    monkeypatch.setattr(panel, 'record', lambda who, action, detail: rec.append((action, detail)))
    monkeypatch.setattr(panel, 'announce', lambda subject, text: told.append(subject))
    return panel, kvs, params, rec, told


def add(panel, cidr, note='JPL, for the testers there', confirm=None):
    return panel.reach_control({'do': 'add', 'range': cidr, 'note': note, 'confirm': confirm or cidr}, 'me')


def test_a_range_goes_to_the_store_as_the_door_reads_it_and_comes_away_again(reach):
    panel, kvs, _, rec, told = reach
    add(panel, JPL)
    add(panel, '137.78.0.0/16')
    assert kvs.items['a-ranges'] == '128.149.0.0/16 137.78.0.0/16'
    view = panel.view_reach()
    assert [r['cidr'] for r in view['ranges']] == view['inStore'] == [JPL, '137.78.0.0/16']
    assert view['ranges'][0]['note'] == 'JPL, for the testers there' and view['fixed'] == ['134.4.0.0/16', '131.215.0.0/16']
    panel.reach_control({'do': 'drop', 'range': '128.149.0.0/16'}, 'me')
    assert kvs.items['a-ranges'] == '137.78.0.0/16'
    panel.reach_control({'do': 'drop', 'range': '137.78.0.0/16'}, 'me')
    assert 'a-ranges' not in kvs.items
    assert [r[0] for r in rec] == ['reach'] * 4 and len(told) == 4


@pytest.mark.parametrize('cidr, said', [
    ('128.149.0.0/8', 'no wider than /12'), ('0.0.0.0/0', 'no wider'), ('10.1.0.0/16', 'private or reserved'),
    ('192.0.2.0/24', 'private or reserved'), ('2001:db8::/32', 'IPv4'), ('jpl.nasa.gov', 'written like'),
    ('134.4.64.0/24', 'already, as part of 134.4.0.0/16'), ('128.149.0.0/33', 'written like')])
def test_a_range_that_will_not_do_is_refused(reach, cidr, said):
    panel, kvs, _, _, _ = reach
    with pytest.raises(panel.Refused, match=said):
        add(panel, cidr, confirm=cidr)
    assert 'a-ranges' not in kvs.items


def test_a_range_is_confirmed_said_what_for_and_not_twice(reach):
    panel, kvs, _, _, _ = reach
    with pytest.raises(panel.Refused, match='Confirm'):
        add(panel, JPL, confirm='yes')
    with pytest.raises(panel.Refused, match='what it is for'):
        add(panel, JPL, note='  ')
    with pytest.raises(panel.Refused, match='plain text'):
        add(panel, JPL, note='<script>')
    add(panel, '128.149.7.9', confirm='128.149.7.9/32')          # one address alone is a /32
    with pytest.raises(panel.Refused, match='already'):
        add(panel, '128.149.7.9/32')
    assert kvs.items['a-ranges'] == '128.149.7.9/32'


def test_no_more_than_the_store_can_hold(reach, monkeypatch):
    panel, kvs, _, _, _ = reach
    for i in range(panel.RANGES_MOST):
        add(panel, f'128.{100 + i}.0.0/16')
    with pytest.raises(panel.Refused, match='At most'):
        add(panel, '129.1.0.0/16')
    assert len(kvs.items['a-ranges'].encode()) < panel.STORE_VALUE_MOST


def test_outside_access_opens_for_a_time_and_closes(reach):
    panel, kvs, _, rec, told = reach
    before = time.time()
    out = panel.reach_control({'do': 'open', 'hours': 24, 'note': 'a day for the testers', 'confirm': 'open'}, 'me')
    until = int(kvs.items['a-open'])
    assert before + 24 * 3600 - 2 <= until <= time.time() + 24 * 3600 and out['open']['until'] == until
    assert panel.view_reach()['open']['until'] == until and told[-1] == 'Outside access is open'
    assert panel.keep_reach().startswith('open until')                    # the timer leaves it while it lasts
    panel.reach_control({'do': 'close'}, 'me')
    assert 'a-open' not in kvs.items and panel.view_reach()['open'] is None
    with pytest.raises(panel.Refused, match='not open'):
        panel.reach_control({'do': 'close'}, 'me')


@pytest.mark.parametrize('body, said', [
    ({'hours': 24, 'note': 'x'}, 'Confirm'), ({'hours': 0.1, 'note': 'x', 'confirm': 'open'}, 'quarter of an hour'),
    ({'hours': 24 * 15, 'note': 'x', 'confirm': 'open'}, '14 days'), ({'hours': 'soon', 'note': 'x', 'confirm': 'open'}, 'quarter'),
    ({'hours': 2, 'note': '', 'confirm': 'open'}, 'what it is for')])
def test_an_opening_that_will_not_do_is_refused(reach, body, said):
    panel, kvs, _, _, _ = reach
    with pytest.raises(panel.Refused, match=said):
        panel.reach_control(dict(body, do='open'), 'me')
    assert 'a-open' not in kvs.items


@pytest.mark.parametrize('mode, said', [('off', 'OutsideAccess=panel lets the panel'), ('on', 'open all the time')])
def test_the_panel_opens_nothing_unless_the_stack_lets_it(reach, mode, said):
    panel, kvs, params, _, _ = reach
    params['OutsideAccess'] = mode
    with pytest.raises(panel.Refused, match=said):
        panel.reach_control({'do': 'open', 'hours': 1, 'note': 'x', 'confirm': 'open'}, 'me')
    assert 'a-open' not in kvs.items


def test_the_timer_takes_away_an_opening_whose_time_has_come_and_says_so(reach):
    panel, kvs, _, rec, told = reach
    assert panel.keep_reach() == 'shut' and not told
    kvs.items['a-open'] = str(int(time.time()) - 5)
    assert panel.keep_reach() == 'closed'
    assert 'a-open' not in kvs.items and told == ['Outside access closed by itself'] and rec[-1][1]['why'] == 'its time had come'
    assert panel.view_reach()['open'] is None


def test_an_email_that_cannot_go_does_not_undo_the_change(reach, monkeypatch):
    panel, kvs, _, _, _ = reach

    def fails(subject, text):
        raise RuntimeError('SNS is down')
    monkeypatch.setattr(panel, 'announce', fails)
    add(panel, JPL)
    assert kvs.items['a-ranges'] == JPL


def test_the_door_and_the_panel_name_the_same_keys():
    door = (Path(__file__).resolve().parent.parent / 'deploy' / 'fargate' / 'stack.yaml').read_text()
    door = door[door.index('  AccessFunction:'):door.index('  Distribution:')]
    assert "kept('a-ranges')" in door and "kept('a-open')" in door
    panel_text = (Path(__file__).resolve().parent.parent / 'deploy' / 'panel' / 'functions' / 'panel.py').read_text()
    assert "RANGES_KEY = 'a-ranges'" in panel_text and "OPEN_KEY = 'a-open'" in panel_text
