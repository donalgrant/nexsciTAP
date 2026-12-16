"""
What GitHub Copilot's second round of reviews found on 14 December 2026 (donalgrant/nexsciTAP#5 to #23),
and Claude confirmed:  each test failed on the code before its fix.
"""
import http.server
import json
import re
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_panel_rewrite import panel  # noqa: E402,F401
from test_panel_access import Bucket  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LABEL = '_access.json'


@pytest.fixture
def store(panel, monkeypatch):
    """The catalog bucket with every write, copy and delete noted in order."""
    b, log = Bucket(), []
    put, delete = b.put_object, b.delete_object

    def put_object(Bucket, Key, Body, ContentType=None):
        log.append(('put', Key))
        put(Bucket, Key, Body, ContentType)

    def delete_object(Bucket, Key):
        log.append(('delete', Key))
        delete(Bucket, Key)

    def copy(self, src, bkt, key, **kw):
        log.append(('copy', key))
        b.objects[key] = b.objects[src['Key']]
    b.put_object, b.delete_object = put_object, delete_object
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: b)
    monkeypatch.setattr(panel.boto3, 'client', lambda name: type('S3', (), {'copy': copy})(), raising=False)
    monkeypatch.setattr(panel, 'keys_under', lambda prefix, bucket=None: [{'Key': k} for k in sorted(b.objects) if k.startswith(prefix)])
    for name, fn in (('staged_report', lambda f: {'ok': True}), ('with_images', lambda f, r: r), ('keep_checks', lambda *a: None),
                     ('save_state', lambda *a: None), ('change_state', lambda *a, **k: None), ('stamp', lambda: '20261214T000000Z'),
                     ('record', lambda *a: None), ('drop_image_files', lambda *a: 0)):
        monkeypatch.setattr(panel, name, fn)
    return panel, b, log


# Files whose names sort before the label's, after it, and far after:  a listing's order must not matter.
FILES = ('0001.parquet', 'Part.parquet', 'a.parquet', 'z.parquet')


def test_a_new_private_table_has_its_label_before_any_of_its_files(store):
    """Until 14 December 2026 the files were copied first:  a catalog made in between served the table to everyone."""
    panel, b, log = store
    for name in FILES:
        b.objects[f'staging/secret/{name}'] = b'x'
    panel.do_move({'id': '1', 'action': 'publish', 'folder': 'secret', 'who': 'me', 'access': ['team'], 'until': None})
    served = [(what, key) for what, key in log if key.startswith('catalogs/secret/')]
    assert served[0] == ('put', 'catalogs/secret/' + LABEL), served[:3]
    assert json.loads(b.objects['catalogs/secret/' + LABEL]) == {'groups': ['team']}
    assert all(f'catalogs/secret/{name}' in b.objects for name in FILES)


@pytest.mark.parametrize('action', ['remove', 'hide'])
def test_a_private_table_keeps_its_label_until_its_last_file_is_gone(store, action):
    """The label's name sorts before most file names, and it was deleted in that order:  the table was public on its way out."""
    panel, b, log = store
    for name in FILES + (LABEL,):
        b.objects[f'catalogs/secret/{name}'] = b'{"groups": ["team"]}' if name == LABEL else b'x'
    panel.do_move({'id': '1', 'action': action, 'folder': 'secret', 'who': 'me'})
    gone = [key for what, key in log if what == 'delete' and key.startswith('catalogs/secret/')]
    assert len(gone) == len(FILES) + 1 and gone[-1] == 'catalogs/secret/' + LABEL, gone
    assert not [k for k in b.objects if k.startswith('catalogs/secret/')]


@pytest.mark.parametrize('action, source', [('unhide', 'hidden/secret/'), ('restore', 'versions/secret/v1/')])
def test_a_private_table_put_back_has_its_label_first(store, action, source):
    panel, b, log = store
    for name in FILES + (LABEL,):
        b.objects[source + name] = b'{"groups": ["team"]}' if name == LABEL else b'x'
    panel.do_move({'id': '1', 'action': action, 'folder': 'secret', 'who': 'me', 'version': 'v1'})
    arrived = [key for what, key in log if what == 'copy' and key.startswith('catalogs/secret/')]
    assert arrived[0] == 'catalogs/secret/' + LABEL and len(arrived) == len(FILES) + 1, arrived


class _Site(http.server.BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        type(self).seen.append((self.server.server_port, self.path, self.headers.get('X-Panel-Secret')))
        if self.path.startswith('/away'):
            self.send_response(302)
            self.send_header('Location', f'http://127.0.0.1:{self.server.other}/bucket/file?sig=1')
            self.end_headers()
        elif self.path.startswith('/near'):
            self.send_response(303)
            self.send_header('Location', '/TAP/sync?there=1')
            self.end_headers()
        else:
            body = b'n\n1\n'
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def log_message(self, *a):
        pass


def test_the_panels_secret_is_not_carried_to_another_host(panel, monkeypatch):
    """A redirect off the service (a file's signed bucket address, say) was followed with X-Panel-Secret still on the request."""
    servers = [http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Site) for _ in range(2)]
    servers[0].other, servers[1].other = servers[1].server_port, servers[0].server_port
    for s in servers:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        _Site.seen.clear()
        monkeypatch.setattr(panel, 'SERVICE_URL', f'http://127.0.0.1:{servers[0].server_port}')
        monkeypatch.setattr(panel, 'SECRET', 'the-panel-secret')
        status, _ = panel.service_get('/away/data/x', {})
        assert status == 302                                            # told of the redirect, and did not go
        assert not [s for s in _Site.seen if s[0] == servers[1].server_port], _Site.seen
        status, body = panel.service_get('/near', {})                   # within the service, a redirect is followed as before
        assert status == 200 and body == b'n\n1\n'
        assert [s[2] for s in _Site.seen if s[1].startswith('/TAP/sync')] == ['the-panel-secret']
        rows, _ = panel.tap('SELECT 1')                                 # and an ordinary question is answered as before
        assert rows == [{'n': '1'}]
    finally:
        for s in servers:
            s.shutdown()


def test_a_semicolon_in_a_path_is_refused_by_the_proxy():
    """/firefly;/admin passed nginx's block on /firefly/admin, and Tomcat read it as the admin page (seen live, 14 December 2026)."""
    conf = (ROOT / 'deploy' / 'fargate' / 'nginx.conf.template').read_text()
    rule = re.search(r'\n    if \(\$request_uri ~\* "([^"]+)"\) \{ return 404; \}\n', conf)
    assert rule, 'no rule on $request_uri'
    assert conf.index(rule.group(0)) < conf.index('location /firefly {')
    refuse = re.compile(rule.group(1), re.IGNORECASE)
    for uri in ('/firefly;/admin/status', '/firefly;x=1/admin/status', '/firefly/;/admin', '/firefly/%3B/admin', '/firefly/%3b/admin', '/TAP;x/sync'):
        assert refuse.search(uri), uri
    for uri in ('/firefly/', '/firefly/admin/status', '/TAP/sync?QUERY=SELECT%201;', '/firefly/CmdSrv/sync?cmd=x;y', '/data/t/a%20b.fits'):
        assert not refuse.search(uri), uri


def test_a_label_that_cannot_be_looked_for_is_a_label_that_cannot_be_read():
    """For a table named with --table, a failed listing was taken for "no label", and the table served to everyone."""
    sys.path.insert(0, str(ROOT / 'tools'))
    import make_duckdb_catalog as tool

    def broken(pattern):
        raise OSError('HTTP 503 from S3')
    assert tool.explicit_label('s3://b/catalogs/allwise_k0_8/*.parquet', broken, lambda f: '{}') == (True, None)
    assert tool.explicit_label('s3://b/catalogs/x/*.parquet', lambda p: [], lambda f: '{}') == (False, None)
    found, groups = tool.explicit_label('s3://b/catalogs/x/*.parquet', lambda p: ['s3://b/catalogs/x/_access.json'],
                                        lambda f: '{"groups": ["team"]}')
    assert found and groups == tool.parse_access('{"groups": ["team"]}')
    assert tool.explicit_label('s3://b/catalogs/x/*.parquet', lambda p: ['f'], lambda f: 'not json') == (True, None)
