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
import calendar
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
END = 'custom:until'            # the last day a person's account is good for (deploy/people/stack.yaml)
SHOWN = 12                      # characters of a token's hash that name it on the page

_tool = None


def tool():
    """
    tools/access_token.py, which keeps the tokens:  from the repository, where
    the TAP server runs, or from beside this file, where the store keeper
    (deploy/panel/functions/keeper.py) is packaged with a copy of both.
    """
    global _tool
    if _tool is None:
        where = ROOT / 'tools' / 'access_token.py'
        if not where.exists():
            where = Path(__file__).resolve().parent / 'access_token.py'
        spec = importlib.util.spec_from_file_location('access_token', where)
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


def ends(day):
    """
    When an account good until this day ('YYYY-MM-DD') ends, or None for what is not a day.  The
    day is good everywhere on Earth:  it is last over at noon UTC of the day after.
    """
    try:
        if not re.fullmatch(r'20\d\d-\d\d-\d\d', day or ''):
            return None
        return calendar.timegm(time.strptime(day, '%Y-%m-%d')) + 36 * 3600
    except (TypeError, ValueError):
        return None


def who(token, cognito=None):
    """
    The signed-in person (their email address, in lower case), and whether
    they have an authenticator, or (None, False) if the token is not one of
    ours or Cognito does not vouch for it.
    """
    return person(token, cognito)[:2]


def person(token, cognito=None):
    """who(), and the last day of the person's account as the pool has it ('' if it has none)."""
    if not token or len(token) > 4096:
        return None, False, ''
    pool, client = settings()
    if not ours(claims(token), pool, client):
        return None, False, ''
    if cognito is None:
        import boto3
        from botocore import UNSIGNED
        from botocore.config import Config
        cognito = boto3.client('cognito-idp', region_name=pool.split('_')[0],
                               config=Config(signature_version=UNSIGNED, connect_timeout=5, read_timeout=10))
    try:
        user = cognito.get_user(AccessToken=token)
    except Exception:
        return None, False, ''
    attrs = {a['Name']: a['Value'] for a in user.get('UserAttributes', [])}
    email = (attrs.get('email') or '').strip().lower()
    # Only an address Cognito has verified:  the pool holds a changed address back until the
    # person proves they receive mail there (deploy/people/stack.yaml), and this holds it too
    # (security review of 12 December 2026).
    if attrs.get('email_verified') != 'true':
        return None, False, ''
    if not tool().USER.fullmatch(email) or len(email) > 64:
        return None, False, ''
    return email, 'SOFTWARE_TOKEN_MFA' in (user.get('UserMFASettingList') or []), attrs.get(END, '')


def groups_of(token):
    """The groups a sign-in names (only after who() has had Cognito vouch for it)."""
    said = claims(token).get('cognito:groups') or []
    group = tool().GROUP
    return sorted({g for g in said if isinstance(g, str) and group.fullmatch(g)})[:tool().MOST_GROUPS]


SESSION_KEY = 's-'              # a browser's session in the door's store;  tokens are under 't-'
SESSION_COOKIE = '__Host-aiab_session'   # "__Host-":  set by this host only, never by another under caltech.edu
SESSIONS_HELD = 5               # a person's sessions at once;  a new one ends the oldest
SESSION_HOURS = 8               # as long as a sign-in to the people's pool lasts


def _new_session(kvs, arn, user, groups, now, last=None):
    """A session's token, its key and what is kept, and the person's sessions to remove with it."""
    import hashlib
    import secrets
    token = 'aiabs_' + secrets.token_urlsafe(32)
    key = SESSION_KEY + hashlib.sha256(token.encode()).hexdigest()
    kept = {'user': user, 'groups': list(groups), 'until': min(now + SESSION_HOURS * 3600, int(last or 1 << 62)),
            'made': now, 'name': 'browser session'}
    mine = [(k, v) for k, v in sessions(kvs, arn) if v.get('user') == user]
    stale = [k for k, v in mine if v.get('until', 0) <= now]
    # At most SESSIONS_HELD at once, so a person cannot fill the store (security review of
    # 12 December 2026);  and a bounded number of deletions in one call to the store.
    live = sorted(((v.get('made', 0), k) for k, v in mine if v.get('until', 0) > now), reverse=True)
    stale += [k for _, k in live[SESSIONS_HELD - 1:]]
    return token, key, kept, stale[:40]


def start_session(kvs, arn, user, groups=(), now=None, signed=None, last=None):
    """
    A session for this person's browser:  a token of its own kind, which
    the door reads from the cookie SESSION_COOKIE as it reads an access
    token from a header.  The browser holds it in a cookie its pages'
    scripts cannot read;  the store keeps only its hash.  The person's
    sessions that have expired are removed at the same time.  Returns the
    token (for the cookie only) and the start of its hash (to end it by).
    last:  when the person's account ends, which the session does not outlast.
    """
    now = int(now or time.time())
    # The person's sessions are read and the new one written as one step:  the write is made
    # only if nothing else wrote since the read, and both are done again otherwise.  Without
    # that, sign-ins arriving together each saw room under the cap (found in review, 14 December 2026).
    for _ in range(8):
        etag = kvs.describe_key_value_store(KvsARN=arn)['ETag']
        # (And a sign-in from before the person's groups were changed starts nothing:  looked at
        # here, after the store's state is noted, so a change since refuses the write below.)
        if signed is not None and tool().too_old(kvs, arn, user, signed):
            raise tool().Stale(user)
        token, key, kept, stale = _new_session(kvs, arn, user, groups, now, last)
        try:
            kvs.update_keys(KvsARN=arn, IfMatch=etag, Puts=[{'Key': key, 'Value': json.dumps(kept, separators=(',', ':'))}],
                            Deletes=[{'Key': k} for k in stale])
        except Exception as e:
            if 'Conflict' not in type(e).__name__ and 'Conflict' not in str(e):
                raise
            time.sleep(0.3)
            continue
        return token, key[len(SESSION_KEY):len(SESSION_KEY) + SHOWN], kept['until']
    raise RuntimeError('the store kept changing under eight tries')


# The account page's own host name (security review of 12 December 2026, item 2).  The page
# is served on a host of its own, so that no script of the service's host (Firefly's among
# them) can reach into it;  but the browser's session is a cookie of the service's host,
# which the account host cannot set ("__Host-").  So the page asks here for a code good
# once and for a minute, and hands it to the service's host (/account/session), which
# redeems it for the session and sets the cookie.  The code is kept by its hash under "c-".
HANDOFF_KEY = 'c-'
HANDOFF_SECONDS = 60
CODE = re.compile(r'[A-Za-z0-9_-]{40,60}')


def start_handoff(kvs, arn, user, groups=(), now=None, signed=None, last=None):
    """
    A code good once, for HANDOFF_SECONDS, that becomes this person's session where it is redeemed.
    The code carries the time of the sign-in it was made from, for redeem() to hold against the
    person's mark (tools/access_token.py, STALE_PREFIX).
    """
    import hashlib
    import secrets
    now = int(now or time.time())
    code = secrets.token_urlsafe(32)
    key = HANDOFF_KEY + hashlib.sha256(code.encode()).hexdigest()
    kept = {'user': user, 'groups': list(groups), 'until': now + HANDOFF_SECONDS}
    if signed is not None:
        kept['signed'] = int(signed or 0)
    if last is not None:
        kept['last'] = int(last)
    stale, more = [], {}
    while True:                         # codes never redeemed go with the next one made
        page = kvs.list_keys(KvsARN=arn, **more)
        for item in page.get('Items', []):
            if item['Key'].startswith(HANDOFF_KEY):
                try:
                    if json.loads(item['Value']).get('until', 0) > now:
                        continue
                except ValueError:
                    pass
                stale.append(item['Key'])
        if not page.get('NextToken'):
            break
        more = {'NextToken': page['NextToken']}
    value = json.dumps(kept, separators=(',', ':'))
    if signed is None:
        tool().change(kvs, arn, puts=[(key, value)], deletes=stale[:40])
    else:
        tool().guarded(kvs, arn, user, signed,
                       lambda etag: kvs.update_keys(KvsARN=arn, IfMatch=etag, Puts=[{'Key': key, 'Value': value}],
                                                    Deletes=[{'Key': k} for k in stale[:40]]))
    return code


def redeem(kvs, arn, code, now=None):
    """
    Turn a handoff code into a session, once:  the code's key goes and the
    session's comes in one write to the store, made only if nothing else
    wrote since the code was read, so two redemptions cannot both succeed.
    Returns (token, the start of its hash, until, user), or None.
    """
    import hashlib
    if not isinstance(code, str) or not CODE.fullmatch(code):
        return None
    key = HANDOFF_KEY + hashlib.sha256(code.encode()).hexdigest()
    now = int(now or time.time())
    for _ in range(5):
        etag = kvs.describe_key_value_store(KvsARN=arn)['ETag']
        try:
            kept = json.loads(kvs.get_key(KvsARN=arn, Key=key)['Value'])
        except ValueError:
            return None
        except Exception as e:
            if 'NotFound' in type(e).__name__ or 'NotFound' in str(e):
                return None             # no such code, or already redeemed
            raise
        user = kept.get('user', '')
        if not isinstance(user, str) or not tool().USER.fullmatch(user):
            return None
        groups = [g for g in kept.get('groups') or [] if isinstance(g, str) and tool().GROUP.fullmatch(g)]
        if kept.get('until', 0) <= now:
            tool().change(kvs, arn, deletes=[key])
            return None
        # A code made from a sign-in that no longer speaks for the person becomes no session.  (A code
        # with no time is from before 15 December 2026, and is good unless the person has a mark at all.)
        if tool().too_old(kvs, arn, user, kept.get('signed', 0)):
            tool().change(kvs, arn, deletes=[key])
            return None
        last = kept.get('last')
        if last is not None and (not isinstance(last, (int, float)) or last <= now):
            tool().change(kvs, arn, deletes=[key])
            return None                 # the account ended in the minute since
        token, skey, skept, stale = _new_session(kvs, arn, user, groups, now, last)
        try:
            kvs.update_keys(KvsARN=arn, IfMatch=etag, Puts=[{'Key': skey, 'Value': json.dumps(skept, separators=(',', ':'))}],
                            Deletes=[{'Key': k} for k in [key] + stale])
        except Exception as e:
            if 'Conflict' not in type(e).__name__ and 'Conflict' not in str(e):
                raise
            time.sleep(0.5)
            continue
        return token, skey[len(SESSION_KEY):len(SESSION_KEY) + SHOWN], skept['until'], user
    raise RuntimeError('the store kept changing under five tries')


def redeemed(kvs, arn, code):
    """redeem() as the service's host answers it:  {"status", "body", "user", "note", "cookie"}."""
    got = redeem(kvs, arn, code)
    if not got:
        return {'status': 403, 'body': {'error': 'That sign-in code is not good:  sign in again.'}, 'user': '',
                'note': {'act': 'redeem', 'err': 'bad code'}, 'cookie': None}
    token, ident, until, user = got
    return {'status': 200, 'body': {'session': ident, 'until': until}, 'user': user,
            'note': {'act': 'redeem', 'id': ident}, 'cookie': cookie(token, until)}


def sessions(kvs, arn):
    """Every browser session the store holds:  [(key, what is kept of it)]."""
    out, more = [], {}
    while True:
        page = kvs.list_keys(KvsARN=arn, **more)
        for item in page.get('Items', []):
            if item['Key'].startswith(SESSION_KEY):
                try:
                    out.append((item['Key'], json.loads(item['Value'])))
                except ValueError:
                    out.append((item['Key'], {}))
        if not page.get('NextToken'):
            return out
        more = {'NextToken': page['NextToken']}


def end_session(kvs, arn, user, ident):
    """End one of this person's sessions, named by the start of its hash.  True if one was ended."""
    ident = str(ident or '').lower()
    if not re.fullmatch(r'[0-9a-f]{8,64}', ident):
        return False
    mine = [k for k, v in sessions(kvs, arn) if v.get('user') == user and k.startswith(SESSION_KEY + ident)]
    if len(mine) != 1:
        return False
    tool().change(kvs, arn, deletes=mine)
    return True


def cookie(token, until=None, now=None):
    """The Set-Cookie value:  the session, or (token None) its removal."""
    if token is None:
        return f'{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict'
    age = max(0, int(until - (now or time.time())))
    # Strict (security review of 12 December 2026, item 7;  Lax until then):  a link followed from
    # another site, a query in it among them, arrives without the session, so it cannot run as the
    # person.  The account host is the same site (caltech.edu), so the handoff still carries it.
    return f'{SESSION_COOKIE}={token}; Path=/; Max-Age={age}; HttpOnly; Secure; SameSite=Strict'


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


EXPIRED_KEPT = 7 * 86400        # an expired token stays listed on the page this long, then goes


def sweep(kvs, arn, user=None, now=None, most=40):
    """
    Remove tokens that expired more than EXPIRED_KEPT ago:  the person's, or
    (user None) anyone's.  Until 12 December 2026 nothing removed them
    (security review, item 5).  Returns how many went.
    """
    at = tool()
    now = now or time.time()
    gone = [k for k, kept in at.held(kvs, arn)
            if (user is None or kept.get('user') == user) and kept.get('until', 0) <= now - EXPIRED_KEPT][:most]
    if gone:
        at.change(kvs, arn, deletes=gone)
    return len(gone)


def act(kvs, arn, user, asked, groups=(), signed=None, last=None):
    """
    Do what the page asked, for this person.  Returns (status, answer).
    asked is the page's JSON:  {"action": "list"}, {"action": "make",
    "name": ..., "days": ...} or {"action": "revoke", "id": <hash start>}.
    """
    at = tool()
    action = asked.get('action') if isinstance(asked, dict) else None
    if action == 'list':
        return 200, {'user': user, 'groups': list(groups), 'tokens': theirs(kvs, arn, user), 'most': MOST_TOKENS,
                     'mostDays': at.MOST_DAYS, 'days': at.DAYS}
    if action == 'make':
        said = str(asked.get('name') or '')
        name = at.plain(said)
        try:
            days = int(at.DAYS if asked.get('days') in (None, '') else asked['days'])
        except (TypeError, ValueError):
            return 400, {'error': 'The days a token lasts must be a whole number.'}
        if not 1 <= days <= at.MOST_DAYS:
            return 400, {'error': f'A token lasts 1 to {at.MOST_DAYS} days.'}
        if not name:
            return 400, {'error': 'Give the token a name, so that you know it again (the laptop, a notebook, a script).'}
        if re.search(r'[<>]', name) or any(not c.isprintable() for c in said):
            return 400, {'error': 'A name may hold only printable characters, and not < or >.'}
        sweep(kvs, arn, user)
        if sum(not t['expired'] for t in theirs(kvs, arn, user)) >= MOST_TOKENS:
            return 400, {'error': f'You have {MOST_TOKENS} tokens in force, the most one person may hold.  Revoke one first.'}
        token = at.make(kvs, arn, user, list(groups), days, name, signed=signed, ends=last)
        # Requests at once could each have counted room (security review of 12 December 2026,
        # item 5):  count again with this one in, and take it back if the person is now over.
        mine = sorted((kept.get('made', 0), k) for k, kept in at.held(kvs, arn)
                      if kept.get('user') == user and kept.get('until', 0) > time.time())
        if len(mine) > MOST_TOKENS:
            at.change(kvs, arn, deletes=[at.key_of(token)])
            return 409, {'error': f'You have {MOST_TOKENS} tokens in force, the most one person may hold.  Revoke one first.'}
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


def keep(signed, asked, kvs, arn, cognito=None):
    """
    The whole of one request of the account page, done where the door's
    store may be written:  in the store keeper (deploy/panel/functions/
    keeper.py) since 12 December 2026, so that the TAP task itself may not
    write tokens (security review of 12 December 2026, item 3).  The person
    is who Cognito says holds the page's sign-in, asked here and not taken
    from the caller.  Returns {"status", "body", "user", "mfa", "note",
    "cookie"}, "cookie" the Set-Cookie value or None.
    """
    user, mfa, day = person(signed, cognito)
    if not user:
        return {'status': 401, 'body': {'error': 'Sign in again.'}, 'user': '', 'mfa': False,
                'note': {'err': 'not signed in'}, 'cookie': None}
    action = str(asked.get('action', ''))[:20] if isinstance(asked, dict) else ''
    out = {'user': user, 'mfa': mfa, 'cookie': None}
    # An account ends (David Imel, 16 December 2026).  The panel's timer switches it off within minutes
    # of its end;  until it has, and for an account nobody gave an end, nothing is made or shown here.
    # What takes away (revoke, endsession) is let through.
    last = ends(day)
    if action not in ('revoke', 'endsession') and (last is None or last <= time.time()):
        why = (f'Your account was good until {day}, and has ended.' if last else 'Your account has no end date, so it is not yet in order.')
        return dict(out, status=403, body={'error': why + '  To go on using it, write to the service\'s administrator.'},
                    note={'act': action, 'err': 'account ended' if last else 'account without an end'})
    # When the sign-in was made, by its own word (Cognito has vouched for the token whole):  whatever
    # it makes is held against the time the person's groups were last changed.
    try:
        at = int(claims(signed).get('iat') or 0)
    except (TypeError, ValueError):
        at = 0
    try:
        if action == 'session':
            # The browser's session:  the token goes in a cookie its pages cannot read, never in the body.
            token, ident, until = start_session(kvs, arn, user, groups_of(signed), signed=at, last=last)
            return dict(out, status=200, body={'session': ident, 'until': until}, note={'act': action, 'id': ident},
                        cookie=cookie(token, until))
        if action == 'handoff':
            # For the service's host, which sets the session's cookie (above, HANDOFF_KEY).
            return dict(out, status=200, body={'code': start_handoff(kvs, arn, user, groups_of(signed), signed=at, last=last)},
                        note={'act': action})
        if action == 'endsession':
            ended = end_session(kvs, arn, user, asked.get('id'))
            return dict(out, status=200, body={'ended': ended}, cookie=cookie(None),
                        note={'act': action, 'id': str(asked.get('id', ''))[:12]})
        status, body = act(kvs, arn, user, asked, groups_of(signed), signed=at, last=last)
    except tool().Stale:
        return dict(out, status=401, body={'error': 'Your groups have been changed since you signed in.  Sign in again.'},
                    note={'act': action, 'err': 'sign-in older than a change of groups'})
    if status == 200:
        body['mfa'] = mfa
        if last:
            body.update(goodUntil=day, ends=last)
    note = {'act': action}
    if status != 200:
        note['err'] = body.get('error', '')[:200]
    elif action in ('make', 'revoke'):
        note['id'] = body.get('id') or body.get('revoked')     # the hash's start, never the token
    return dict(out, status=status, body=body, note=note)


def through_keeper(name, signed, asked, lam=None, do=None):
    """
    Ask the store keeper, a function of the panel's stack (STORE_KEEPER),
    to do keep() for the page (or, with do={"do": "redeem", "code": ...},
    redeemed()).  The TAP task may call it and may not write the store.
    Raises on a failure to reach it.
    """
    if lam is None:
        import boto3
        from botocore.config import Config
        lam = boto3.client('lambda', config=Config(connect_timeout=5, read_timeout=30, retries={'max_attempts': 2}))
    r = lam.invoke(FunctionName=name, Payload=json.dumps(do or {'do': 'account', 'token': signed, 'asked': asked}).encode())
    out = json.loads(r['Payload'].read())
    if r.get('FunctionError') or not isinstance(out, dict) or 'status' not in out:
        raise RuntimeError(f'the store keeper failed: {str(out)[:300]}')
    return out
