"""The control panel's People tab (deploy/panel/functions/panel.py):  accounts in the people's pool, and every access token."""
import json
import time
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_panel_rewrite import panel  # noqa: E402,F401  (the fixture that loads the function)
from test_register_address import Store  # noqa: E402


class Pool:
    """A stand-in for the people's user pool."""

    def __init__(self):
        self.users, self.groups, self.sent = {}, {}, []

    def list_users(self, UserPoolId, **more):
        return {'Users': [{'Username': u, 'Attributes': [{'Name': 'email', 'Value': u}], 'UserStatus': st,
                           'Enabled': True, 'UserCreateDate': datetime(2026, 12, 11, tzinfo=timezone.utc)}
                          for u, st in self.users.items()]}

    def admin_list_groups_for_user(self, UserPoolId, Username):
        return {'Groups': [{'GroupName': g} for g, who in self.groups.items() if Username in who]}

    def list_groups(self, UserPoolId, Limit):
        return {'Groups': [{'GroupName': g} for g in self.groups]}

    def create_group(self, UserPoolId, GroupName, Description):
        self.groups[GroupName] = set()

    def admin_add_user_to_group(self, UserPoolId, Username, GroupName):
        self.groups[GroupName].add(Username)

    def admin_remove_user_from_group(self, UserPoolId, Username, GroupName):
        self.groups[GroupName].discard(Username)

    def admin_create_user(self, UserPoolId, Username, DesiredDeliveryMediums, UserAttributes=None, MessageAction=None):
        self.sent.append((Username, MessageAction or 'INVITE'))
        self.users.setdefault(Username, 'FORCE_CHANGE_PASSWORD')

    def admin_delete_user(self, UserPoolId, Username):
        del self.users[Username]

    def admin_user_global_sign_out(self, UserPoolId, Username):
        self.sent.append((Username, 'SIGNED_OUT'))


class KVS(Store):
    def list_keys(self, KvsARN, **more):
        return super().list_keys(KvsARN)


@pytest.fixture
def people(panel, monkeypatch):
    pool, kvs, rec = Pool(), KVS(), []
    monkeypatch.setattr(panel, 'PEOPLE_POOL', 'us-west-2_POOL')
    monkeypatch.setattr(panel, 'TOKEN_STORE', 'arn:store')
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: pool if name == 'cognito-idp' else kvs)
    monkeypatch.setattr(panel, 'record', lambda who, action, detail: rec.append((action, detail)))
    return panel, pool, kvs, rec


def token(kvs, key, user, groups=(), until=4e9):
    kvs.items['t-' + key] = json.dumps({'user': user, 'groups': list(groups), 'name': 'n', 'made': 1, 'until': until})


def test_without_a_pool_the_tab_says_so(panel, monkeypatch):
    monkeypatch.setattr(panel, 'PEOPLE_POOL', '')
    assert panel.view_people({})['configured'] is False
    with pytest.raises(panel.Refused):
        panel.people_control({'do': 'invite', 'email': 'a@b.edu'}, 'me')


def test_an_invitation_makes_the_account_and_its_groups(people):
    panel, pool, kvs, rec = people
    out = panel.people_control({'do': 'invite', 'email': ' Alice@Example.EDU ', 'groups': 'hops_team, cosmos'}, 'me')
    assert out == {'invited': 'alice@example.edu', 'groups': ['cosmos', 'hops_team']}
    assert pool.sent == [('alice@example.edu', 'INVITE')] and pool.groups == {'cosmos': {'alice@example.edu'}, 'hops_team': {'alice@example.edu'}}
    view = panel.view_people({})
    assert view['people'][0]['email'] == 'alice@example.edu' and view['people'][0]['groups'] == ['cosmos', 'hops_team']
    assert rec and rec[0][0] == 'people'
    with pytest.raises(panel.Refused, match='already'):
        panel.people_control({'do': 'invite', 'email': 'alice@example.edu'}, 'me')


@pytest.mark.parametrize('body', [{'do': 'invite', 'email': 'not an address'}, {'do': 'invite', 'email': 'a@b.edu', 'groups': 'bad name!'},
                                  {'do': 'groups', 'email': 'nobody@b.edu', 'groups': ''}, {'do': 'whatever', 'email': 'a@b.edu'}])
def test_what_is_not_right_is_refused(people, body):
    panel, pool, kvs, _ = people
    with pytest.raises(panel.Refused):
        panel.people_control(body, 'me')
    assert not pool.users and not kvs.items


def test_a_change_of_groups_reaches_the_persons_tokens_and_no_one_elses(people):
    panel, pool, kvs, _ = people
    pool.users['alice@example.edu'] = 'CONFIRMED'
    token(kvs, 'aa' * 32, 'alice@example.edu', ['old'])
    token(kvs, 'bb' * 32, 'bob@example.edu', ['old'])
    kvs.items['44-1-1-1'] = '1000'                         # a task's address, beside the tokens
    out = panel.people_control({'do': 'groups', 'email': 'alice@example.edu', 'groups': ['hops_team']}, 'me')
    assert out['tokens'] == 1
    assert json.loads(kvs.items['t-' + 'aa' * 32])['groups'] == ['hops_team']
    assert json.loads(kvs.items['t-' + 'bb' * 32])['groups'] == ['old'] and kvs.items['44-1-1-1'] == '1000'


def test_removing_a_person_wants_their_address_and_revokes_their_tokens(people):
    panel, pool, kvs, _ = people
    pool.users['alice@example.edu'] = 'CONFIRMED'
    token(kvs, 'aa' * 32, 'alice@example.edu')
    token(kvs, 'bb' * 32, 'bob@example.edu')
    with pytest.raises(panel.Refused, match='confirm'):
        panel.people_control({'do': 'remove', 'email': 'alice@example.edu'}, 'me')
    assert panel.people_control({'do': 'remove', 'email': 'alice@example.edu', 'confirm': 'alice@example.edu'}, 'me') == \
        {'removed': 'alice@example.edu', 'tokens': 1}
    assert not pool.users and list(kvs.items) == ['t-' + 'bb' * 32]


def test_an_invitation_is_sent_again_only_before_the_first_sign_in(people):
    panel, pool, _, _ = people
    pool.users['new@example.edu'] = 'FORCE_CHANGE_PASSWORD'
    pool.users['old@example.edu'] = 'CONFIRMED'
    panel.people_control({'do': 'resend', 'email': 'new@example.edu'}, 'me')
    assert pool.sent == [('new@example.edu', 'RESEND')]
    with pytest.raises(panel.Refused):
        panel.people_control({'do': 'resend', 'email': 'old@example.edu'}, 'me')


def test_any_token_is_revoked_by_the_start_of_its_hash(people):
    panel, _, kvs, _ = people
    token(kvs, 'ab' * 32, 'alice@example.edu')
    token(kvs, 'ac' * 32, 'bob@example.edu')
    with pytest.raises(panel.Refused):
        panel.people_control({'do': 'revoke', 'id': 'a'}, 'me')           # too short
    with pytest.raises(panel.Refused, match='one token'):
        panel.people_control({'do': 'revoke', 'id': 'ffffffff'}, 'me')
    assert panel.people_control({'do': 'revoke', 'id': 'abababab'}, 'me')['of'] == 'alice@example.edu'
    assert list(kvs.items) == ['t-' + 'ac' * 32]
    view = panel.view_people({})
    assert [t['user'] for t in view['tokens']] == ['bob@example.edu'] and 'ac' * 32 not in json.dumps(view)


def test_a_persons_sessions_follow_their_groups_and_go_with_them(people):
    panel, pool, kvs, _ = people
    pool.users['alice@example.edu'] = 'CONFIRMED'
    token(kvs, 'aa' * 32, 'alice@example.edu')
    kvs.items['s-' + 'cc' * 32] = json.dumps({'user': 'alice@example.edu', 'groups': [], 'until': 4e9})
    panel.people_control({'do': 'groups', 'email': 'alice@example.edu', 'groups': 'cosmos'}, 'me')
    assert json.loads(kvs.items['s-' + 'cc' * 32])['groups'] == ['cosmos']
    assert [t['id'] for t in panel.view_people({})['tokens']] == ['aa' * 6]          # sessions are not listed as tokens
    out = panel.people_control({'do': 'remove', 'email': 'alice@example.edu', 'confirm': 'alice@example.edu'}, 'me')
    assert out['tokens'] == 1 and not kvs.items


def test_the_timer_clears_expired_sessions_only(people):
    panel, _, kvs, _ = people
    kvs.items['s-' + 'aa' * 32] = json.dumps({'user': 'a@b.edu', 'until': 10})
    kvs.items['s-' + 'bb' * 32] = json.dumps({'user': 'a@b.edu', 'until': 4e9})
    token(kvs, 'cc' * 32, 'a@b.edu', until=time.time() - 86400)   # expired yesterday:  stays, to be seen in the list
    token(kvs, 'dd' * 32, 'a@b.edu', until=10)                      # long expired:  goes (security review of 12 December, item 5)
    assert panel.sweep_sessions() == 2
    assert sorted(kvs.items) == ['s-' + 'bb' * 32, 't-' + 'cc' * 32]


def test_a_person_is_found_whatever_the_case_of_their_address(people):
    panel, pool, kvs, _ = people
    pool.users['Alice@Example.edu'] = 'CONFIRMED'
    with pytest.raises(panel.Refused, match='has an account already'):
        panel.people_control({'do': 'invite', 'email': 'alice@example.edu'}, 'me')


def test_taking_a_person_out_of_a_group_ends_their_sign_in(people):
    # Security review of 12 December 2026:  the account page's sign-in names its groups for
    # 8 hours, and a token made with it would carry a group taken away for a year.
    panel, pool, kvs, _ = people
    pool.users['alice@example.edu'] = 'CONFIRMED'
    panel.people_control({'do': 'groups', 'email': 'alice@example.edu', 'groups': ['a', 'b']}, 'me')
    assert ('alice@example.edu', 'SIGNED_OUT') not in pool.sent          # added to groups:  nothing to end
    panel.people_control({'do': 'groups', 'email': 'alice@example.edu', 'groups': ['a']}, 'me')
    assert ('alice@example.edu', 'SIGNED_OUT') in pool.sent


def test_an_unknown_action_on_a_known_person_is_refused(people):
    panel, pool, kvs, _ = people
    pool.users['alice@example.edu'] = 'CONFIRMED'
    with pytest.raises(panel.Refused, match='People tab'):
        panel.people_control({'do': 'whatever', 'email': 'alice@example.edu'}, 'me')
