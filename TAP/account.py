"""
The account page's server side (/account/api):  who is signed in, and
that person's own access tokens (AUTH-DESIGN.md, phase 1).

A person signs in on the page through the service's user pool (stack
aiab-people), and the page sends the access token Cognito gave it in the
header X-Account-Token.  Cognito's GetUser vouches that the token is
genuine and not revoked;  the token's own claims, read after that, say it
is of this pool and for this page's client (GetUser would answer for a
token of any pool in any account).  The person is their email address.

What a person may do here is about their own tokens only:  list them, make
one (shown once), revoke one.  The tokens are kept as tools/access_token.py
keeps them, in the door's key-value store, so the door checks them as it
checks the administrator's.  A token carries the person's groups as the
sign-in names them (Cognito's claim cognito:groups, set by the panel's
People tab);  the panel writes a change of groups into existing tokens.

The header is one a page of another site cannot send without the service's
leave, and the service never gives it (it sends no CORS headers), so
another site's page cannot act here in a signed-in person's name.
"""
import base64
import importlib.util
import json
import os
import re
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / 'deploy' / 'fargate' / 'site' / 'account' / 'config.json'
HEADER = 'X-Account-Token'
MOST_TOKENS = 10                # unexpired tokens one person may hold
DAYS = 90                       # a token's life when none is asked for
SHOWN = 12                      # characters of a token's hash that name it on the page

_tool = None


def tool():
    """tools/access_token.py, which keeps the tokens (the TAP server runs from the repository)."""
    global _tool
    if _tool is None:
        spec = importlib.util.spec_from_file_location('access_token', ROOT / 'tools' / 'access_token.py')
        _tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_tool)
    return _tool


def settings():
    """The pool and the page's client:  the page's own config.json, unless the environment says otherwise."""
    try:
        conf = json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        conf = {}
    pool = os.environ.get('ACCOUNT_POOL') or conf.get('pool', '')
    client = os.environ.get('ACCOUNT_CLIENT') or conf.get('client', '')
    return pool, client


def claims(token):
    """A token's claims, read without checking its signature (see ours)."""
    try:
        part = token.split('.')[1]
        return json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))
    except Exception:
        return {}


def ours(said, pool, client):
    """Is this an access token of the service's pool, made for the account page?"""
    if not pool or not client or '_' not in pool:
        return False
    region = pool.split('_')[0]
    return (said.get('iss') == f'https://cognito-idp.{region}.amazonaws.com/{pool}'
            and said.get('client_id') == client and said.get('token_use') == 'access')


def who(token, cognito=None):
    """
    The signed-in person (their email address, in lower case), and whether
    they have an authenticator, or (None, False) if the token is not one of
    ours or Cognito does not vouch for it.
    """
    if not token or len(token) > 4096:
        return None, False
    pool, client = settings()
    if not ours(claims(token), pool, client):
        return None, False
    if cognito is None:
        import boto3
        from botocore import UNSIGNED
        from botocore.config import Config
        cognito = boto3.client('cognito-idp', region_name=pool.split('_')[0],
                               config=Config(signature_version=UNSIGNED, connect_timeout=5, read_timeout=10))
    try:
        user = cognito.get_user(AccessToken=token)
    except Exception:
        return None, False
    attrs = {a['Name']: a['Value'] for a in user.get('UserAttributes', [])}
    email = (attrs.get('email') or '').strip().lower()
    if not tool().USER.fullmatch(email) or len(email) > 64:
        return None, False
    return email, 'SOFTWARE_TOKEN_MFA' in (user.get('UserMFASettingList') or [])


def groups_of(token):
    """The groups a sign-in names (only after who() has had Cognito vouch for it)."""
    said = claims(token).get('cognito:groups') or []
    group = tool().GROUP
    return sorted({g for g in said if isinstance(g, str) and group.fullmatch(g)})[:20]


def theirs(kvs, arn, user):
    """The person's tokens, as the page shows them:  newest first."""
    at = tool()
    now = time.time()
    out = []
    for key, kept in at.held(kvs, arn):
        if kept.get('user') != user:
            continue
        out.append({'id': key[len(at.PREFIX):len(at.PREFIX) + SHOWN], 'name': kept.get('name', ''),
                    'made': kept.get('made', 0), 'until': kept.get('until', 0),
                    'expired': kept.get('until', 0) <= now})
    return sorted(out, key=lambda t: -t['made'])


def act(kvs, arn, user, asked, groups=()):
    """
    Do what the page asked, for this person.  Returns (status, answer).
    asked is the page's JSON:  {"action": "list"}, {"action": "make",
    "name": ..., "days": ...} or {"action": "revoke", "id": <hash start>}.
    """
    at = tool()
    action = asked.get('action') if isinstance(asked, dict) else None
    if action == 'list':
        return 200, {'user': user, 'groups': list(groups), 'tokens': theirs(kvs, arn, user), 'most': MOST_TOKENS,
                     'mostDays': at.MOST_DAYS}
    if action == 'make':
        name = ' '.join(str(asked.get('name') or '').split())[:60]
        try:
            days = int(DAYS if asked.get('days') in (None, '') else asked['days'])
        except (TypeError, ValueError):
            return 400, {'error': 'The days a token lasts must be a whole number.'}
        if not 1 <= days <= at.MOST_DAYS:
            return 400, {'error': f'A token lasts 1 to {at.MOST_DAYS} days.'}
        if not name:
            return 400, {'error': 'Give the token a name, so that you know it again (the laptop, a notebook, a script).'}
        if re.search(r'[\x00-\x1f\x7f<>]', name):
            return 400, {'error': 'A name may not hold < or >.'}
        if sum(not t['expired'] for t in theirs(kvs, arn, user)) >= MOST_TOKENS:
            return 400, {'error': f'You have {MOST_TOKENS} tokens in force, the most one person may hold.  Revoke one first.'}
        token = at.make(kvs, arn, user, list(groups), days, name)
        return 200, {'token': token, 'id': at.key_of(token)[len(at.PREFIX):len(at.PREFIX) + SHOWN],
                     'tokens': theirs(kvs, arn, user)}
    if action == 'revoke':
        ident = str(asked.get('id') or '').lower()
        if not re.fullmatch(r'[0-9a-f]{8,64}', ident):
            return 400, {'error': 'That is not a token of yours.'}
        mine = [k for k, kept in at.held(kvs, arn)
                if kept.get('user') == user and k.startswith(at.PREFIX + ident)]
        if len(mine) != 1:
            return 404, {'error': 'That is not a token of yours.'}
        at.change(kvs, arn, deletes=mine)
        return 200, {'revoked': ident, 'tokens': theirs(kvs, arn, user)}
    return 400, {'error': 'The page asked for something this service does not do.'}
