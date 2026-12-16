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
        self.users, self.groups, self.sent, self.until, self.off, self.words = {}, {}, [], {}, set(), {}

    def list_users(self, UserPoolId, **more):
        return {'Users': [{'Username': u, 'Attributes': [{'Name': 'email', 'Value': u}] + ([{'Name': 'custom:until', 'Value': self.until[u]}] if u in self.until else []),
                           'UserStatus': st, 'Enabled': u not in self.off, 'UserCreateDate': datetime(2026, 12, 11, tzinfo=timezone.utc)}
                          for u, st in self.users.items()]}

    def admin_list_groups_for_user(self, UserPoolId, Username):
        return {'Groups': [{'GroupName': g} for g, who in self.groups.items() if Username in who]}

    def list_groups(self, UserPoolId, Limit):
        return {'Groups': [{'GroupName': g, 'Description': self.words.get(g, '')} for g in self.groups]}

    def create_group(self, UserPoolId, GroupName, Description):
        self.groups[GroupName] = set()
        self.words[GroupName] = Description

    def update_group(self, UserPoolId, GroupName, Description):
        self.words[GroupName] = Description

    def admin_add_user_to_group(self, UserPoolId, Username, GroupName):
        self.groups[GroupName].add(Username)

    def admin_remove_user_from_group(self, UserPoolId, Username, GroupName):
        self.groups[GroupName].discard(Username)

    def admin_create_user(self, UserPoolId, Username, DesiredDeliveryMediums, UserAttributes=None, MessageAction=None):
        self.sent.append((Username, MessageAction or 'INVITE'))
        self.users.setdefault(Username, 'FORCE_CHANGE_PASSWORD')
        self.until.update({Username: a['Value'] for a in UserAttributes or [] if a['Name'] == 'custom:until'})

    def admin_delete_user(self, UserPoolId, Username):
        del self.users[Username]

    def admin_update_user_attributes(self, UserPoolId, Username, UserAttributes):
        self.until[Username] = UserAttributes[0]['Value']

    def admin_disable_user(self, UserPoolId, Username):
        self.off.add(Username)

    def admin_enable_user(self, UserPoolId, Username):
        self.off.discard(Username)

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
    pool.groups = {g: set() for g in ('hops_team', 'cosmos',)}
    out = panel.people_control({'do': 'invite', 'email': ' Alice@Example.EDU ', 'groups': 'hops_team, cosmos'}, 'me')
    assert {k: out[k] for k in ('invited', 'groups')} == {'invited': 'alice@example.edu', 'groups': ['cosmos', 'hops_team']}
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
    pool.groups = {g: set() for g in ('hops_team',)}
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
    # (What stays of the person is a mark:  the time before which a sign-in of theirs makes nothing.)
    assert not pool.users and [k for k in kvs.items if not k.startswith('r-')] == ['t-' + 'bb' * 32]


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
    pool.groups = {g: set() for g in ('cosmos',)}
    pool.users['alice@example.edu'] = 'CONFIRMED'
    token(kvs, 'aa' * 32, 'alice@example.edu')
    kvs.items['s-' + 'cc' * 32] = json.dumps({'user': 'alice@example.edu', 'groups': [], 'until': 4e9})
    panel.people_control({'do': 'groups', 'email': 'alice@example.edu', 'groups': 'cosmos'}, 'me')
    assert json.loads(kvs.items['s-' + 'cc' * 32])['groups'] == ['cosmos']
    assert [t['id'] for t in panel.view_people({})['tokens']] == ['aa' * 6]          # sessions are not listed as tokens
    out = panel.people_control({'do': 'remove', 'email': 'alice@example.edu', 'confirm': 'alice@example.edu'}, 'me')
    assert out['tokens'] == 1 and not [k for k in kvs.items if not k.startswith('r-')]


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
    pool.groups = {g: set() for g in ('a', 'b',)}
    pool.users['alice@example.edu'] = 'CONFIRMED'
    # (Since 15 December 2026 every change of groups ends it, an addition too:  a change tried a
    # second time after failing half way has nothing left to take away, and must still end it.)
    panel.people_control({'do': 'groups', 'email': 'alice@example.edu', 'groups': ['a', 'b']}, 'me')
    panel.people_control({'do': 'groups', 'email': 'alice@example.edu', 'groups': ['a']}, 'me')
    assert pool.sent.count(('alice@example.edu', 'SIGNED_OUT')) == 2


def test_an_unknown_action_on_a_known_person_is_refused(people):
    panel, pool, kvs, _ = people
    pool.users['alice@example.edu'] = 'CONFIRMED'
    with pytest.raises(panel.Refused, match='People tab'):
        panel.people_control({'do': 'whatever', 'email': 'alice@example.edu'}, 'me')


# ---- 13 December 2026:  who can see what, sessions, the account page's record, deleting a group ----

def _private(panel, monkeypatch, private):
    monkeypatch.setattr(panel, 'labels', lambda full=False: ({t: {'groups': g, 'until': None, 'ended': False} for t, g in private.items()}
                                                             if full else dict(private)))


def test_who_can_see_what_with_the_warnings_an_administrator_needs(people, monkeypatch):
    panel, pool, kvs, _ = people
    pool.users.update({'alice@example.edu': 'CONFIRMED', 'bob@example.edu': 'CONFIRMED'})
    pool.groups.update({'hops_team': {'alice@example.edu'}, 'empty': set(), 'idle': {'bob@example.edu'}})
    token(kvs, 'aa' * 32, 'alice@example.edu', ['hops_team'])
    token(kvs, 'ab' * 32, 'script@example.edu', ['by_hand'])
    kvs.items['s-' + 'cc' * 32] = json.dumps({'user': 'alice@example.edu', 'groups': ['hops_team'], 'until': 4e9})
    kvs.items['s-' + 'cd' * 32] = json.dumps({'user': 'bob@example.edu', 'groups': [], 'until': 1})          # expired:  not listed
    _private(panel, monkeypatch, {'hops_private': ['hops_team'], 'orphan': ['gone_group'], 'shut': [], 'nobody_in': ['empty']})
    view = panel.view_people({})
    assert [(x['user'], x['id']) for x in view['sessions']] == [('alice@example.edu', 'cc' * 6)] and 'cc' * 32 not in json.dumps(view)
    tables = {t['table']: t for t in view['access']['tables']}
    assert tables['hops_private']['people'] == ['alice@example.edu'] and not tables['hops_private']['warnings']
    assert 'only the panel' in tables['shut']['warnings'][0]
    assert 'no person can see it' in tables['orphan']['warnings'][0] and 'no person can see it' in tables['nobody_in']['warnings'][0]
    groups = {g['name']: g for g in view['access']['groups']}
    assert groups['hops_team']['people'] == ['alice@example.edu'] and groups['hops_team']['tables'] == ['hops_private']
    assert (groups['hops_team']['tokens'], groups['hops_team']['sessions']) == (1, 1) and not groups['hops_team']['warnings']
    assert not groups['gone_group']['inPool'] and 'the pool has no such group' in groups['gone_group']['warnings'][0]
    assert 'nobody is in it' in groups['empty']['warnings']
    assert groups['idle']['warnings'] == ['opens no table']
    assert 'not a group of the pool' in groups['by_hand']['warnings'][0]


def test_one_session_is_ended_by_the_start_of_its_hash(people):
    panel, _, kvs, rec = people
    kvs.items['s-' + 'cc' * 32] = json.dumps({'user': 'alice@example.edu', 'groups': [], 'until': 4e9})
    kvs.items['s-' + 'cd' * 32] = json.dumps({'user': 'bob@example.edu', 'groups': [], 'until': 4e9})
    token(kvs, 'cc' * 32, 'alice@example.edu')                                  # a token whose hash starts the same is not a session
    with pytest.raises(panel.Refused):
        panel.people_control({'do': 'endsession', 'id': 'c'}, 'me')
    with pytest.raises(panel.Refused, match='one session'):
        panel.people_control({'do': 'endsession', 'id': 'ffffffff'}, 'me')
    assert panel.people_control({'do': 'endsession', 'id': 'cccccccc'}, 'me') == {'ended': 'cccccccc', 'of': 'alice@example.edu'}
    assert sorted(kvs.items) == ['s-' + 'cd' * 32, 't-' + 'cc' * 32]
    assert rec[-1] == ('people', {'session ended': 'cccccccc', 'of': 'alice@example.edu'})


def test_a_group_is_deleted_only_when_nobody_is_in_it_and_no_table_is_open_to_it(people, monkeypatch):
    panel, pool, _, rec = people
    pool.delete_group = lambda UserPoolId, GroupName: pool.groups.pop(GroupName)
    pool.users['alice@example.edu'] = 'CONFIRMED'
    pool.groups.update({'in_use': {'alice@example.edu'}, 'labelled': set(), 'spare': set()})
    _private(panel, monkeypatch, {'hops_private': ['labelled']})
    with pytest.raises(panel.Refused, match='1 member'):
        panel.people_control({'do': 'delgroup', 'group': 'in_use'}, 'me')
    with pytest.raises(panel.Refused, match='hops_private is open to labelled'):
        panel.people_control({'do': 'delgroup', 'group': 'labelled'}, 'me')
    with pytest.raises(panel.Refused, match='no group named'):
        panel.people_control({'do': 'delgroup', 'group': 'never'}, 'me')
    with pytest.raises(panel.Refused):
        panel.people_control({'do': 'delgroup', 'group': 'a b'}, 'me')
    assert panel.people_control({'do': 'delgroup', 'group': 'spare'}, 'me') == {'deleted': 'spare'}
    assert sorted(pool.groups) == ['in_use', 'labelled'] and rec[-1] == ('people', {'group deleted': 'spare'})


class Logs:
    def __init__(self, lines):
        self.lines = lines

    def filter_log_events(self, **asked):
        self.asked = asked
        return {'events': [{'timestamp': int(t * 1000), 'message': m} for t, m in self.lines]}


def test_the_account_pages_record_is_read_from_the_keepers_log(people, monkeypatch):
    panel, pool, kvs, _ = people
    now = time.time()
    logs = Logs([(now - 50, json.dumps({'keeper': 'api', 'act': 'make', 'status': 200, 'user': 'alice@example.edu', 'addr': '131.215.1.2'})),
                 (now - 40, 'START RequestId: abc'),
                 (now - 30, json.dumps({'keeper': 'api', 'act': 'list', 'status': 401, 'user': '', 'addr': '131.215.9.9'})),
                 (now - 20, '2026-12-13T00:00:00Z abc ' + json.dumps({'keeper': 'session', 'act': 'session', 'status': 200, 'user': 'bob@example.edu', 'addr': '134.4.1.1'})),
                 (now - 10, json.dumps({'keeper': 'address', 'wrote': 1})),
                 (now - 5, 'not json {')])
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: pool if name == 'cognito-idp' else logs if name == 'logs' else kvs)
    assert panel.account_activity() is None                                     # not told of the log
    monkeypatch.setattr(panel, 'KEEPER_LOG', '/aws/lambda/aiab-panel-KeeperFunction-X')
    got = panel.account_activity()
    assert [(x['who'], x['act'], x['status']) for x in got] == [('bob@example.edu', 'session', 200), ('', 'list', 401), ('alice@example.edu', 'make', 200)]
    assert logs.asked['logGroupName'].endswith('KeeperFunction-X')
    assert [x['act'] for x in panel.view_people({})['activity']] == ['session', 'list', 'make']


def test_refused_tokens_and_sign_ins_make_the_accounts_rule(panel):
    assert 'accounts' in panel.RULES and panel.ACCOUNTS_MAX == 20


# ---- 13 December 2026:  a backup of the door's store ----

@pytest.fixture
def backed(people, monkeypatch):
    panel, pool, kvs, rec = people
    state = {}
    monkeypatch.setattr(panel, 'load_state', lambda name, default=None: json.loads(state[name]) if name in state else default)
    monkeypatch.setattr(panel, 'save_state', lambda name, value: state.__setitem__(name, json.dumps(value)))
    monkeypatch.setattr(panel, 'today', lambda: '2026-12-13')
    return panel, kvs, rec, state


def test_the_tokens_are_copied_when_they_change_and_once_a_day(backed, monkeypatch):
    panel, kvs, _, state = backed
    token(kvs, 'aa' * 32, 'alice@example.edu', ['hops_team'])
    kvs.items['s-' + 'cc' * 32] = json.dumps({'user': 'alice@example.edu', 'groups': [], 'until': 4e9})
    kvs.items['44-1-1-1'] = '1797000000'
    assert panel.backup_store() == 1
    snap = json.loads(state['store-backup/latest'])
    assert list(snap['tokens']) == ['t-' + 'aa' * 32] and snap['day'] == '2026-12-13' and snap['days'] == ['2026-12-13']     # tokens only
    assert state['store-backup/days/2026-12-13'] == state['store-backup/latest']
    assert panel.backup_store() == 0                                            # nothing changed:  nothing written
    token(kvs, 'ab' * 32, 'bob@example.edu')
    assert panel.backup_store() == 2
    monkeypatch.setattr(panel, 'today', lambda: '2026-12-14')
    assert panel.backup_store() == 2                                            # a new day:  a copy of its own
    assert json.loads(state['store-backup/latest'])['days'] == ['2026-12-13', '2026-12-14'] and 'store-backup/days/2026-12-14' in state
    seen = panel.backup_seen()
    assert (seen['tokens'], seen['missing'], seen['days']) == (2, 0, ['2026-12-13', '2026-12-14'])


def test_an_emptied_store_does_not_empty_the_backup_and_is_put_back_from_it(backed):
    panel, kvs, rec, state = backed
    token(kvs, 'aa' * 32, 'alice@example.edu', ['hops_team'])
    token(kvs, 'ab' * 32, 'bob@example.edu')
    token(kvs, 'ac' * 32, 'carol@example.edu', until=5)                       # past its end
    panel.backup_store()
    kvs.items.clear()                                                           # the store lost
    assert panel.backup_store() == 'kept' and len(json.loads(state['store-backup/latest'])['tokens']) == 3
    assert panel.backup_seen()['missing'] == 2
    with pytest.raises(panel.Refused, match='restore'):
        panel.people_control({'do': 'restoretokens'}, 'me')
    with pytest.raises(panel.Refused, match='no backup'):
        panel.people_control({'do': 'restoretokens', 'confirm': 'restore', 'day': '2026-01-01'}, 'me')
    out = panel.people_control({'do': 'restoretokens', 'confirm': 'restore'}, 'me')
    assert out == {'restored': 2, 'of': 3, 'day': '2026-12-13'}
    assert sorted(kvs.items) == ['t-' + 'aa' * 32, 't-' + 'ab' * 32]            # not the one past its end
    assert json.loads(kvs.items['t-' + 'aa' * 32])['groups'] == ['hops_team']
    assert rec[-1][1]['tokens restored'] == 2
    assert panel.people_control({'do': 'restoretokens', 'confirm': 'restore', 'day': '2026-12-13'}, 'me')['restored'] == 0     # nothing is put back twice


def test_a_restore_changes_nothing_that_is_there_and_takes_only_tokens(backed):
    panel, kvs, _, state = backed
    token(kvs, 'aa' * 32, 'alice@example.edu', ['old'])
    panel.backup_store()
    token(kvs, 'aa' * 32, 'alice@example.edu', ['new'])                         # changed since the copy
    snap = json.loads(state['store-backup/latest'])
    snap['tokens'].update({'s-' + 'dd' * 32: {'user': 'x@example.edu', 'until': 4e9},        # what a copy should never hold
                           't-short': {'user': 'x@example.edu', 'until': 4e9},
                           't-' + 'ee' * 32: {'user': 'not an address', 'until': 4e9},
                           '44-1-1-1': {'until': 4e9}})
    state['store-backup/latest'] = json.dumps(snap)
    assert panel.people_control({'do': 'restoretokens', 'confirm': 'restore'}, 'me')['restored'] == 0
    assert list(kvs.items) == ['t-' + 'aa' * 32] and json.loads(kvs.items['t-' + 'aa' * 32])['groups'] == ['new']


# ---- a lost phone (the required second factor, 16 December 2026) ----------------------------------

class NoApp(Exception):
    response = {'Error': {'Code': 'ResourceNotFoundException'}}


def test_a_lost_phone_takes_the_app_off_and_ends_the_sign_ins_but_not_the_tokens(people):
    panel, pool, kvs, rec = people
    pool.users['alice@example.edu'] = 'CONFIRMED'
    apps = {'alice@example.edu'}

    def delete(UserPoolId, Username):
        if Username not in apps:
            raise NoApp()
        apps.discard(Username)
    pool.admin_delete_software_token = delete
    token(kvs, 'aa' * 32, 'alice@example.edu')
    for who, key in (('alice@example.edu', 'cc'), ('bob@example.edu', 'dd')):
        kvs.items['s-' + key * 32] = json.dumps({'user': who, 'groups': [], 'made': 1, 'until': 4e9})
    asked = {'do': 'newapp', 'email': 'alice@example.edu'}
    with pytest.raises(panel.Refused, match='confirm'):
        panel.people_control(asked, 'me')
    assert apps and not pool.sent
    asked['confirm'] = 'alice@example.edu'
    assert panel.people_control(asked, 'me') == {'newapp': 'alice@example.edu', 'sessions': 1}
    assert not apps and pool.sent == [('alice@example.edu', 'SIGNED_OUT')]
    kept = {k for k in kvs.items if not k.startswith('r-')}
    assert kept == {'t-' + 'aa' * 32, 's-' + 'dd' * 32}
    assert any(k.startswith('r-') for k in kvs.items)          # a sign-in from before makes nothing
    assert rec[-1][0] == 'people' and 'authenticator taken off' in rec[-1][1]
    with pytest.raises(panel.Refused, match='no authenticator'):
        panel.people_control(asked, 'me')


def test_the_panel_may_take_an_app_off_and_the_page_offers_it():
    root = Path(__file__).resolve().parent.parent / 'deploy' / 'panel'
    assert 'cognito-idp:AdminDeleteSoftwareToken' in (root / 'stack.yaml').read_text()
    js = (root / 'site' / 'panel.js').read_text()
    assert "do: 'newapp', email, confirm: email" in js and 'data-papp="${esc(x.email)}"' in js
