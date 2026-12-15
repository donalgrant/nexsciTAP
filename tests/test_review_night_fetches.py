"""
Fetches from addresses an outside host chooses, as GitHub Copilot's second round of reviews found them
(donalgrant/nexsciTAP#12, #16, #18, #19), taken up on the night of 14 December 2026:  the panel's look at a
published file, and the ingest's reading of a list of addresses.  Each test failed on the code before its fix.
"""
import http.server
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_panel_rewrite import panel  # noqa: E402,F401

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'tools'))
import make_image_table as mit  # noqa: E402


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        type(self).seen.append((self.server.server_port, self.path, self.headers.get('Host')))
        if self.path.startswith('/away'):
            self.send_response(302)
            self.send_header('Location', f'http://127.0.0.1:{self.server.inside}/secret')
            self.send_header('Content-Length', '0')
            return self.end_headers()
        body = b'S' * 100
        self.send_response(206)
        self.send_header('Content-Range', f'bytes 0-99/{len(body)}')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def two():
    """An archive, and something inside the deployment that the archive redirects to."""
    _Handler.seen = []
    archive = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
    inside = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
    archive.inside = inside.inside = inside.server_port
    for s in (archive, inside):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    yield archive.server_port, inside.server_port, _Handler.seen
    archive.shutdown()
    inside.shutdown()


def test_the_panel_is_not_sent_inside_by_an_archives_redirect(panel, monkeypatch, two):
    """Only the scheme of a redirect was looked at, so an archive could have the panel ask an address inside AWS."""
    archive, inside, seen = two
    real = panel._public_addresses
    monkeypatch.setattr(panel, '_public_addresses', lambda host, port: ['127.0.0.1'] if port == archive else real(host, port))
    with pytest.raises(panel.ServiceError, match='public'):
        panel.fetch_start(f'http://archive.example:{archive}/away/a.fits', 100)
    assert [port for port, _, _ in seen] == [archive], 'the inside address was never asked'
    with pytest.raises(panel.ServiceError, match='public'):
        panel.fetch_start(f'http://127.0.0.1:{inside}/secret', 100)


def test_the_panel_connects_to_the_address_it_looked_at(panel, monkeypatch, two):
    """A name that is looked up twice can answer twice:  once for the check and once, differently, for the call."""
    archive, inside, seen = two
    monkeypatch.setattr(panel, '_public_addresses', lambda host, port: ['127.0.0.1'])
    data, size = panel.fetch_start(f'http://no-such-host.invalid:{archive}/a.fits', 100)
    assert data == b'S' * 100 and size == 100
    assert seen[-1][2].startswith('no-such-host.invalid'), 'asked by its name, at the address that was checked'


def test_the_ingest_is_not_sent_inside_by_a_redirect_or_a_second_answer(monkeypatch, two):
    archive, inside, seen = two
    monkeypatch.delenv('IMAGE_HOSTS_PRIVATE', raising=False)
    monkeypatch.setattr(mit, '_checked_hosts', {'archive.example': True, 'no-such-host.invalid': True})
    real = mit._public_addresses
    monkeypatch.setattr(mit, '_public_addresses', lambda host, port: ['127.0.0.1'] if port == archive else real(host, port))
    # The connection is made to the address that was looked at, by the name it was listed under.
    source = mit.UrlSource([f'http://no-such-host.invalid:{archive}/a.fits'])
    f = source.files()[0]
    assert source.read(f, 0, 99) == b'S' * 100 and f['size'] == 100
    # And a redirect to an inside address is not followed.
    source = mit.UrlSource([f'http://archive.example:{archive}/away/a.fits'])
    with pytest.raises(mit.Problem):
        source.read(source.files()[0], 0, 99)
    assert inside not in [port for port, _, _ in seen]


def test_the_ingest_refuses_a_header_that_asks_for_enormous_distortion_tables():
    from astropy.io import fits
    h = fits.Header()
    for k, v in (('NAXIS', 2), ('NAXIS1', 10), ('NAXIS2', 10), ('CTYPE1', 'RA---TAN-SIP'), ('CTYPE2', 'DEC--TAN-SIP'),
                 ('CRPIX1', 5.0), ('CRPIX2', 5.0), ('CRVAL1', 10.0), ('CRVAL2', 20.0), ('CDELT1', -0.001), ('CDELT2', 0.001),
                 ('A_ORDER', 3000), ('B_ORDER', 2)):
        h[k] = v
    with pytest.raises(mit.Problem, match='order'):
        mit.geometry(h, (10, 10))
