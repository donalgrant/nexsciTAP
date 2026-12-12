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
    def __init__(self, email='Alice@Example.edu', mfa=False, fails=False, verified='true'):
        self.email, self.mfa, self.fails, self.verified, self.asked = email, mfa, fails, verified, []

    def get_user(self, AccessToken):
        self.asked.append(AccessToken)
        if self.fails:
            raise RuntimeError('NotAuthorizedException')
        said = [{'Name': 'email', 'Value': self.email}]
        if self.verified is not None:
            said.append({'Name': 'email_verified', 'Value': self.verified})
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
    assert c.startswith(f'__Host-aiab_session={token};') and 'Domain' not in c and 'Path=/;' in c and 'HttpOnly' in c and 'Secure' in c and 'SameSite=Lax' in c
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


def test_a_person_holds_at_most_a_few_sessions_and_the_oldest_go(monkeypatch):
    store = {}

    class Tool:
        @staticmethod
        def change(kvs, arn, puts=(), deletes=()):
            for k in deletes:
                store.pop(k, None)
            for k, v in puts:
                store[k] = v
    monkeypatch.setattr(account, 'tool', lambda: Tool)
    monkeypatch.setattr(account, 'sessions', lambda kvs, arn: [(k, json.loads(v)) for k, v in store.items()])
    for i in range(12):
        account.start_session(None, 'arn', 'a@b.edu', now=1000 + i)
    account.start_session(None, 'arn', 'other@b.edu', now=2000)
    mine = [json.loads(v) for v in store.values() if json.loads(v)['user'] == 'a@b.edu']
    assert len(mine) == account.SESSIONS_HELD and min(v['made'] for v in mine) == 1000 + 12 - account.SESSIONS_HELD
    assert sum(json.loads(v)['user'] == 'other@b.edu' for v in store.values()) == 1
