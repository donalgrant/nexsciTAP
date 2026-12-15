# Copyright (c) 2020, Caltech IPAC.
# This code is released with a BSD 3-clause license. License information is at
#   https://github.com/Caltech-IPAC/nexsciTAP/blob/master/LICENSE

"""
Serve nexsciTAP from a pre-loaded process that forks once per request.

    python -m TAP.forkserver --conf TAP.conf [--host 127.0.0.1] [--port 8080]
                             [--user www-data] [--max-children 16]

Under a web server's CGI interface every request starts a new Python
interpreter and imports the whole service again (astropy alone takes several
tenths of a second), which dominates the response time of small queries.

This server imports everything once.  Each request is then handled in a child
made with fork(), which starts with the modules already loaded and otherwise
runs exactly the code a CGI request runs (TAP.tap.Tap):  the child gets the
CGI environment variables, the request body on standard input, and the client
connection as standard output, so the service's own HTTP response ("nph"
output) goes straight to the client.

The parent never opens a database connection and never starts a thread, so
fork() is safe.  A child serves one request and exits, so nothing a request
does can leak into the next one.

The TAP endpoints appear under /TAP, and files in TAP_WORKDIR are served under
TAP_WORKURL, except uploaded tables (upload_*.vot) and the service's own
bookkeeping files, which stay private.

CLIENT_LIMIT in the configuration's [WEB] section is the most requests one
client may have in progress at once; one more is refused with status 429 and
a Retry-After header, so that a single client cannot take every place and
shut the others out.  A client is the address the connection comes from, or,
behind a reverse proxy, the value of the header named by CLIENT_HEADER, which
the proxy must set itself (never pass on what the client sent).  Addresses in
UNLIMITED_CLIENTS are exempt.

TOTAL_LIMIT is the most requests in progress from all clients together; one
more is refused the same way.  It should be below --max-children, beyond which
requests wait unanswered, health checks among them.  The clients named in
TOTAL_EXEMPT (default "health", the name a container's own health check
gives itself) are neither counted nor refused.

STOP_ABANDONED=on stops a query whose client has closed the connection
before the answer was ready (it gave up, or a proxy in front timed out).
The server must then be behind a proxy that keeps the connection open while
it waits, as nginx does;  a client that closes its sending side as soon as
it has sent the request would be taken for gone.

There is no TLS and no authentication:  run it behind a reverse proxy.
"""

import argparse
import fnmatch
import grp
import hmac
import http.server
import json
import mimetypes
import os
import pwd
import re
import shutil
import signal
import socket
import socketserver
import struct
import sys
import tempfile
import time
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit
from xml.sax.saxutils import escape as _xml_escape

PRIVATE_FILES = ('upload_*.vot', 'worker', 'abort')


def _groups(said):
    """
    The groups a header names:  whole names between commas, each a well-formed one, and no
    others.  A name that is not well formed names no group;  it used to be read for the
    well-formed pieces in it, so "team.g" made its holder a member of "g" (review of
    13 December 2026).
    """
    return [g for g in (part.strip() for part in (said or '').split(',')) if re.fullmatch(r'[A-Za-z0-9_-]{1,40}', g)]

# How long the address of an image's picture, as its links give it, may be used by whoever holds it
# (Handler._preview_sig):  long enough for a portal's download to fetch it after reading the links.
PREVIEW_SIG_SECONDS = 15 * 60
PREVIEW_KEY_DAYS = 7        # the key that signs them is changed this often (the one before is read for an hour more)

# Imported on demand by the service; loading them here keeps that cost out of
# the requests.  Missing optional packages are skipped.
PRELOAD = ('duckdb', 'numpy', 'pyarrow', 'astropy.units', 'astropy.io.votable',
           'astropy_healpix', 'lxml.etree', 'ipaddress', 'http.client', 'ssl')

_tap = None
_cgi = None
_volume = None


def preload():
    """Import the service and its lazy dependencies in the parent."""

    global _tap, _cgi, _volume

    # TAP.tap parses a CGI form when it is imported.  Give it an empty one
    # so the import neither reads standard input nor the command line.
    os.environ['REQUEST_METHOD'] = 'GET'
    os.environ['QUERY_STRING'] = ''

    import cgi

    from TAP import tap, volume

    from TAP import datafiles
    if datafiles.configured():
        try:
            datafiles.client()          # made here, so that no request pays for the import
        except Exception as e:
            sys.stderr.write(f'data files: no client: {e!r}\n')

    _tap, _cgi, _volume = tap, cgi, volume

    for name in PRELOAD:
        try:
            __import__(name)
        except ImportError:
            pass

    # The service reads its own job status documents, which are XML, with
    # BeautifulSoup's HTML parser, and its tag look-ups rely on what that
    # parser does to the names.  BeautifulSoup says so in seven lines of
    # warning each time anyone looks at a job, which buries the server's log.
    try:
        import warnings

        from bs4 import XMLParsedAsHTMLWarning
        warnings.filterwarnings('ignore', category=XMLParsedAsHTMLWarning)
    except ImportError:
        pass


# A job's own record:  /async/<job>, and its phase, error, results list and the like.
# Not the list of jobs, and not a result file (those are served from the work area).
JOB_STATUS = re.compile(r'/async/[A-Za-z0-9_.-]+(/(phase|error|quote|executionduration|destruction|owner|parameters|results))?/?$')


SIA_MOST = 64 * 1024                # bytes of an image request sent as a form
FORM_MOST = 2 * 1024 * 1024         # bytes of a request body that is not a multipart upload
FORM_FIELDS = 100                   # fields in one request
HARD_LIMIT = int(os.environ.get('TAP_HARD_LIMIT', '3600') or 0)     # seconds one request's process may live; 0: no limit
SOCKET_WAIT = 120                   # seconds a send or receive may make no progress
# Bytes of data one request's process may hold (TAP_PROCESS_MEMORY, written like 2GB; unset or 0: no limit).
PROCESS_MEMORY = 0


class Handler(http.server.BaseHTTPRequestHandler):

    def setup(self):
        # A client that stops reading its answer, or stops sending its
        # request, would otherwise hold one of the server's processes for as
        # long as it liked.  Set on the socket itself, so that it also holds
        # for the copy of it that is standard output.
        try:
            wait = struct.pack('ll', SOCKET_WAIT, 0)
            self.request.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, wait)
            self.request.setsockopt(socket.SOL_SOCKET, socket.SO_RCVTIMEO, wait)
        except OSError:
            pass
        super().setup()

    conf = ''
    workdir = ''
    workurl = '/workspace'
    own_hosts = ()          # the names this service is reached by:  a file addressed there under /data/ is ours

    # Seconds a request may take to arrive; large uploads over slow links.
    timeout = 900

    client_header = ''
    user_header = ''
    proxy_secret = ''       # what only the proxy in front sends (PROXY_SECRET_FILE);  '' asks nothing
    client_limit = 0
    unlimited_clients = ()
    shared_clients = ()
    shared_client_limit = 0
    shared_user_limit = 0
    volume_limit = 0
    shared_volume_limit = 0
    total_limit = 0
    total_exempt = ('health',)
    total_volume_limit = 0
    dldir = ''
    stop_abandoned = False
    rundir = ''
    _place = None
    _user_place = None
    _why = ''

    def _client(self):
        """Who is asking: the proxy's word for it if configured, else the peer address."""
        named = self.headers.get(self.client_header, '') if self.client_header else ''
        # (Not '..' or the like:  the name becomes a directory's.)
        named = re.sub(r'[^0-9A-Za-z.:_-]', '', named.split(',')[-1])[:64].strip('.')
        client = named or self.client_address[0]
        global _FOR, _FROM
        # A request with a good access token is its owner's, whatever address
        # it came from:  the door names the owner (the proxy's word, as the
        # address is).  An owner is an account, written like an email address,
        # so it is never an address or one of the names with rules of their own.
        said = self.headers.get(self.user_header, '') if self.user_header else ''
        owner = re.sub(r'[^0-9A-Za-z.@_+-]', '', said)[:64].strip('.')
        # Which private tables this request may see (TAP/duckdbsupport.py reads these):  the
        # groups the door named with the owner, and from nowhere else;  everything for the
        # control panel's own questions, unless it asks as nobody (its canary's check that a
        # private table is hidden).  The door removes all three headers from what a client sends.
        os.environ.pop('TAP_GROUPS', None)
        os.environ.pop('TAP_SEE_ALL', None)
        if '@' in owner and owner == said.strip() and client not in self.shared_clients:
            _FROM, client = client, owner
            groups = _groups(self.headers.get('X-Groups', ''))
            os.environ['TAP_GROUPS'] = ','.join(sorted(set(groups))[:20])
        elif client == 'panel' and not self.headers.get('X-Panel-Anonymous'):
            os.environ['TAP_SEE_ALL'] = '1'
        _FOR = self._user(client)       # for the record of the request (log_query)
        # Through a portal (AUTH-DESIGN.md, phase 3):  the groups of the signed-in person it
        # asks for, which the proxy in front of Firefly took from the door and Firefly's adapter
        # passes on (deploy/fargate/firefly-adapter).  Read from a shared client only, and only
        # with an account named:  a person browsing anonymously has their address as their name.
        if client in self.shared_clients and '@' in _FOR:
            groups = _groups(self.headers.get('X-Portal-Groups', ''))
            os.environ['TAP_GROUPS'] = ','.join(sorted(set(groups))[:20])
        return client

    def _user(self, client):
        """
        Which of a shared client's users this request is for, or ''.

        A portal beside this service asks for all its users from one
        address.  Firefly passes on, as a bearer credential, whatever the
        proxy in front of it wrote in X-Forwarded-User (its bundled header
        adapter;  tried 11 December 2026), and the proxy writes the
        viewer's address there.  So the name is the proxy's word, as the
        client's is, and it is read only from a shared client:  from any
        other, an Authorization header says nothing here.
        """
        if client not in self.shared_clients:
            return ''
        said = self.headers.get('Authorization', '') or ''
        if said[:7].lower() != 'bearer ':
            return ''
        # (As for a client:  the name becomes a directory's.)
        user = re.sub(r'[^0-9A-Za-z.:@_+-]', '', said[7:].strip())[:64].strip('.')
        if user in self.shared_clients or user in self.unlimited_clients or user in self.total_exempt:
            return ''                   # a user is never one of the names that have rules of their own
        return user

    def _limit(self, client):
        """Requests this client may have in progress at once (0: no limit)."""
        if client in self.unlimited_clients:
            return 0
        if client in self.shared_clients:
            # An address many users share (a portal beside this service):
            # its own limit, for all of them together.
            return self.shared_client_limit
        return self.client_limit

    def _admit(self, client):
        """Take a place for this request, unless the client has its share already."""
        limit = self._limit(client)
        total = 0 if (client in self.total_exempt or client in self.unlimited_clients) else self.total_limit
        if limit <= 0 and total <= 0:
            return True

        # One file per request in progress, named by its process.
        places = os.path.join(self.rundir, client.replace(':', '_'))
        os.makedirs(places, exist_ok=True)
        mine = os.path.join(places, str(os.getpid()))
        with open(mine, 'w'):
            pass

        def held_in(folder):
            n = 0
            try:
                names = os.listdir(folder)
            except OSError:
                return 0
            for name in names:
                try:
                    os.kill(int(name), 0)
                    n += 1
                except (OSError, ValueError):
                    try:                    # that request is over
                        os.remove(os.path.join(folder, name))
                    except OSError:
                        pass
            return n

        if limit > 0 and held_in(places) > limit:
            os.remove(mine)
            Handler._why = 'client'
            return False

        if total > 0:
            everyone = sum(held_in(os.path.join(self.rundir, d)) for d in os.listdir(self.rundir)
                           if d.replace('_', ':') not in self.total_exempt and d not in self.total_exempt)
            if everyone > total:
                os.remove(mine)
                Handler._why = 'total'
                return False

        # One of a portal's users has a share of the portal's places, so
        # that one user's searches cannot take them all from the others.
        user = self._user(client)
        if user and self.shared_user_limit > 0:
            theirs = os.path.join(self.rundir.rstrip(os.sep) + '-users', user.replace(':', '_'))
            os.makedirs(theirs, exist_ok=True)
            second = os.path.join(theirs, str(os.getpid()))
            with open(second, 'w'):
                pass
            if held_in(theirs) > self.shared_user_limit:
                os.remove(second)
                os.remove(mine)
                Handler._why = 'user'
                return False
            Handler._user_place = second

        Handler._place = mine
        return True

    def _admit_download(self, client):
        """
        Take a place for a file fetched from the work area, unless the client
        has as many downloads in progress as it may have requests.  A
        download is held for as long as its reader cares to take, so without
        this one client could hold every process the server has (found in
        review, 23 November 2026).  Counted apart from the client's requests:
        a client fetching results is not thereby refused its next query.
        """
        limit = self._limit(client)
        if limit <= 0 or not self.dldir:
            return True
        places = os.path.join(self.dldir, client.replace(':', '_'))
        os.makedirs(places, exist_ok=True)
        mine = os.path.join(places, str(os.getpid()))
        with open(mine, 'w'):
            pass
        held = 0
        for name in os.listdir(places):
            try:
                os.kill(int(name), 0)
                held += 1
            except (OSError, ValueError):
                try:
                    os.remove(os.path.join(places, name))
                except OSError:
                    pass
        if held > limit:
            os.remove(mine)
            return False
        Handler._place = mine
        return True

    def _volume_limit(self, client):
        """Bytes this client may be sent in a day (0: no limit)."""
        if client in self.unlimited_clients:
            return 0
        if client in self.shared_clients:
            return self.shared_volume_limit
        return self.volume_limit

    def _over_volume(self, client):
        """True, with the refusal sent, if the client has had its day's volume."""
        if client in self.unlimited_clients or client in self.total_exempt:
            return False
        # Everyone together first:  the caps by client bound what one
        # address is sent, and any number of addresses is any volume.
        if self.total_volume_limit > 0:
            try:
                had, wait = _volume.used(self.workdir, _volume.EVERYONE)
            except Exception as e:                  # a count that cannot be read refuses nobody
                sys.stderr.write(f'volume not read: {e!r}\n')
                had, wait = 0, 0
            if had >= self.total_volume_limit:
                soon = f'{wait // 3600 + 1} hours' if wait >= 5400 else f'{max(1, wait // 60)} minutes'
                body = (f'This service sends at most {_volume.show_size(self.total_volume_limit)} in a day to all '
                        f'its users together, and has sent {_volume.show_size(had)} in the last day.  '
                        f'Try again in about {soon}.\n')
                self._refuse(body, wait, status=503)
                return True
        # One of a portal's users is held to what any one client is, by
        # the same count:  the person at an address is one client, through
        # the portal or beside it.
        user = self._user(client)
        if user and self.volume_limit > 0:
            try:
                had, wait = _volume.used(self.workdir, user)
            except Exception as e:
                sys.stderr.write(f'volume not read: {e!r}\n')
                had, wait = 0, 0
            if had >= self.volume_limit:
                soon = f'{wait // 3600 + 1} hours' if wait >= 5400 else f'{max(1, wait // 60)} minutes'
                self._refuse(f'This service sends one client at most {_volume.show_size(self.volume_limit)} in a day, '
                             f'and {user} has been sent {_volume.show_size(had)} in the last day.  '
                             f'Try again in about {soon}.\n', wait)
                return True
        limit = self._volume_limit(client)
        if limit <= 0:
            return False
        try:
            had, wait = _volume.used(self.workdir, client)
        except Exception as e:                      # a count that cannot be read refuses nobody
            sys.stderr.write(f'volume not read: {e!r}\n')
            return False
        if had < limit:
            return False
        who = 'this portal, for all its users,' if client in self.shared_clients else client
        soon = f'{wait // 3600 + 1} hours' if wait >= 5400 else f'{max(1, wait // 60)} minutes'
        body = (f'This service sends one client at most {_volume.show_size(limit)} in a day, and {who} '
                f'has been sent {_volume.show_size(had)} in the last day.  Try again in about {soon}.\n').encode()
        self._refuse(body, wait)
        return True

    def _refuse(self, message, wait, status=429):
        """Answer 429 (or the status given) with the message as a DALI error document.

        TAP clients read an error from a VOTable whose QUERY_STATUS is ERROR
        and show its text;  given plain text they show only the status, or
        fail on the parse.  The message stays readable to a person with curl.
        """
        if isinstance(message, bytes):
            message = message.decode()
        body = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                '<VOTABLE version="1.3" xmlns="http://www.ivoa.net/xml/VOTable/v1.3">\n'
                '<RESOURCE type="results">\n'
                '<INFO name="QUERY_STATUS" value="ERROR">\n'
                + _xml_escape(message.strip()) +
                '\n</INFO>\n</RESOURCE>\n</VOTABLE>\n').encode()
        self.send_response(status)
        if wait is not None:
            self.send_header('Retry-After', str(wait))
        self.send_header('Content-Type', 'application/x-votable+xml')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _sent(self, client, sent):
        """Write down what the client was sent, where a cap on it is in force."""
        if not sent or client in self.unlimited_clients or client in self.total_exempt:
            return
        try:
            if self._volume_limit(client) > 0:
                _volume.add(self.workdir, client, sent)
            user = self._user(client)
            if user and self.volume_limit > 0:
                _volume.add(self.workdir, user, sent)
            if self.total_volume_limit > 0:
                _volume.add(self.workdir, _volume.EVERYONE, sent)
        except Exception as e:                      # a count, never a reason to fail
            sys.stderr.write(f'volume not written: {e!r}\n')

    def _admit_image(self):
        """
        Take one of the few places for a cutout or a preview being made, all
        clients together (IMAGE_LIMIT;  default 4, 0 for no limit).  Each
        holds up to twice the bytes it reads and a connection to the archive
        that has the image, so a dozen at once, which the limit on requests
        allows, is more than the task's memory and more than is fair to that
        archive (security review, 11 December 2026).  False if none is free.
        """
        try:
            limit = int(os.environ.get('IMAGE_LIMIT', '') or 4)
        except ValueError:
            limit = 4
        if limit <= 0 or not self.rundir:
            return True
        places = self.rundir.rstrip(os.sep) + '-images'
        os.makedirs(places, exist_ok=True)
        mine = os.path.join(places, str(os.getpid()))
        with open(mine, 'w'):
            pass
        held = 0
        for name in os.listdir(places):
            try:
                os.kill(int(name), 0)
                held += 1
            except (OSError, ValueError):
                try:                                # that request is over
                    os.remove(os.path.join(places, name))
                except OSError:
                    pass
        if held > limit:
            os.remove(mine)
            return False
        self._image_place = mine
        return True

    def _release(self):
        if getattr(self, '_image_place', None):
            try:
                os.remove(self._image_place)
            except OSError:
                pass
        if self._place:
            try:
                os.remove(self._place)
            except OSError:
                pass
        if self._user_place:
            try:
                os.remove(self._user_place)
            except OSError:
                pass

    def do_GET(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def do_DELETE(self):
        self._dispatch()

    def _through_the_front_door(self):
        """
        True if this request came through the proxy, or no proxy is asked for.

        Firefly sits beside this server and fetches a table from any address
        its user gives it, this server's own port among them, so a request
        sent straight to the port came as the portal with nobody named, past
        that user's own limits (security review of 12 December 2026, item 4).
        The proxy now sends a secret made fresh for each task, in a volume
        Firefly's container does not have;  anything without it is refused.
        """
        if not self.proxy_secret:
            return True
        said = self.headers.get('X-Proxy-Secret', '') or ''
        if hmac.compare_digest(said.encode(), self.proxy_secret.encode()):
            return True
        self._refuse('This service is reached only through its front door.', None, 403)
        return False

    def do_HEAD(self):
        if not self._through_the_front_door():
            return
        path = urlsplit(self.path).path
        if path.startswith(self.workurl + '/'):
            return self._static(unquote(path[len(self.workurl) + 1:]), body=False)
        if path.startswith('/data/'):
            return self._data(unquote(path[len('/data/'):]), body=False)
        self.send_error(405)

    def log_message(self, fmt, *args):
        # Not a picture's signature:  whoever reads the log within its time would hold a
        # working address of a private image (found in review, 14 December 2026).
        line = re.sub(r'(?i)([?&]SIG=)[^&\s"]+', r'\1-', fmt % args)
        sys.stderr.write('%s - - [%s] %s\n' % (self.address_string(),
                         self.log_date_time_string(), line))
        sys.stderr.flush()

    def _dispatch(self):
        if not self._through_the_front_door():
            return
        parts = urlsplit(self.path)
        path = parts.path

        if path.startswith(self.workurl + '/'):
            return self._static(unquote(path[len(self.workurl) + 1:]))

        if path == '/TAP' or path.startswith('/TAP/'):
            return self._tap(path[len('/TAP'):], parts.query)

        if path.startswith('/data/') and self.command == 'GET':
            return self._data(unquote(path[len('/data/'):]))

        if path.startswith('/sia/'):
            return self._sia(path[len('/sia'):].rstrip('/'), parts.query)

        if path.startswith('/soda/'):
            return self._soda(path[len('/soda'):].rstrip('/'), parts.query)

        if path.startswith('/datalink/'):
            return self._datalink(path[len('/datalink'):].rstrip('/'), parts.query)

        if path.startswith('/preview/'):
            return self._preview(path[len('/preview'):].rstrip('/'), parts.query)

        if path == '/account/api':
            return self._account()

        if path == '/account/session':
            return self._session()

        self.send_error(404)

    def _account(self):
        """
        The account page's questions (TAP/account.py):  a signed-in person's
        own access tokens.  The person is who Cognito says holds the page's
        sign-in;  nothing the door or the proxy says names them here.
        """
        from TAP import account
        started = time.time()
        addr = self._client()           # the address (or the door's account), for the record

        def answer(status, out, who='', note=None, set_cookie=None):
            global _FROM
            body = json.dumps(out).encode()
            try:
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                if set_cookie:
                    self.send_header('Set-Cookie', set_cookie)
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                self.close_connection = True
            if who and who != addr:
                _FROM = addr                # the record keeps the address beside the person
            log_query(self.command, '/account/api', who or addr, started, 0, None, False,
                      sent=len(body), note=note)

        if self.command != 'POST':
            return self.send_error(405)
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            length = -1
        if not 0 < length <= 16384:
            return answer(400, {'error': 'The page sent nothing this service can read.'})
        if HARD_LIMIT > 0:
            signal.alarm(60)
        try:
            asked = json.loads(self.rfile.read(length))
        except ValueError:
            return answer(400, {'error': 'The page sent nothing this service can read.'})
        signed = self.headers.get(account.HEADER, '')
        keeper = os.environ.get('STORE_KEEPER', '')
        arn = os.environ.get('ADDRESS_STORE', '')
        if not keeper and not arn:
            user, _ = account.who(signed)
            if not user:
                return answer(401, {'error': 'Sign in again.'}, note={'err': 'not signed in'})
            return answer(503, {'error': 'Access tokens are not kept by this deployment.'}, user)
        action = str(asked.get('action', ''))[:20] if isinstance(asked, dict) else ''
        try:
            if keeper:
                # The store keeper writes the door's store and asks Cognito who this is;  this task
                # may not write the store (security review of 12 December 2026, item 3).
                out = account.through_keeper(keeper, signed, asked)
            else:
                import boto3
                kvs = boto3.client('cloudfront-keyvaluestore', region_name='us-east-1')
                out = account.keep(signed, asked, kvs, arn)
        except Exception as e:
            sys.stderr.write(f'account: {action} failed: {e!r}\n')
            return answer(503, {'error': 'The tokens could not be reached.  Try again shortly.'}, '',
                          {'act': action, 'err': 'store'})
        answer(out['status'], out['body'], out.get('user') or '', out.get('note'), out.get('cookie'))

    def _session(self):
        """
        The browser's session, set on the service's host for the account page,
        which has a host of its own (ACCOUNT_HOST;  security review of 12 December
        2026, item 2).  The page, signed in, gets a code good once (TAP/account.py,
        "handoff") and posts it here from its own host;  this sets the session's
        cookie.  Or it posts "end", and the cookie goes.  Only the account host's
        own page may ask:  the browser names it in Origin, which no other page can
        forge, so another site cannot sign a person's browser in as someone else.
        """
        from TAP import account
        started = time.time()
        addr = self._client()
        host = os.environ.get('ACCOUNT_HOST', '')
        origin = f'https://{host}'

        def answer(status, out, who='', note=None, cookie=None):
            global _FROM
            body = json.dumps(out).encode()
            try:
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                if self.headers.get('Origin') == origin:
                    self.send_header('Access-Control-Allow-Origin', origin)
                    self.send_header('Access-Control-Allow-Credentials', 'true')
                self.send_header('Vary', 'Origin')
                if cookie:
                    self.send_header('Set-Cookie', cookie)
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                self.close_connection = True
            if who and who != addr:
                _FROM = addr
            log_query(self.command, '/account/session', who or addr, started, 0, None, False,
                      sent=len(body), note=note)

        if not host:
            return self.send_error(404)
        if self.command != 'POST':
            return self.send_error(405)
        if self.headers.get('Origin') != origin:
            return answer(403, {'error': 'Only the account page may ask this.'}, note={'err': 'origin'})
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            length = -1
        if not 0 < length <= 1024:
            return answer(400, {'error': 'Nothing this service can read.'})
        asked = dict(parse_qsl(self.rfile.read(length).decode('latin-1')))
        if asked.get('end') == '1':
            return answer(200, {'ended': True}, note={'act': 'end'}, cookie=account.cookie(None))
        code = asked.get('code', '')
        keeper = os.environ.get('STORE_KEEPER', '')
        arn = os.environ.get('ADDRESS_STORE', '')
        try:
            if keeper:
                out = account.through_keeper(keeper, '', {}, do={'do': 'redeem', 'code': code})
            elif arn:
                import boto3
                out = account.redeemed(boto3.client('cloudfront-keyvaluestore', region_name='us-east-1'), arn, code)
            else:
                return answer(503, {'error': 'Sessions are not kept by this deployment.'})
        except Exception as e:
            sys.stderr.write(f'account: redeem failed: {e!r}\n')
            return answer(503, {'error': 'The sign-in could not be finished.  Try again shortly.'}, note={'act': 'redeem', 'err': 'store'})
        answer(out['status'], out['body'], out.get('user') or '', out.get('note'), out.get('cookie'))

