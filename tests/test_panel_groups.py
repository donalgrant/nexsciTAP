"""
Groups are made on purpose (David Imel, 16 December 2026):  under Groups on the People tab, with a word on
what each is for, and never by being named for a person or a table, where a slip of the typing made a new one.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_panel_access import bucket  # noqa: E402,F401
from test_panel_people import people, token  # noqa: E402,F401
from test_panel_rewrite import panel  # noqa: E402,F401

ROOT = Path(__file__).resolve().parent.parent / 'deploy' / 'panel'
ALICE = 'alice@example.edu'


def make(panel, name, words='Colleagues trying the pilot'):
    return panel.people_control({'do': 'newgroup', 'group': name, 'description': words}, 'me')


def test_a_group_is_made_with_what_it_is_for_and_shown_so(people):
    panel, pool, _, rec = people
    assert make(panel, 'alpha-tester', '  Colleagues\n trying  the pilot ') == {'group': 'alpha-tester', 'description': 'Colleagues trying the pilot'}
    assert pool.groups == {'alpha-tester': set()} and rec[-1][1]['group made'] == 'alpha-tester'
    g = panel.view_people({})['access']['groups'][0]
    assert (g['name'], g['description'], g['inPool']) == ('alpha-tester', 'Colleagues trying the pilot', True)
    panel.people_control({'do': 'describegroup', 'group': 'alpha-tester', 'description': 'New words'}, 'me')
    assert pool.words['alpha-tester'] == 'New words'
    with pytest.raises(panel.Refused, match='no group'):
        panel.people_control({'do': 'describegroup', 'group': 'other', 'description': 'x'}, 'me')


@pytest.mark.parametrize('name, words, said', [
    ('two words', 'x', 'letters'), ('', 'x', 'letters'), ('a' * 41, 'x', 'letters'), ('good', '', 'what the group is for'), ('good', ' \n ', 'what the group is for'),
    ('good', 'x' * 201, 'at most'), ('Admin', 'x', 'powers'), ('everyone', 'x', 'powers'),
    ('alpha-tester', 'x', 'already'), ('Alpha_Tester', 'x', 'too like'), ('alphatester', 'x', 'too like')])
def test_a_group_that_will_not_do_is_refused(people, name, words, said):
    panel, pool, _, _ = people
    pool.groups['alpha-tester'] = set()
    with pytest.raises(panel.Refused, match=said):
        make(panel, name, words)
    assert list(pool.groups) == ['alpha-tester']


def test_a_person_is_put_only_in_a_group_there_is(people):
    panel, pool, kvs, _ = people
    pool.groups, pool.users[ALICE] = {'alpha-tester': {ALICE}}, 'CONFIRMED'
    token(kvs, 'aa' * 32, ALICE, ['alpha-tester'])
    before = dict(kvs.items)
    with pytest.raises(panel.Refused, match='no group named alpha-testr.  Did you mean alpha-tester'):
        panel.people_control({'do': 'groups', 'email': ALICE, 'groups': ['alpha-testr']}, 'me')
    with pytest.raises(panel.Refused, match='made first, under Groups'):
        panel.people_control({'do': 'invite', 'email': 'bob@example.edu', 'groups': ['cosmos']}, 'me')
    # Refused before anything was done:  no sign-in ended, no account made, no group.
    assert pool.groups == {'alpha-tester': {ALICE}} and not pool.sent and 'bob@example.edu' not in pool.users and kvs.items == before


def test_a_table_is_opened_only_to_a_group_there_is(bucket, monkeypatch):
    panel, b, _ = bucket
    monkeypatch.setattr(panel, 'PEOPLE_POOL', 'us-west-2_POOL')
    monkeypatch.setattr(panel, 'pool_groups', lambda: {'hops_team': {}})
    with pytest.raises(panel.Refused, match='Did you mean hops_team'):
        panel.set_access('hops', ['hops_taem'], 'me')
    assert 'catalogs/hops/_access.json' not in b.objects
    panel.set_access('hops', ['hops_team'], 'me')
    assert 'catalogs/hops/_access.json' in b.objects
    panel.set_access('hops', [], 'me')                                       # public:  no group to look for
    assert 'catalogs/hops/_access.json' not in b.objects


def test_a_publish_asks_the_same(panel):
    code = (ROOT / 'functions' / 'panel.py').read_text()
    at = code.index("move['access'] = label_asked(more['access'])")
    assert "_must_exist(move['access'])" in code[at:at + 200] and code.count('create_group(') == 1


def test_more_groups_than_a_page_are_all_known(people, monkeypatch):
    panel, pool, _, _ = people
    pages = [{'Groups': [{'GroupName': 'a'}], 'NextToken': 'n'}, {'Groups': [{'GroupName': 'b'}]}]
    monkeypatch.setattr(pool, 'list_groups', lambda **k: pages[1 if k.get('NextToken') else 0])
    assert list(panel.pool_groups()) == ['a', 'b']


def test_the_page_has_no_place_to_type_a_group_for_a_person_or_a_table():
    js = (ROOT / 'site' / 'panel.js').read_text()
    assert 'separated by spaces' not in js and 'id="pgroups"' not in js
    assert js.count('pickGroups(') >= 4 and "do: 'newgroup'" in js and "do: 'describegroup'" in js
    assert 'cognito-idp:UpdateGroup' in (ROOT / 'stack.yaml').read_text()
    assert 'It is private now.' in js                                  # a private table is not made public by one click
