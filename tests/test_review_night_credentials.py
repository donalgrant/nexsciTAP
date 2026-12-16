"""
Races around tokens, sessions and groups, as GitHub Copilot's second round of reviews found them
(donalgrant/nexsciTAP#20 and #21), taken up on the night of 14 December 2026.  Each test failed on the code
before its fix.
"""
import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from TAP import account  # noqa: E402
import access_token  # noqa: E402
from test_panel_rewrite import panel  # noqa: E402,F401
from test_panel_people import Pool, KVS, token  # noqa: E402
from test_account import jwt, GOOD, Cognito, POOL, CLIENT  # noqa: E402

ALICE = 'alice@example.edu'


class Kvs(KVS):
    """The store, with single keys read as the account code reads them, and something done just before a write."""
    before_write = None

    def get_key(self, KvsARN, Key):
        if Key not in self.items:
            raise type('ResourceNotFoundException', (Exception,), {})('NotFound')
        return {'Value': self.items[Key]}

    def update_keys(self, KvsARN, IfMatch, Puts, Deletes):
        hook, self.before_write = self.before_write, None
        if hook:
            hook()
        if IfMatch != str(self.etag):
            raise type('ConflictException', (Exception,), {})('changed')
        for p in Puts:
            self.items[p['Key']] = p['Value']
        for d in Deletes:
            self.items.pop(d['Key'], None)
        self.etag += 1

    def write(self, key, value=None):
        """Another writer's change, made whole."""
        if value is None:
            self.items.pop(key, None)
        else:
            self.items[key] = value
        self.etag += 1


@pytest.fixture
def people(panel, monkeypatch):
    pool, kvs, rec = Pool(), Kvs(), []
    monkeypatch.setattr(panel, 'PEOPLE_POOL', 'us-west-2_POOL')
    monkeypatch.setattr(panel, 'TOKEN_STORE', 'arn:store')
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: pool if name == 'cognito-idp' else kvs)
    monkeypatch.setattr(panel, 'record', lambda who, action, detail: rec.append((action, detail)))
    monkeypatch.setattr(panel.time, 'sleep', lambda s: None)
    pool.users[ALICE] = 'CONFIRMED'
    return panel, pool, kvs, rec


@pytest.fixture(autouse=True)
def pool_named(monkeypatch):
    monkeypatch.setenv('ACCOUNT_POOL', POOL)
    monkeypatch.setenv('ACCOUNT_CLIENT', CLIENT)
    monkeypatch.setattr(account.time, 'sleep', lambda s: None)


# ---- the panel's writes -----------------------------------------------------------

def test_a_change_of_groups_does_not_bring_back_a_token_revoked_meanwhile(people):
    """The tokens were read, then written back with their new groups:  one revoked between the two came back."""
    panel, pool, kvs, _ = people
    pool.groups = {'new': set()}
    token(kvs, 'aa' * 32, ALICE, ['old'])
    token(kvs, 'cc' * 32, ALICE, ['old'])
    kvs.before_write = lambda: kvs.write('t-' + 'aa' * 32)          # the person revokes it on the account page
    panel.people_control({'do': 'groups', 'email': ALICE, 'groups': ['new']}, 'me')
    assert 't-' + 'aa' * 32 not in kvs.items, 'the revoked token stays revoked'
    assert json.loads(kvs.items['t-' + 'cc' * 32])['groups'] == ['new']


def test_a_token_made_while_groups_change_gets_the_new_groups(people):
    panel, pool, kvs, _ = people
    token(kvs, 'aa' * 32, ALICE, ['old'])
    kvs.before_write = lambda: kvs.write('t-' + 'dd' * 32, json.dumps({'user': ALICE, 'groups': ['old'], 'name': 'n', 'made': 2, 'until': 4e9}))
    panel.people_control({'do': 'groups', 'email': ALICE, 'groups': []}, 'me')
    assert all(json.loads(v)['groups'] == [] for k, v in kvs.items.items() if k.startswith('t-'))


def test_a_token_too_long_for_its_new_groups_loses_its_name_or_goes(people):
    """The store keeps 1 KB under a key.  A write refused for size left every token of the person with the groups taken away."""
    panel, pool, kvs, _ = people
    pool.groups = {f'{i:02d}' + 'g' * 38: set() for i in range(16)}
    kvs.items['t-' + 'aa' * 32] = json.dumps({'user': ALICE, 'groups': ['old'], 'name': 'é' * 60, 'made': 1, 'until': 4e9})
    groups = [f'{i:02d}' + 'g' * 38 for i in range(16)]
    panel.people_control({'do': 'groups', 'email': ALICE, 'groups': groups}, 'me')
    kept = json.loads(kvs.items['t-' + 'aa' * 32])
    assert kept['groups'] == groups and len(kvs.items['t-' + 'aa' * 32].encode()) <= 1024 and kept.get('name', '') != 'é' * 60


def test_every_change_of_groups_ends_the_sign_in_and_marks_the_time(people):
    """A change that failed after the groups were taken away, tried again, found nothing to take away and ended nothing."""
    panel, pool, kvs, _ = people
    pool.groups = {'a': {ALICE}}
    panel.people_control({'do': 'groups', 'email': ALICE, 'groups': ['a']}, 'me')      # as a second try would be
    assert (ALICE, 'SIGNED_OUT') in pool.sent
    assert int(kvs.items[access_token.stale_key(ALICE)]) >= int(time.time()) - 5


def test_a_person_removed_leaves_a_mark_and_nothing_else(people):
    panel, pool, kvs, _ = people
    token(kvs, 'aa' * 32, ALICE)
    token(kvs, 'bb' * 32, 'bob@example.edu')
    panel.people_control({'do': 'remove', 'email': ALICE, 'confirm': ALICE}, 'me')
    assert sorted(kvs.items) == sorted(['t-' + 'bb' * 32, access_token.stale_key(ALICE)])
    assert (ALICE, 'SIGNED_OUT') in pool.sent


# ---- the account page's writes ----------------------------------------------------

def _signed(iat):
    return jwt(**dict(GOOD, iat=iat, **{'cognito:groups': ['old']}))


@pytest.mark.parametrize('asked', [{'action': 'session'}, {'action': 'handoff'}, {'action': 'make', 'name': 'laptop', 'days': 30}])
def test_a_sign_in_from_before_a_change_of_groups_makes_nothing(asked):
    """A request Cognito had vouched for just before the change wrote its credential after it, with the groups taken away."""
    kvs = Kvs()
    kvs.items[access_token.stale_key(ALICE)] = '1000'
    out = account.keep(_signed(999), asked, kvs, 'arn', Cognito(email=ALICE))
    assert out['status'] == 401 and list(kvs.items) == [access_token.stale_key(ALICE)], out
    out = account.keep(_signed(1001), asked, kvs, 'arn', Cognito(email=ALICE))
    assert out['status'] == 200 and len(kvs.items) == 2


@pytest.mark.parametrize('asked', [{'action': 'session'}, {'action': 'handoff'}, {'action': 'make', 'name': 'laptop', 'days': 30}])
def test_the_mark_is_looked_at_in_the_same_step_as_the_write(asked):
    """The panel's change arriving between the look and the write:  the write does not go through on the old look."""
    kvs = Kvs()
    kvs.before_write = lambda: kvs.write(access_token.stale_key(ALICE), '1000')
    out = account.keep(_signed(999), asked, kvs, 'arn', Cognito(email=ALICE))
    assert out['status'] == 401 and list(kvs.items) == [access_token.stale_key(ALICE)], out


def test_a_code_from_before_a_change_of_groups_becomes_no_session():
    kvs = Kvs()
    code = account.start_handoff(kvs, 'arn', ALICE, ['old'], signed=999)
    kvs.write(access_token.stale_key(ALICE), '1000')
    assert account.redeem(kvs, 'arn', code) is None
    assert not [k for k in kvs.items if k.startswith('s-')]


def test_an_administrators_token_needs_no_sign_in():
    kvs = Kvs()
    kvs.items[access_token.stale_key(ALICE)] = str(int(time.time()))
    assert access_token.make(kvs, 'arn', ALICE, ['a'], 1, 'by hand').startswith('aiab_')


# ---- the panel's own sign-in ------------------------------------------------------

def test_a_panel_sign_in_is_not_remembered_past_its_end(panel, monkeypatch):
    """A token looked at just before it ended was taken for another two minutes without asking again."""
    asked = []

    class C:
        def get_user(self, AccessToken):
            asked.append(AccessToken)
            return {'Username': 'x', 'UserAttributes': [{'Name': 'email', 'Value': 'admin@example.edu'}]}
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: C())
    monkeypatch.setattr(panel, 'ours', lambda claims: True)
    now = [1000.0]
    monkeypatch.setattr(panel.time, 'time', lambda: now[0])
    panel._known.clear()
    tok = jwt(exp=1030)
    assert panel.signed_in({'x-panel-token': tok}) == 'admin@example.edu'
    now[0] = 1020
    assert panel.signed_in({'x-panel-token': tok}) == 'admin@example.edu' and len(asked) == 1     # remembered
    now[0] = 1031
    panel.signed_in({'x-panel-token': tok})
    assert len(asked) == 2, 'past its end, Cognito is asked again'
