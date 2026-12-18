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
import fcntl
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

from TAP import statement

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
    viewer_key = b''        # what the proxy signs the portal's word with (VIEWER_KEY_FILE);  b'' takes it unsigned
    unbelieved = None       # a file every request's process shares:  when one was last said not to be believed
    _judged = None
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
    download_limit = None       # files sent at once to all clients together (None:  half of total_limit)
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
            groups = _groups(self._portal_says()[1])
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
        other, an Authorization header says nothing here.  With a key
        (VIEWER_KEY_FILE) it is not read at all:  see _portal_says.
        """
        if client not in self.shared_clients:
            return ''
        # (As for a client:  the name becomes a directory's.)
        user = re.sub(r'[^0-9A-Za-z.:@_+-]', '', self._portal_says()[0])[:64].strip('.')
        if user in self.shared_clients or user in self.unlimited_clients or user in self.total_exempt:
            return ''                   # a user is never one of the names that have rules of their own
        return user

    def _portal_says(self):
        """
        (name, groups) of the person a shared client asks for, as text not yet judged.

        With a key, from the statement the proxy signed (TAP/statement.py) and from nothing
        else:  the bearer name and X-Portal-Groups are the portal's own word, and whoever
        controls the portal could write any.  Without a statement to be believed the request
        is the portal's with nobody named, which sees public tables only.  Settled once for a
        request, so that a statement that ends while it runs does not change whose it is.
        """
        if not self.viewer_key:
            said = self.headers.get('Authorization', '') or ''
            return (said[7:].strip() if said[:7].lower() == 'bearer ' else ''), self.headers.get('X-Portal-Groups', '')
        if self._judged is None:
            try:
                self._judged = statement.read(self.headers.get_all('X-Portal-Statement') or [], self.viewer_key, time.time())
            except statement.NotBelieved as e:
                self._judged = ('', '')
                self._say_unbelieved(str(e))
        return self._judged

    def _say_unbelieved(self, why):
        """
        A line in the log, at most one a minute from all the requests together.  Each request
        is a process of its own, so the time of the last is kept in a file they share, under a
        lock that goes with the process that holds it.
        """
        if self.unbelieved is not None:
            try:
                fd = self.unbelieved.fileno()
                fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    last = float(os.pread(fd, 32, 0) or 0)
                    if 0 <= time.time() - last < 60:
                        return
                    os.pwrite(fd, b'%-31.3f' % time.time(), 0)
                finally:
                    fcntl.lockf(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                return                  # another request is saying it
            except (OSError, ValueError):
                pass                    # better said too often than not at all
        sys.stderr.write(f'portal: a request was taken as nobody\'s:  {why}\n')
        sys.stderr.flush()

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
        # (A portal user's own share is a limit too:  until 14 December 2026 a portal with no
        # limit of its own, and none in all, returned here before its users' was looked at.)
        if limit <= 0 and total <= 0 and not (self.shared_user_limit > 0 and self._user(client)):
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

    def _download_total(self, client):
        """
        Files this server sends at once, to all clients together (0: no limit):
        TOTAL_DOWNLOADS, or half of TOTAL_LIMIT.  Each client's own count of
        downloads bounded that client;  nothing bounded them all, and enough
        clients fetching slowly held every process the server has (found by
        a reviewer that was not Claude, 14 December 2026).
        """
        if client in self.total_exempt or client in self.unlimited_clients:
            return 0
        if self.download_limit is not None:
            return self.download_limit
        return max(2, self.total_limit // 2) if self.total_limit > 0 else 0

    def _admit_download(self, client):
        """
        Take a place for a file fetched from the work area, unless the client
        has as many downloads in progress as it may have requests, or one of a
        portal's users has their share, or the server is sending as many as it
        sends at once.  A download is held for as long as its reader cares to
        take, so without this one client could hold every process the server
        has (found in review, 23 November 2026).  Counted apart from requests:
        a client fetching results is not thereby refused its next query.
        """
        limit, total = self._limit(client), self._download_total(client)
        user = self._user(client)
        share = self.shared_user_limit if user else 0
        if not self.dldir or (limit <= 0 and total <= 0 and share <= 0):
            return True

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
                    try:
                        os.remove(os.path.join(folder, name))
                    except OSError:
                        pass
            return n

        places = os.path.join(self.dldir, client.replace(':', '_'))
        os.makedirs(places, exist_ok=True)
        mine = os.path.join(places, str(os.getpid()))
        with open(mine, 'w'):
            pass
        Handler._download_why = ''
        if limit > 0 and held_in(places) > limit:
            os.remove(mine)
            Handler._download_why = 'client'
            return False
        if total > 0 and sum(held_in(os.path.join(self.dldir, d)) for d in os.listdir(self.dldir)
                             if d.replace('_', ':') not in self.total_exempt and d not in self.total_exempt) > total:
            os.remove(mine)
            Handler._download_why = 'total'
            return False
        if share > 0:
            theirs = os.path.join(self.dldir.rstrip(os.sep) + '-users', user.replace(':', '_'))
            os.makedirs(theirs, exist_ok=True)
            second = os.path.join(theirs, str(os.getpid()))
            with open(second, 'w'):
                pass
            if held_in(theirs) > share:
                os.remove(second)
                os.remove(mine)
                Handler._download_why = 'user'
                return False
            Handler._user_place = second
        Handler._place = mine
        return True

    def _too_many_files(self, client):
        """The refusal of a download that found no place (_admit_download)."""
        why = getattr(Handler, '_download_why', '')
        if why == 'total':
            said = f'This service is sending {self._download_total(client)} files, the most it sends at once.'
        elif why == 'user':
            said = (f'Too many files being fetched through this portal for {self._user(client)} at once '
                    f'(this service sends {self.shared_user_limit} at a time for one of its users).')
        else:
            who = 'through this portal' if client in self.shared_clients else f'by {client}'
            said = f'Too many files being fetched {who} at once (this service sends {self._limit(client)} at a time).'
        return self._refuse(said + '  Try again shortly.\n', 5)

    def _volume_limit(self, client):
        """Bytes this client may be sent in a day (0: no limit)."""
        if client in self.unlimited_clients:
            return 0
        if client in self.shared_clients:
            return self.shared_volume_limit
        return self.volume_limit

    def _count_not_read(self, e):
        """
        True, with the refusal sent:  a count of what has been sent that cannot
        be read refuses the request, to be tried again.  Until 14 December 2026
        it refused nobody, and a client over its volume was let through on any
        fault of the shared work area (found by a reviewer that was not Claude).
        """
        sys.stderr.write(f'volume not read: {e!r}\n')
        self._refuse('This service could not read its count of what it has sent, so it cannot say whether '
                     'more may be sent.  Try again shortly.\n', 30, status=503)
        return True

    def _over_volume(self, client):
        """True, with the refusal sent, if the client has had its day's volume."""
        if client in self.unlimited_clients or client in self.total_exempt:
            return False
        # Everyone together first:  the caps by client bound what one
        # address is sent, and any number of addresses is any volume.
        if self.total_volume_limit > 0:
            try:
                had, wait = _volume.used(self.workdir, _volume.EVERYONE)
            except Exception as e:
                return self._count_not_read(e)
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
                return self._count_not_read(e)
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
        except Exception as e:
            return self._count_not_read(e)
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
        # (The name as written or with any of its letters encoded:  "%53IG" was not seen as "SIG".)
        line = re.sub(r'(?i)([?&](?:S|%[57]3)(?:I|%[46]9)(?:G|%[46]7)=)[^&\s"]+', r'\1-', fmt % args)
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

        if path.rstrip('/') == '/TAP/search-all':
            return self._everywhere(parts.query)

        if path.rstrip('/') == '/TAP/match':
            return self._match(parts.query)

        if path == '/TAP/coverage' or path.startswith('/TAP/coverage/'):
            return self._coverage(unquote(path[len('/TAP/coverage'):]))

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

        if path == '/spectrum' or path.startswith('/spectrum/'):
            return self._spectrum(path[len('/spectrum'):].rstrip('/'), parts.query)
        if path == '/lightcurve' or path.startswith('/lightcurve/'):
            return self._lightcurve(path[len('/lightcurve'):].rstrip('/'), parts.query)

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

    def _sia(self, what, query):
        """
        The image protocol (TAP/sia.py):  a request for images is turned
        into a query on ivoa.obscore and answered as a synchronous TAP
        query is, so every limit and the record apply to it unchanged.
        """
        if what in ('/capabilities', '/availability') and self.command == 'GET':
            return self._tap(what, '')

        # The address itself is the query's too:  a portal given "<service>/sia" asks there (Firefly, seen 11 December 2026).
        if what not in ('/query', '') or self.command not in ('GET', 'POST'):
            return self.send_error(404)

        pairs = self._pairs(query)
        if pairs is None:
            return

        from TAP import sia as _sia

        started = time.time()
        try:
            asked = _sia.request(pairs)
        except (_sia.SiaError, ValueError, OverflowError) as e:
            message = str(e) if isinstance(e, _sia.SiaError) else 'A parameter of this request is not as the image protocol writes it.'
            self._refuse(message, None, status=400)
            return log_query(self.command, '/sia/query', self._client(), started, 0, None, False, sent=0,
                             note={'q': ' '.join(f'{k}={v}' for k, v in pairs)[:500], 'err': message})

        # Asked for no rows, the service says what may be asked of it, with the collections,
        # telescopes and instruments it has, and a portal builds its search form from that.
        if asked.get('MAXREC') == '0':
            # Who is asking first:  the choices are read as that person (their private
            # collections among them), which _client() sets up (seen 13 December 2026:
            # read before it, a member was offered public collections only).
            self._client()
            try:
                os.environ['SIA_SELF'] = json.dumps(self._choices(_sia.CHOICE_COLUMNS, _sia.MOST_CHOICES))
            except Exception as e:                  # the description then has no lists to choose from
                sys.stderr.write(f'image search: the choices were not looked up: {e!r}\n')
                os.environ['SIA_SELF'] = '{}'

        self.command = 'GET'
        return self._tap('/sync', urlencode(asked), length=0)

    def _pairs(self, query):
        """The parameters of a small request, from its query string and its form.  None if it was answered here."""
        pairs = parse_qsl(query, keep_blank_values=True)
        if self.command == 'POST':
            try:
                length = int(self.headers.get('Content-Length', '0') or '0')
            except ValueError:
                self.send_error(400)
                return None
            if not 0 <= length <= SIA_MOST:
                self.close_connection = True
                self.send_error(413, 'Such a request may be at most %d bytes' % SIA_MOST)
                return None
            sent = self.rfile.read(length) if length else b''
            if 'application/x-www-form-urlencoded' not in (self.headers.get('Content-Type') or '').lower():
                self._refuse('The request is sent as a query string or as a form (application/x-www-form-urlencoded).',
                             None, status=400)
                return None
            pairs += parse_qsl(sent.decode('utf-8', 'replace'), keep_blank_values=True)
        return pairs

    def _soda(self, what, query):
        """
        A cutout of an image (TAP/cutout.py).  The limits on requests in
        progress and on volume apply as to a query, and what is sent is
        counted and recorded.
        """
        if what in ('/capabilities', '/availability') and self.command == 'GET':
            return self._tap(what, '')
        if what != '/sync' or self.command not in ('GET', 'POST'):
            return self.send_error(404)

        pairs = self._pairs(query)
        if pairs is None:
            return

        from TAP import cutout
        started = time.time()
        client = self._client()
        asked = ' '.join(f'{k}={v}' for k, v in pairs)[:500]

        def refuse(message, status):
            self._refuse(message, None, status=status)
            log_query(self.command, '/soda/sync', client, started, 0, None, False, sent=0, note={'q': asked, 'err': message})

        try:
            ident, region = cutout.request(pairs)
            band = cutout.band_of(pairs)
        except cutout.CutoutError as e:
            return refuse(str(e), e.status)

        if HARD_LIMIT > 0:
            signal.alarm(min(HARD_LIMIT, 600))
        if PROCESS_MEMORY > 0:
            try:
                import resource
                resource.setrlimit(resource.RLIMIT_DATA, (PROCESS_MEMORY, PROCESS_MEMORY))
            except (ImportError, ValueError, OSError) as e:
                sys.stderr.write(f'no memory limit set for the request: {e!r}\n')

        if not self._admit(client):
            return self._refuse('This service is busy with other requests.  Try again shortly.', 5)
        try:
            if self._over_volume(client):
                return

            try:
                row = self._image(ident)
            except Exception as e:
                sys.stderr.write(f'cutout: the image was not looked up: {e!r}\n')
                return refuse('The image could not be looked up.  Try again shortly.', 503)
            if row is None:
                return refuse('No image of this service has that ID (the obs_publisher_did of ivoa.obscore).', 404)
            address, s_region, hdu = row[:3]
            more = self._image_more(row)

            if cutout._BAD_IN_URL.search(address or ''):
                return refuse('The image has no address this service can give.', 404)
            if band is not None and more.get('em_min') is not None and more.get('em_max') is not None \
                    and (band[1] < more['em_min'] or band[0] > more['em_max']):
                self.send_response(204)             # SODA:  the band and the image have nothing in common
                self.send_header('Content-Length', '0')
                self.end_headers()
                return log_query(self.command, '/soda/sync', client, started, 0, None, False, sent=0, note={'q': asked})
            if region is None and (band is None or more.get('dataproduct_type') != 'cube'):
                # the whole image:  it has an address already
                self.send_response(303)
                self.send_header('Location', address)
                self.send_header('Content-Length', '0')
                self.end_headers()
                return log_query(self.command, '/soda/sync', client, started, 0, None, False, sent=0, note={'q': asked})

            from TAP import footprint
            corners = footprint.corners_of(s_region)
            read = None
            try:
                if region is not None and corners and not cutout.meets(region, corners):
                    raise cutout.Nothing()
                if not self._admit_image():
                    raise cutout.CutoutError('This service is making as many cutouts and previews as it makes at once.  Try again shortly.', 503)
                if not self._own_file_named(address):
                    raise cutout.CutoutError('No image of this service has that ID (the obs_publisher_did of ivoa.obscore).', 404)
                read, _ = cutout.reader(address, self.own_hosts, served=self._table_served)
                self._out_of_time('/soda/sync', client, started, asked, read)
                body, about = cutout.cut(read, int(hdu or 0), region, address, band=band,
                                         spectral=more.get('spectral'), companions=more.get('companions'))
            except cutout.Nothing:
                self.send_response(204)             # SODA:  the region and the image have nothing in common
                self.send_header('Content-Length', '0')
                self.end_headers()
                return log_query(self.command, '/soda/sync', client, started, 0, None, False, sent=0, note={'q': asked})
            except cutout.CutoutError as e:
                return refuse(str(e), e.status)
            except MemoryError:
                return refuse('This cutout needs more memory than a request may have.  Ask for a smaller region.', 413)
            finally:
                # What the service read to answer counts as volume too, sent or not:  a strip one pixel
                # wide reads its rows whole, and without this a client could have the service read
                # without end from the archive that holds the images.
                self._sent(client, getattr(read, 'count', 0))

            name = re.sub(r'[^A-Za-z0-9._-]', '_', address.rsplit('/', 1)[-1])[:80] or 'image.fits'
            name = re.sub(r'\.(fits|fit|fts)$', '', name, flags=re.I) + '_cutout.fits'
            self.send_response(200)
            self.send_header('Content-Type', 'application/fits')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Content-Disposition', f'attachment; filename="{name}"')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            # In pieces, so that the time allowed is for each piece and not for the whole:  a large cutout
            # to a slow reader takes minutes (seen 10 December 2026:  207 MB cut off after two).
            self.connection.settimeout(120)
            sent, view = 0, memoryview(body)
            try:
                for i in range(0, len(body), 1 << 20):
                    self.wfile.write(view[i:i + (1 << 20)])
                    sent = min(i + (1 << 20), len(body))
            except OSError:
                self.close_connection = True        # the reader went away, or stopped reading
            finally:
                # What went out is counted, whether or not all of it did.
                self._sent(client, sent)
                note = {'q': asked, 'read': about['read']}
                if sent < len(body):
                    note['err'] = f'The reader took {sent} of {len(body)} bytes.'
                log_query(self.command, '/soda/sync', client, started, 0, None, False, sent=sent, note=note)
        finally:
            self._release()

    def _spectrum(self, what, query):
        """
        A spectrum at a position (TAP/spectrum.py), from the spectral images and cubes this person may
        see:  POS (ra dec, degrees);  and COLLECTION, ID (one image or cube), BAND (meters), RADIUS (the
        aperture, arcseconds) and MAXREC (images, at most spectrum.MOST_IMAGES).  A Spectrum DM VOTable.
        Limits, volume and record as for a cutout;  what is read counts as volume.
        """
        if what in ('/capabilities', '/availability') and self.command == 'GET':
            return self._tap(what, '')
        if what not in ('', '/sync') or self.command not in ('GET', 'POST'):
            return self.send_error(404)
        pairs = self._pairs(query)
        if pairs is None:
            return
        import concurrent.futures as cf
        import math as _math
        from TAP import cutout, footprint, spectrum as spm
        started = time.time()
        client = self._client()
        asked = ' '.join(f'{k}={v}' for k, v in pairs)[:500]

        def refuse(message, status):
            self._refuse(message, None, status=status)
            log_query(self.command, '/spectrum', client, started, 0, None, False, sent=0, note={'q': asked, 'err': message})

        given = {}
        for k, v in pairs:
            if v is not None and v.strip():
                given.setdefault(k.upper(), []).append(v.strip())
        if given.get('ID') and not given.get('POS'):
            return self._stored_spectrum(given, pairs, client, started, asked, refuse)
        try:
            pos = (given.get('POS') or [''])[0].replace(',', ' ').split()
            if pos and pos[0].upper() == 'CIRCLE':
                pos = pos[1:3]
            ra, dec = float(pos[0]), float(pos[1])
            if not (_math.isfinite(ra) and _math.isfinite(dec) and -90 <= dec <= 90):
                raise ValueError
            ra %= 360.0
        except (ValueError, IndexError):
            return refuse('A spectrum is asked for at a position:  POS=ra dec, in degrees (ICRS).', 400)
        try:
            band = cutout.band_of(pairs)
        except cutout.CutoutError as e:
            return refuse(str(e), 400)
        try:
            radius_arcsec = float(given['RADIUS'][0]) if 'RADIUS' in given else None
            if radius_arcsec is not None and not 0 < radius_arcsec <= 120:
                raise ValueError
            most = min(int(given['MAXREC'][0]) if 'MAXREC' in given else spm.DEFAULT_IMAGES, spm.MOST_IMAGES)
            if most < 1:
                raise ValueError
        except ValueError:
            return refuse(f'RADIUS is the aperture in arcseconds (above 0, at most 120);  MAXREC the images to read (1 to {spm.MOST_IMAGES}).', 400)
        collections = given.get('COLLECTION', [])[:20]
        ident = (given.get('ID') or [None])[0]
        tables = [t for t in given.get('TABLE', [])[:20] if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,62}', t)]

        if HARD_LIMIT > 0:
            signal.alarm(min(HARD_LIMIT, 600))
        if not self._admit(client):
            return self._refuse('This service is busy with other requests.  Try again shortly.', 5)
        total = {'read': 0}
        try:
            if self._over_volume(client):
                return
            try:
                rows = self._spectral_rows(ra, dec, collections, ident, band, most, tables)
            except Exception as e:
                sys.stderr.write(f'spectrum: the images were not looked up: {e!r}\n')
                return refuse('The images could not be looked up.  Try again shortly.', 503)
            if not self._admit_image():
                return refuse('This service is making as many cutouts, previews and spectra as it makes at once.  Try again shortly.', 503)
            self._out_of_time('/spectrum', client, started, asked, type('R', (), {'count': property(lambda _: total['read'])})())

            # Whether each file may be read, one at a time:  the check asks the database, whose connections
            # are not to be opened from several threads at once (found by the tests).
            readable = {}
            for row in rows:
                url = row['access_url'] or ''
                if url not in readable:
                    readable[url] = bool(url) and not cutout._BAD_IN_URL.search(url) and self._own_file_named(url)

            def one(row):
                if not readable.get(row['access_url'] or ''):
                    return [], 'not readable'
                read, _ = cutout.reader(row['access_url'], self.own_hosts, served=self._table_served)
                try:
                    rpix = spm.APERTURE
                    if radius_arcsec and row.get('scale'):
                        rpix = max(0.5, radius_arcsec / row['scale'])
                    ann = (max(spm.ANNULUS[0], rpix * 2), max(spm.ANNULUS[1], rpix * 3))
                    if row['dataproduct_type'] == 'cube':
                        got = spm.from_cube(read, row, ra, dec, rpix, ann, band)
                    else:
                        q = spm.from_image(read, row, ra, dec, rpix, ann)
                        got = [q] if q else []
                    return got, None
                finally:
                    total['read'] += getattr(read, 'count', 0)

            points, failed = [], 0
            with cf.ThreadPoolExecutor(16) as pool:
                for got, problem in pool.map(lambda r: self._spectrum_one(one, r), rows):
                    if problem:
                        failed += 1
                    points += got
            if band:
                points = [q for q in points if band[0] <= q['wave'] <= band[1]]
            said = []
            # A point whose aperture lost pixels to a flag (a saturated core, a cosmic ray) reads low, and on a
            # plot looks like an absorption line:  left out unless asked for (PARTIAL=keep), and counted.
            if (given.get('PARTIAL') or [''])[0].lower() != 'keep':
                partial = [q for q in points if q.get('partial')]
                if partial:
                    points = [q for q in points if not q.get('partial')]
                    said.append(f'{len(partial)} point(s) whose aperture had flagged pixels are left out (PARTIAL=keep gives them, marked).')
            if not rows:
                said.append('No spectral image or cube that this service holds covers this position.')
            if failed:
                said.append(f'{failed} of {len(rows)} images could not be read and are left out.')
            if len(rows) >= most:
                said.append(f'At most {most} images are read for one spectrum (MAXREC);  there may be more.  BAND or COLLECTION narrows them.')
            rp = f'{radius_arcsec:g} arcseconds' if radius_arcsec else f'{spm.APERTURE:g} pixels'
            body = spm.votable(points, ra, dec, spm.ABOUT.format(r=spm.APERTURE, a=spm.ANNULUS[0], b=spm.ANNULUS[1]).replace(
                f'a circle of {spm.APERTURE:g} pixels', f'a circle of {rp}'), said)
            self.send_response(200)
            self.send_header('Content-Type', 'application/x-votable+xml')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            sent = 0
            try:
                self.wfile.write(body)
                sent = len(body)
            except OSError:
                self.close_connection = True
            finally:
                self._sent(client, sent + total['read'])
                log_query(self.command, '/spectrum', client, started, 0, None, False, sent=sent,
                          note={'q': asked, 'points': len(points), 'images': len(rows), 'failed': failed, 'read': total['read']})
        finally:
            self._release()

    def _stored_spectrum(self, given, pairs, client, started, asked, refuse):
        """/spectrum?ID=:  one stored 1-D spectrum (dataproduct_type spectrum) as a Spectrum DM VOTable."""
        from TAP import cutout, spectrum as spm
        ident = given['ID'][0]
        try:
            band = cutout.band_of(pairs)
        except cutout.CutoutError as e:
            return refuse(str(e), 400)
        if HARD_LIMIT > 0:
            signal.alarm(min(HARD_LIMIT, 600))
        if not self._admit(client):
            return self._refuse('This service is busy with other requests.  Try again shortly.', 5)
        read = None
        try:
            if self._over_volume(client):
                return
            try:
                row = self._image(ident)
                more = self._image_more(row) if row else {}
            except Exception as e:
                sys.stderr.write(f'spectrum: not looked up: {e!r}\n')
                return refuse('The spectrum could not be looked up.  Try again shortly.', 503)
            if not row or more.get('dataproduct_type') != 'spectrum' or not more.get('spectral') or not more.get('companions'):
                return refuse('No spectrum of this service has that ID (the obs_publisher_did of ivoa.obscore).  '
                              'A spectrum at a position is asked for with POS.', 404)
            kept = json.loads(more['spectral'])
            source = kept.get('source') or ''
            # The file:  this service's own only if it is in the folder of the table the row was just read
            # from, through this person's connection (a stored spectrum's access_url is its /spectrum
            # address, not its file's, so the check by access_url does not apply);  or another archive's.
            own = next((source[len(p):] for host in self.own_hosts for p in (f'https://{host}/data/', f'http://{host}/data/')
                        if source.startswith(p)), None)
            table = row[6] if len(row) > 6 else None
            if cutout._BAD_IN_URL.search(source) or (own is not None and own.split('/', 1)[0] != table) \
                    or (own is None and not source.startswith(('https://', 'http://'))):
                return refuse('This spectrum\'s file cannot be read.', 404)
            r = {'hdu': row[2], 'spectral': more['spectral'], 'companions': more['companions'], 'obs_publisher_did': ident, 't_min': None}
            try:
                read, _ = cutout.reader(source, self.own_hosts, served=self._table_served)
                points, bad = spm.from_table(read, r, keep_bad=(given.get('PARTIAL') or [''])[0].lower() == 'keep')
            except (cutout.CutoutError, spm.SpectrumError) as e:
                return refuse(str(e), e.status)
            if band:
                points = [q for q in points if band[0] <= q['wave'] <= band[1]]
            said = [f'{bad} point(s) its mask marks not to use are left out (PARTIAL=keep gives them, marked).'] if bad and (given.get('PARTIAL') or [''])[0].lower() != 'keep' else []
            ra, dec = self._center_of(ident)
            body = spm.votable(points, ra, dec, spm.STORED.format(source=source.rsplit('/', 1)[-1], hdu=row[2]), said)
            self.send_response(200)
            self.send_header('Content-Type', 'application/x-votable+xml')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            sent = 0
            try:
                self.wfile.write(body)
                sent = len(body)
            except OSError:
                self.close_connection = True
            finally:
                self._sent(client, sent + getattr(read, 'count', 0))
                log_query(self.command, '/spectrum', client, started, 0, None, False, sent=sent,
                          note={'q': asked, 'points': len(points), 'read': getattr(read, 'count', 0)})
        finally:
            self._release()

    def _lightcurve(self, what, query):
        """
        A light curve (TAP/timeseries.py;  TIMESERIES-DESIGN.md):  ID, one stored light curve (a row of
        ivoa.obscore whose dataproduct_type is timeseries);  or POS (ra dec) with TABLE, the detections
        of a catalog of single-epoch photometry near it.  Also TIME (two MJDs), BANDNAME, RADIUS
        (arcsec), MAXREC and BAD=keep.  A VOTable with TIMESYS.  Limits, volume and record as for a spectrum.
        """
        if what in ('/capabilities', '/availability') and self.command == 'GET':
            return self._tap(what, '')
        if what not in ('', '/sync') or self.command not in ('GET', 'POST'):
            return self.send_error(404)
        pairs = self._pairs(query)
        if pairs is None:
            return
        started = time.time()
        client = self._client()
        asked = ' '.join(f'{k}={v}' for k, v in pairs)[:500]

        def refuse(message, status):
            self._refuse(message, None, status=status)
            log_query(self.command, '/lightcurve', client, started, 0, None, False, sent=0, note={'q': asked, 'err': message})

        given = {}
        for k, v in pairs:
            if v is not None and v.strip():
                given.setdefault(k.upper(), []).append(v.strip())
        try:
            window = None
            if given.get('TIME'):
                a, b = (float(x) for x in given['TIME'][0].replace(',', ' ').split())
                if not (a <= b):
                    raise ValueError
                window = (a, b)
        except ValueError:
            return refuse('TIME is two MJDs, the earlier first:  TIME=59000 59100.', 400)
        if given.get('ID') and not given.get('POS'):
            return self._stored_lightcurve(given, client, started, asked, refuse, window)
        if given.get('POS'):
            return self._lightcurve_at(given, client, started, asked, refuse, window)
        return refuse('A light curve is asked for by ID (a stored light curve\'s obs_publisher_did) or by POS=ra dec '
                      'with TABLE (a catalog of single-epoch photometry).', 400)

    def _lightcurve_at(self, given, client, started, asked, refuse, window):
        """
        /lightcurve?POS=&TABLE=:  the detections near a position, in a catalog of single-epoch photometry
        marked as time series at ingest (aiab.timeseries).  Through the person's own connection:  a table
        they may not see is not one of them.
        """
        import math as _math
        from TAP import duckdbsupport, timeseries as tsm
        from TAP.configparam import configParam
        try:
            pos = given['POS'][0].replace(',', ' ').split()
            if pos and pos[0].upper() == 'CIRCLE':
                pos = pos[1:3]
            ra, dec = float(pos[0]), float(pos[1])
            if not (_math.isfinite(ra) and _math.isfinite(dec) and -90 <= dec <= 90):
                raise ValueError
            ra %= 360.0
        except (ValueError, IndexError):
            return refuse('A light curve is asked for at a position:  POS=ra dec, in degrees (ICRS).', 400)
        try:
            radius = float(given['RADIUS'][0]) if 'RADIUS' in given else tsm.RADIUS
            if not 0 < radius <= tsm.MOST_RADIUS:
                raise ValueError
        except ValueError:
            return refuse(f'RADIUS is in arcseconds, more than 0 and at most {tsm.MOST_RADIUS:g}.', 400)
        try:
            most = int(given['MAXREC'][0]) if 'MAXREC' in given else tsm.DEFAULT_POINTS
            if not 0 < most <= tsm.MOST_POINTS:
                raise ValueError
        except ValueError:
            return refuse(f'MAXREC is a whole number of points, at most {tsm.MOST_POINTS}.', 400)
        bands = {b.strip() for v in given.get('BANDNAME', []) for b in v.split(',') if b.strip()} or None
        keep = (given.get('BAD') or [''])[0].lower() == 'keep'
        if HARD_LIMIT > 0:
            signal.alarm(min(HARD_LIMIT, 120))
        if not self._admit(client):
            return self._refuse('This service is busy with other requests.  Try again shortly.', 5)
        conn = None
        try:
            if self._over_volume(client):
                return
            conf = configParam(self.conf)
            info = dict(conf.connectInfo)
            if str(info.get('dbms', '')).lower() != 'duckdb':
                return self.send_error(404)
            info['query_timeout'] = min(float(info.get('query_timeout') or 50), 50)      # CloudFront waits 60 s
            vector = [conf.adqlparam.get(k) or k[0] for k in ('xcol', 'ycol', 'zcol')]
            conn = duckdbsupport.connect(info)
            cursor = conn.cursor()
            try:
                cursor.execute("SELECT s.table_name, s.descriptor FROM aiab.timeseries s JOIN tap_schema.tables t "
                               "ON t.table_name = s.table_name AND t.schema_name = 'main' ORDER BY 1")
                series = dict(cursor.fetchall())
            except Exception:
                series = {}                     # (a catalog made before 17 December 2026 has no such listing)
            wanted = (given.get('TABLE') or [''])[0].strip().lower()
            if wanted.startswith('main.'):
                wanted = wanted[5:]
            if wanted:
                table = next((n for n in series if n.lower() == wanted), None)
            else:
                table = next(iter(series)) if len(series) == 1 else None
            if table is None:
                return refuse(('No table of this service by that name is a catalog of detections with light curves.  ' if wanted else
                               'Name the catalog with TABLE.  ') + ('Those there are:  ' + ', '.join(series) + '.' if series else
                                                                     'There are none.'), 404 if wanted else 400)
            desc = json.loads(series[table])
            try:
                points, said = tsm.assemble(cursor, table, desc, vector, ra, dec, radius, window, bands, keep, most)
            except tsm.LightCurveError as e:
                return refuse(str(e), e.status)
            bands_about = {b['name']: {'identifier': b.get('id'), 'wavelength': b.get('wavelength'), 'system': b.get('system')}
                           for b in desc['bands'] if not bands or b['name'] in bands}
            body = tsm.votable(points, tsm.ASSEMBLED.format(table=table, r=radius),
                               tsm.timesys(desc['timesys'], desc['refposition']), kind=desc['value'], unit=desc['unit'],
                               ra=ra, dec=dec, bands=bands_about, warnings_=said, has_distance=True)
            self._send_votable(body, client, started, asked, {'points': len(points), 'table': table})
        except duckdbsupport.QueryTimeout:
            refuse('The light curve took too long and was stopped.  TIME or a smaller RADIUS narrows it.', 504)
        except Exception as e:
            sys.stderr.write(f'lightcurve: {e!r}\n')
            refuse('The light curve could not be made just now.  Try again shortly.', 503)
        finally:
            if conn is not None:
                conn.close()
            self._release()

    def _send_votable(self, body, client, started, asked, note, read=None):
        self.send_response(200)
        self.send_header('Content-Type', 'application/x-votable+xml')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        sent = 0
        try:
            self.wfile.write(body)
            sent = len(body)
        except OSError:
            self.close_connection = True
        finally:
            self._sent(client, sent + getattr(read, 'count', 0))
            log_query(self.command, '/lightcurve', client, started, 0, None, False, sent=sent,
                      note=dict(note, q=asked, read=getattr(read, 'count', 0)))

    def _stored_lightcurve(self, given, client, started, asked, refuse, window):
        """/lightcurve?ID=:  one stored light curve, read by byte range from its file."""
        from TAP import cutout, timeseries as tsm
        ident = given['ID'][0]
        if HARD_LIMIT > 0:
            signal.alarm(min(HARD_LIMIT, 600))
        if not self._admit(client):
            return self._refuse('This service is busy with other requests.  Try again shortly.', 5)
        try:
            if self._over_volume(client):
                return
            try:
                row = self._image(ident)
                more = self._image_more(row) if row else {}
            except Exception as e:
                sys.stderr.write(f'lightcurve: not looked up: {e!r}\n')
                return refuse('The light curve could not be looked up.  Try again shortly.', 503)
            if not row or more.get('dataproduct_type') != 'timeseries' or not more.get('spectral') or not more.get('companions'):
                return refuse('No light curve of this service has that ID (the obs_publisher_did of ivoa.obscore).  '
                              'A light curve at a position is asked for with POS and TABLE.', 404)
            kept = json.loads(more['spectral'])
            source = kept.get('source') or ''
            own = next((source[len(p):] for host in self.own_hosts for p in (f'https://{host}/data/', f'http://{host}/data/')
                        if source.startswith(p)), None)
            table = row[6] if len(row) > 6 else None
            if kept.get('kind') != 'timeseries' or cutout._BAD_IN_URL.search(source) \
                    or (own is not None and own.split('/', 1)[0] != table) \
                    or (own is None and not source.startswith(('https://', 'http://'))):
                return refuse('This light curve\'s file cannot be read.', 404)
            keep = (given.get('BAD') or [''])[0].lower() == 'keep'
            r = {'hdu': row[2], 'spectral': more['spectral'], 'companions': more['companions'], 'obs_publisher_did': ident}
            read = None
            try:
                read, _ = cutout.reader(source, self.own_hosts, served=self._table_served)
                points, bad, kept = tsm.from_stored(read, r, keep_bad=keep)
            except (cutout.CutoutError, tsm.LightCurveError) as e:
                return refuse(str(e), e.status)
            if window:
                points = [q for q in points if window[0] <= q['mjd'] <= window[1]]
            said = [f'{bad} point(s) its quality flags mark not to use are left out (BAD=keep gives them, marked).'] if bad and not keep else []
            ra, dec = self._center_of(ident)
            band = kept.get('band') or ''
            bands = {band: {'identifier': kept.get('band_id'), 'wavelength': kept.get('wavelength')}} if band else {}
            body = tsm.votable(points, tsm.STORED.format(source=source.rsplit('/', 1)[-1], hdu=row[2]), kept['timesys'],
                               kind=kept.get('value', 'flux'), unit=kept.get('unit'), ra=ra, dec=dec, bands=bands, warnings_=said)
            self._send_votable(body, client, started, asked, {'points': len(points)}, read)
        finally:
            self._release()

    def _center_of(self, ident):
        """(s_ra, s_dec) of a row of ivoa.obscore, or (None, None)."""
        found = self._images([ident], ('obs_publisher_did', 's_ra', 's_dec'))
        row = found.get(ident)
        return (row[1], row[2]) if row else (None, None)

    @staticmethod
    def _spectrum_one(one, row):
        try:
            return one(row)
        except Exception as e:
            sys.stderr.write(f'spectrum: {row.get("obs_publisher_did")}: {e!r}\n')
            return [], 'failed'

    def _spectral_kinds(self, found):
        """{ID: 'spectral image' or 'cube'} of the rows of DataLink's `found` whose own table keeps a spectral axis."""
        from TAP import duckdbsupport
        from TAP.configparam import configParam
        tables = {}
        for ident, row in found.items():
            table = row[11] if len(row) > 11 else None
            if table and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,62}', str(table)):
                tables.setdefault(table, []).append(ident)
        if not tables:
            return {}
        out = {}
        conn = duckdbsupport.connect(configParam(self.conf).connectInfo)
        try:
            cursor = conn.cursor()
            for table, ids in tables.items():
                cursor.execute("SELECT count(*) FROM duckdb_columns() WHERE schema_name = 'main' AND table_name = ? AND column_name = 'spectral'", [table])
                if not cursor.fetchone()[0]:
                    continue
                cursor.execute(f'SELECT obs_publisher_did, spectral FROM main."{table}" WHERE spectral IS NOT NULL AND obs_publisher_did IN '
                               f'({", ".join("?" for _ in ids)})', ids)
                for ident, kept in cursor.fetchall():
                    try:
                        out[ident] = json.loads(kept).get('kind')
                    except (ValueError, AttributeError):
                        pass
        except Exception as e:
            sys.stderr.write(f'links: spectral axes not looked up: {e!r}\n')
        finally:
            conn.close()
        return out

    def _spectral_rows(self, ra, dec, collections, ident, band, most, tables=()):
        """
        The spectral images and cubes of ivoa.obscore covering a position, as this person may see them,
        newest first:  [{obs_publisher_did, access_url, hdu, dataproduct_type, t_min, bunit, spectral,
        companions, sky_wcs, scale}].
        """
        import math as _math
        from TAP import duckdbsupport, footprint
        from TAP.configparam import configParam
        info = configParam(self.conf).connectInfo
        if str(info.get('dbms', '')).lower() != 'duckdb':
            return []
        conn = duckdbsupport.connect(info)
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT column_name FROM duckdb_columns() WHERE schema_name = 'ivoa' AND table_name = 'obscore'")
            has = {r[0] for r in cursor.fetchall()}
            if not {'aiab_table', 'hdu'} <= has:
                return []
            r0, d0 = _math.radians(ra), _math.radians(dec)
            where = ["sin(radians(s_dec)) * ? + cos(radians(s_dec)) * ? * cos(radians(s_ra) - ?) >= cos(radians(least(s_fov, 179) / 2))",
                     "dataproduct_type IN ('image', 'cube')"]
            args = [_math.sin(d0), _math.cos(d0), r0]
            if collections:
                where.append(f"obs_collection IN ({', '.join('?' for _ in collections)})")
                args += collections
            if ident:
                where.append('obs_publisher_did = ?')
                args.append(ident)
            if tables:
                where.append(f"aiab_table IN ({', '.join('?' for _ in tables)})")
                args += list(tables)
            if band:
                where.append('(em_max IS NULL OR em_max >= ?) AND (em_min IS NULL OR em_min <= ?)')
                args += [band[0], band[1]]
            cursor.execute('SELECT obs_publisher_did, access_url, hdu, dataproduct_type, t_min, s_region, aiab_table '
                           f'FROM ivoa.obscore WHERE {" AND ".join(where)} ORDER BY t_min DESC NULLS LAST LIMIT ?', args + [most * 3])
            found = []
            for did, url, hdu, kind, tmin, region, table in cursor.fetchall():
                corners = footprint.corners_of(region)
                if corners and not footprint.covers(corners, ra, dec):
                    continue
                found.append({'obs_publisher_did': did, 'access_url': url, 'hdu': hdu, 'dataproduct_type': kind,
                              't_min': tmin, 'table': table})
            out = []
            for table in sorted({f['table'] for f in found}):
                if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,62}', str(table)):
                    continue
                cursor.execute("SELECT column_name FROM duckdb_columns() WHERE schema_name = 'main' AND table_name = ?", [table])
                cols = {r[0] for r in cursor.fetchall()}
                if not {'spectral', 'companions', 'sky_wcs'} <= cols:
                    continue
                mine = [f for f in found if f['table'] == table]
                marks = ', '.join('?' for _ in mine)
                scale = 's_pixel_scale' if 's_pixel_scale' in cols else 'NULL'
                bunit = 'bunit' if 'bunit' in cols else 'NULL'
                cursor.execute(f'SELECT obs_publisher_did, spectral, companions, sky_wcs, {bunit}, {scale} FROM main."{table}" '
                               f'WHERE obs_publisher_did IN ({marks})', [f['obs_publisher_did'] for f in mine])
                more = {r[0]: r[1:] for r in cursor.fetchall()}
                for f in mine:
                    m = more.get(f['obs_publisher_did'])
                    if not m or not m[0] or not m[1] or not m[2]:
                        continue
                    kind = json.loads(m[0]).get('kind')
                    if kind not in ('spectral image', 'cube'):
                        continue
                    f.update(spectral=m[0], companions=m[1], sky_wcs=m[2], bunit=m[3], scale=m[4])
                    out.append(f)
            out.sort(key=lambda f: -(f['t_min'] or 0))
            return out[:most]
        finally:
            conn.close()

    def _datalink(self, what, query):
        """
        The links of images (TAP/datalink.py):  for each ID, the file and
        the service that cuts a part of it.  A small answer made from the
        rows of ivoa.obscore;  it takes a place among the requests in
        progress and is recorded like the others.
        """
        if what in ('/capabilities', '/availability') and self.command == 'GET':
            return self._tap(what, '')
        if what != '/links' or self.command not in ('GET', 'POST'):
            return self.send_error(404)

        pairs = self._pairs(query)
        if pairs is None:
            return

        from TAP import datalink
        started = time.time()
        client = self._client()
        asked = ' '.join(f'{k}={v}' for k, v in pairs)[:500]

        def refuse(message, status):
            self._refuse(message, None, status=status)
            log_query(self.command, '/datalink/links', client, started, 0, None, False, sent=0, note={'q': asked, 'err': message})

        idents = []
        for name, value in pairs:
            name = name.upper()
            if name == 'ID':
                if re.search(r'[\x00-\x1f\x7f]', value.strip()) or len(value) > 500:
                    return refuse('ID:  that is not an ID of this service.', 400)     # (and XML has no way to write those characters)
                if value.strip() and value.strip() not in idents:
                    idents.append(value.strip())
            elif name == 'RESPONSEFORMAT':
                kind = value.split(';')[0].strip().lower()
                if kind not in ('', 'votable', 'application/x-votable+xml', 'text/xml'):
                    return refuse('RESPONSEFORMAT:  links are given as a VOTable (%s).' % datalink.CONTENT_TYPE, 400)
        overflow = len(idents) > datalink.MOST
        idents = idents[:datalink.MOST]

        if HARD_LIMIT > 0:
            signal.alarm(min(HARD_LIMIT, 120))
        if not self._admit(client):
            return self._refuse('This service is busy with other requests.  Try again shortly.', 5)
        try:
            if self._over_volume(client):
                return
            try:
                found = self._images(idents, datalink.NEEDS) if idents else {}
                from TAP.configparam import configParam
                os.environ.pop('HTTP_HOST', None)
                public = configParam(self.conf).httpurl         # the address the world uses
                os.environ['HTTP_HOST'] = self.headers.get('Host', '')
                base = configParam(self.conf).httpurl           # the one this request came by (a portal's may differ)
            except Exception as e:
                sys.stderr.write(f'datalink: the images were not looked up: {e!r}\n')
                return refuse('The images could not be looked up.  Try again shortly.', 503)

            body = datalink.links(base, idents, found, overflow, public=public, sign=self._sign_or_not(), spectra=self._spectral_kinds(found))
            self.send_response(200)
            self.send_header('Content-Type', datalink.CONTENT_TYPE)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            sent = 0
            try:
                self.wfile.write(body)
                sent = len(body)
            except OSError:
                self.close_connection = True
            finally:
                self._sent(client, sent)
                log_query(self.command, '/datalink/links', client, started, 0, None, False, sent=sent, note={'q': asked, 'n': len(found)})
        finally:
            self._release()

    def _coverage(self, what):
        """
        The maps of where each table has data (TAP/coverage.py, made by
        tools/make_coverage.py), of the tables the person asking may see:

            /TAP/coverage               all of them, in JSON, the pictures within
            /TAP/coverage/TABLE.png     one picture
            /TAP/coverage/TABLE.fits    one as a MOC, for Firefly and other programs
            /TAP/coverage/mocs.csv      a list of those, in the form Firefly reads
        """
        if self.command not in ('GET', 'HEAD'):
            return self.send_error(405)
        import base64
        from TAP import coverage, duckdbsupport
        from TAP.configparam import configParam
        started = time.time()
        client = self._client()
        m = re.fullmatch(r'/([A-Za-z_][A-Za-z0-9_]*)\.(png|fits)', what)
        if not (m or what in ('', '/', '/mocs.csv')):
            return self.send_error(404)
        if HARD_LIMIT > 0:
            signal.alarm(min(HARD_LIMIT, 60))
        if not self._admit(client):
            return self._refuse('This service is busy with other requests.  Try again shortly.', 5)
        try:
            if self._over_volume(client):
                return
            info = configParam(self.conf).connectInfo
            if str(info.get('dbms', '')).lower() != 'duckdb':
                return self.send_error(404)
            try:
                with open(str(info['db']) + '.coverage') as f:
                    maps = json.load(f)
            except (OSError, ValueError, KeyError):
                maps = {}                                       # none made yet
            conn = duckdbsupport.connect(info)
            try:
                cursor = conn.cursor()
                cursor.execute("SELECT table_name FROM tap_schema.tables WHERE schema_name = 'main'")
                seen = {r[0] for r in cursor.fetchall()}
            finally:
                conn.close()
            maps = {t: base for t, base in maps.items() if t in seen}

            def read(table, end):
                with open(maps[table] + end, 'rb') as f:
                    return f.read()

            if m:
                table, end = m.groups()
                if table not in maps:
                    return self.send_error(404)
                body, kind = read(table, '.' + end), {'png': 'image/png', 'fits': 'application/fits'}[end]
            else:
                about = {}
                for table in sorted(maps):
                    try:
                        about[table] = json.loads(read(table, '.json'))
                        about[table]['words'] = coverage.in_words(about[table])
                        about[table]['shade'] = coverage.shade_words(about[table])
                        if what != '/mocs.csv':
                            about[table]['png'] = base64.b64encode(read(table, '.png')).decode()
                    except (OSError, ValueError):
                        about.pop(table, None)
                if what == '/mocs.csv':
                    rows = ['coverage,waveband,title,order,release,info_url,moc_url']
                    # (A fraction, which Firefly shows in percent;  and the name first, since its legend is short.)
                    title = re.sub(r'[^A-Za-z0-9 .()&-]', '', os.environ.get('SERVICE_TITLE') or 'Archive in a Box')[:60]   # (no comma:  a CSV)
                    rows += [f'{a["fraction"]:.4g},,{t} ({title}),{a["order"]},,,{t}.fits' for t, a in about.items()]
                    body, kind = ('\n'.join(rows) + '\n').encode(), 'text/csv'
                else:
                    body, kind = json.dumps({'tables': about}, separators=(',', ':')).encode(), 'application/json'
            self.send_response(200)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')           # (who may see a table can change)
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            sent = 0
            try:
                if self.command == 'GET':
                    self.wfile.write(body)
                    sent = len(body)
            except OSError:
                self.close_connection = True
            finally:
                self._sent(client, sent)
                log_query(self.command, '/coverage' + what, client, started, 0, None, False, sent=sent)
        except Exception as e:
            sys.stderr.write(f'coverage: {e!r}\n')
            return self.send_error(503)
        finally:
            self._release()

    def _everywhere(self, query):
        """
        What every catalog has at one position (TAP/everywhere.py), as JSON.
        One request of its client's, with one place in the limits, however
        many tables it asks;  recorded like the others.
        """
        if self.command != 'GET':
            return self.send_error(405)
        from TAP import duckdbsupport, everywhere
        from TAP.configparam import configParam
        started = time.time()
        client = self._client()
        asked = {k.upper(): v.strip() for k, v in parse_qsl(query, keep_blank_values=True)}
        target = asked.get('TARGET', '')[:500]
        note = {'q': f"{target} {asked.get('RADIUS', '')[:20]}".strip()}

        def answer(status, out):
            body = json.dumps(out, separators=(',', ':')).encode()
            sent = 0
            try:
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.end_headers()
                self.wfile.write(body)
                sent = len(body)
            except OSError:
                self.close_connection = True
            self._sent(client, sent)
            log_query(self.command, '/search-all', client, started, 0, None, False, sent=sent, note=note)

        def wrong(message, status):
            note['err'] = message
            answer(status, {'error': message})

        if HARD_LIMIT > 0:
            signal.alarm(min(HARD_LIMIT, 90))
        if not self._admit(client):
            return self._refuse('This service is busy with other requests.  Try again shortly.', 5)
        conn = None
        try:
            if self._over_volume(client):
                return
            if not target:
                return wrong('Give the name of an object, or a position.', 400)
            radius = everywhere.radius_of(asked.get('RADIUS'))
            at = everywhere.position(target)
            at = {'lon': at[0], 'lat': at[1]} if at else everywhere.resolve(target)
            conf = configParam(self.conf)
            info = dict(conf.connectInfo)
            if str(info.get('dbms', '')).lower() != 'duckdb':
                return self.send_error(404)
            info['query_timeout'] = min(float(info.get('query_timeout') or 50), 50)      # CloudFront waits 60 s
            vector = [conf.adqlparam.get(k) or k[0] for k in ('xcol', 'ycol', 'zcol')]
            conn = duckdbsupport.connect(info)
            tables = everywhere.search(conn, vector, at['lon'], at['lat'], radius)
            note['n'] = sum(1 for t in tables if t['n'])
            answer(200, {'target': target, 'ra': at['lon'], 'dec': at['lat'], 'name': at.get('name'), 'by': at.get('by'),
                         'radius': radius * 60, 'looked': everywhere.LOOKED, 'tables': tables})
        except everywhere.Problem as e:
            wrong(str(e), e.status)
        except duckdbsupport.QueryTimeout:
            wrong('The search took too long and was stopped.  Try a smaller radius.', 504)
        except Exception as e:
            sys.stderr.write(f'search-all: {e!r}\n')
            wrong('The catalogs could not be searched just now.  Try again shortly.', 503)
        finally:
            if conn is not None:
                conn.close()
            self._release()

    def _match(self, query):
        """
        One object in every catalog (TAP/xmatch.py, XMATCH-DESIGN.md):  for each table this person may
        see, the row most likely to be the object, with its chance.  JSON, or a VOTable with FORMAT=votable.
        One request of its client's, with one place in the limits;  recorded as /match.
        """
        if self.command != 'GET':
            return self.send_error(405)
        from TAP import duckdbsupport, everywhere, xmatch
        from TAP.configparam import configParam
        started = time.time()
        client = self._client()
        asked = {k.upper(): v.strip() for k, v in parse_qsl(query, keep_blank_values=True)}
        target = asked.get('TARGET', '')[:500]
        note = {'q': ' '.join(v for v in (target, asked.get('TABLE', '')[:64], asked.get('ERROR', '')[:20]) if v)}
        votable = asked.get('FORMAT', '').lower() in ('votable', 'vot', 'xml')

        def answer(status, out):
            if votable and status == 200:
                body, kind = xmatch.as_votable(out), 'application/x-votable+xml'
            else:
                body, kind = json.dumps(out, separators=(',', ':')).encode(), 'application/json'
            sent = 0
            try:
                self.send_response(status)
                self.send_header('Content-Type', kind)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.end_headers()
                self.wfile.write(body)
                sent = len(body)
            except OSError:
                self.close_connection = True
            self._sent(client, sent)
            log_query(self.command, '/match', client, started, 0, None, False, sent=sent, note=note)

        def wrong(message, status):
            note['err'] = message
            answer(status, {'error': message})

        if HARD_LIMIT > 0:
            signal.alarm(min(HARD_LIMIT, 90))
        if not self._admit(client):
            return self._refuse('This service is busy with other requests.  Try again shortly.', 5)
        conn = None
        try:
            if self._over_volume(client):
                return
            if not target:
                return wrong('Give the name of an object, or a position.', 400)
            seed = xmatch.seed_from(asked, everywhere)
            conf = configParam(self.conf)
            info = dict(conf.connectInfo)
            if str(info.get('dbms', '')).lower() != 'duckdb':
                return self.send_error(404)
            info['query_timeout'] = min(float(info.get('query_timeout') or 50), 50)      # CloudFront waits 60 s
            vector = [conf.adqlparam.get(k) or k[0] for k in ('xcol', 'ycol', 'zcol')]
            conn = duckdbsupport.connect(info)
            cursor = conn.cursor()
            try:
                tables = everywhere._tables(cursor, vector)
                try:
                    cursor.execute('SELECT table_name FROM aiab.timeseries')
                    series = {r[0] for r in cursor.fetchall()}
                except Exception:
                    series = set()
            finally:
                cursor.close()
            only = asked.get('TABLE') or None
            if only and only not in {t for t, _ in tables}:
                return wrong(f'There is no table {only[:64]!r} to match in, or it holds images.', 404)
            out = xmatch.match(conn, tables, vector, seed, series, only)
            note['n'] = sum(1 for t in out['tables'] if (t.get('best') or {}).get('verdict') == 'match')
            answer(200, {'target': target, 'ra': seed['lon'], 'dec': seed['lat'], 'name': seed.get('name'), 'by': seed['by'],
                         'error': seed['error'], 'epoch': seed['year'], 'pm': seed['pm'] and list(seed['pm'][:2]), **out})
        except (everywhere.Problem, xmatch.Problem) as e:
            wrong(str(e), e.status)
        except duckdbsupport.QueryTimeout:
            wrong('The match took too long and was stopped.  Try one table (TABLE=).', 504)
        except Exception as e:
            sys.stderr.write(f'match: {e!r}\n')
            wrong('The catalogs could not be matched just now.  Try again shortly.', 503)
        finally:
            if conn is not None:
                conn.close()
            self._release()

    def _signing_key(self, earlier=False):
        """
        The key that signs pictures' addresses:  made once, in the shared work area, so every
        task and every restart knows it.  A hidden file, which _static never serves.  It is
        written whole beside its place and linked in, so no task ever reads a part of it, and a
        file that is not a key (empty, cut short) is replaced (review of 13 December 2026:  made
        in two steps, an empty one stopped every links document).

        After PREVIEW_KEY_DAYS a new one is made, and the one before is kept beside it
        (.preview-key.old) and still read for an hour, for the addresses it signed;  earlier=True
        gives that one, or None.
        """
        path = os.path.join(self.workdir, '.preview-key')
        if earlier:
            try:
                if time.time() - os.stat(path + '.old').st_ctime > 3600:
                    return None
                with open(path + '.old') as f:
                    key = f.read().strip()
                return key.encode() if re.fullmatch(r'[0-9a-f]{64}', key) else None
            except OSError:
                return None
        for _ in range(3):
            try:
                with open(path) as f:
                    key = f.read().strip()
                if re.fullmatch(r'[0-9a-f]{64}', key):
                    if time.time() - os.stat(path).st_mtime < PREVIEW_KEY_DAYS * 86400:
                        return key.encode()
                    os.replace(path, path + '.old')     # its time is up:  kept for the addresses it signed
                else:
                    os.unlink(path)                     # not a key:  make another
            except FileNotFoundError:
                pass
            new = f'{path}.{os.getpid()}.{os.urandom(4).hex()}'
            fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, 'w') as f:
                    f.write(os.urandom(32).hex())
                try:
                    os.link(new, path)                  # fails if another task's is there first:  then theirs is read
                except FileExistsError:
                    pass
            finally:
                os.unlink(new)
        raise OSError('no key for pictures could be made or read')

    def _sign_or_not(self):
        """The signer the links are given:  _preview_sig, or None (unsigned addresses) if there is no key to sign with."""
        try:
            self._signing_key()
            return self._preview_sig
        except OSError as e:
            sys.stderr.write(f'links: the pictures\' addresses are not signed: {e!r}\n')
            return None

    def _preview_sig(self, ident, size=None, now=None):
        """A signature for the picture of this image at this size, good for PREVIEW_SIG_SECONDS:  "<until>.<hex>"."""
        from TAP import preview
        until = int((now or time.time()) + PREVIEW_SIG_SECONDS)
        mac = hmac.new(self._signing_key(), f'{ident}|{int(size or preview.DEFAULT_SIZE)}|{until}'.encode(), 'sha256').hexdigest()[:32]
        return f'{until}.{mac}'

    def _preview_signed(self, ident, pairs, size=None, now=None):
        """Whether the request carries a signature, still good, for the picture of this image at this size."""
        from TAP import preview
        said = [v for k, v in pairs if k.upper() == 'SIG']
        if len(said) != 1 or not re.fullmatch(r'[0-9]{1,12}\.[0-9a-f]{32}', said[0]):
            return False
        until, mac = said[0].split('.')
        if int(until) < (now or time.time()) or int(until) > (now or time.time()) + PREVIEW_SIG_SECONDS + 60:
            return False
        try:
            keys = [self._signing_key(), self._signing_key(earlier=True)]
        except OSError as e:
            sys.stderr.write(f'preview: no key for pictures: {e!r}\n')
            return False
        signed = f'{ident}|{int(size or preview.DEFAULT_SIZE)}|{until}'.encode()
        return any(hmac.compare_digest(hmac.new(key, signed, 'sha256').hexdigest()[:32], mac) for key in keys if key)

    def _preview(self, what, query):
        """
        A picture of an image (TAP/preview.py):  made on the first asking
        and kept in the work area.  The limits apply as to a cutout, and
        what is sent is counted and recorded.
        """
        if what != '/image' or self.command not in ('GET', 'POST'):
            return self.send_error(404)
        pairs = self._pairs(query)
        if pairs is None:
            return

        from TAP import cutout, preview
        started = time.time()
        client = self._client()
        # Not the signature:  whoever reads the record within its time would hold a working address.
        asked = ' '.join(f'{k}={v}' for k, v in pairs if k.upper() != 'SIG')[:500]

        def refuse(message, status):
            self._refuse(message, None, status=status)
            log_query(self.command, '/preview/image', client, started, 0, None, False, sent=0, note={'q': asked, 'err': message})

        try:
            ident, size = preview.request(pairs)
        except cutout.CutoutError as e:
            return refuse(str(e), e.status)

        if HARD_LIMIT > 0:
            signal.alarm(min(HARD_LIMIT, 600))
        if PROCESS_MEMORY > 0:
            try:
                import resource
                resource.setrlimit(resource.RLIMIT_DATA, (PROCESS_MEMORY, PROCESS_MEMORY))
            except (ImportError, ValueError, OSError) as e:
                sys.stderr.write(f'no memory limit set for the request: {e!r}\n')

        if not self._admit(client):
            return self._refuse('This service is busy with other requests.  Try again shortly.', 5)
        try:
            if self._over_volume(client):
                return
            try:
                row = self._images([ident], ('obs_publisher_did', 'access_url', 'hdu')).get(ident)
            except Exception as e:
                sys.stderr.write(f'preview: the image was not looked up: {e!r}\n')
                return refuse('The image could not be looked up.  Try again shortly.', 503)
            if row is None and self._preview_signed(ident, pairs, size):
                # An image this asker may not see, named by an address this service signed
                # for someone who may (its links;  Handler._preview_sig).
                os.environ['TAP_SEE_ALL'] = '1'
                try:
                    row = self._images([ident], ('obs_publisher_did', 'access_url', 'hdu')).get(ident)
                except Exception as e:
                    sys.stderr.write(f'preview: the image was not looked up: {e!r}\n')
                    return refuse('The image could not be looked up.  Try again shortly.', 503)
                finally:
                    os.environ.pop('TAP_SEE_ALL', None)
                note_signed = True
            else:
                note_signed = False
            if row is None or not self._own_file_named(row[1], see_all=note_signed):
                return refuse('No image of this service has that ID (the obs_publisher_did of ivoa.obscore).', 404)
            _, address, hdu = row

            path = preview.kept_path(self.workdir, ident, address, int(hdu or 0), size)
            body, note = preview.kept(path), {'q': asked}
            if note_signed:
                note['signed'] = True
            if body is None:
                read = None
                try:
                    if not self._admit_image():
                        raise cutout.CutoutError('This service is making as many cutouts and previews as it makes at once.  Try again shortly.', 503)
                    read, _ = cutout.reader(address, self.own_hosts, served=self._table_served)
                    self._out_of_time('/preview/image', client, started, asked, read)
                    body, about = preview.render(read, int(hdu or 0), size)
                except cutout.CutoutError as e:
                    return refuse(str(e), e.status)
                except MemoryError:
                    return refuse('This preview needs more memory than a request may have.', 413)
                finally:
                    self._sent(client, getattr(read, 'count', 0))      # what was read counts as volume, as for a cutout
                preview.keep(path, body)
                note['read'] = about['read']
                if about.get('sampled'):
                    note['sampled'] = True

            self.send_response(200)
            self.send_header('Content-Type', 'image/png')
            self.send_header('Content-Length', str(len(body)))
            # Inline, so a browser still shows it;  the name, so a download keeps it as a PNG.
            self.send_header('Content-Disposition', f'inline; filename="{preview.file_name(address, hdu, size)}"')
            self.send_header('Cache-Control', 'private, max-age=3600')
            self.end_headers()
            sent = 0
            try:
                self.wfile.write(body)
                sent = len(body)
            except OSError:
                self.close_connection = True
            finally:
                self._sent(client, sent)
                log_query(self.command, '/preview/image', client, started, 0, None, False, sent=sent, note=note)
        finally:
            self._release()

    def _table_served(self, table):
        from TAP import datafiles
        return datafiles.is_served(table, self.workdir)

    def _out_of_time(self, path, client, started, asked, read):
        """
        From here on, the alarm that ends this request says so in the record
        and counts what was read.  (Unhandled, it ended the process with no
        line at all.)  The reader's own deadline comes first for an archive
        that is slow;  this is for whatever else holds a request.
        """
        def ended(signum, frame):
            try:
                self._sent(client, getattr(read, 'count', 0))
                log_query(self.command, path, client, started, 0, None, False, sent=0,
                          note={'q': asked, 'err': 'The request ran out of time and was ended.'})
            finally:
                os._exit(1)
        try:
            signal.signal(signal.SIGALRM, ended)
        except (ValueError, OSError):
            pass

    def _is_listed(self, rel):
        """Is /data/<rel> on this service the access_url of an image of ivoa.obscore?"""
        return self._listing(rel)[0]

    def _listing(self, rel):
        """
        (listed, private):  is /data/<rel> the access_url of an image that this request may see
        IN THE TABLE WHOSE FOLDER HOLDS IT, and is that table a private one (a label in the
        catalog's aiab.access)?  The table is the folder's own, not any table of ivoa.obscore:
        a row of a public table that named a file under a private table's folder would otherwise
        hand that file to everyone (review of 13 December 2026;  no ingest makes such a row, and
        nothing refused one).
        """
        from TAP import duckdbsupport
        from TAP.configparam import configParam
        info = configParam(self.conf).connectInfo
        table = rel.split('/', 1)[0]
        if str(info.get('dbms', '')).lower() != 'duckdb' or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', table):
            return False, False
        addresses = [f'{scheme}://{host}/data/{rel}' for host in self.own_hosts for scheme in ('https', 'http')]
        if not addresses:
            return False, False
        conn = duckdbsupport.connect(info)
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT count(*) FROM duckdb_columns() WHERE schema_name = 'main' AND table_name = ? "
                           "AND column_name = 'access_url'", [table])
            if not cursor.fetchone()[0]:
                return False, False
            marks = ', '.join('?' for _ in addresses)
            cursor.execute(f'SELECT count(*) FROM main."{table}" WHERE access_url IN ({marks})', addresses)
            if not cursor.fetchone()[0]:
                return False, False
            cursor.execute("SELECT count(*) FROM duckdb_tables() WHERE schema_name = 'aiab' AND table_name = 'access'")
            if not cursor.fetchone()[0]:
                return True, False
            cursor.execute('SELECT count(*) FROM aiab.access WHERE table_name = ?', [table])
            return True, bool(cursor.fetchone()[0])
        finally:
            conn.close()

    def _own_file_named(self, address, see_all=False):
        """
        For a cutout or a picture:  if the image's address is a file of this service (/data/... on
        one of its names), is it named by the table whose folder holds it, as this request sees
        that table (see_all:  as the signed address of a picture is looked up)?  Any other address
        is another archive's, and is as the row gives it.
        """
        parts = urlsplit(address or '')
        if not (parts.path.startswith('/data/') and parts.hostname in self.own_hosts):
            return True
        if see_all:
            os.environ['TAP_SEE_ALL'] = '1'
        try:
            return self._listing(unquote(parts.path[len('/data/'):]))[0]
        except Exception as e:
            sys.stderr.write(f'an image file was not looked up in its own table: {e!r}\n')
            return False
        finally:
            if see_all:
                os.environ.pop('TAP_SEE_ALL', None)

    def _choices(self, columns, most):
        """{column: its distinct values in ivoa.obscore, at most `most`}, for the image search's description of itself."""
        from TAP import duckdbsupport
        from TAP.configparam import configParam
        info = configParam(self.conf).connectInfo
        if str(info.get('dbms', '')).lower() != 'duckdb':
            return {}
        conn = duckdbsupport.connect(info)
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT column_name FROM duckdb_columns() WHERE schema_name = 'ivoa' AND table_name = 'obscore'")
            has = {r[0] for r in cursor.fetchall()}
            out = {}
            for column in columns:
                if column in has:
                    cursor.execute(f'SELECT DISTINCT "{column}" FROM ivoa.obscore WHERE "{column}" IS NOT NULL ORDER BY 1 LIMIT {int(most)}')
                    out[column] = [str(r[0]) for r in cursor.fetchall()]
            return out
        finally:
            conn.close()

    def _images(self, idents, columns):
        """{obs_publisher_did: row} of the images of ivoa.obscore with these IDs, each row these columns."""
        from TAP import duckdbsupport
        from TAP.configparam import configParam
        info = configParam(self.conf).connectInfo
        if str(info.get('dbms', '')).lower() != 'duckdb':
            return {}
        conn = duckdbsupport.connect(info)
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT column_name FROM duckdb_columns() WHERE schema_name = 'ivoa' AND table_name = 'obscore'")
            has = {r[0] for r in cursor.fetchall()}
            if 'obs_publisher_did' not in has:
                return {}
            cols = ', '.join(c if c in has else 'NULL' for c in columns)
            marks = ', '.join('?' for _ in idents)
            cursor.execute(f'SELECT {cols} FROM ivoa.obscore WHERE obs_publisher_did IN ({marks})', list(idents))
            out = {}
            for row in cursor.fetchall():
                out.setdefault(row[0], row)
            return out
        finally:
            conn.close()

    def _image(self, ident):
        """
        (access_url, s_region, hdu, dataproduct_type, em_min, em_max, aiab_table) of the image with this
        obs_publisher_did in ivoa.obscore, or None.  (The last four are None where the view lacks them.)
        """
        from TAP import duckdbsupport
        from TAP.configparam import configParam
        info = configParam(self.conf).connectInfo
        if str(info.get('dbms', '')).lower() != 'duckdb':
            return None
        conn = duckdbsupport.connect(info)
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT count(*) FROM duckdb_views() WHERE schema_name = 'ivoa' AND view_name = 'obscore'")
            if not cursor.fetchone()[0]:
                return None
            cursor.execute("SELECT count(*) FROM duckdb_columns() WHERE schema_name = 'ivoa' AND table_name = 'obscore' AND column_name = 'hdu'")
            hdu = 'hdu' if cursor.fetchone()[0] else '0'
            cursor.execute("SELECT count(*) FROM duckdb_columns() WHERE schema_name = 'ivoa' AND table_name = 'obscore' AND column_name = 'aiab_table'")
            own = 'aiab_table' if cursor.fetchone()[0] else 'NULL'
            ask = f'SELECT access_url, s_region, {hdu}, dataproduct_type, em_min, em_max, {own} FROM ivoa.obscore WHERE obs_publisher_did = ? LIMIT 1'
            cursor.execute(ask, [ident])
            row = cursor.fetchone()
            # An ID that has lost its "#<hdu>":  Firefly's "Prepare Download" writes the ID
            # into the cutout's address without encoding its "#", so what follows it never
            # reaches a server (seen 13 December 2026).  It is then the file's first image.
            if row is None and '#' not in ident:
                cursor.execute(ask, [ident + '#0'])
                row = cursor.fetchone()
            return row
        finally:
            conn.close()

    def _image_more(self, row):
        """
        {dataproduct_type, em_min, em_max, spectral, companions, sky_wcs} of an image row from `_image`:
        the last three from the collection's own table (a few kilobytes, not in ivoa.obscore), where it
        has them.  Through the person's own connection, so a table they may not see gives nothing.
        """
        out = {'dataproduct_type': row[3] if len(row) > 3 else None,
               'em_min': row[4] if len(row) > 4 else None, 'em_max': row[5] if len(row) > 5 else None}
        table = row[6] if len(row) > 6 else None
        if not table or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,62}', str(table)):
            return out
        from TAP import duckdbsupport
        from TAP.configparam import configParam
        conn = duckdbsupport.connect(configParam(self.conf).connectInfo)
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT column_name FROM duckdb_columns() WHERE schema_name = 'main' AND table_name = ? "
                           "AND column_name IN ('spectral', 'companions', 'sky_wcs')", [table])
            cols = [c[0] for c in cursor.fetchall()]
            if cols:
                cursor.execute(f'SELECT {", ".join(cols)} FROM main."{table}" WHERE access_url = ? AND hdu = ? LIMIT 1', [row[0], row[2]])
                got = cursor.fetchone()
                if got:
                    out.update(zip(cols, got))
        except Exception as e:
            sys.stderr.write(f'image: its spectral axis was not looked up: {e!r}\n')
        finally:
            conn.close()
        return out

    def _data(self, rel, body=True):
        """
        A file of a served table (TAP/datafiles.py):  answered with a redirect
        to a signed address in the bucket, after the limits have had their
        say and the file's size has been counted against the client's volume.
        A file of a private collection is sent by this server itself, as the
        portal's are (PRIVATE_FILES=stream, the default;  "redirect" goes back to
        the bucket's address):  no address that anyone holding it could use
        again leaves the service, and what is counted is what went out.
        """
        from TAP import datafiles
        started = time.time()
        if not datafiles.configured():
            return self.send_error(404)
        client = self._client()
        try:
            table, key = datafiles.key_of(rel)
            # Only a file that a served image table names:  not an earlier ingest's, not one staged and
            # unpublished, not one a removed table left behind (all of which lie under the same folder).
            listed, private = self._listing(rel) if datafiles.is_served(table, self.workdir) else (False, False)
            size = datafiles.size_of(key) if listed else None
        except ValueError:
            size = None
        except Exception as e:
            sys.stderr.write(f'data file not looked up: {e!r}\n')
            return self.send_error(503, 'The file store did not answer.  Try again shortly.')
        if size is None:
            return self.send_error(404)
        if body and self._over_volume(client):
            return
        byte_range, count = datafiles.asked(self.headers.get('Range'), size) if body else (None, 0)
        streamed = private and os.environ.get('PRIVATE_FILES', 'stream').strip().lower() != 'redirect'
        if client in self.shared_clients or streamed:
            if body and datafiles.impossible(self.headers.get('Range'), size):
                # (It used to be answered with the whole file;  the bucket itself says 416 to the others.)
                self.send_response(416)
                self.send_header('Content-Range', f'bytes */{size}')
                self.send_header('Content-Length', '0')
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                return
            return self._data_sent(rel, key, size, byte_range, count, client, started, body, private)
        try:
            where = datafiles.signed(key, 'GET' if body else 'HEAD', byte_range)
        except Exception as e:
            sys.stderr.write(f'data file not signed: {e!r}\n')
            return self.send_error(503, 'The file store did not answer.  Try again shortly.')
        self.send_response(302)
        self.send_header('Location', where)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', '0')
        self.end_headers()
        if body:
            # Counted when the address is given out:  the bytes themselves go from the bucket.
            # A small range counts as the least the count writes down, or a file could be had in pieces for nothing.
            self._sent(client, max(count, _volume.SMALL))
            log_query('GET', '/data/' + rel, client, started, 0, None, False, sent=count)

    def _data_sent(self, rel, key, size, byte_range, count, client, started, body, private=False):
        """
        A file of the service's own, sent to the portal by this server, where anyone else is sent
        to the bucket:  Firefly carries its bearer header to the bucket's signed address after the
        redirect, and the bucket refuses a request with two kinds of authorization (seen live,
        12 December 2026:  400 for every file).  Counted by what went out, as a work-area file is.
        """
        from TAP import datafiles
        if body and not self._admit_download(client):
            return self._too_many_files(client)
        sent = 0
        try:
            try:
                got = datafiles.opened(key, byte_range) if body else None
            except Exception as e:
                sys.stderr.write(f'data file not read: {e!r}\n')
                return self.send_error(503, 'The file store did not answer.  Try again shortly.')
            ctype = mimetypes.guess_type(rel)[0] or 'application/octet-stream'
            if body and got.get('ContentRange'):
                self.send_response(206)
                self.send_header('Content-Range', got['ContentRange'])
            else:
                self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(got['ContentLength'] if body else size))
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            if body:
                stream = got['Body']
                try:
                    while True:
                        chunk = stream.read(1 << 20)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        sent += len(chunk)
                except OSError:
                    self.close_connection = True
                finally:
                    stream.close()
        finally:
            if body:
                self._sent(client, sent)
                log_query('GET', '/data/' + rel, client, started, 0, None, False, sent=sent,
                          note=dict({'via': 'server'}, **({'private': True} if private else {})))
            self._release()

    def _static(self, rel, body=True):
        root = os.path.realpath(self.workdir)
        full = os.path.realpath(os.path.join(root, rel))
        name = os.path.basename(full)

        # A signed-in person's job's files are theirs alone (TAP/jobworker.py, yours).
        inside = full[len(root):].lstrip(os.sep).split(os.sep)
        if len(inside) >= 3 and inside[0] == 'TAP' and inside[1].startswith('tap_'):
            from TAP import jobworker
            client = self._client()
            if not jobworker.yours(os.path.join(root, 'TAP', inside[1]), jobworker.holder(client, _FOR)):
                return self.send_error(404)

        hidden = any(part.startswith('.') for part in full[len(root):].split(os.sep))

        if (not full.startswith(root + os.sep) or not os.path.isfile(full) or hidden
                or any(fnmatch.fnmatch(name, p) for p in PRIVATE_FILES)):
            return self.send_error(404)

        ctype = mimetypes.guess_type(full)[0] or 'application/octet-stream'
        if full.endswith('.xml'):
            ctype = 'text/xml'

        # A result fetched from the work area counts toward the client's
        # volume for the day, as one returned by a sync query does.
        client = self._client()
        if body and self._over_volume(client):
            return
        if body and not self._admit_download(client):
            return self._too_many_files(client)

        try:
            with open(full, 'rb') as f:
                size = os.fstat(f.fileno()).st_size
                self.send_response(200)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(size))
                self.end_headers()
                if body:
                    # What is counted is what went out, also when the client
                    # hangs up part-way:  a download cut short and started
                    # again used to count for nothing.
                    sent = 0
                    try:
                        while True:
                            chunk = f.read(1 << 20)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            sent += len(chunk)
                    finally:
                        self._sent(client, sent)
        finally:
            self._release()

    def _tap(self, path_info, query, length=None):
        """Run the CGI entry point in this (already forked) process."""

        try:
            if length is None:          # (given by a caller that has read the body itself)
                length = int(self.headers.get('Content-Length', '0') or '0')
        except ValueError:
            return self.send_error(400)

        if length < 0:
            return self.send_error(400)

        # A form that is not an upload is a query and a few settings.  Read
        # as a form, a body costs some fifty times its size in memory, so
        # tens of megabytes of "a=1&a=1&..." were gigabytes (found in
        # review, 23 November 2026).
        # (The type itself, not anything written after it:  "...urlencoded; note=multipart/form-data"
        # passed for an upload until 14 December 2026.)
        if length > FORM_MOST and (self.headers.get('Content-Type') or '').split(';')[0].strip().lower() != 'multipart/form-data':
            # What is nearly sent already is read and dropped, so that the
            # client hears the answer and not a closed connection.
            left = min(length, 4 * FORM_MOST)
            while left > 0:
                chunk = self.rfile.read(min(left, 1 << 16))
                if not chunk:
                    break
                left -= len(chunk)
            self.close_connection = True
            return self.send_error(413, 'A request that is not an upload may be at most %d bytes' % FORM_MOST)

        # However it goes, this request's process does not outlive this:  an
        # upload is read before the query's own time limit starts, and
        # reading a hostile one could run for ever, holding its place.
        if HARD_LIMIT > 0:
            signal.alarm(HARD_LIMIT)

        # And it has a size.  The engine's memory limit does not count a
        # single huge value, nor what Python holds of a result or an upload:
        # one request could take several GB and have the kernel kill
        # whatever else was running in the container (found in review, 23
        # November 2026).  With this the request itself fails.
        if PROCESS_MEMORY > 0:
            try:
                import resource
                resource.setrlimit(resource.RLIMIT_DATA, (PROCESS_MEMORY, PROCESS_MEMORY))
            except (ImportError, ValueError, OSError) as e:
                sys.stderr.write(f'no memory limit set for the request: {e!r}\n')

        # If the container runs out of memory all the same, the kernel
        # chooses a process to kill.  Let it be a request and not the server
        # itself, whose death is the container's (and with it every other
        # request, and a minute without the service).  A process may raise
        # its own score without any privilege;  an async job's worker,
        # forked from here, keeps it.
        try:
            with open('/proc/self/oom_score_adj', 'w') as f:
                f.write('700')
        except OSError:
            pass                        # not Linux, or not allowed:  as before

        client = self._client()
        # Asking how a job is doing takes no place.  It does no work, and a
        # client that is refused the answer takes its job for failed:  Firefly
        # showed "Error getting phase" for a search that was in fact running
        # (21 November 2026).  The firewall in front still bounds how often.
        if not (self.command in ('GET', 'HEAD') and JOB_STATUS.match(path_info or '')) and not self._admit(client):
            if self._why == 'total':
                body = (f'This service is handling {self.total_limit} requests, the most it takes at once.  '
                        f'Try again shortly.\n').encode()
            elif self._why == 'user':
                body = (f'Too many requests in progress through this portal for {self._user(client)} '
                        f'(this service handles {self.shared_user_limit} at once for one of its users).  '
                        f'Try again shortly.\n').encode()
            elif client in self.shared_clients:
                body = (f'Too many requests in progress through this portal '
                        f'(this service handles {self._limit(client)} at once for all its users).  Try again shortly.\n').encode()
            else:
                body = (f'Too many requests in progress from {client} '
                        f'(this service handles {self._limit(client)} at once for one client).  Try again shortly.\n').encode()
            self._refuse(body, 5)
            return

        if self._over_volume(client):
            self._release()
            return

        # The request body becomes standard input.  It is spooled to an
        # unnamed file because part of it is already in this handler's
        # read buffer, and uploads can be hundreds of megabytes.
        body = tempfile.TemporaryFile(dir=self.workdir)
        left = length
        while left > 0:
            chunk = self.rfile.read(min(left, 1 << 20))
            if not chunk:
                break
            body.write(chunk)
            left -= len(chunk)
        body.flush()
        body.seek(0)

        self.log_request('-')

        for key in [k for k in os.environ if k.startswith('HTTP_')]:
            del os.environ[key]

        os.environ.update({
            'GATEWAY_INTERFACE': 'CGI/1.1',
            'SERVER_PROTOCOL': 'HTTP/1.1',
            'SERVER_SOFTWARE': 'nexsciTAP-forkserver/1.0',
            'REQUEST_METHOD': self.command,
            'QUERY_STRING': query,
            'PATH_INFO': path_info,
            'SCRIPT_NAME': '/TAP',
            'REMOTE_ADDR': self.client_address[0],
            'TAP_CLIENT': client,
            'TAP_USER': self._user(client),
            'TAP_ASYNC_STDERR': 'keep',
            'CONTENT_TYPE': self.headers.get('Content-Type', ''),
            'CONTENT_LENGTH': str(length),
            'HTTP_HOST': self.headers.get('Host', ''),
            'TAP_CONF': self.conf,
        })

        # Standard input and output now belong to the request.  Every other
        # reference to the client connection and to the listening socket is
        # dropped, so that an async job's background process, which points
        # its standard streams at /dev/null, holds neither of them open.
        #
        # The handler's read timeout put the socket in non-blocking mode,
        # which is a property of the connection, not of this file object.
        # The service writes with plain blocking writes, and would otherwise
        # fail part way through any response larger than the socket buffer
        # whenever the client reads more slowly than it writes.
        sys.stdout.flush()
        self.connection.setblocking(True)
        os.dup2(body.fileno(), 0)
        os.dup2(self.connection.fileno(), 1)
        body.close()

        # Everything the service answers with goes through sys.stdout;
        # count it, for the record of the request and the client's volume.
        counted = sys.stdout = _volume.Counted(sys.stdout)

        self.close_connection = True
        self.rfile = self.wfile = _Closed()
        os.close(self.connection.detach())
        self.server.socket.close()

        os.chdir(self.workdir)

        # Whoever asked may give up, or a proxy in front may time out, while
        # the query runs on.  Watch the connection, and stop the query if
        # the other end closes it.  The whole request has been read by now,
        # so anything "readable" on the connection is its end.
        gone = []
        # (Sync requests only:  an async request answers at once, and forks,
        # which a process with a second thread should not do.)
        if self.stop_abandoned and (path_info or '').startswith('/sync'):
            _watch_for_hangup(1, gone)

        _tap.Tap.pid = os.getpid()
        _tap.Tap.debugfname = '/tmp/tap_' + str(os.getpid()) + '.debug'
        try:
            _tap.Tap.form = _cgi.FieldStorage(max_num_fields=FORM_FIELDS)
        except ValueError:
            self._release()
            # The connection is this process's standard output by now.
            said = 'Too many fields in the request (at most %d).\n' % FORM_FIELDS
            sys.stdout.write('HTTP/1.1 400 Bad Request\r\nContent-Type: text/plain\r\n'
                             'Content-Length: %d\r\nConnection: close\r\n\r\n%s' % (len(said), said))
            sys.stdout.flush()
            return

        started = time.time()
        request_pid = os.getpid()
        seen = []

        class Request(_tap.Tap):
            # The service does its work in the constructor and usually leaves
            # it by SystemExit, so this is the only hold on the object.
            def __new__(cls, *args, **kwargs):
                seen.append(super().__new__(cls))
                return seen[0]

            # The message of a failed query is not kept on the object.
            def __printError__(self, fmt, errmsg, **kwargs):
                self.said = errmsg
                return super().__printError__(fmt, errmsg, **kwargs)

            def __writeAsyncError__(self, errmsg, *args, **kwargs):
                self.said = errmsg
                return super().__writeAsyncError__(errmsg, *args, **kwargs)

        status = 0
        try:
            Request()
        except SystemExit:
            pass
        except BaseException:
            status = 1
            if gone:                    # nobody to tell; the failed write is expected
                sys.stderr.write('request abandoned by its client; stopped\n')
            else:
                import traceback
                traceback.print_exc()

        # The query as the client wrote it; the service keeps only its translation.
        asked = ''
        try:
            form = _tap.Tap.form
            for key in form.keys():
                if key.lower() == 'query':
                    asked = form[key].value
        except Exception:
            pass

        try:
            log_query(self.command, path_info, client, started, status,
                      seen[0] if seen else None, os.getpid() != request_pid, asked,
                      counted.sent if os.getpid() == request_pid else None)
        except Exception as e:                      # a record, never a reason to fail
            sys.stderr.write(f'query record failed: {e!r}\n')

        # Leave here: the socket server's own clean-up expects a connection
        # this process no longer holds.
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except (OSError, ValueError):
            pass

        if os.getpid() == request_pid:
            self._sent(client, counted.sent)
            _forget_sync(seen[0] if seen else None, self.workdir)

        self._release()
        _tap.jobworker.finished()

        os._exit(status)


def _watch_for_hangup(fd, gone):
    """Start a thread that stops this process's queries when the peer of socket `fd` closes.

    Returns an event that ends the watch when set, or None if `fd` is not a socket.
    """
    import select
    import socket
    import stat
    import threading

    try:
        if not stat.S_ISSOCK(os.fstat(fd).st_mode):
            return
        sock = socket.socket(fileno=os.dup(fd))
    except OSError:
        return

    mine = os.getpid()
    stop = threading.Event()

    def watch():
        try:
            while os.getpid() == mine and not stop.is_set():
                readable, _, _ = select.select([sock], [], [], 1.0)
                if not readable:
                    continue
                try:
                    data = sock.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
                except BlockingIOError:
                    continue
                except OSError:
                    data = b''
                if data:
                    return              # more arrived:  not what was expected; leave the request alone
                gone.append(True)
                from TAP import duckdbsupport
                # The query may not have started yet;  keep at it until the process ends.
                while not stop.is_set():
                    duckdbsupport.abandon()
                    time.sleep(0.5)
        except Exception as e:          # a watch, never a reason to fail
            sys.stderr.write(f'connection watch ended: {e!r}\n')

    threading.Thread(target=watch, daemon=True).start()
    return stop


def _forget_sync(tap, workdir):
    """
    Remove what a sync query left in the work area:  its answer has gone to
    the client, and nothing can ask for it again.  It used to stay for the
    retention period, a result file for every query, on a file system that
    bills by the gigabyte (found in review, 23 November 2026).
    TAP_KEEP_SYNC=1 keeps them, to look at.
    """
    if tap is None or os.environ.get('TAP_KEEP_SYNC', '') not in ('', '0'):
        return
    try:
        # (And a request for the table list:  its file names every table its asker may see, private
        # ones for the panel, and stayed for anyone with its id;  review of 13 December 2026.)
        if getattr(tap, 'tapcontext', '') not in ('sync', 'tables'):
            return
        mine = os.path.realpath(getattr(tap, 'userWorkdir', '') or '')
        home = os.path.realpath(os.path.join(workdir, 'TAP'))
        if os.path.dirname(mine) == home and os.path.basename(mine).startswith('tap_') and os.path.isdir(mine):
            shutil.rmtree(mine, ignore_errors=True)
    except Exception as e:                          # tidying, never a reason to fail
        sys.stderr.write(f'sync work area not removed: {e!r}\n')


QUERY_RECORD = 'TAPQ'
VERSION_RECORD = 'TAPV'
QUERY_TEXT_LIMIT = 4000


_FOR = ''        # which of a portal's users this process's request is for
_FROM = ''       # the address of a request whose client is an account


def log_query(method, path_info, client, started, status, tap, is_job, asked='', sent=None, note=None):
    """
    One line on standard error for each request the service handled, as JSON
    after the word TAPQ, for whoever counts queries from the log:

        t       when the request arrived (seconds since 1970)
        ms      how long this process spent on it
        client  who asked (see Handler._client)
        m, path the request
        job     true for the line an async job's own process writes when the
                query is over; the request that submitted or started the job
                has a line of its own
        phase   COMPLETED or ERROR for a query that ran; absent otherwise
        rows    rows returned, for a query that completed
        id      the job, for a request about an async job
        fmt, q  the output format and the query as the client sent it (ADQL).
                For a job started by a later request, which carries no
                query, q is the service's translation of it
        err     the service's message, for a query that failed
        bytes   what the request was answered with, headers included; absent
                for the line an async job's own process writes
    """

    rec = {'t': round(started, 3), 'ms': int((time.time() - started) * 1000),
           'client': client, 'm': method, 'path': path_info or '/', 'job': bool(is_job)}

    # Which of a portal's users it was for (Handler._user).
    if _FOR or os.environ.get('TAP_USER'):
        rec['for'] = _FOR or os.environ['TAP_USER']
    # The address a signed-in client's request came from (the client is then the account).
    if _FROM:
        rec['addr'] = _FROM

    if sent is not None:
        rec['bytes'] = int(sent)

    # What a request that is not a query has to say of itself (a cutout:  what was asked, what was read).
    for key, value in (note or {}).items():
        rec[key] = value if isinstance(value, (int, float)) else ' '.join(str(value).split())[:QUERY_TEXT_LIMIT]

    if status:
        rec['phase'] = 'ERROR'
        rec['err'] = 'internal error'

    if tap is not None:
        query = asked or getattr(tap, 'query', '') or ''
        phase = getattr(tap, 'phase', '') or ''

        if query:
            rec['q'] = ' '.join(str(query).split())[:QUERY_TEXT_LIMIT]
            rec['fmt'] = getattr(tap, 'format', '') or ''

        # Which job, for a request about one: what an administrator needs
        # to find it again or to stop it.
        jobid = getattr(tap, 'id', '') or getattr(tap, 'workspace', '') or ''     # a new job has no id yet, only its place
        if jobid and (path_info or '').startswith('/async'):
            rec['id'] = str(jobid)

        said = getattr(tap, 'said', None)

        if said is not None:
            rec['phase'] = 'ERROR'
            rec['err'] = ' '.join(str(said).split())[:500]
        elif phase == 'COMPLETED' and (query or is_job):
            rec['phase'] = phase
            rec['rows'] = int(getattr(tap, 'ntot', 0) or 0)

    sys.stderr.write(QUERY_RECORD + ' ' + json.dumps(rec, separators=(',', ':')) + '\n')
    sys.stderr.flush()


def log_versions():
    """One line at start-up naming what this server is made of (TAPV + JSON)."""

    import platform

    rec = {'python': platform.python_version()}

    try:
        from importlib import metadata
        rec['nexsciTAP'] = metadata.version('nexsciTAP')
    except Exception:
        # Run from a source tree: the version is in setup.py beside the package.
        try:
            setup = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'setup.py')
            with open(setup) as f:
                rec['nexsciTAP'] = re.search(r"version\s*=\s*['\"]([^'\"]+)", f.read()).group(1)
        except Exception:
            pass

    for name in ('duckdb', 'pyarrow', 'astropy'):
        try:
            rec[name] = __import__(name).__version__
        except Exception:
            pass

    if os.environ.get('TAP_COMMIT'):
        rec['commit'] = os.environ['TAP_COMMIT']

    sys.stderr.write(VERSION_RECORD + ' ' + json.dumps(rec, separators=(',', ':')) + '\n')
    sys.stderr.flush()


class _Closed:
    """Stand-in for the handler's socket files once the socket is handed over."""

    closed = True

    def flush(self):
        pass

    def close(self):
        pass


class Server(socketserver.ForkingMixIn, http.server.HTTPServer):

    allow_reuse_address = True
    request_queue_size = 64
    max_children = 16

    # Sent by this process itself, without a child, when every child is busy.
    FULL = ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<VOTABLE version="1.3" xmlns="http://www.ivoa.net/xml/VOTable/v1.3">\n'
            '<RESOURCE type="results">\n<INFO name="QUERY_STATUS" value="ERROR">\n'
            'This service is as busy as it can be.  Try again shortly.\n'
            '</INFO>\n</RESOURCE>\n</VOTABLE>\n').encode()

    def collect_children(self, *, blocking=False):
        # The library's own waits, when every child is busy, for one to
        # end, and answers nobody meanwhile:  not the health check, and not
        # with a refusal.  Sixteen requests that were slow to finish stopped
        # the server so (found in review, 23 November 2026).  This only
        # gathers the children that have ended.
        if not self.active_children:
            return
        for pid in list(self.active_children):
            try:
                done, _ = os.waitpid(pid, 0 if blocking else os.WNOHANG)
            except ChildProcessError:
                done = pid
            except OSError:
                done = 0
            if done:
                self.active_children.discard(pid)

    def process_request(self, request, client_address):
        self.collect_children()
        if self.active_children and len(self.active_children) >= self.max_children:
            # No child to give it to.  Said from here, briefly, so that the
            # client hears why and this process goes straight on.
            try:
                request.settimeout(0.5)
                try:
                    request.recv(65536)         # the request, so that closing does not reset the answer
                except OSError:
                    pass
                request.sendall(b'HTTP/1.1 503 Service Unavailable\r\nRetry-After: 5\r\n'
                                b'Content-Type: application/x-votable+xml\r\nConnection: close\r\n'
                                b'Content-Length: ' + str(len(self.FULL)).encode() + b'\r\n\r\n' + self.FULL)
            except OSError:
                pass
            sys.stderr.write('every process busy: a request refused (503)\n')
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def service_actions(self):
        self.collect_children()

        # Background workers of async jobs outlive the request that started
        # them and are inherited by this process when it is a container's
        # first process.  Collect them so they do not pile up as zombies.
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            pass


def drop_privileges(user):
    pw = pwd.getpwnam(user)
    os.setgroups([g.gr_gid for g in grp.getgrall() if user in g.gr_mem])
    os.setgid(pw.pw_gid)
    os.setuid(pw.pw_uid)
    os.environ['HOME'] = os.environ.get('TAP_HOME', pw.pw_dir)
    os.environ['USER'] = user


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--conf', required=True, help='nexsciTAP configuration file')
    p.add_argument('--port', type=int, help='default: HTTP_PORT from the configuration')
    p.add_argument('--host', default='127.0.0.1')
    p.add_argument('--user', help='switch to this user after binding the port')
    p.add_argument('--max-children', type=int, default=16,
                   help='requests handled at once; further ones wait (default 16)')
    args = p.parse_args()

    from configobj import ConfigObj

    web = ConfigObj(args.conf)['WEB']

    Handler.conf = os.path.abspath(args.conf)
    Handler.workdir = os.path.abspath(web['TAP_WORKDIR'])
    Handler.workurl = web.get('TAP_WORKURL', '/workspace')
    names = [str(web.get('HTTP_URL', ''))] + [h for h in str(web.get('HTTP_HOSTS', '')).replace(' ', '').split(',') if h]
    Handler.own_hosts = tuple(sorted({urlsplit(n if '://' in n else '//' + n).hostname or '' for n in names} - {''}))

    Handler.client_header = str(web.get('CLIENT_HEADER', '')).strip()
    Handler.user_header = str(web.get('USER_HEADER', '')).strip()
    # Read before the switch of user:  the file is root's.  Named and missing or
    # empty, the server does not start (never open by mistake).
    secret_file = os.environ.get('PROXY_SECRET_FILE', '').strip()
    if secret_file:
        with open(secret_file) as f:
            Handler.proxy_secret = f.read().strip()
        if len(Handler.proxy_secret) < 16:
            raise SystemExit(f'{secret_file} holds no secret')
    # The key of the proxy's statements of whom the portal asks for, the same way.
    key_file = os.environ.get('VIEWER_KEY_FILE', '').strip()
    if key_file:
        with open(key_file) as f:
            key = f.read().strip()
        if not statement.KEY.fullmatch(key):
            raise SystemExit(f'{key_file} holds no key')
        Handler.viewer_key = key.encode('ascii')
        Handler.unbelieved = tempfile.TemporaryFile()
    Handler.client_limit = int(str(web.get('CLIENT_LIMIT', '') or 0).strip() or 0)
    unlimited = web.get('UNLIMITED_CLIENTS', '')
    if isinstance(unlimited, str):
        unlimited = unlimited.split(',')
    Handler.unlimited_clients = tuple(u.strip() for u in unlimited if u.strip())
    shared = web.get('SHARED_CLIENTS', '')
    if isinstance(shared, str):
        shared = shared.split(',')
    Handler.shared_clients = tuple(u.strip() for u in shared if u.strip())
    Handler.shared_client_limit = int(str(web.get('SHARED_CLIENT_LIMIT', '') or 0).strip() or 0)
    Handler.shared_user_limit = int(str(web.get('SHARED_USER_LIMIT', '') or 0).strip() or 0)

    # Bytes one client may be sent in a day, written like 20GB (TAP/volume.py).
    from TAP.volume import parse_size
    Handler.volume_limit = parse_size(web.get('VOLUME_LIMIT', ''))
    global PROCESS_MEMORY
    PROCESS_MEMORY = parse_size(os.environ.get('TAP_PROCESS_MEMORY', ''))
    Handler.shared_volume_limit = parse_size(web.get('SHARED_VOLUME_LIMIT', ''))

    Handler.total_volume_limit = parse_size(web.get('TOTAL_VOLUME_LIMIT', ''))
    Handler.total_limit = int(str(web.get('TOTAL_LIMIT', '') or 0).strip() or 0)
    if str(web.get('TOTAL_DOWNLOADS', '') or '').strip():
        Handler.download_limit = int(str(web.get('TOTAL_DOWNLOADS')).strip())
    exempt = web.get('TOTAL_EXEMPT', 'health')
    if isinstance(exempt, str):
        exempt = exempt.split(',')
    Handler.total_exempt = tuple(u.strip() for u in exempt if u.strip())
    Handler.stop_abandoned = str(web.get('STOP_ABANDONED', '')).strip().lower() in ('on', 'yes', 'true', '1')

    Server.max_children = args.max_children

    port = args.port or int(web.get('HTTP_PORT', 8080))
    server = Server((args.host, port), Handler)

    if args.user:
        drop_privileges(args.user)

    # Places held by requests in progress (see Handler._admit); made after
    # the switch of user, so the request processes can write here.
    Handler.rundir = tempfile.mkdtemp(prefix='tap_clients_')
    Handler.dldir = tempfile.mkdtemp(prefix='tap_downloads_')

    # tap.py expects <workdir>/TAP to exist for VOSI and async requests.
    os.makedirs(os.path.join(Handler.workdir, 'TAP'), exist_ok=True)

    preload()

    # As a container's first process this one is sent SIGTERM to stop, and
    # the kernel delivers that to a first process only if it asked for it.
    # Without this the container sat out its whole stop timeout every time.
    def stop(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)

    log_versions()
    print(f'nexsciTAP fork server: http://{args.host}:{port}/TAP  (conf {Handler.conf})', flush=True)
    server.serve_forever(poll_interval=0.5)


if __name__ == '__main__':
    main()
