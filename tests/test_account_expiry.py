"""
Accounts that end (David Imel, 16 December 2026):  a last day kept with the account, nothing of a
person's outlasting it, the panel's timer switching the account off and keeping it, and a renewal.
And the panel's sign-out, which ends the sign-in itself.
"""
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from TAP import account  # noqa: E402
from test_account import CLIENT, GOOD, POOL, Cognito, jwt  # noqa: E402
from test_panel_people import people, token  # noqa: E402,F401
from test_panel_rewrite import panel  # noqa: E402,F401
from test_register_address import Store  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
ALICE = 'alice@example.edu'


def day(n):
    return (datetime.now(timezone.utc) + timedelta(days=n)).strftime('%Y-%m-%d')


@pytest.fixture(autouse=True)
def pool(monkeypatch):
    monkeypatch.setenv('ACCOUNT_POOL', POOL)
    monkeypatch.setenv('ACCOUNT_CLIENT', CLIENT)


def keep(store, until, **asked):
    return account.keep(jwt(**GOOD, iat=int(time.time())), asked, store, 'arn', Cognito(until=until))


# ---- the store keeper's side ---------------------------------------------------------------

def test_a_last_day_is_over_when_it_is_over_everywhere(panel):
    at = int(datetime(2027, 12, 17, 12, tzinfo=timezone.utc).timestamp())
    assert account.ends('2027-12-16') == at == panel.account_ends('2027-12-16')
    for bad in ('', None, '2027-13-01', '2027-02-30', '16 Dec 2027', '2027-12-16 ', '1999-01-01', '9999-01-01', 5):
        assert account.ends(bad) is None and panel.account_ends(bad) is None, bad


@pytest.mark.parametrize('until, said', [(day(-2), 'has ended'), (None, 'no end date'), ('', 'no end date'), ('soon', 'no end date')])
@pytest.mark.parametrize('action', ['list', 'make', 'session', 'handoff'])
def test_an_ended_account_and_one_with_no_end_are_given_nothing(until, said, action):
    s = Store()
    out = keep(s, until, action=action, name='x', days=1)
    assert out['status'] == 403 and said in out['body']['error'] and out['cookie'] is None and not s.items
    assert 'token' not in json.dumps(out['body']).replace('tokens', '')


def test_what_takes_away_is_let_through_for_an_ended_account():
    s = Store()
    ident = keep(s, day(5), action='make', name='x')['body']['id']
    assert keep(s, day(-2), action='revoke', id=ident)['status'] == 200 and not s.items


def test_no_token_or_session_outlasts_the_account():
    s, until = Store(), day(0)                              # today:  it ends at noon UTC tomorrow
    end = account.ends(until)
    out = keep(s, until, action='make', name='x', days=30)
    assert out['body']['goodUntil'] == until and out['body']['ends'] == end
    keep(s, until, action='session')
    assert account.redeem(s, 'arn', keep(s, until, action='handoff')['body']['code'])
    kept = [json.loads(v) for v in s.items.values()]
    assert len(kept) == 3 and all(k['until'] <= end for k in kept) and kept[0]['until'] == end


def test_a_sign_in_code_is_not_good_past_the_accounts_end():
    s, now = Store(), int(time.time())
    code = account.start_handoff(s, 'arn', ALICE, now=now, last=now + 10)
    assert account.redeem(s, 'arn', code, now=now + 11) is None and not s.items
    code = account.start_handoff(s, 'arn', ALICE, now=now, last=now + 100)
    assert account.redeem(s, 'arn', code, now=now + 11)[2] == now + 100


def test_a_token_lasts_at_most_ninety_days_and_thirty_if_none_are_asked():
    s = Store()
    assert keep(s, day(300), action='make', name='x', days=91)['status'] == 400
    assert keep(s, day(300), action='make', name='x', days=90)['status'] == 200
    out = keep(s, day(300), action='list')['body']
    assert (out['mostDays'], out['days']) == (90, 30)
    keep(s, day(300), action='make', name='y')
    assert sorted(round((json.loads(v)['until'] - time.time()) / 86400) for v in s.items.values()) == [30, 90]


# ---- the administrator's side --------------------------------------------------------------

@pytest.fixture
def ending(people, monkeypatch):
    panel, pool, kvs, rec = people
    state, sent = {}, []
    monkeypatch.setattr(panel, 'load_state', lambda name, default=None: state.get(name, default))
    monkeypatch.setattr(panel, 'change_state', lambda name, change, default=None: state.__setitem__(name, change(state.get(name, default))))
    monkeypatch.setattr(panel, 'announce', lambda subject, text: sent.append(text))
    return panel, pool, kvs, rec, sent


def session(kvs, key, user, until=4e9):
    kvs.items['s-' + key * 32] = json.dumps({'user': user, 'groups': [], 'made': 1, 'until': until})


def test_an_invitation_gives_a_year_or_the_day_asked_for(people):
    panel, pool, _, rec = people
    assert panel.people_control({'do': 'invite', 'email': ALICE}, 'me')['until'] == day(365) == pool.until[ALICE]
    panel.people_control({'do': 'invite', 'email': 'bob@example.edu', 'until': day(30)}, 'me')
    assert pool.until['bob@example.edu'] == day(30) and rec[-1][1]['good until'] == day(30)
    seen = {p['email']: p for p in panel.view_people({})['people']}
    assert seen[ALICE]['until'] == day(365) and seen[ALICE]['ends'] == panel.account_ends(day(365))


@pytest.mark.parametrize('bad', ['soon', '2027-02-30', day(-1), day(800)])
@pytest.mark.parametrize('do', ['invite', 'until'])
def test_a_last_day_that_will_not_do_is_refused(people, bad, do):
    panel, pool, _, _ = people
    if do == 'until':
        pool.users[ALICE] = 'CONFIRMED'
    with pytest.raises(panel.Refused):
        panel.people_control({'do': do, 'email': ALICE, 'until': bad}, 'me')
    assert not pool.until and not pool.sent


def test_the_timer_switches_an_ended_account_off_and_keeps_it(ending):
    panel, pool, kvs, rec, sent = ending
    for who, until in ((ALICE, day(-2)), ('bob@example.edu', day(200))):
        pool.users[who], pool.until[who] = 'CONFIRMED', until
        token(kvs, {'a': 'aa', 'b': 'bb'}[who[0]] * 32, who, until=time.time() + 86400)
        session(kvs, {'a': 'cc', 'b': 'dd'}[who[0]], who, until=time.time() + 3600)
    pool.users['nodate@example.edu'] = 'CONFIRMED'
    token(kvs, 'ee' * 32, 'nodate@example.edu')
    assert panel.expire_accounts() == 1
    assert pool.off == {ALICE} and ALICE in pool.users and (ALICE, 'SIGNED_OUT') in pool.sent
    assert {k for k in kvs.items if not k.startswith('r-')} == {'t-' + 'bb' * 32, 's-' + 'dd' * 32, 't-' + 'ee' * 32}
    assert panel.stale_key(ALICE) in kvs.items                       # a sign-in from before makes nothing
    assert [d for a, d in rec if 'account ended' in d] and len(sent) == 1 and ALICE in sent[0] and 'bob' not in sent[0]
    # Again:  nothing more to do, and nothing more said.
    before = dict(kvs.items)
    assert panel.expire_accounts() == 0 and kvs.items == before and len(sent) == 1


def test_a_run_cut_short_is_finished_by_the_next(ending):
    panel, pool, kvs, _, _ = ending
    pool.users[ALICE], pool.until[ALICE] = 'CONFIRMED', day(-2)
    pool.off.add(ALICE)                                              # switched off, and then the store failed
    token(kvs, 'aa' * 32, ALICE)
    panel.expire_accounts()
    assert not [k for k in kvs.items if k.startswith('t-')]


def test_the_administrator_is_told_before_and_on_the_day_once_each(ending):
    panel, pool, _, _, sent = ending
    pool.users[ALICE], pool.until[ALICE] = 'CONFIRMED', day(10)
    panel.expire_accounts(), panel.expire_accounts()
    assert len(sent) == 1 and f'good until {day(10)}.' in sent[0] and not pool.off
    pool.until[ALICE] = day(-2)
    panel.expire_accounts(), panel.expire_accounts()
    assert len(sent) == 2 and 'switched off' in sent[1]
    panel.people_control({'do': 'until', 'email': ALICE, 'until': day(5)}, 'me')
    panel.expire_accounts()
    assert len(sent) == 3                                            # a new last day is a new matter


def test_an_email_that_could_not_be_sent_is_tried_again(ending, monkeypatch):
    panel, pool, _, _, sent = ending
    pool.users[ALICE], pool.until[ALICE] = 'CONFIRMED', day(10)
    good = panel.announce
    monkeypatch.setattr(panel, 'announce', lambda *a: (_ for _ in ()).throw(RuntimeError('SNS')))
    with pytest.raises(RuntimeError):
        panel.expire_accounts()
    monkeypatch.setattr(panel, 'announce', good)
    panel.expire_accounts()
    assert len(sent) == 1


def test_what_would_outlast_an_account_is_cut_to_it(ending):
    # A token put back from the backup, or one an administrator made by hand.
    panel, pool, kvs, _, _ = ending
    pool.users[ALICE], pool.until[ALICE] = 'CONFIRMED', day(20)
    token(kvs, 'aa' * 32, ALICE)
    token(kvs, 'bb' * 32, 'script@example.edu')                      # an owner with no account is not looked at
    panel.expire_accounts()
    assert json.loads(kvs.items['t-' + 'aa' * 32])['until'] == panel.account_ends(day(20))
    assert json.loads(kvs.items['t-' + 'bb' * 32])['until'] == 4e9


def test_a_renewal_switches_it_on_with_nothing_from_before(ending):
    panel, pool, kvs, rec, _ = ending
    pool.users[ALICE], pool.until[ALICE], pool.groups = 'CONFIRMED', day(-2), {'hops_team': {ALICE}}
    token(kvs, 'aa' * 32, ALICE)
    panel.expire_accounts()
    token(kvs, 'ab' * 32, ALICE)                                     # something came back in between
    out = panel.people_control({'do': 'until', 'email': ALICE}, 'me')
    assert out == {'email': ALICE, 'until': day(365), 'switchedOn': True, 'cut': 0}
    assert not pool.off and pool.groups == {'hops_team': {ALICE}} and not [k for k in kvs.items if k.startswith('t-')]


def test_a_shorter_day_cuts_what_is_held_and_a_longer_one_lengthens_nothing(ending):
    panel, pool, kvs, _, _ = ending
    pool.users[ALICE], pool.until[ALICE] = 'CONFIRMED', day(300)
    token(kvs, 'aa' * 32, ALICE, until=time.time() + 80 * 86400)
    session(kvs, 'cc', ALICE, until=time.time() + 3600)
    assert panel.people_control({'do': 'until', 'email': ALICE, 'until': day(10)}, 'me')['cut'] == 1
    assert panel.people_control({'do': 'until', 'email': ALICE, 'until': day(400)}, 'me')['cut'] == 0
    assert json.loads(kvs.items['t-' + 'aa' * 32])['until'] == panel.account_ends(day(10))


# ---- signing out of the panel --------------------------------------------------------------

def test_signing_out_of_the_panel_ends_the_sign_in_at_its_source(panel, monkeypatch):
    ended = []

    class Pool:
        def global_sign_out(self, AccessToken):
            ended.append(AccessToken)
    monkeypatch.setattr(panel, 'SIGN_IN', True)
    monkeypatch.setattr(panel, 'signed_in', lambda headers: 'me@example.edu')
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: Pool())
    panel._known['tok'] = ('me', time.time(), time.time() + 999)
    event = {'rawPath': '/api/signout', 'requestContext': {'http': {'method': 'POST'}}, 'headers': {'X-Panel-Token': 'tok'}, 'body': '{}'}
    assert panel.handler(event, None)['statusCode'] == 403 and not ended      # another site's page cannot add the header
    event['headers']['X-Panel'] = '1'
    assert panel.handler(event, None)['statusCode'] == 200 and ended == ['tok'] and 'tok' not in panel._known


def test_the_pieces_agree():
    stack = (ROOT / 'deploy' / 'people' / 'stack.yaml').read_text()
    assert '{Name: until, AttributeDataType: String, Mutable: true' in stack and 'WriteAttributes: [name]' in stack
    need = (ROOT / 'deploy' / 'panel' / 'stack.yaml').read_text()
    for call in ('AdminUpdateUserAttributes', 'AdminDisableUser', 'AdminEnableUser'):
        assert 'cognito-idp:' + call in need
    code = (ROOT / 'deploy' / 'panel' / 'functions' / 'panel.py').read_text()
    assert "('accounts', expire_accounts)" in code
    page = (ROOT / 'deploy' / 'panel' / 'site' / 'panel.js').read_text()
    assert "sendPost('/api/signout', {})" in page and "do: 'until', email" in page and 'offered to them, not required' not in page


def test_a_fault_in_keeping_what_was_said_never_repeats_an_email(ending, monkeypatch):
    # Seen live, 16 December 2026:  the email went and the note of it could not be kept, so the next run would send it again.
    panel, pool, _, _, sent = ending
    pool.users[ALICE], pool.until[ALICE] = 'CONFIRMED', day(-2)
    monkeypatch.setattr(panel, 'change_state', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('AccessDenied')))
    for _ in range(3):
        with pytest.raises(RuntimeError):
            panel.expire_accounts()
    assert not sent and pool.off == {ALICE}


def test_the_panel_can_tell_a_stored_value_that_is_not_there_from_one_refused():
    need = (ROOT / 'deploy' / 'panel' / 'stack.yaml').read_text()
    assert need.count('StringLike: {s3:prefix: state/*}') == 2         # the watch function's role, and the panel's own
