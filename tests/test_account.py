"""The account page's server side (TAP/account.py):  only a sign-in of the service's own pool counts, and a person touches only their own tokens."""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "deploy" / "ec2"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from TAP import account  # noqa: E402
from test_register_address import Store  # noqa: E402

POOL, CLIENT = 'us-west-2_POOL', 'theclient'


def jwt(**claims):
    part = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
    return f'head.{part}.sig'


GOOD = dict(iss=f'https://cognito-idp.us-west-2.amazonaws.com/{POOL}', client_id=CLIENT, token_use='access')


class Cognito:
    def __init__(self, email='Alice@Example.edu', mfa=False, fails=False, verified='true', until='2098-12-31'):
        self.email, self.mfa, self.fails, self.verified, self.until, self.asked = email, mfa, fails, verified, until, []

    def get_user(self, AccessToken):
        self.asked.append(AccessToken)
        if self.fails:
            raise RuntimeError('NotAuthorizedException')
        said = [{'Name': 'email', 'Value': self.email}]
        if self.verified is not None:
            said.append({'Name': 'email_verified', 'Value': self.verified})
        if self.until is not None:
            said.append({'Name': 'custom:until', 'Value': self.until})
        return {'Username': 'x', 'UserAttributes': said,
                'UserMFASettingList': ['SOFTWARE_TOKEN_MFA'] if self.mfa else []}


@pytest.fixture(autouse=True)
def pool(monkeypatch):
    monkeypatch.setenv('ACCOUNT_POOL', POOL)
    monkeypatch.setenv('ACCOUNT_CLIENT', CLIENT)


def test_the_page_names_the_pool_the_stack_made():
    conf = json.loads((ROOT / 'deploy' / 'fargate' / 'site' / 'account' / 'config.json').read_text())
    assert conf['pool'].startswith('us-west-2_') and conf['client'] and conf['host'].endswith('.amazoncognito.com')


def test_a_sign_in_of_this_pool_names_the_person():
    c = Cognito(mfa=True)
    assert account.who(jwt(**GOOD), c) == ('alice@example.edu', True)


@pytest.mark.parametrize('change', [dict(iss='https://cognito-idp.us-west-2.amazonaws.com/us-west-2_OTHER'),
                                    dict(client_id='the-panel'), dict(token_use='id')])
def test_a_sign_in_of_another_pool_or_client_is_not_asked_about(change):
    c = Cognito()
    assert account.who(jwt(**dict(GOOD, **change)), c) == (None, False) and not c.asked


def test_what_cognito_does_not_vouch_for_is_nobody():
    assert account.who(jwt(**GOOD), Cognito(fails=True)) == (None, False)
    assert account.who('', Cognito()) == (None, False)
    assert account.who('not a token', Cognito()) == (None, False)
    assert account.who(jwt(**GOOD), Cognito(email='no address')) == (None, False)


def test_a_person_makes_lists_and_revokes_their_own():
    s = Store()
    status, made = account.act(s, 'arn', 'alice@example.edu', {'action': 'make', 'name': 'my  laptop', 'days': 30})
    assert status == 200 and made['token'].startswith('aiab_')
    (key, value), = s.items.items()
    assert json.loads(value)['user'] == 'alice@example.edu' and json.loads(value)['groups'] == []
    assert made['token'] not in json.dumps(made['tokens'])            # listed by its hash only
    status, out = account.act(s, 'arn', 'alice@example.edu', {'action': 'list'})
    assert [t['name'] for t in out['tokens']] == ['my laptop'] and out['tokens'][0]['id'] == made['id']
    status, out = account.act(s, 'arn', 'alice@example.edu', {'action': 'revoke', 'id': made['id']})
    assert status == 200 and not s.items and out['tokens'] == []


def test_nobody_sees_or_revokes_another_persons_token():
    s = Store()
    _, made = account.act(s, 'arn', 'alice@example.edu', {'action': 'make', 'name': 'a', 'days': 5})
    assert account.act(s, 'arn', 'bob@example.edu', {'action': 'list'})[1]['tokens'] == []
    status, _ = account.act(s, 'arn', 'bob@example.edu', {'action': 'revoke', 'id': made['id']})
    assert status == 404 and len(s.items) == 1


def test_the_tasks_addresses_beside_the_tokens_are_left_alone():
    s = Store({'44-1-1-1': '1000'})
    account.act(s, 'arn', 'alice@example.edu', {'action': 'make', 'name': 'a'})
    assert account.act(s, 'arn', 'alice@example.edu', {'action': 'list'})[1]['tokens'][0]['name'] == 'a'
    assert s.items['44-1-1-1'] == '1000'


@pytest.mark.parametrize('asked', [{'action': 'make', 'name': ''}, {'action': 'make', 'name': 'a', 'days': 0},
                                   {'action': 'make', 'name': 'a', 'days': 400}, {'action': 'make', 'name': 'a', 'days': 'x'},
                                   {'action': 'make', 'name': '<script>'}, {'action': 'revoke', 'id': 'abc'},
                                   {'action': 'delete everything'}, ['make']])
def test_what_is_not_right_is_refused_and_nothing_written(asked):
    s = Store()
    status, out = account.act(s, 'arn', 'alice@example.edu', asked)
    assert status in (400, 404) and out['error'] and not s.items


def test_a_person_holds_at_most_so_many_tokens():
    s = Store()
    for i in range(account.MOST_TOKENS):
        assert account.act(s, 'arn', 'alice@example.edu', {'action': 'make', 'name': f't{i}'})[0] == 200
    status, out = account.act(s, 'arn', 'alice@example.edu', {'action': 'make', 'name': 'one more'})
    assert status == 400 and 'Revoke one' in out['error'] and len(s.items) == account.MOST_TOKENS


def test_a_token_carries_the_groups_the_sign_in_names():
    s = Store()
    token = jwt(**dict(GOOD, **{'cognito:groups': ['hops_team', 'bad name!', 'cosmos']}))
    groups = account.groups_of(token)
    assert groups == ['cosmos', 'hops_team']
    _, made = account.act(s, 'arn', 'alice@example.edu', {'action': 'make', 'name': 'a'}, groups)
    (value,) = s.items.values()
    assert json.loads(value)['groups'] == ['cosmos', 'hops_team']
    assert account.act(s, 'arn', 'alice@example.edu', {'action': 'list'}, groups)[1]['groups'] == groups
    assert account.groups_of(jwt(**GOOD)) == []


def test_a_session_is_kept_by_its_hash_and_handed_out_only_as_a_cookie():
    import hashlib
    s = Store()
    token, ident, until = account.start_session(s, 'arn', 'alice@example.edu', ['cosmos'], now=1000)
    assert token.startswith('aiabs_') and until == 1000 + account.SESSION_HOURS * 3600
    (key, value), = s.items.items()
    assert key == 's-' + hashlib.sha256(token.encode()).hexdigest() and key[2:].startswith(ident)
    assert token not in value and json.loads(value)['groups'] == ['cosmos']
    c = account.cookie(token, until, now=1000)
    assert c.startswith(f'__Host-aiab_session={token};') and 'Domain' not in c and 'Path=/;' in c and 'HttpOnly' in c and 'Secure' in c and 'SameSite=Strict' in c
    assert f'Max-Age={account.SESSION_HOURS * 3600}' in c
    assert 'Max-Age=0' in account.cookie(None)
    # A session is no access token:  the account page does not list it.
    assert account.act(s, 'arn', 'alice@example.edu', {'action': 'list'})[1]['tokens'] == []


def test_a_new_session_clears_the_persons_expired_ones_and_no_one_elses():
    s = Store()
    account.start_session(s, 'arn', 'alice@example.edu', now=1000)
    account.start_session(s, 'arn', 'bob@example.edu', now=1000)
    later = 1000 + account.SESSION_HOURS * 3600 + 1
    account.start_session(s, 'arn', 'alice@example.edu', now=later)
    users = sorted(json.loads(v)['user'] for v in s.items.values())
    assert users == ['alice@example.edu', 'bob@example.edu']


def test_only_the_owner_ends_a_session():
    s = Store()
    _, ident, _ = account.start_session(s, 'arn', 'alice@example.edu')
    assert not account.end_session(s, 'arn', 'bob@example.edu', ident) and len(s.items) == 1
    assert not account.end_session(s, 'arn', 'alice@example.edu', 'zz') and len(s.items) == 1
    assert account.end_session(s, 'arn', 'alice@example.edu', ident) and not s.items


@pytest.mark.parametrize('verified', ['false', None])
def test_an_address_cognito_has_not_verified_names_nobody(verified):
    # Security review of 12 December 2026:  a person could change their own address to another's.
    assert account.who(jwt(**GOOD), Cognito(verified=verified)) == (None, False)


def test_a_person_holds_at_most_a_few_sessions_and_the_oldest_go():
    store = Store()
    for i in range(12):
        account.start_session(store, 'arn', 'a@b.edu', now=1000 + i)
    account.start_session(store, 'arn', 'other@b.edu', now=2000)
    mine = [json.loads(v) for v in store.items.values() if json.loads(v)['user'] == 'a@b.edu']
    assert len(mine) == account.SESSIONS_HELD and min(v['made'] for v in mine) == 1000 + 12 - account.SESSIONS_HELD
    assert sum(json.loads(v)['user'] == 'other@b.edu' for v in store.items.values()) == 1


def test_sign_ins_arriving_together_still_leave_a_few_sessions():
    """
    The cap is counted and the session written as one step.  Counted first and written after,
    sign-ins that arrived together each saw room and all went in (found in review, 14 December 2026).
    Here another sign-in of the same person lands between each count and its write.
    """
    store = Store()
    for i in range(account.SESSIONS_HELD - 1):
        account.start_session(store, 'arn', 'a@b.edu', now=1000 + i)
    plain, butted = store.update_keys, {'n': 0}

    def update(KvsARN, IfMatch, Puts, Deletes):
        if butted['n'] < 3:                          # someone else's write gets in first, three times over
            butted['n'] += 1
            store.update_keys = plain
            account.start_session(store, 'arn', 'a@b.edu', now=2000 + butted['n'])
            store.update_keys = update
            raise type('ConflictException', (Exception,), {})('changed')
        return plain(KvsARN=KvsARN, IfMatch=IfMatch, Puts=Puts, Deletes=Deletes)
    store.update_keys = update
    account.start_session(store, 'arn', 'a@b.edu', now=3000)
    mine = [json.loads(v) for v in store.items.values() if json.loads(v)['user'] == 'a@b.edu']
    assert butted['n'] == 3 and len(mine) == account.SESSIONS_HELD and max(v['made'] for v in mine) == 3000


class Keyed(Store):
    """The store, with the one key read the handoff needs."""
    def get_key(self, KvsARN, Key):
        if Key not in self.items:
            raise type('ResourceNotFoundException', (Exception,), {})(Key)
        return {'Key': Key, 'Value': self.items[Key]}


def test_a_handoff_code_becomes_one_session_once():
    # Security review of 12 December 2026, item 2:  the account page has a host of its own, and hands
    # the service's host a code that it redeems for the session's cookie.
    s = Keyed()
    out = account.keep(jwt(**GOOD), {'action': 'handoff'}, s, 'arn', Cognito())
    code = out['body']['code']
    assert out['status'] == 200 and out['cookie'] is None and set(out['body']) == {'code'}
    (key, value), = s.items.items()
    assert key.startswith('c-') and code not in value and json.loads(value)['user'] == 'alice@example.edu'
    got = account.redeemed(s, 'arn', code)
    assert got['status'] == 200 and got['user'] == 'alice@example.edu'
    assert got['cookie'].startswith('__Host-aiab_session=aiabs_') and got['body']['session']
    assert [k[:2] for k in s.items] == ['s-']                 # the code is gone, the session is there
    assert account.redeemed(s, 'arn', code)['status'] == 403    # once only
    assert [k[:2] for k in s.items] == ['s-']


@pytest.mark.parametrize('code', ['', None, 'short', 'x' * 43 + '<', 7])
def test_what_is_no_code_redeems_nothing(code):
    s = Keyed({'c-x': '{}'})
    assert account.redeem(s, 'arn', code) is None and s.items == {'c-x': '{}'}


def test_an_old_code_is_no_good_and_old_codes_go():
    s = Keyed()
    code = account.start_handoff(s, 'arn', 'alice@example.edu', now=1000)
    assert account.redeem(s, 'arn', code, now=1000 + account.HANDOFF_SECONDS) is None and s.items == {}
    account.start_handoff(s, 'arn', 'alice@example.edu', now=1000)
    account.start_handoff(s, 'arn', 'bob@example.edu', now=2000)
    assert [json.loads(v)['user'] for v in s.items.values()] == ['bob@example.edu']


def test_a_redeemed_session_carries_the_sign_ins_groups():
    s = Keyed()
    code = account.keep(jwt(**dict(GOOD, **{'cognito:groups': ['cosmos', 'bad group']})), {'action': 'handoff'}, s, 'arn',
                        Cognito())['body']['code']
    account.redeem(s, 'arn', code)
    (value,) = s.items.values()
    assert json.loads(value)['groups'] == ['cosmos'] and json.loads(value)['name'] == 'browser session'


def test_two_redemptions_at_once_make_one_session():
    class Racing(Keyed):
        def update_keys(self, KvsARN, IfMatch, Puts, Deletes):
            if not getattr(self, 'raced', False) and any(d['Key'].startswith('c-') for d in Deletes):
                self.raced = True
                code_key = next(d['Key'] for d in Deletes if d['Key'].startswith('c-'))
                super().update_keys(KvsARN, IfMatch, [{'Key': 's-other', 'Value': '{}'}], [{'Key': code_key}])
                raise type('ConflictException', (Exception,), {})('changed')
            return super().update_keys(KvsARN, IfMatch, Puts, Deletes)
    s = Racing()
    code = account.start_handoff(s, 'arn', 'alice@example.edu')
    assert account.redeem(s, 'arn', code) is None and list(s.items) == ['s-other']


def test_a_store_that_cannot_be_read_is_a_fault_not_a_bad_code():
    class Refusing(Keyed):
        def get_key(self, KvsARN, Key):
            raise type('AccessDeniedException', (Exception,), {})('no GetKey')
    s = Refusing()
    code = account.start_handoff(s, 'arn', 'alice@example.edu')
    with pytest.raises(Exception, match='no GetKey'):
        account.redeem(s, 'arn', code)


# ---- security review of 12 December 2026, item 5 ---------------------------

def test_requests_at_once_cannot_pass_the_cap(monkeypatch):
    # Two requests that both counted room:  the second to write takes its own back.
    s = Store()
    for i in range(account.MOST_TOKENS - 1):
        assert account.act(s, 'arn', 'alice@example.edu', {'action': 'make', 'name': f't{i}'})[0] == 200
    at = account.tool()
    make = at.make

    def both(kvs, arn, user, groups, days, name, signed=None, ends=None):
        make(kvs, arn, user, groups, days, 'the other request')       # the other one, written meanwhile
        return make(kvs, arn, user, groups, days, name)
    monkeypatch.setattr(at, 'make', both)
    status, out = account.act(s, 'arn', 'alice@example.edu', {'action': 'make', 'name': 'this one'})
    assert status == 409 and 'Revoke one' in out['error']
    assert len(s.items) == account.MOST_TOKENS


def test_tokens_long_expired_are_swept_and_recent_ones_shown():
    import time
    s = Store()
    at = account.tool()
    at.make(s, 'arn', 'alice@example.edu', [], 1, 'old', now=time.time() - 30 * 86400)
    at.make(s, 'arn', 'alice@example.edu', [], 1, 'yesterday', now=time.time() - 2 * 86400)
    at.make(s, 'arn', 'bob@example.edu', [], 1, 'his', now=time.time() - 30 * 86400)
    assert account.sweep(s, 'arn', 'alice@example.edu') == 1
    assert sorted(v['name'] for v in map(json.loads, s.items.values())) == ['his', 'yesterday']
    assert account.sweep(s, 'arn') == 1


@pytest.mark.parametrize('name', ['line\nbreak', 'bell\x07', 'right‮to left', 'esc\x1b[2J'])
def test_a_name_with_what_a_terminal_would_act_on_is_refused(name):
    s = Store()
    status, out = account.act(s, 'arn', 'alice@example.edu', {'action': 'make', 'name': name})
    assert status == 400 and 'printable' in out['error'] and not s.items


def test_the_administrators_list_shows_no_raw_control_characters():
    at = account.tool()
    line = at.show('t-' + 'a' * 64, {'user': 'a@b.edu', 'name': 'x\x1b[2Jy', 'groups': [], 'until': 4e9})
    assert '\x1b' not in line and '\\x1b' in line


def test_a_token_carries_a_bounded_number_of_groups_and_fits_the_store():
    at = account.tool()
    s = Store()
    many = [f'g{i:02d}' + 'x' * 36 for i in range(at.MOST_GROUPS + 4)]
    assert len(account.groups_of(jwt(**dict(GOOD, **{'cognito:groups': many})))) == at.MOST_GROUPS
    with pytest.raises(ValueError):
        at.make(s, 'arn', 'alice@example.edu', many, 1, 'a')
    at.make(s, 'arn', 'a' * 50 + '@example.edu', many[:at.MOST_GROUPS], 1, 'n' * 60)
    (value,) = s.items.values()
    assert len(value.encode()) <= at.MOST_VALUE


def test_the_cookie_is_strict():
    assert 'SameSite=Strict' in account.cookie('aiabs_x', 4e9, 0) and 'SameSite=Strict' in account.cookie(None)
