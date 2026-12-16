"""
Who the portal asks for, as the proxy in front signed it.

Firefly sits beside this service and asks it for all of its users.  It passes on
the name and groups that the proxy gave it, and until 15 December 2026 they were
taken on its word:  whoever controlled Firefly's container could have named
anyone, and read their private tables.  Now the proxy signs them
(deploy/fargate/njs/statement.js) with a key this server has and Firefly has not:

    v1;<name>;<groups>;<until>;<HMAC-SHA256 of all before this semicolon, in hex>

The name is an account or an address, the groups are names between commas, and
`until` is the second at which the statement ends, a whole hour at most three
hours off.  None of them can hold a semicolon, so there is one way to read it.
"""

import hmac
import re

MOST = 3 * 3600                 # the longest life the proxy gives a statement
FORM = re.compile(r'(v1;([A-Za-z0-9.@_+-]{1,64});([A-Za-z0-9_,-]{0,1000});([1-9][0-9]{9}));([0-9a-f]{64})')
KEY = re.compile(r'[A-Za-z0-9_-]{32,200}')


class NotBelieved(ValueError):
    """Why a statement says nothing.  Never holds any of the statement."""


def read(sent, key, now):
    """
    (name, groups) of the one statement in `sent`, the values of every header of its name.

    Raises NotBelieved for none, for more than one, and for one that is not whole, not the
    proxy's or not of this time.  What a name or a group may be is for the caller to say;
    that they are what the proxy wrote is said here.
    """
    if not sent:
        raise NotBelieved('it came without a statement of whom it is for')
    if len(sent) > 1:
        raise NotBelieved('it came with more than one statement')
    m = FORM.fullmatch(sent[0])
    if not m:
        raise NotBelieved('its statement is not well formed')
    body, name, groups, until, mac = m.groups()
    if not hmac.compare_digest(hmac.new(key, body.encode('ascii'), 'sha256').hexdigest(), mac):
        raise NotBelieved("its statement is not the proxy's")
    if int(until) <= now:
        raise NotBelieved('its statement has expired')
    if int(until) > now + MOST + 60:
        raise NotBelieved('its statement ends too far in the future')
    return name, groups
