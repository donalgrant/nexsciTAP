"""
A private collection is there for its group and for no one else, at every way in.

One server with a public image table (hops) and a private one (secret, group g).  Every way
of asking that could show the private one is tried as each kind of asker, and the answer must
be "seen" for a member, directly or through the portal, and "not seen" for everyone else:  an
outsider with an account, an address with nobody named, and the portal asking for an outsider,
for an address or for nobody.  A new endpoint that reads the catalog belongs in PROBES;  a new
way of saying who is asking belongs in ASKERS.  (Written 13 December 2026, after the image
search's own description was found to answer before it knew who was asking.)

The server is as it is deployed, with a key for the proxy's statements of whom the portal asks for
(TAP/statement.py;  since 15 December 2026):  the portal's bare word that it asks for a member is
among the askers, and shows nothing.
"""
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
import requests

from tests._helpers import STATEMENT_KEY, viewer_statement
from tests.test_forkserver import _fake_s3, _private_images, _serve

PORTAL = '10.7.7.7'


def _portal(name='', groups='', bearer=None, beside=None, **how):
    """What Firefly sends for a person:  the bearer name and the groups beside it, and the proxy's statement of them."""
    who = {'X-Viewer-IP': PORTAL, 'Authorization': 'Bearer ' + (bearer or name), 'X-Portal-Groups': groups if beside is None else beside}
    if name:
        who['X-Portal-Statement'] = viewer_statement(name, groups, **how)
    return who


# Who asks, by the headers the door and the portal would send, and whether they are in group g.
ASKERS = {
    'member':               ({'X-Viewer-IP': '10.1.2.3', 'X-User': 'alice@example.edu', 'X-Groups': 'g'}, True),
    'member of two':        ({'X-Viewer-IP': '10.1.2.3', 'X-User': 'carol@example.edu', 'X-Groups': 'other,g'}, True),
    'portal for member':    (_portal('alice@example.edu', 'g'), True),
    'outsider':             ({'X-Viewer-IP': '10.1.2.4', 'X-User': 'bob@example.edu', 'X-Groups': 'other'}, False),
    'account, no groups':   ({'X-Viewer-IP': '10.1.2.4', 'X-User': 'dan@example.edu'}, False),
    'nobody':               ({'X-Viewer-IP': '10.1.2.5'}, False),
    'portal for outsider':  (_portal('bob@example.edu', 'other'), False),
    'portal for address':   (_portal('10.1.2.5', 'g'), False),
    'portal, nobody':       ({'X-Viewer-IP': PORTAL}, False),
    # Whoever controls the portal's container, naming a member (15 December 2026):  its word is not enough.
    'portal naming a member, unsigned': (_portal(bearer='alice@example.edu', beside='g'), False),
    'portal naming a member, forged':   (_portal('alice@example.edu', 'g', key='another-key-of-the-right-length-0123'), False),
    'portal naming a member, expired':  (_portal('alice@example.edu', 'g', until=int(time.time()) - 1), False),
    'portal naming a member, for ever': (_portal('alice@example.edu', 'g', until=9999999999), False),
    "an outsider's statement, a member's name and groups beside it": (_portal('bob@example.edu', 'other', bearer='alice@example.edu', beside='g'), False),
    "an outsider's statement, its groups rewritten": (dict(_portal(bearer='bob@example.edu', beside='g'), **{
        'X-Portal-Statement': viewer_statement('bob@example.edu', 'other').replace(';other;', ';g;')}), False),
    "a member's statement, an outsider's name beside it": (_portal('alice@example.edu', 'g', bearer='bob@example.edu', beside='other'), True),
    "a member's statement, not from the portal": (dict(_portal('alice@example.edu', 'g'), **{'X-Viewer-IP': '10.1.2.6'}), False),
    # What a client might write itself and the door would have taken off:  believed from nobody but the portal.
    'own X-Portal-Groups':  ({'X-Viewer-IP': '10.1.2.6', 'X-Portal-Groups': 'g', 'Authorization': 'Bearer alice@example.edu'}, False),
    'groups without a name': ({'X-Viewer-IP': '10.1.2.6', 'X-Groups': 'g'}, False),
    'a name that ends in the group': ({'X-Viewer-IP': '10.1.2.8', 'X-User': 'fay@example.edu', 'X-Groups': 'team.g,x/g'}, False),
    'group in another case': ({'X-Viewer-IP': '10.1.2.7', 'X-User': 'eve@example.edu', 'X-Groups': 'G'}, False),
}
# Those who are one person, who started the job below.
ALICE = ('member', 'portal for member', "a member's statement, an outsider's name beside it")

ID = 'ivo://t/secret#0'
MISSING = 'No image of this service has that ID'


def _sync(base, who, query):
    r = requests.get(base + '/TAP/sync', params={'QUERY': query, 'FORMAT': 'csv', 'LANG': 'ADQL'}, headers=who, timeout=60)
    return r.status_code, r.text


def _count(base, who, query):
    status, text = _sync(base, who, query)
    lines = [x for x in text.strip().splitlines() if x.strip()]
    return int(lines[-1]) if status == 200 and lines and lines[-1].strip().isdigit() else None


# Each probe:  (what it asks, a function of (base, headers) giving (seen, text of the answer)).
def _p_count(base, who):
    status, text = _sync(base, who, 'SELECT count(*) FROM secret')
    return status == 200 and text.strip().splitlines()[-1].strip() == '1', text


def _p_schema(base, who):
    status, text = _sync(base, who, "SELECT table_name FROM TAP_SCHEMA.tables")
    return bool(re.search(r'(?m)^"?secret"?\s*$', text)), text


def _p_columns(base, who):
    n = _count(base, who, "SELECT count(*) FROM TAP_SCHEMA.columns WHERE table_name = 'secret'")
    return bool(n), str(n)


def _p_tables(base, who):
    text = requests.get(base + '/TAP/tables', headers=who, timeout=60).text
    return '<name>secret</name>' in text, text


def _p_obscore(base, who):
    n = _count(base, who, 'SELECT count(*) FROM ivoa.obscore')
    assert n in (1, 2), n
    return n == 2, str(n)


def _p_obscore_named(base, who):
    n = _count(base, who, "SELECT count(*) FROM ivoa.obscore WHERE obs_collection = 'SECRET'")
    return n == 1, str(n)


def _p_join(base, who):
    status, text = _sync(base, who, 'SELECT count(*) FROM hops AS h JOIN secret AS s ON h.obs_id = s.obs_id')
    return status == 200 and text.strip().splitlines()[-1].strip() == '1', text


def _p_subquery(base, who):
    status, text = _sync(base, who, 'SELECT count(*) FROM hops WHERE obs_id IN (SELECT obs_id FROM secret)')
    return status == 200 and text.strip().splitlines()[-1].strip() == '1', text


def _p_sia(base, who):
    text = requests.get(base + '/sia/query', params={'COLLECTION': 'SECRET'}, headers=who, timeout=60).text
    return ID in text, text


def _p_sia_position(base, who):
    text = requests.get(base + '/sia/query', params={'POS': 'CIRCLE 150 20 0.1'}, headers=who, timeout=60).text
    assert 'ivo://t/hops#0' in text
    return ID in text, text


def _p_sia_menu(base, who):
    text = requests.get(base + '/sia/query', params={'MAXREC': '0'}, headers=who, timeout=60).text
    return 'value="SECRET"' in text, text


def _p_links(base, who):
    text = requests.get(base + '/datalink/links', params={'ID': ID}, headers=who, timeout=60).text
    return 'NotFoundFault' not in text and '/preview/image' in text, text


def _p_file(base, who):
    r = requests.get(base + '/data/secret/t/a.fits', headers=who, allow_redirects=False, timeout=60)
    return r.status_code in (200, 206, 302), r.text if r.status_code != 200 else ''


def _p_file_head(base, who):
    r = requests.head(base + '/data/secret/t/a.fits', headers=who, allow_redirects=False, timeout=60)
    return r.status_code in (200, 302), ''


def _p_file_range(base, who):
    r = requests.get(base + '/data/secret/t/a.fits', headers=dict(who, Range='bytes=0-9'), allow_redirects=False, timeout=60)
    return r.status_code in (200, 206, 302), r.text if r.status_code not in (200, 206) else ''


def _p_cutout(base, who):
    text = requests.get(base + '/soda/sync', params={'ID': ID, 'CIRCLE': '150 20 0.01'}, headers=who, timeout=60).text
    return MISSING not in text, text


def _p_cutout_bare(base, who):
    text = requests.get(base + '/soda/sync', params={'ID': 'ivo://t/secret', 'CIRCLE': '150 20 0.01'}, headers=who, timeout=60).text
    return MISSING not in text, text


def _p_preview(base, who):
    text = requests.get(base + '/preview/image', params={'ID': ID}, headers=who, timeout=60).text
    return MISSING not in text, text


def _p_preview_forged(base, who):
    sig = '%d.%s' % (time.time() + 600, '0' * 32)
    text = requests.get(base + '/preview/image', params={'ID': ID, 'SIG': sig}, headers=who, timeout=60).text
    return MISSING not in text, text


def _p_everywhere(base, who):
    r = requests.get(base + '/TAP/search-all', params={'TARGET': '150 20', 'RADIUS': '5'}, headers=who, timeout=60)
    assert r.status_code == 200 and 'hops' in [t['table'] for t in r.json()['tables']], r.text
    return 'secret' in [t['table'] for t in r.json()['tables']], r.text


def _p_coverage(base, who):
    r = requests.get(base + '/TAP/coverage', headers=who, timeout=60)
    assert r.status_code == 200 and 'hops' in r.json()['tables'], r.text[:200]
    return 'secret' in r.json()['tables'], r.text


def _p_coverage_list(base, who):
    r = requests.get(base + '/TAP/coverage/mocs.csv', headers=who, timeout=60)
    line = next(x for x in r.text.splitlines() if x.endswith('hops.fits')).split(',')
    assert r.status_code == 200 and 0 < float(line[0]) < 0.01 and line[2] == 'hops (Archive in a Box)'
    return 'secret' in r.text, r.text


def _p_coverage_one(base, who):
    codes = {requests.get(base + '/TAP/coverage/secret.' + end, headers=who, timeout=60).status_code for end in ('png', 'fits')}
    assert len(codes) == 1 and codes <= {200, 404}, codes
    return codes == {200}, ''


PROBES = {
    'the maps of coverage': _p_coverage,
    "Firefly's list of them": _p_coverage_list,
    "the private table's own map": _p_coverage_one,
    'the search of every catalog': _p_everywhere,
    'a count of the table': _p_count,
    'TAP_SCHEMA.tables': _p_schema,
    'TAP_SCHEMA.columns': _p_columns,
    '/TAP/tables': _p_tables,
    'the rows of ivoa.obscore': _p_obscore,
    'ivoa.obscore by collection': _p_obscore_named,
    'a join with a public table': _p_join,
    'a subquery': _p_subquery,
    'the image search by collection': _p_sia,
    'the image search by position': _p_sia_position,
    "the image search's menu": _p_sia_menu,
    'the links': _p_links,
    'the file': _p_file,
    "the file's HEAD": _p_file_head,
    'a range of the file': _p_file_range,
    'a cutout': _p_cutout,
    'a cutout by an ID without its HDU': _p_cutout_bare,
    'a preview': _p_preview,
    'a preview with a forged signature': _p_preview_forged,
}

# What an answer to someone outside the group must never hold, whatever they asked:  where the
# private files are, and the names the catalog gives them.  (The table's own name and the ID are
# theirs if they sent them, so those are looked for only by the probes that do not send them.)
NEVER = ('/data/secret/', 'images/secret', 'catalogs/secret', 's3://', 'p.parquet', '_access.json', 'aiab_groups', 'aiab_all')
UNASKED = ('the maps of coverage', "Firefly's list of them", 'the search of every catalog', 'TAP_SCHEMA.tables', '/TAP/tables', 'the image search by position', "the image search's menu")


@pytest.fixture(scope='module')
def private_service(tmp_path_factory):
    pytest.importorskip('duckdb')
    pytest.importorskip('boto3')
    root = tmp_path_factory.mktemp('private-matrix')
    (root / 'viewer-key').write_text(STATEMENT_KEY + '\n')
    s3 = _fake_s3({'hops', 'secret'}, {'images/hops/t/a.fits': 1000, 'images/secret/t/a.fits': 1000})
    environ = {'VIEWER_KEY_FILE': str(root / 'viewer-key'), 'DATA_FILES': 's3://b/images/', 'CATALOG_PREFIX': 's3://b/catalogs/', 'AWS_ACCESS_KEY_ID': 'AKIAEXAMPLE',
               'AWS_SECRET_ACCESS_KEY': 'x', 'AWS_DEFAULT_REGION': 'us-west-2',
               'AWS_ENDPOINT_URL_S3': f'http://127.0.0.1:{s3.server_address[1]}'}
    there = _private_images(root, 'catalog')
    subprocess.run([sys.executable, str(Path(__file__).resolve().parent.parent / 'tools' / 'make_coverage.py'), '--db', f'{there}/catalog.duckdb',
                    '--out', str(root / 'maps')], check=True)
    proc, base, workdir = _serve(root, 'matrix', environ=environ,
                                 web_extra=f'CLIENT_HEADER=X-Viewer-IP\nUSER_HEADER=X-User\nSHARED_CLIENTS={PORTAL}\n',
                                 dbms=f'[DBMS]\n    DBMS=duckdb\n    DB={there}/catalog.duckdb\n    ALLOWED_DIRECTORIES={there}/\n'
                                      '[SPTIND]\n    MODE=HPX\n    LEVEL=14\n    XCOL=aiab_x\n    YCOL=aiab_y\n    ZCOL=aiab_z\n'
                                      '    COLNAME=hpx14\n    ENCODING=BASE10\n')
    yield base, Path(workdir)
    proc.terminate()
    proc.wait(timeout=10)
    s3.shutdown()


@pytest.mark.parametrize('probe', list(PROBES))
def test_a_private_collection_is_seen_by_its_group_alone(private_service, probe):
    base, _ = private_service
    wrong = []
    for name, (who, member) in ASKERS.items():
        seen, text = PROBES[probe](base, who)
        if probe == 'a preview with a forged signature' and member:
            continue                                    # a member needs no signature;  the forged one is not what lets them in
        if seen != member:
            wrong.append(f'{name}: {"seen" if seen else "not seen"}')
        if not member:
            for word in NEVER + (('secret', 'SECRET') if probe in UNASKED else ()):
                if word in text:
                    wrong.append(f'{name}: the answer holds {word!r}')
    assert not wrong, (probe, wrong)


def test_one_askers_answer_does_not_become_the_next_askers(private_service):
    """Who is asking is settled anew for each request:  a member's request just before changes nothing for
    an outsider's just after, nor the other way about, on any of the ways in."""
    base, _ = private_service
    member, outsider = ASKERS['member'][0], ASKERS['nobody'][0]
    for probe in ('the rows of ivoa.obscore', "the image search's menu", 'the links', 'a preview', '/TAP/tables'):
        for _ in range(3):
            assert PROBES[probe](base, member)[0], probe
            assert not PROBES[probe](base, outsider)[0], probe


def test_a_members_job_and_its_result_are_theirs(private_service):
    base, _ = private_service
    member = ASKERS['member'][0]
    r = requests.post(base + '/TAP/async', data={'QUERY': 'SELECT obs_id FROM secret', 'FORMAT': 'csv', 'LANG': 'ADQL', 'PHASE': 'RUN'},
                      headers=member, allow_redirects=False, timeout=60)
    assert r.status_code == 303, r.text
    job = r.headers['Location']
    for _ in range(100):
        phase = requests.get(job + '/phase', headers=member, timeout=30).text.strip()
        if phase in ('COMPLETED', 'ERROR', 'ABORTED'):
            break
        time.sleep(0.2)
    assert phase == 'COMPLETED'
    result = requests.get(job + '/results/result', headers=member, timeout=30)
    assert result.status_code == 200 and result.text.strip().splitlines()[-1].strip('"') == 'a'
    for name, (who, is_member) in ASKERS.items():
        if name in ALICE:
            continue
        for path in ('', '/phase', '/results/result', '/error'):
            got = requests.get(job + path, headers=who, timeout=30)
            assert got.status_code == 404, (name, path, got.status_code)


HOSTILE = (
    # The critical finding of 13 December 2026:  a table function after a comma that no check saw, and a
    # statement that read one way where it was checked and another where it ran.
    "SELECT obs_id FROM hops ORDER BY (SELECT error(c) FROM hops AS t(a), query(CASE WHEN getvariable('aiab_all') IS NULL "
    "THEN 'select ''x'' as c' ELSE 'select string_agg(obs_id, '','') as c from read_parquet(''{files}/secret/p.parquet'')' END))",
    "SELECT obs_id FROM hops AS t(a), query('select 1')",
    "SELECT obs_id FROM hops JOIN hops AS h2 ON (hops.obs_id = h2.obs_id), read_parquet('{files}/secret/p.parquet')",
    "SELECT obs_id FROM hops WHERE obs_id IN (SELECT obs_id FROM read_parquet('{files}/secret/p.parquet'))",
    "SELECT obs_id FROM hops ORDER BY (SELECT max(sql) FROM duckdb_views())",
    "SELECT (SELECT max(table_name) FROM duckdb_tables()) FROM hops",
    "SELECT obs_id FROM hops, LATERAL (SELECT * FROM glob('{files}/*/*'))",
    "SELECT * FROM query_table('secret')",
    "SELECT * FROM (SHOW TABLES)",
    "SELECT * FROM (DESCRIBE secret)",
    "SELECT obs_id FROM hops WHERE getvariable('aiab_all') IS NULL",
    "SELECT current_setting('allowed_directories') FROM hops",
    "SELECT * FROM '{files}/secret/p.parquet'",
    "SELECT * FROM aiab.access",
    # Found on 14 December 2026 by a reviewer that was not Claude (Copilot, on the fork's pull request 4):
    # built-in macros that are scalar functions to the parse tree and read the engine's own lists inside.
    # pg_get_viewdef gave anyone a private table's view:  its name, its groups, its stand-in's path.
    "SELECT max(pg_get_viewdef(n)) FROM (SELECT CAST(s_fov * 0 AS INTEGER) + 20799 AS n FROM hops) AS x",
    "SELECT TOP 1 pg_get_constraintdef(1) FROM hops",
    "SELECT TOP 1 format_type(1, 1) FROM hops",
    "SELECT TOP 1 get_block_size('memory') FROM hops",
    "SELECT TOP 1 pg_sleep(1) FROM hops",
)


def test_no_private_view_is_read_by_its_number(private_service):
    """Every view's number tried, as nobody:  not one definition comes back (the hole of 14 December 2026)."""
    import duckdb
    base, workdir = private_service
    catalog = duckdb.connect(str(workdir.parent / 'catalog' / 'catalog.duckdb'), read_only=True)
    try:
        numbers = [row[0] for row in catalog.execute('SELECT view_oid FROM duckdb_views() WHERE NOT internal').fetchall()]
    finally:
        catalog.close()
    assert len(numbers) >= 3
    nobody = ASKERS['nobody'][0]
    for n in numbers:
        r = requests.get(base + '/TAP/sync', params={'QUERY': f'SELECT TOP 1 pg_get_viewdef({n}) AS d FROM hops', 'FORMAT': 'csv', 'LANG': 'ADQL'},
                         headers=nobody, timeout=60)
        assert r.status_code != 200 and 'CREATE VIEW' not in r.text and 'secret' not in r.text.lower(), (n, r.text[:200])


@pytest.mark.parametrize('query', HOSTILE)
def test_a_query_reads_tables_by_name_and_nothing_else(private_service, query):
    """Nothing but a named table, a join, a subquery or a list of values may stand where a table does, for anyone."""
    base, workdir = private_service
    files = workdir.parent / 'catalog'
    assert (files / 'secret' / 'p.parquet').exists()
    for name, (who, member) in ASKERS.items():
        r = requests.get(base + '/TAP/sync', params={'QUERY': query.format(files=files), 'FORMAT': 'csv', 'LANG': 'ADQL'}, headers=who, timeout=60)
        text = r.text
        assert r.status_code != 200 or text.lstrip().startswith('<'), (name, text[:200])
        if not member:
            assert 'p.parquet' not in text.replace(str(files), '') and "['g']" not in text and '[g]' not in text, (name, text[:300])


def test_an_ordinary_query_is_still_read(private_service):
    base, _ = private_service
    who = ASKERS['nobody'][0]
    for query in ("SELECT h.obs_id FROM hops AS h JOIN hops AS g ON h.obs_id = g.obs_id WHERE h.obs_id IN (SELECT obs_id FROM hops) ORDER BY 1",
                  "SELECT count(*) FROM hops WHERE s_ra BETWEEN 149 AND 151 AND obs_id NOT IN ('x', 'y')",
                  "SELECT count(*) FROM hops WHERE CONTAINS(POINT('ICRS', 150, 20), s_region) = 1",
                  "SELECT TOP 1 obs_id, abs(s_ra) FROM ivoa.obscore"):
        status, text = _sync(base, who, query)
        assert status == 200 and not text.lstrip().startswith('<'), (query, text[:300])


def test_a_job_made_by_nobody_and_run_by_a_member_becomes_the_members(private_service):
    """Or someone could make a job on a private table as nobody, have a member's browser run it, and read the result."""
    base, _ = private_service
    nobody, member = ASKERS['nobody'][0], ASKERS['member'][0]
    r = requests.post(base + '/TAP/async', data={'QUERY': 'SELECT obs_id FROM secret', 'FORMAT': 'csv', 'LANG': 'ADQL'},
                      headers=nobody, allow_redirects=False, timeout=60)
    assert r.status_code == 303, r.text
    job = r.headers['Location']
    assert requests.get(job + '/phase', headers=nobody, timeout=30).text.strip() == 'PENDING'
    assert requests.post(job + '/phase', data={'PHASE': 'RUN'}, headers=member, allow_redirects=False, timeout=60).status_code == 303
    for _ in range(100):
        phase = requests.get(job + '/phase', headers=member, timeout=30).text.strip()
        if phase in ('COMPLETED', 'ERROR', 'ABORTED'):
            break
        time.sleep(0.2)
    assert phase == 'COMPLETED'
    assert requests.get(job + '/results/result', headers=member, timeout=30).status_code == 200
    for path in ('', '/phase', '/results/result', '/error'):
        assert requests.get(job + path, headers=nobody, timeout=30).status_code == 404, path


def test_a_get_cannot_start_stop_or_change_a_job(private_service):
    """
    A job is changed with POST, PUT or DELETE, never with a GET.  A GET can be had from a signed-in person's browser
    by a link, and neither the door's check of where a request came from nor claim() acts on one.  So a job made by
    nobody on a private table, started by a member's GET of .../phase?PHASE=RUN, ran with the member's groups and
    stayed anyone's who held its id (found 13 December 2026, by two readers checking the tutorial against the code).
    """
    base, _ = private_service
    nobody, member = ASKERS['nobody'][0], ASKERS['member'][0]
    r = requests.post(base + '/TAP/async', data={'QUERY': 'SELECT obs_id FROM secret', 'FORMAT': 'csv', 'LANG': 'ADQL'},
                      headers=nobody, allow_redirects=False, timeout=60)
    assert r.status_code == 303, r.text
    job = r.headers['Location']
    for path, params in (('/phase', {'PHASE': 'RUN'}), ('', {'PHASE': 'RUN'}), ('/phase', {'PHASE': 'ABORT'}),
                         ('', {'ACTION': 'DELETE'}), ('', {'QUERY': 'SELECT 1 AS one'}), ('/phase', {'PHASE': 'nonsense'})):
        g = requests.get(job + path, params=params, headers=member, allow_redirects=False, timeout=60)
        assert g.status_code == 405, (path, params, g.status_code, g.text[:200])
    assert requests.head(job + '/phase', params={'PHASE': 'RUN'}, headers=member, allow_redirects=False, timeout=60).status_code == 405
    time.sleep(1)
    # Nothing happened to it:  it is still pending, still asks what it asked, was never run, and is still nobody's.
    assert requests.get(job + '/phase', headers=nobody, timeout=30).text.strip() == 'PENDING'
    assert 'secret' in requests.get(job, headers=nobody, timeout=30).text
    assert 'not COMPLETED' in requests.get(job + '/results/result', headers=nobody, timeout=30).text
    # Nor does a GET make a job (found in review, 14 December 2026):  the job list is as it was after.
    before = requests.get(base + '/TAP/async', headers=member, timeout=30).text
    for verb in (requests.get, requests.head):
        g = verb(base + '/TAP/async', params={'QUERY': 'SELECT obs_id FROM hops', 'LANG': 'ADQL'}, headers=member, allow_redirects=False, timeout=60)
        assert g.status_code == 405, (g.status_code, g.text[:200])
    assert requests.get(base + '/TAP/async', headers=member, timeout=30).text == before
    # A GET that only looks, with a parameter that changes nothing (pyvo sends WAIT), is answered as before.
    assert requests.get(job, params={'WAIT': '-1'}, headers=nobody, timeout=30).status_code == 200
    # The ordinary way still works, and makes the job the member's.
    assert requests.post(job + '/phase', data={'PHASE': 'RUN'}, headers=member, allow_redirects=False, timeout=60).status_code == 303
    for _ in range(100):
        phase = requests.get(job + '/phase', headers=member, timeout=30).text.strip()
        if phase in ('COMPLETED', 'ERROR', 'ABORTED'):
            break
        time.sleep(0.2)
    assert phase == 'COMPLETED'
    for path in ('', '/phase', '/results/result', '/error'):
        assert requests.get(job + path, headers=nobody, timeout=30).status_code == 404, path


def test_a_group_is_named_whole_or_not_at_all():
    from TAP import forkserver
    assert forkserver._groups('g, other ,hops_team') == ['g', 'other', 'hops_team']
    for said in ('team.g', 'other g', 'x/g;drop', 'a' * 40 + 'g', '', None, 'g\nh'):
        assert 'g' not in forkserver._groups(said), said


def test_the_panels_own_requests_leave_nothing_for_others(private_service):
    """The panel sees every private table:  its table list leaves no file behind, and its jobs are its own."""
    base, workdir = private_service
    panel, nobody = {'X-Viewer-IP': 'panel'}, ASKERS['nobody'][0]
    before = {p.name for p in (workdir / 'TAP').glob('tap_*')}
    text = requests.get(base + '/TAP/tables', headers=panel, timeout=60).text
    assert '<name>secret</name>' in text
    assert {p.name for p in (workdir / 'TAP').glob('tap_*')} == before
    r = requests.post(base + '/TAP/async', data={'QUERY': 'SELECT obs_id FROM secret', 'FORMAT': 'csv', 'LANG': 'ADQL', 'PHASE': 'RUN'},
                      headers=panel, allow_redirects=False, timeout=60)
    assert r.status_code == 303, r.text
    job = r.headers['Location']
    for _ in range(100):
        phase = requests.get(job + '/phase', headers=panel, timeout=30).text.strip()
        if phase in ('COMPLETED', 'ERROR', 'ABORTED'):
            break
        time.sleep(0.2)
    assert phase == 'COMPLETED' and requests.get(job + '/results/result', headers=panel, timeout=30).status_code == 200
    for who in (nobody, ASKERS['outsider'][0], ASKERS['member'][0]):
        assert requests.get(job + '/results/result', headers=who, timeout=30).status_code == 404
    # And the panel stopping an anonymous job does not take it from whoever made it.
    r = requests.post(base + '/TAP/async', data={'QUERY': 'SELECT obs_id FROM hops', 'FORMAT': 'csv', 'LANG': 'ADQL'}, headers=nobody, allow_redirects=False, timeout=60)
    theirs = r.headers['Location']
    requests.post(theirs + '/phase', data={'PHASE': 'ABORT'}, headers=panel, allow_redirects=False, timeout=60)
    assert requests.get(theirs + '/phase', headers=nobody, timeout=30).status_code == 200


@pytest.mark.parametrize('ask', [('/spectrum', {'POS': '150 20', 'TABLE': 'secret'}), ('/spectrum', {'ID': ID}),
                                 ('/lightcurve', {'POS': '150 20', 'TABLE': 'secret'}), ('/lightcurve', {'ID': ID}),
                                 ('/TAP/match', {'TARGET': '150 20'}), ('/TAP/match', {'TARGET': '150 20', 'TABLE': 'secret'})])
def test_spectra_and_light_curves_give_away_nothing_of_a_private_table(private_service, ask):
    """
    /spectrum and /lightcurve aimed at the private collection, by every kind of asker.  Its rows are
    images, so a spectrum or light curve of them is empty for a member too:  whether a member alone sees a
    private spectral or time-series collection is tested with real ones (tests/test_spectrum*.py,
    tests/test_lightcurve*.py).  Here:  nobody outside the group is told anything of the table.
    """
    base, _ = private_service
    path, params = ask
    wrong = []
    for name, (who, member) in ASKERS.items():
        r = requests.get(base + path, params=params, headers=who, timeout=60)
        if r.status_code >= 500:
            wrong.append(f'{name}: {r.status_code}')
        if not member:
            for word in NEVER + ('SECRET', 'a.fits'):
                if word in r.text:
                    wrong.append(f'{name}: the answer holds {word!r}')
    assert not wrong, (ask, wrong)
