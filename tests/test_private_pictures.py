"""
Pictures by signed address, private files sent by the server, and a file named by the wrong table.

From the security review of 13 December 2026 (the weekend's private-file changes):  the reviewer's
proofs, kept as tests.  Here the stand-in bucket holds a real FITS image, so a picture is really made.
"""
import http.server
import io
import json
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from tests import test_forkserver as tf

REPO = Path(__file__).resolve().parent.parent
pytest.importorskip('duckdb')
pytest.importorskip('boto3')
pytest.importorskip('astropy')

def fits_bytes():
    import numpy as np
    from astropy.io import fits
    y, x = np.mgrid[0:60, 0:80]
    h = fits.PrimaryHDU((np.hypot(x - 40, y - 30)).astype('float32'))
    h.header['CTYPE1'] = 'RA---TAN'; h.header['CTYPE2'] = 'DEC--TAN'
    h.header['CRVAL1'] = 150.0; h.header['CRVAL2'] = 20.0; h.header['CRPIX1'] = 40; h.header['CRPIX2'] = 30
    h.header['CDELT1'] = -0.005; h.header['CDELT2'] = 0.005
    b = io.BytesIO(); h.writeto(b); return b.getvalue()

def fake_s3(tables, files):
    class S3(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            key = urlsplit(self.path).path.split('/', 2)[-1]
            if 'prefix' not in parse_qs(urlsplit(self.path).query) and key in files:
                data = files[key]
                m = re.fullmatch(r'bytes=(\d+)-(\d+)', self.headers.get('Range', '') or '')
                if m:
                    a, b = int(m.group(1)), min(int(m.group(2)), len(data) - 1)
                    self.send_response(206); self.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}'); data = data[a:b + 1]
                else:
                    self.send_response(200)
                self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data); return
            prefix = parse_qs(urlsplit(self.path).query).get('prefix', [''])[0]
            found = prefix.rstrip('/').rsplit('/', 1)[-1] in tables
            body = ('<?xml version="1.0"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                    f'<Name>b</Name><Prefix>{prefix}</Prefix><KeyCount>{int(found)}</KeyCount><MaxKeys>1</MaxKeys><IsTruncated>false</IsTruncated>'
                    + (f'<Contents><Key>{prefix}part-00.parquet</Key><Size>5</Size></Contents>' if found else '') + '</ListBucketResult>').encode()
            self.send_response(200); self.send_header('Content-Type', 'application/xml')
            self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
        def do_HEAD(self):
            key = urlsplit(self.path).path.split('/', 2)[-1]
            if key in files: self.send_response(200); self.send_header('Content-Length', str(len(files[key])))
            else: self.send_response(404)
            self.end_headers()
    s = http.server.ThreadingHTTPServer(('127.0.0.1', 0), S3)
    threading.Thread(target=s.serve_forever, daemon=True).start(); return s

def catalog(root, name, hops_url='https://127.0.0.1/data/hops/t/a.fits', extra_public=None):
    import duckdb
    there = root / name
    rows = {'hops': [('ivo://t/hops#0', hops_url)], 'secret': [('ivo://t/secret#0', 'https://127.0.0.1/data/secret/t/a.fits')]}
    if extra_public: rows['hops'] += extra_public
    for table, label in (('hops', None), ('secret', ['g'])):
        (there / table).mkdir(parents=True, exist_ok=True)
        con = duckdb.connect()
        con.execute("""CREATE TABLE t(obs_publisher_did VARCHAR, obs_collection VARCHAR, obs_id VARCHAR, dataproduct_type VARCHAR,
                       calib_level BIGINT, access_url VARCHAR, access_format VARCHAR, ra DOUBLE, dec DOUBLE, s_ra DOUBLE, s_dec DOUBLE,
                       s_fov DOUBLE, s_region VARCHAR, hdu BIGINT)""")
        for did, url in rows[table]:
            con.execute("INSERT INTO t VALUES (?, ?, 'a', 'image', 2, ?, 'image/fits', 150, 20, 150, 20, 0.5, "
                        "'POLYGON ICRS 150.2 19.8 150.2 20.2 149.8 20.2 149.8 19.8', 0)", [did, table.upper(), url])
        con.execute(f"COPY t TO '{there / table}/p.parquet' (FORMAT parquet)"); con.close()
        if label: (there / table / '_access.json').write_text(json.dumps({'groups': label}))
    subprocess.run([sys.executable, str(REPO / 'tools' / 'make_duckdb_catalog.py'), '--db', str(there / 'catalog.duckdb'),
                    '--table', f'hops={there}/hops/*.parquet', '--table', f'secret={there}/secret/*.parquet'], check=True, capture_output=True)
    return there

def serve(root, name, there, s3, extra_env=None):
    env = {'DATA_FILES': 's3://b/images/', 'CATALOG_PREFIX': 's3://b/catalogs/', 'AWS_ACCESS_KEY_ID': 'AKIAEXAMPLE',
           'AWS_SECRET_ACCESS_KEY': 'x', 'AWS_DEFAULT_REGION': 'us-west-2', 'AWS_ENDPOINT_URL_S3': f'http://127.0.0.1:{s3.server_address[1]}'}
    env.update(extra_env or {})
    return tf._serve(root, name, web_extra="CLIENT_HEADER=X-Viewer-IP\nUSER_HEADER=X-User\nSHARED_CLIENTS=127.0.0.1\n", environ=env,
                     dbms=f"[DBMS]\n    DBMS=duckdb\n    DB={there}/catalog.duckdb\n    ALLOWED_DIRECTORIES={there}/\n"
                          "[SPTIND]\n    MODE=HPX\n    LEVEL=14\n    XCOL=aiab_x\n    YCOL=aiab_y\n    ZCOL=aiab_z\n    COLNAME=hpx14\n    ENCODING=BASE10\n")

MEMBER = {'X-Viewer-IP': '10.1.2.3', 'X-User': 'alice@example.edu', 'X-Groups': 'g'}
OUTSIDER = {'X-Viewer-IP': '10.1.2.4', 'X-User': 'bob@example.edu', 'X-Groups': 'other'}
ANON = {'X-Viewer-IP': '10.1.2.5'}
PORTAL_NOBODY = {'X-Viewer-IP': '127.0.0.1'}
PORTAL_ANON_USER = {'X-Viewer-IP': '127.0.0.1', 'Authorization': 'Bearer 10.9.9.9', 'X-Portal-Groups': 'g'}   # groups without an account
PORTAL_MEMBER = {'X-Viewer-IP': '127.0.0.1', 'Authorization': 'Bearer alice@example.edu', 'X-Portal-Groups': 'g'}
SECRET, HOPS = 'ivo://t/secret#0', 'ivo://t/hops#0'

def sigs(base, ident, who):
    text = requests.get(base + '/datalink/links', params={'ID': ident}, headers=who, timeout=30).text
    return re.findall(r'SIG=([0-9]+\.[0-9a-f]+)', text), text

def pic(base, params, who):
    return requests.get(base + '/preview/image', params=params, headers=who, timeout=30)

def test_pictures_and_signatures(fixture_root: Path):
    F = fits_bytes()
    s3 = fake_s3({'hops', 'secret'}, {'images/hops/t/a.fits': F, 'images/secret/t/a.fits': F})
    there = catalog(fixture_root, 'ra-pics')
    proc, base, workdir = serve(fixture_root, 'ra-pics', there, s3)
    out = {}
    try:
        # nobody outside the group is given a signature, nor told anything
        for who in (OUTSIDER, ANON, PORTAL_NOBODY, PORTAL_ANON_USER):
            got, text = sigs(base, SECRET, who)
            assert got == [] and 'NotFoundFault' in text, who
            assert pic(base, {'ID': SECRET}, who).status_code == 404, who
            assert requests.get(base + '/data/secret/t/a.fits', headers=who, allow_redirects=False, timeout=20).status_code == 404, who
            assert requests.head(base + '/data/secret/t/a.fits', headers=who, allow_redirects=False, timeout=20).status_code == 404, who
        assert sigs(base, SECRET, PORTAL_MEMBER)[0]                       # the portal for a member (inside the task only)
        msig = sigs(base, SECRET, MEMBER)[0][0]
        hsig = sigs(base, HOPS, OUTSIDER)[0][0]                           # a real signature, for another image
        # a signed fetch by nobody: a real PNG, and what it says
        r = pic(base, {'ID': SECRET, 'SIG': msig}, PORTAL_NOBODY)
        out['signed'] = (r.status_code, r.headers.get('Content-Type'), r.headers.get('Content-Disposition'), r.content[:4])
        assert r.status_code == 200 and r.content.startswith(b'\x89PNG')
        # the kept copy is now in the work area: still nothing without the signature
        assert list((Path(workdir) / 'TAP' / '.previews').rglob('*.png'))
        for who in (OUTSIDER, ANON, PORTAL_NOBODY):
            assert pic(base, {'ID': SECRET}, who).status_code == 404
        # a signature for another image, a real one, is no use (replay across IDs)
        assert pic(base, {'ID': SECRET, 'SIG': hsig}, ANON).status_code == 404
        # the '#0' retry does not reach pictures: the ID without its hdu, with the member's signature
        assert pic(base, {'ID': 'ivo://t/secret', 'SIG': msig}, ANON).status_code == 404
        # two SIGs, case, whitespace
        r2 = requests.get(base + f'/preview/image?ID={requests.utils.quote(SECRET, safe="")}&SIG={hsig}&SIG={msig}', headers=ANON, timeout=30)
        assert r2.status_code == 404
        assert pic(base, {'ID': SECRET, 'sig': msig}, ANON).status_code == 200
        # replay across sizes: by design, noted
        # A signature is for one size of the picture (13 December 2026:  it fetched every size).
        assert pic(base, {'ID': SECRET, 'SIG': msig, 'SIZE': '1024'}, ANON).status_code == 404
        assert pic(base, {'ID': SECRET, 'SIG': msig, 'SIZE': '128'}, ANON).status_code == 404
        thumb = sigs(base, SECRET, MEMBER)[0][1]
        assert pic(base, {'ID': SECRET, 'SIG': thumb, 'SIZE': '128'}, ANON).status_code == 200
        assert pic(base, {'ID': SECRET, 'SIG': thumb}, ANON).status_code == 404
        # an outsider's cutout of the private image, with and without '#0', and with a SIG
        for ident in (SECRET, 'ivo://t/secret'):
            c = requests.get(base + '/soda/sync', params={'ID': ident, 'CIRCLE': '150 20 0.01', 'SIG': msig}, headers=ANON, timeout=30)
            assert c.status_code == 404
        # the key: not served, mode, and what the links do when it is empty
        key = Path(workdir) / '.preview-key'
        out['key mode'] = oct(key.stat().st_mode & 0o777)
        for p in ('/workspace/.preview-key', '/workspace/./.preview-key', '/workspace/TAP/../.preview-key', '/workspace/%2epreview-key'):
            assert requests.get(base + p, timeout=10).status_code == 404
        # one request per process? (environment set for one request cannot reach the next)
        s = socket.create_connection(('127.0.0.1', int(base.rsplit(':', 1)[1])))
        s.sendall(b'GET /nothing HTTP/1.1\r\nHost: x\r\nConnection: keep-alive\r\n\r\nGET /nothing HTTP/1.1\r\nHost: x\r\n\r\n')
        time.sleep(1); data = s.recv(65536); s.close()
        out['answers on one connection'] = data.count(b'HTTP/1.')
        assert out['key mode'] == '0o600' and out['answers on one connection'] == 1
        # A key file that is no key (empty, as a write cut short would leave it) is replaced:  the links still
        # answer, signed with the new one, and what the old one signed is no longer good.
        key.write_text('')
        e = requests.get(base + '/datalink/links', params={'ID': HOPS}, headers=ANON, timeout=30)
        assert e.status_code == 200 and 'SIG=' in e.text
        assert re.fullmatch(r'[0-9a-f]{64}', key.read_text().strip())
        assert pic(base, {'ID': SECRET, 'SIG': msig}, ANON).status_code == 404
        assert pic(base, {'ID': SECRET, 'SIG': sigs(base, SECRET, MEMBER)[0][0]}, ANON).status_code == 200
        # The signature is not written into the record of requests.
    finally:
        proc.terminate(); proc.wait(timeout=10); s3.shutdown()

def test_expiry_unit():
    from TAP import forkserver
    import tempfile
    h = forkserver.Handler.__new__(forkserver.Handler); h.workdir = tempfile.mkdtemp()
    t0 = 1_800_000_000
    sig = h._preview_sig('X', now=t0)
    assert h._preview_signed('X', [('SIG', sig)], now=t0 + 899)
    assert not h._preview_signed('X', [('SIG', sig)], now=t0 + 901)          # expired
    assert not h._preview_signed('Y', [('SIG', sig)], now=t0)
    assert not h._preview_signed('X|1', [('SIG', sig)], now=t0)
    assert not h._preview_signed('X', [('SIG', sig + '\n')], now=t0)
    # 'ident|until' cannot be split another way
    until, mac = sig.split('.')
    s2 = h._preview_sig('X|%s' % until, now=t0)
    assert not h._preview_signed('X', [('SIG', s2)], now=t0)
    # One size's signature is no other's.
    assert h._preview_signed('X', [('SIG', h._preview_sig('X', 128, now=t0))], 128, now=t0)
    assert not h._preview_signed('X', [('SIG', h._preview_sig('X', 128, now=t0))], 512, now=t0)


def test_the_key_is_changed_and_the_one_before_read_a_while():
    import os
    import tempfile
    from TAP import forkserver
    h = forkserver.Handler.__new__(forkserver.Handler); h.workdir = tempfile.mkdtemp()
    first = h._signing_key()
    sig = h._preview_sig('X')
    assert h._signing_key() == first and h._signing_key(earlier=True) is None
    old = time.time() - (forkserver.PREVIEW_KEY_DAYS + 1) * 86400
    os.utime(os.path.join(h.workdir, '.preview-key'), (old, old))
    second = h._signing_key()
    assert second != first and h._signing_key(earlier=True) == first and h._signing_key() == second
    assert h._preview_signed('X', [('SIG', sig)])                               # what the one before signed, within its hour
    assert h._preview_signed('X', [('SIG', h._preview_sig('X'))])
    os.remove(os.path.join(h.workdir, '.preview-key.old'))
    assert not h._preview_signed('X', [('SIG', sig)])

def test_stream_edges(fixture_root):
    data = bytes(i % 251 for i in range(600_000))
    s3 = fake_s3({'hops', 'secret'}, {'images/hops/t/a.fits': data[:1000], 'images/secret/t/a.fits': data, 'images/secret/t/b.fits': data})
    there = catalog(fixture_root, 'ra-stream')
    out = {}
    proc, base, workdir = serve(fixture_root, 'ra-stream', there, s3, {'PRIVATE_FILES': 'Redirct'})      # misspelled
    try:
        r = requests.get(base + '/data/secret/t/a.fits', headers=MEMBER, allow_redirects=False, timeout=20)
        out['misspelled PRIVATE_FILES'] = r.status_code
        assert r.status_code == 200 and 'Location' not in r.headers
        # a file under the private folder that no row names
        assert requests.get(base + '/data/secret/t/b.fits', headers=MEMBER, allow_redirects=False, timeout=20).status_code == 404
        for bad in ('/data/secret/t/../t/a.fits', '/data/secret/t%2Fa.fits', '/data/secret//t/a.fits', '/data/SECRET/t/a.fits',
                    '/data/hops/../secret/t/a.fits', '/data/secret/t/a.fits%00', '/data/secret/t/a.fits/'):
            for who in (OUTSIDER, ANON, PORTAL_NOBODY):
                c = requests.get(base + bad, headers=who, allow_redirects=False, timeout=20).status_code
                assert c in (404, 400), (bad, who, c)
        out['%2F for the member'] = requests.get(base + '/data/secret/t%2Fa.fits', headers=MEMBER, allow_redirects=False, timeout=20).status_code
        def ranged(rng, who=MEMBER):
            p = requests.get(base + '/data/secret/t/a.fits', headers=dict(who, Range=rng), allow_redirects=False, timeout=20)
            return p.status_code, len(p.content), p.headers.get('Content-Range')
        # A range the file has none of is 416, not the whole file (13 December 2026).
        for rng in ('bytes=700000-', 'bytes=-0', 'bytes=5-2', 'bytes=600000-600001'):
            assert ranged(rng) == (416, 0, 'bytes */600000'), rng
        assert ranged('bytes=0-9') == (206, 10, 'bytes 0-9/600000')
        assert ranged('bytes=599990-999999999') == (206, 10, 'bytes 599990-599999/600000')
        assert ranged('bytes=0-0,5-6')[0] == 200                            # not a single range:  the whole file
        assert ranged('bytes=700000-', OUTSIDER)[0] == 404                  # and nothing of it to anyone else
    finally:
        proc.terminate(); proc.wait(timeout=10); s3.shutdown()

def test_public_table_naming_a_private_folders_file(fixture_root):
    """Table-name confusion: a PUBLIC table's row whose access_url is a file under the PRIVATE table's folder."""
    data = bytes(i % 251 for i in range(5000))
    s3 = fake_s3({'hops', 'secret'}, {'images/hops/t/a.fits': data[:1000], 'images/secret/t/a.fits': data})
    there = catalog(fixture_root, 'ra-confuse', extra_public=[('ivo://t/hops-x#0', 'https://127.0.0.1/data/secret/t/a.fits')])
    proc, base, workdir = serve(fixture_root, 'ra-confuse', there, s3)
    try:
        member_of_other = {'X-Viewer-IP': '10.1.2.3', 'X-User': 'alice@example.edu', 'X-Groups': 'g'}
        for who in (ANON, OUTSIDER, PORTAL_NOBODY):
            # The file, by its address:  only the folder's own table can name it.
            assert requests.get(base + '/data/secret/t/a.fits', headers=who, allow_redirects=False, timeout=20).status_code == 404, who
            # And through the public row that names it:  no cutout and no picture of it.
            c = requests.get(base + '/soda/sync', params={'ID': 'ivo://t/hops-x#0', 'CIRCLE': '150 20 0.01'}, headers=who, timeout=30)
            assert c.status_code == 404, (who, c.status_code, c.text[:200])
            assert pic(base, {'ID': 'ivo://t/hops-x#0'}, who).status_code == 404, who
            sig = sigs(base, 'ivo://t/hops-x#0', who)[0]
            assert not sig or pic(base, {'ID': 'ivo://t/hops-x#0', 'SIG': sig[0]}, who).status_code == 404, who
        # The member still has the file by its own table.
        assert requests.get(base + '/data/secret/t/a.fits', headers=member_of_other, allow_redirects=False, timeout=20).status_code == 200
    finally:
        proc.terminate(); proc.wait(timeout=10); s3.shutdown()
