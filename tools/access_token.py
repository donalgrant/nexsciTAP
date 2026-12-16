#!/usr/bin/env python
"""
Personal access tokens of the service:  make one, list them, revoke one.

A token is a random string with the prefix "aiab_".  A script sends it as
"Authorization: Bearer <token>", or as the password of HTTP Basic with any
user name.  The door of the service (the CloudFront function in
deploy/fargate/stack.yaml) looks up the token's SHA-256 in its key-value
store and, finding it unexpired, tells the service whose request it is.
The store holds the hash, the owner, the owner's groups, a name and the
expiry;  the token itself is shown once, here, and kept nowhere.

    access_token.py make USER [--groups a,b] [--days 30] [--name TEXT]
    access_token.py list [USER]
    access_token.py revoke HASH-PREFIX | --user USER

USER is an account, written like an email address.  The store is found by
its name (--store-name, default aiab-fargate-task-addresses) or given by
--store ARN.  A change is in force at the door within about a minute.
Needs boto3 with awscrt, and AWS credentials that may write the store.
"""
import argparse
import hashlib
import json
import re
import secrets
import sys
import time

MOST_KEYS = 50                  # keys in one write to the store (CloudFront's limit)
PREFIX = 't-'                   # a token's key in the store;  the tasks' addresses are the other keys
MOST_DAYS = 90                  # a token needs no second factor when it is used (David Imel, 16 December 2026;  366 before)
DAYS = 30                       # a token's life when none is asked for
USER = re.compile(r'[A-Za-z0-9._+-]+@[A-Za-z0-9.-]+')
GROUP = re.compile(r'[A-Za-z0-9_-]{1,40}')
MOST_GROUPS = 16                # a token's groups:  with the rest, well inside the store's 1 KB a value
MOST_VALUE = 1024               # bytes:  the most the door's store keeps under one key


def plain(text, most=60):
    """A name as it is kept:  one line of printable characters, spaces collapsed (security review of
    12 December 2026, item 5:  nothing that would act on the terminal of an administrator who lists it)."""
    return ' '.join(''.join(c for c in str(text) if c.isprintable()).split())[:most]


def shown(text):
    """For a terminal:  anything not printable written as an escape, never as itself."""
    return ''.join(c if c.isprintable() else c.encode('unicode_escape').decode() for c in str(text))


def key_of(token):
    return PREFIX + hashlib.sha256(token.encode()).hexdigest()


# For each person whose groups an administrator has changed, or who has been removed:  the time
# before which a sign-in no longer speaks for them.  A request the pool had vouched for just before
# such a change could write its token or session just after it, with the groups that were taken
# away (found by a reviewer that was not Claude, 14 December 2026).  So whatever makes a credential
# from a sign-in looks at this mark in the same step as it writes (guarded).  The door reads no
# such key.
STALE_PREFIX = 'r-'


class Stale(Exception):
    """The sign-in is from before the person's groups were changed:  they sign in again."""


def stale_key(user):
    return STALE_PREFIX + hashlib.sha256(user.encode()).hexdigest()


def stale_before(kvs, arn, user):
    """The time before which a sign-in of this person makes nothing (0:  no such time)."""
    try:
        return int(float(kvs.get_key(KvsARN=arn, Key=stale_key(user))['Value']))
    except ValueError:
        return 1 << 62                  # a mark that cannot be read lets nothing through
    except Exception as e:
        if 'NotFound' in type(e).__name__ or 'NotFound' in str(e):
            return 0
        raise


def too_old(kvs, arn, user, signed):
    """Is a sign-in of this time from before the person's mark?  (No mark:  no sign-in is.)"""
    mark = stale_before(kvs, arn, user)
    return bool(mark) and int(signed or 0) <= mark


def guarded(kvs, arn, user, signed, write, tries=8):
    """
    Make a credential for a sign-in of time `signed`:  write(etag) is called to do the one write to
    the store, with the store's state as it was before the person's mark was looked at, so a mark
    set since then refuses the write, and the look is made again.  Stale if the sign-in is too old.
    """
    for _ in range(tries):
        etag = kvs.describe_key_value_store(KvsARN=arn)['ETag']
        if too_old(kvs, arn, user, signed):
            raise Stale(user)
        try:
            return write(etag)
        except Exception as e:
            if 'Conflict' not in type(e).__name__ and 'Conflict' not in str(e):
                raise
            time.sleep(0.3)
    raise RuntimeError('the store kept changing under eight tries')


def change(kvs, arn, puts=(), deletes=()):
    """Write to the store, again if something else wrote first."""
    for _ in range(5):
        etag = kvs.describe_key_value_store(KvsARN=arn)['ETag']
        try:
            kvs.update_keys(KvsARN=arn, IfMatch=etag, Puts=[{'Key': k, 'Value': v} for k, v in puts],
                            Deletes=[{'Key': k} for k in deletes])
            return
        except Exception as e:
            if 'Conflict' not in type(e).__name__ and 'Conflict' not in str(e):
                raise
            time.sleep(1)
    raise RuntimeError('the store kept changing under five tries')


def held(kvs, arn):
    """Every token the store holds:  (key, what is kept of it)."""
    out, more = [], {}
    while True:
        page = kvs.list_keys(KvsARN=arn, **more)
        for item in page.get('Items', []):
            if item['Key'].startswith(PREFIX):
                try:
                    out.append((item['Key'], json.loads(item['Value'])))
                except ValueError:
                    out.append((item['Key'], {}))
        if not page.get('NextToken'):
            return out
        more = {'NextToken': page['NextToken']}


def make(kvs, arn, user, groups=(), days=DAYS, name='', now=None, signed=None, ends=None):
    """
    Make a token for the user and return it.  It cannot be had again.  signed:  the time of the
    sign-in it is made from (the account page's), or None for one an administrator makes by hand.
    ends:  when the person's account ends, which no token of theirs outlasts.
    """
    if not USER.fullmatch(user) or len(user) > 64:
        raise ValueError(f'not an account (written like an email address, at most 64 characters): {user!r}')
    groups = [g for g in groups if g]
    for g in groups:
        if not GROUP.fullmatch(g):
            raise ValueError(f'not a group name (letters, digits, _ and -): {g!r}')
    if len(groups) > MOST_GROUPS:
        raise ValueError(f'a token carries at most {MOST_GROUPS} groups')
    if not 1 <= days <= MOST_DAYS:
        raise ValueError(f'a token lasts 1 to {MOST_DAYS} days')
    now = int(now or time.time())
    token = 'aiab_' + secrets.token_urlsafe(32)
    kept = {'user': user, 'groups': groups, 'until': min(now + days * 86400, int(ends or 1 << 62)), 'made': now,
            'name': plain(name)}
    value = json.dumps(kept, separators=(',', ':'))
    if len(value.encode()) > MOST_VALUE:
        raise ValueError('the token\'s groups and name are too long for the store (1 KB a token)')
    if signed is None:
        change(kvs, arn, puts=[(key_of(token), value)])
    else:
        guarded(kvs, arn, user, signed,
                lambda etag: kvs.update_keys(KvsARN=arn, IfMatch=etag, Puts=[{'Key': key_of(token), 'Value': value}], Deletes=[]))
    return token


def revoke(kvs, arn, prefix=None, user=None):
    """Remove the one token whose hash starts so, or every token of a user.  Returns what went."""
    if user:
        gone = [(k, v) for k, v in held(kvs, arn) if v.get('user') == user]
    else:
        prefix = PREFIX + prefix.lower().removeprefix(PREFIX)
        if len(prefix) < len(PREFIX) + 8:
            raise ValueError('give at least eight characters of the hash')
        gone = [(k, v) for k, v in held(kvs, arn) if k.startswith(prefix)]
        if len(gone) > 1:
            raise ValueError('more than one token starts so;  give more of the hash')
    # CloudFront takes at most 50 keys in one write.  A person with more records than that
    # (expired ones count) could not be revoked at all (found in review, 14 December 2026).
    keys = [k for k, _ in gone]
    for i in range(0, len(keys), MOST_KEYS):
        change(kvs, arn, deletes=keys[i:i + MOST_KEYS])
    return gone


def show(key, kept, now=None):
    now = now or time.time()
    left = (kept.get('until', 0) - now) / 86400
    when = f'{left:.0f} days left' if left > 0 else 'EXPIRED'
    return (f"{key[len(PREFIX):len(PREFIX) + 12]}  {shown(kept.get('user', '?')):32s} {when:14s} "
            f"groups={shown(','.join(kept.get('groups', []))) or '-'}  {shown(kept.get('name', ''))}")


def store_arn(name):
    import boto3
    cf = boto3.client('cloudfront')
    for item in cf.list_key_value_stores().get('KeyValueStoreList', {}).get('Items', []):
        if item['Name'] == name:
            return item['ARN']
    raise SystemExit(f'no key-value store named {name}')


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--store', help='ARN of the key-value store')
    p.add_argument('--store-name', default='aiab-fargate-task-addresses')
    sub = p.add_subparsers(dest='what', required=True)
    m = sub.add_parser('make')
    m.add_argument('user')
    m.add_argument('--groups', default='')
    m.add_argument('--days', type=int, default=DAYS)
    m.add_argument('--name', default='')
    ls = sub.add_parser('list')
    ls.add_argument('user', nargs='?')
    r = sub.add_parser('revoke')
    r.add_argument('hash', nargs='?')
    r.add_argument('--user')
    a = p.parse_args(argv)

    import boto3
    arn = a.store or store_arn(a.store_name)
    kvs = boto3.client('cloudfront-keyvaluestore', region_name='us-east-1')
    try:
        if a.what == 'make':
            token = make(kvs, arn, a.user, a.groups.split(','), a.days, a.name)
            print(token)
            print(f'For {a.user}, {a.days} days.  Shown this once;  the service keeps only its hash '
                  f'({key_of(token)[len(PREFIX):len(PREFIX) + 12]}...).', file=sys.stderr)
        elif a.what == 'list':
            for key, kept in sorted(held(kvs, arn), key=lambda kv: (kv[1].get('user', ''), kv[1].get('made', 0))):
                if not a.user or kept.get('user') == a.user:
                    print(show(key, kept))
        else:
            if not a.hash and not a.user:
                raise ValueError('give the start of a hash, or --user')
            gone = revoke(kvs, arn, a.hash, a.user)
            for key, kept in gone:
                print('revoked', show(key, kept))
            if not gone:
                print('nothing to revoke', file=sys.stderr)
    except ValueError as e:
        raise SystemExit(str(e))


if __name__ == '__main__':
    main()
