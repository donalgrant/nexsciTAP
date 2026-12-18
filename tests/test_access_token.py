"""Personal access tokens (tools/access_token.py), the door that checks them, and the server that believes the door."""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "deploy" / "ec2"))
import access_token as at  # noqa: E402
import register_address as ra  # noqa: E402
from test_register_address import Store  # noqa: E402


def test_a_token_is_kept_as_its_hash_and_nothing_more():
    s = Store()
    token = at.make(s, 'arn', 'alice@example.edu', ['hops_team'], days=30, name='my  laptop', now=1000)
    assert re.fullmatch(r'aiab_[A-Za-z0-9_-]{43}', token)
    (key, value), = s.items.items()
    assert key == 't-' + hashlib.sha256(token.encode()).hexdigest()
    assert token not in value and token[5:] not in key
    assert json.loads(value) == {'user': 'alice@example.edu', 'groups': ['hops_team'], 'until': 1000 + 30 * 86400,
                                 'made': 1000, 'name': 'my laptop'}
    assert len(key) <= 512 and len(value) <= 1024                # the store's own limits


@pytest.mark.parametrize('user', ['alice', '134.4.1.1', 'health', 'a b@c', 'a@b;c', '../x@y', 'x' * 70 + '@y.edu'])
def test_an_owner_is_an_account(user):
    with pytest.raises(ValueError):
        at.make(Store(), 'arn', user)


def test_bad_groups_and_lifetimes_are_refused():
    for kw in ({'groups': ['a,b']}, {'groups': ['a b']}, {'days': 0}, {'days': 400}):
        with pytest.raises(ValueError):
            at.make(Store(), 'arn', 'alice@example.edu', **kw)


def test_revoking_one_token_or_all_of_a_users():
    s = Store({'44-1-1-1': '5'})
    a1 = at.make(s, 'arn', 'alice@example.edu')
    a2 = at.make(s, 'arn', 'alice@example.edu')
    b1 = at.make(s, 'arn', 'bob@example.edu')
    assert len(at.held(s, 'arn')) == 3
    with pytest.raises(ValueError):
        at.revoke(s, 'arn', 'abc')                               # too short to be meant
    gone = at.revoke(s, 'arn', at.key_of(a1)[2:14])
    assert [k for k, _ in gone] == [at.key_of(a1)]
    assert at.revoke(s, 'arn', user='alice@example.edu')[0][0] == at.key_of(a2)
    assert set(s.items) == {'44-1-1-1', at.key_of(b1)}           # the tasks' addresses are not its to touch
    assert at.revoke(s, 'arn', user='nobody@example.edu') == []


def test_a_task_tidying_its_addresses_leaves_the_tokens():
    """The two share one store (a CloudFront function reads only one)."""
    s = Store({'44-1-1-1': '1000'})
    token = at.make(s, 'arn', 'alice@example.edu')
    ra.write(s, 'arn', '44.3.3.3', now=10_000)
    assert set(s.items) == {'44-3-3-3', at.key_of(token)}


def _door():
    text = (ROOT / "deploy" / "fargate" / "stack.yaml").read_text()
    return text[text.index("      FunctionCode: !Sub |"):text.index("  Distribution:")]


def test_the_door_names_nobody_a_client_names():
    """Its text in the template.  (Its behavior is tried in CloudFront itself.)"""
    code = _door()
    handler = code[code.index("async function handler(event)"):]
    assert "var request = event.request, h = request.headers;" in handler
    for header in ('x-user', 'x-groups', 'x-viewer-ip'):
        assert f"delete h['{header}'];" in handler
    # ...before anything is let through.
    assert handler.index("delete h['x-user']") < handler.index("return request")
    known = code[code.index("async function known(request)"):code.index("async function handler(event)")]
    # The token goes no further than the door, good or not.
    assert known.index("delete request.headers.authorization;") < known.index("named(request, 't-', token)")
    # So does a browser's session cookie, whatever it holds, before anything is looked up or returned.
    assert known.index("delete request.cookies.aiab_session;") < min(known.index("named("), known.index("return "))
    looked = code[code.index("async function named(request, prefix, token)"):code.index("async function known(request)")]
    assert "held.until > Date.now() / 1000" in looked and "statusCode: 401" in known
    # Only an allowed address reaches the token check:  outside is refused as before, token or not.
    assert handler.count("known(request)") == 1
    assert handler.index("inRange(ip, r)") < handler.index("if (inside)") < handler.index("known(request)")
    # Nothing CloudFormation would fill in, but the account page's own host, whose pages may send a session's request (13 December 2026).
    # (The service's title and its home's name are settings of the instance, plain words by their patterns.)
    assert "${" not in (known.replace("${AllowedCidr", "").replace("'https://${AccountDomainName}'", "")
                        .replace('realm="${ServiceTitle}"', '').replace('Outside ${HomeName}', ''))


def test_the_door_and_the_tool_agree_on_what_a_token_and_an_owner_are():
    code = _door()
    token = at.make(Store(), 'arn', 'alice@example.edu')
    shape = re.search(r"/(\^aiab_[^/]+)/\.test\(token\)", code).group(1)
    assert re.fullmatch(shape.strip('^$'), token) and 30 <= len(token) <= 200
    owner = re.search(r"/(\^\[A-Za-z0-9\._\+-\]\+@[^/]+)/\.test\(held\.user\)", code).group(1)
    assert re.fullmatch(owner.strip('^$'), 'alice+x@example.edu') and at.USER.fullmatch('alice+x@example.edu')
    assert not re.fullmatch(owner.strip('^$'), '127.0.0.1')
