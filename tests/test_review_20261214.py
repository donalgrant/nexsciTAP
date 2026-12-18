"""
What an outside reviewer found on 14 December 2026 (GitHub Copilot, on four review-only pull
requests of the door, the store keeper, the account code and the engine's wall), each held here
by a test.  The macro that read view definitions has its own (tests/test_private_matrix.py).
"""
from __future__ import annotations

import json
import logging
import re
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))
import access_token as at  # noqa: E402
from test_register_address import Store  # noqa: E402

duckdb = pytest.importorskip('duckdb')
from TAP import duckdbsupport  # noqa: E402
from TAP.tablevalidator import TableValidationError, TableValidator  # noqa: E402


# ---- the engine's wall fails closed --------------------------------------

def _catalog(tmp_path, tables):
    db = tmp_path / 'c.duckdb'
    conn = duckdb.connect(str(db))
    conn.execute('CREATE SCHEMA aiab')
    for ddl in tables:
        conn.execute(ddl)
    conn.close()
    return duckdb.connect(str(db), read_only=True)


FOLDERS = "CREATE TABLE aiab.folders AS SELECT 'secret' AS table_name, '/data/cat/secret/*.parquet' AS path, true AS private"
ACCESS = "CREATE TABLE aiab.access AS SELECT 'secret' AS table_name, ['g'] AS groups"
STUBS = "CREATE TABLE aiab.stubs AS SELECT '/data/stubs/' AS path"


def test_a_catalog_with_the_wall_whole_opens_only_what_its_person_may_see(tmp_path):
    conn = _catalog(tmp_path, [FOLDERS, ACCESS, STUBS])
    assert duckdbsupport._allowed(conn, ['/data/cat/', '/work/'], {}) == ['/data/stubs/', '/work/']
    assert '/data/cat/secret/' in duckdbsupport._allowed(conn, ['/data/cat/', '/work/'], {'TAP_GROUPS': 'g'})


@pytest.mark.parametrize('tables', [[FOLDERS, ACCESS], [FOLDERS, STUBS], [ACCESS, STUBS], [STUBS]])
def test_a_wall_with_a_piece_missing_is_an_error_and_not_the_whole_prefix(tmp_path, tables):
    """It used to fall back to "as configured":  the catalogs' whole prefix, private folders with it."""
    conn = _catalog(tmp_path, tables)
    with pytest.raises(Exception):
        duckdbsupport._allowed(conn, ['/data/cat/', '/work/'], {})


def test_a_catalog_of_before_the_wall_is_still_as_configured(tmp_path):
    db = tmp_path / 'old.duckdb'
    duckdb.connect(str(db)).close()
    conn = duckdb.connect(str(db), read_only=True)
    assert duckdbsupport._allowed(conn, ['/data/cat/'], {}) == ['/data/cat/']


# ---- a start-up statement is not written to the log ----------------------

def test_the_engines_start_up_statements_are_not_logged(tmp_path, caplog):
    db = tmp_path / 'c.duckdb'
    duckdb.connect(str(db)).close()
    init = tmp_path / 'init.sql'
    init.write_text("SET VARIABLE k = 'AKIAEXAMPLEKEYID0000';\nSELECT 'wJalrXUtnFEMIsecretsecretsecret' AS x;\n")
    with caplog.at_level(logging.DEBUG):
        conn = duckdbsupport.connect({'db': str(db), 'init_sql_file': str(init)}, debug=1)
    conn.close()
    assert 'DuckDB init: SET VARIABLE ...' in caplog.text
    assert 'AKIAEXAMPLE' not in caplog.text and 'wJalrXUtn' not in caplog.text


# ---- a reconnection does not start the clock again -----------------------

def test_a_connection_made_again_has_what_was_left_of_the_time(tmp_path, monkeypatch):
    db = tmp_path / 'c.duckdb'
    duckdb.connect(str(db)).close()
    monkeypatch.setattr(duckdbsupport, 'ask_for_refresh', lambda path: True)
    conn = duckdbsupport.connect({'db': str(db), 'query_timeout': 100})
    conn._deadline.started -= 70                     # seventy seconds of the hundred are spent
    assert conn.renewed()
    assert 29 <= conn._deadline.seconds <= 30
    conn.close()

    spent = duckdbsupport.connect({'db': str(db), 'query_timeout': 100})
    spent._deadline.started -= 101
    assert not spent.renewed() and spent._deadline.expired


# ---- a qualified name is the name that is listed --------------------------

class _Listed:
    def __init__(self, names):
        self.names = names

    def cursor(self):
        names = self.names

        class C:
            def execute(self, sql):
                pass

            def fetchall(self):
                return [(n,) for n in names]

            def close(self):
                pass
        return C()


def test_a_known_schema_joined_to_a_known_name_is_not_a_listed_table():
    """With the engine this service runs.  (For upstream's databases the looser rule is upstream's own, and its tests hold it.)"""
    v = TableValidator(_Listed(['stars', 'TAP_SCHEMA.tables', 'ivoa.obscore']), {'tap_schema': 'TAP_SCHEMA', 'dbms': 'duckdb'})
    v.validate(['stars', 'tap_schema.tables', 'IVOA.ObsCore', 'tables', 'obscore'])
    for name in ('TAP_SCHEMA.stars', 'ivoa.stars', 'ivoa.tables', 'TAP_SCHEMA.obscore', 'aiab.stars', 'information_schema.tables'):
        with pytest.raises(TableValidationError):
            v.validate([name])


def test_the_engines_default_schema_is_the_one_alias():
    v = TableValidator(_Listed(['stars', 'ivoa.obscore']), {'tap_schema': 'TAP_SCHEMA', 'dbms': 'duckdb'})
    v.validate(['main.stars'])
    with pytest.raises(TableValidationError):
        v.validate(['main.obscore'])                 # listed under ivoa, and under nothing else


# ---- a person with many records can still be revoked ----------------------

class Limited(Store):
    """The store, refusing more than fifty keys in one write, as CloudFront does."""
    def update_keys(self, KvsARN, IfMatch, Puts, Deletes):
        if len(Puts) + len(Deletes) > 50:
            raise RuntimeError('ValidationException: at most 50 keys')
        return super().update_keys(KvsARN, IfMatch, Puts, Deletes)


def test_revoking_a_persons_tokens_takes_as_many_writes_as_it_needs():
    s = Limited()
    for i in range(120):
        s.items[f't-{i:064x}'] = json.dumps({'user': 'alice@example.edu', 'groups': [], 'until': 5})
    keep = at.make(s, 'arn', 'bob@example.edu')
    assert len(at.revoke(s, 'arn', user='alice@example.edu')) == 120
    assert set(s.items) == {at.key_of(keep)}


# ---- a picture's signature is not in the request log ----------------------

def test_a_signature_is_not_written_to_the_request_log(capsys):
    from TAP import forkserver
    handler = forkserver.Handler.__new__(forkserver.Handler)
    handler.client_address = ('10.0.0.1', 1)
    handler.log_message('"%s" %s %s', 'GET /preview/image?ID=ivo://x&SIZE=128&SIG=1797000000.0123456789abcdef0123456789abcdef HTTP/1.1', '200', '-')
    handler.log_message('"%s" %s %s', 'GET /preview/image?sig=1797000000.0123456789abcdef&ID=ivo://x HTTP/1.1', '200', '-')
    err = capsys.readouterr().err
    assert '0123456789abcdef' not in err and 'SIG=-' in err and 'sig=-&ID=ivo://x' in err and 'SIZE=128' in err
    proxy = (ROOT / 'deploy' / 'fargate' / 'nginx.conf.template').read_text()
    block = proxy[proxy.index('location /preview/ {'):]
    assert 'access_log off;' in block[:block.index('}')]


# ---- what the templates themselves refuse ---------------------------------

def _pattern(text, name):
    block = text[text.index(f'  {name}:\n'):]
    return re.search(r"AllowedPattern: '(.*)'\n", block).group(1)


@pytest.mark.parametrize('stack, name', [('fargate', 'AllowedCidr1'), ('fargate', 'AllowedCidr2'), ('panel', 'AdminCidr')])
def test_an_address_range_is_a_real_one(stack, name):
    """The door's arithmetic reads "/33" as "/1", half of all addresses:  the template refuses it."""
    pattern = _pattern((ROOT / 'deploy' / stack / 'stack.yaml').read_text(), name)
    for good in ('134.4.0.0/16', '131.215.0.0/16', '203.0.113.7/32', '0.0.0.0/0', '255.255.255.255/8'):
        assert re.fullmatch(pattern, good), good
    for bad in ('134.4.0.0/33', '134.4.0.0/99', '134.4.0.0/', '134.4.0/16', '256.4.0.0/16', '134.4.0.0.0/16', '134.4.0.0/16 ', '134.4.0.0/-1'):
        assert not re.fullmatch(pattern, bad), bad


def test_outside_access_cannot_be_switched_on_without_its_conditions():
    text = (ROOT / 'deploy' / 'fargate' / 'stack.yaml').read_text()
    rule = text[text.index('\nRules:\n'):text.index('\nConditions:\n')]
    assert "RuleCondition: !Not [!Equals [!Ref OutsideAccess, 'off']]" in rule      # 'on' and 'panel' alike
    for needed in ('OriginDomainName', 'OriginCertificateArn', 'StoreKeeper'):
        assert f"- Assert: !Not [!Equals [!Ref {needed}, '']]" in rule


def test_the_panels_secret_is_long_or_absent():
    pattern = _pattern((ROOT / 'deploy' / 'panel' / 'stack.yaml').read_text(), 'PanelSecret')
    assert re.fullmatch(pattern, '') and re.fullmatch(pattern, 'x' * 32) and not re.fullmatch(pattern, 'hunter2')


def test_the_door_names_nobody_from_a_bad_record_and_strips_the_panels_requests():
    """Its text.  (Its behavior is tried in CloudFront itself:  auth-trial/door_cases.py.)"""
    text = (ROOT / 'deploy' / 'fargate' / 'stack.yaml').read_text()
    code = text[text.index('      FunctionCode: !Sub |'):text.index('  Distribution:')]
    named = code[code.index('async function named('):code.index('async function known(')]
    # The groups are worked out before the owner is named:  a record whose groups are not a list names nobody.
    assert named.index("(held.groups || []).join(',')") < named.index("request.headers['x-user'] =")
    panel = code[code.index("{ value: 'panel' }"):]
    panel = panel[:panel.index('return request;')]
    assert 'delete h.authorization;' in panel and 'request.cookies = {};' in panel
    # CloudFront takes 10,240 bytes of function, with its settings filled in.
    body = textwrap.dedent(code.split('\n', 1)[1])
    for name, value in (('AllowedCidr1', '255.255.255.255/32'), ('AllowedCidr2', '255.255.255.255/32'), ('PanelSecretHash', 'a' * 64),
                        ('AccountDomainName', 'aiab-account.ipac.caltech.edu'), ('OutsideAccess', 'panel'),
                        ('ServiceTitle', 'x' * 60), ('HomeName', 'x' * 40)):      # (each at its longest)
        body = body.replace('${' + name + '}', value)
    assert '${' not in body and len(body.encode()) <= 10240, len(body.encode())
