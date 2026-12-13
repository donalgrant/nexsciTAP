"""The pre-loaded forking server (TAP.forkserver) against the SQLite fixtures.

It must give the same answers as the CGI fixture, since each request runs
the same entry point; these tests cover what is specific to the server:
handing the connection to the request, async jobs outliving their request,
and the files it serves from the work directory.
"""
from __future__ import annotations

import os
import re
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
import requests
from _helpers import row_count_from_ipac
from conftest import FIXTURES, STUBS, TESTS_DIR, _free_port


def _serve(fixture_root: Path, name: str, web_extra: str = "", workdir: Path | None = None, args=(), environ=None, dbms=None):
    """Start a fork server with its own configuration and (unless given one) work directory."""
    port = _free_port()
    workdir = workdir or fixture_root / f"{name}-workdir"
    (workdir / "TAP").mkdir(parents=True, exist_ok=True)

    text = (FIXTURES / "TAP.conf.template").read_text().format(
        TEST_WORKDIR=str(workdir),
        TEST_HTTP_HOST="127.0.0.1",
        TEST_HTTP_PORT=str(port),
        TEST_DB_PATH=str(fixture_root / "test_data.db"),
        TEST_TAP_SCHEMA=str(fixture_root / "tap_schema.db"),
    )
    if web_extra:
        assert "[WEB]" in text
        text = text.replace("[WEB]", "[WEB]\n" + web_extra, 1)

    if dbms:                                    # another database in place of the template's
        text = text[:text.index("[DBMS]")] + dbms

    conf = fixture_root / f"TAP-{name}.conf"
    conf.write_text(text)

    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        [str(TESTS_DIR.parent), str(STUBS)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))

    proc = subprocess.Popen(
        [sys.executable, "-m", "TAP.forkserver", "--conf", str(conf), "--port", str(port), *args],
        env=dict(env, **(environ or {})), cwd=str(fixture_root))

    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            requests.get(base + "/nothing", timeout=1)
            break
        except requests.ConnectionError:
            assert proc.poll() is None, "fork server exited during start-up"
            time.sleep(0.1)
    return proc, base, workdir


@pytest.fixture(scope="module")
def fork_server(fixture_root: Path):
    proc, base, workdir = _serve(fixture_root, "fork")
    try:
        yield base, workdir
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.fixture(scope="module")
def limited_server(fixture_root: Path):
    proc, base, _ = _serve(fixture_root, "limited", "MAXREC_LIMIT=4")
    try:
        yield base
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_maxrec_limit_caps_every_query(limited_server):
    """MAXREC_LIMIT applies with no MAXREC, a larger one, and not a smaller one."""
    url = limited_server + "/TAP/sync"
    query = "select l1filename from data_l1"   # 10 rows

    for extra, rows in (({}, 4), ({"maxrec": "1000"}, 4), ({"maxrec": "2"}, 2)):
        r = requests.post(url, data={"query": query, "format": "ipac", **extra})
        assert r.status_code == 200, r.text[:500]
        assert row_count_from_ipac(r.text) == rows, extra

    vot = requests.post(url, data={"query": query, "format": "votable"})
    assert vot.text.count("<TR>") == 4
    assert 'value="OVERFLOW"' in vot.text


def test_sync_query(fork_server):
    base, _ = fork_server
    for _ in range(3):
        r = requests.post(base + "/TAP/sync",
                          data={"query": "select l0filename, program from data_l0", "format": "ipac"})
        assert r.status_code == 200, r.text[:500]
        assert row_count_from_ipac(r.text) == 6


def test_requests_do_not_share_state(fork_server):
    """A failed request leaves nothing behind for the next one."""
    base, _ = fork_server
    bad = requests.post(base + "/TAP/sync", data={"query": "select nothing from nowhere", "format": "ipac"})
    assert bad.status_code != 200

    good = requests.post(base + "/TAP/sync", data={"query": "select l1filename from data_l1", "format": "ipac"})
    assert good.status_code == 200, good.text[:500]
    assert row_count_from_ipac(good.text) == 10


def test_async_job_outlives_its_request(fork_server):
    base, _ = fork_server
    r = requests.post(base + "/TAP/async",
                      data={"query": "select l0filename from data_l0", "format": "ipac", "phase": "RUN"},
                      allow_redirects=False)
    assert r.status_code == 303, r.text[:500]
    job = r.headers["Location"]

    phase = ""
    for _ in range(100):
        phase = requests.get(job + "/phase").text.strip()
        if phase in ("COMPLETED", "ERROR", "ABORTED"):
            break
        time.sleep(0.1)
    assert phase == "COMPLETED"

    result = requests.get(job + "/results/result")
    assert result.status_code == 200, result.text[:500]
    assert row_count_from_ipac(result.text) == 6


def test_large_response_to_slow_reader_is_complete(fork_server):
    """The whole response arrives even when the client is slow to read it.

    The service writes to the connection with blocking writes; a socket left
    in non-blocking mode cuts the response off once its buffer fills.
    """
    import socket
    from urllib.parse import urlencode, urlsplit

    base, _ = fork_server
    query = ("select a.l0filename, b.l0filename, c.l0filename, d.l0filename, e.l0filename "
             "from data_l0 a, data_l0 b, data_l0 c, data_l0 d, data_l0 e")
    body = urlencode({"query": query, "format": "csv"}).encode()
    host, port = urlsplit(base).hostname, urlsplit(base).port

    with socket.create_connection((host, port)) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        s.sendall(b"POST /TAP/sync HTTP/1.0\r\nContent-Type: application/x-www-form-urlencoded\r\n"
                  b"Content-Length: %d\r\n\r\n" % len(body) + body)
        time.sleep(1.5)
        data = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk

    head, _, text = data.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200"), head[:200]
    assert len(text) > 500_000
    assert len(text.strip().splitlines()) == 6 ** 5 + 1


def test_vosi_capabilities(fork_server):
    base, _ = fork_server
    r = requests.get(base + "/TAP/capabilities")
    assert r.status_code == 200
    assert "<vosi:capabilities" in r.text


def test_work_files_served_but_uploads_private(fork_server):
    base, workdir = fork_server
    job = workdir / "TAP" / "tap_static"
    job.mkdir()
    (job / "result.csv").write_text("a,b\n1,2\n")
    (job / "upload_mine.vot").write_text("<VOTABLE/>")

    ok = requests.get(base + "/workspace/TAP/tap_static/result.csv")
    assert ok.status_code == 200 and ok.text == "a,b\n1,2\n"
    assert requests.head(base + "/workspace/TAP/tap_static/result.csv").headers["Content-Length"] == "8"

    assert requests.get(base + "/workspace/TAP/tap_static/upload_mine.vot").status_code == 404
    assert requests.get(base + "/workspace/../TAP.conf").status_code == 404
    assert requests.get(base + "/elsewhere").status_code == 404


# ---- two servers sharing one work area --------------------------------

@pytest.fixture(scope="module")
def second_server(fixture_root: Path, fork_server):
    """Another server on the first one's work directory, as with a shared file system."""
    _, workdir = fork_server
    proc, base, _ = _serve(fixture_root, "second", workdir=workdir)
    try:
        yield base
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def _elsewhere(job_url: str, base: str) -> str:
    return base + job_url[job_url.index("/TAP/"):]


def test_job_submitted_to_one_server_is_served_by_the_other(fork_server, second_server):
    base, _ = fork_server
    r = requests.post(base + "/TAP/async",
                      data={"query": "select l0filename from data_l0", "format": "ipac", "phase": "RUN"},
                      allow_redirects=False)
    assert r.status_code == 303, r.text[:500]
    job = _elsewhere(r.headers["Location"], second_server)

    phase = ""
    for _ in range(100):
        phase = requests.get(job + "/phase").text.strip()
        if phase in ("COMPLETED", "ERROR", "ABORTED"):
            break
        time.sleep(0.1)
    assert phase == "COMPLETED"

    result = requests.get(job + "/results/result")
    assert result.status_code == 200, result.text[:500]
    assert row_count_from_ipac(result.text) == 6


def test_job_whose_server_is_gone_is_reported_as_failed(fork_server, second_server):
    """A job left EXECUTING by a server that stopped must not look alive for ever."""
    base, workdir = fork_server
    r = requests.post(base + "/TAP/async",
                      data={"query": "select l0filename from data_l0", "format": "ipac", "phase": "RUN"},
                      allow_redirects=False)
    job = r.headers["Location"]
    for _ in range(100):
        if requests.get(job + "/phase").text.strip() == "COMPLETED":
            break
        time.sleep(0.1)

    # Put the job back as its server would have left it on dying mid-query.
    jobdir = workdir / "TAP" / job.rsplit("/", 1)[1]
    status = jobdir / "status.xml"
    status.write_text(status.read_text().replace("<uws:phase>COMPLETED</uws:phase>",
                                                 "<uws:phase>EXECUTING</uws:phase>"))
    (jobdir / "worker").write_text(f"a-host-that-is-gone 4242 {time.time() - 3600:.0f}\n")

    other = _elsewhere(job, second_server)
    assert requests.get(other + "/phase").text.strip() == "ERROR"
    assert "stopped before the job finished" in requests.get(other).text


# ---- one client cannot take every place ---------------------------------

@pytest.fixture(scope="module")
def fair_server(fixture_root: Path):
    proc, base, _ = _serve(fixture_root, "fair", "CLIENT_LIMIT=2\nCLIENT_HEADER=X-Client\nUNLIMITED_CLIENTS=portal\nSHARED_CLIENTS=firefly\nSHARED_CLIENT_LIMIT=3")
    try:
        yield base
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def _stalled_request(base: str, client: str, user: str = ""):
    """A request that has arrived but not finished: its body never comes."""
    import socket
    host, port = base.replace("http://", "").split(":")
    s = socket.create_connection((host, int(port)))
    said = f"Authorization: Bearer {user}\r\n" if user else ""
    s.sendall(f"POST /TAP/sync HTTP/1.1\r\nHost: {host}\r\nX-Client: {client}\r\n{said}"
              "Content-Type: application/x-www-form-urlencoded\r\nContent-Length: 50\r\n\r\n".encode())
    return s


def test_client_limit(fair_server):
    base = fair_server
    ask = {"query": "select l0filename from data_l0", "format": "ipac"}
    held = [_stalled_request(base, "alice"), _stalled_request(base, "alice")]
    try:
        time.sleep(0.5)

        r = requests.post(base + "/TAP/sync", data=ask, headers={"X-Client": "alice"})
        assert r.status_code == 429 and r.headers["Retry-After"]
        # The refusal is a DALI error document, which TAP clients can show.
        assert r.headers["Content-Type"] == "application/x-votable+xml"
        assert 'name="QUERY_STATUS" value="ERROR"' in r.text and "Too many requests" in r.text
        assert "alice" in r.text

        # Asking after a job takes no place, so it is never refused for want of one.
        r = requests.get(base + "/TAP/async/tap_nosuchjob/phase", headers={"X-Client": "alice"})
        assert r.status_code != 429
        assert requests.get(base + "/TAP/async/tap_nosuchjob", headers={"X-Client": "alice"}).status_code != 429

        # Someone else is not affected, and neither is an exempt client.
        assert requests.post(base + "/TAP/sync", data=ask, headers={"X-Client": "bob"}).status_code == 200
        more = [_stalled_request(base, "portal") for _ in range(3)]
        time.sleep(0.3)
        assert requests.post(base + "/TAP/sync", data=ask, headers={"X-Client": "portal"}).status_code == 200
        for s in more:
            s.close()

        # A shared client (a portal's address, many users) has its own limit:
        # more than one client's two, and not unlimited.
        more = [_stalled_request(base, "firefly") for _ in range(3)]
        time.sleep(0.3)
        r = requests.post(base + "/TAP/sync", data=ask, headers={"X-Client": "firefly"})
        assert r.status_code == 429 and "portal" in r.text and "3 at once" in r.text
        for s in more:
            s.close()
    finally:
        for s in held:
            s.close()

    # The places come back when the requests end.
    for _ in range(50):
        r = requests.post(base + "/TAP/sync", data=ask, headers={"X-Client": "alice"})
        if r.status_code == 200:
            break
        time.sleep(0.1)
    assert r.status_code == 200


@pytest.fixture(scope="module")
def owner_server(fixture_root: Path):
    proc, base, workdir = _serve(fixture_root, "owner", "CLIENT_LIMIT=2\nCLIENT_HEADER=X-Client\nUSER_HEADER=X-Owner\n"
                                 "SHARED_CLIENTS=firefly\nSHARED_CLIENT_LIMIT=4")
    try:
        yield base, workdir
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def _stalled_request_as(base: str, headers: dict):
    """A request that has arrived but not finished, with these headers."""
    import socket
    host, port = base.replace("http://", "").split(":")
    s = socket.create_connection((host, int(port)))
    said = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    s.sendall(f"POST /TAP/sync HTTP/1.1\r\nHost: {host}\r\n{said}"
              "Content-Type: application/x-www-form-urlencoded\r\nContent-Length: 50\r\n\r\n".encode())
    return s


# ---- one of a portal's users cannot take every place the portal has -----

@pytest.fixture(scope="module")
def portal_server(fixture_root: Path):
    proc, base, workdir = _serve(fixture_root, "portal", "CLIENT_LIMIT=2\nCLIENT_HEADER=X-Client\nSHARED_CLIENTS=firefly\n"
                                 "SHARED_CLIENT_LIMIT=4\nSHARED_USER_LIMIT=2\nVOLUME_LIMIT=12000\nSHARED_VOLUME_LIMIT=1MB")
    try:
        yield base, workdir
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_a_portal_user_has_a_share_of_the_portal(portal_server):
    """The portal says which user it asks for;  one user is held to a share of its places."""
    base, workdir = portal_server
    ask = {"query": "select l0filename from data_l0", "format": "ipac"}
    portal = lambda user: {"X-Client": "firefly", "Authorization": f"Bearer {user}"}
    held = [_stalled_request(base, "firefly", "131.215.7.7"), _stalled_request(base, "firefly", "131.215.7.7")]
    try:
        time.sleep(0.5)
        r = requests.post(base + "/TAP/sync", data=ask, headers=portal("131.215.7.7"))
        assert r.status_code == 429 and "for 131.215.7.7" in r.text and "2 at once for one of its users" in r.text

        # Another of the portal's users is not affected, nor one it does not name.
        assert requests.post(base + "/TAP/sync", data=ask, headers=portal("134.4.9.9")).status_code == 200
        assert requests.post(base + "/TAP/sync", data=ask, headers={"X-Client": "firefly"}).status_code == 200

        # The portal's own limit, for all its users together, still holds.
        more = [_stalled_request(base, "firefly", "134.4.9.9"), _stalled_request(base, "firefly", "10.9.9.9")]
        time.sleep(0.3)
        r = requests.post(base + "/TAP/sync", data=ask, headers=portal("10.1.1.1"))
        assert r.status_code == 429 and "4 at once for all its users" in r.text
        for s in more:
            s.close()

        # A name is the portal's to give and nobody else's:  from another
        # client the header says nothing, and that client has its own limit.
        direct = {"X-Client": "mallory", "Authorization": "Bearer 131.215.7.7"}
        assert requests.post(base + "/TAP/sync", data=ask, headers=direct).status_code == 200
    finally:
        for s in held:
            s.close()

    for _ in range(50):
        r = requests.post(base + "/TAP/sync", data=ask, headers=portal("131.215.7.7"))
        if r.status_code == 200:
            break
        time.sleep(0.1)
    assert r.status_code == 200


def test_a_request_with_a_token_is_its_owners(owner_server):
    """The door names a token's owner;  the owner is the client, whatever address the request came from."""
    base, workdir = owner_server
    ask = {"query": "select l0filename from data_l0", "format": "ipac"}
    alice = lambda ip: {"X-Client": ip, "X-Owner": "alice@example.edu"}
    held = [_stalled_request_as(base, alice("10.1.1.1")), _stalled_request_as(base, alice("10.2.2.2"))]
    try:
        time.sleep(0.5)
        # Two in progress from two addresses are both hers:  the third is refused, from a third address.
        r = requests.post(base + "/TAP/sync", data=ask, headers=alice("10.3.3.3"))
        assert r.status_code == 429 and "alice@example.edu" in r.text
        # The addresses themselves, with no owner named, are other clients.
        assert requests.post(base + "/TAP/sync", data=ask, headers={"X-Client": "10.1.1.1"}).status_code == 200
        # What is not an account is not believed:  the request is its address's.
        for said in ("health", "127.0.0.1", "firefly", "a@b c", "../x@y", "x" * 80 + "@y"):
            r = requests.post(base + "/TAP/sync", data=ask, headers={"X-Client": "10.4.4.4", "X-Owner": said})
            assert r.status_code == 200, said
    finally:
        for s in held:
            s.close()


def test_a_portal_user_is_named_safely(portal_server):
    """What the portal passes on becomes a directory's name and a line of the record."""
    base, workdir = portal_server
    ask = {"query": "select l0filename from data_l0", "format": "ipac"}
    for said in ("Bearer ../../etc", "Bearer firefly", "Basic abc", "Bearer ", "Bearer " + "9" * 500):
        r = requests.post(base + "/TAP/sync", data=ask, headers={"X-Client": "firefly", "Authorization": said})
        assert r.status_code == 200, said
    assert not (workdir.parent / "etc").exists()


def test_a_portal_user_has_one_clients_volume(portal_server):
    """Through the portal or beside it, the person at an address is sent one client's volume."""
    base, workdir = portal_server
    ask = {"query": "select * from data_l0", "format": "ipac"}
    portal = {"X-Client": "firefly", "Authorization": "Bearer 131.215.8.8"}
    for _ in range(40):
        r = requests.post(base + "/TAP/sync", data=ask, headers=portal)
        if r.status_code == 429:
            break
    assert r.status_code == 429 and "131.215.8.8 has been sent" in r.text
    # The same address beside the portal has had its volume too;  another of the portal's users has not.
    assert requests.post(base + "/TAP/sync", data=ask, headers={"X-Client": "131.215.8.8"}).status_code == 429
    other = {"X-Client": "firefly", "Authorization": "Bearer 131.215.8.9"}
    assert requests.post(base + "/TAP/sync", data=ask, headers=other).status_code == 200


# ---- one client cannot download without end ------------------------------

@pytest.fixture(scope="module")
def capped_server(fixture_root: Path):
    proc, base, workdir = _serve(fixture_root, "capped", "CLIENT_HEADER=X-Client\nUNLIMITED_CLIENTS=portal\n"
                                 "SHARED_CLIENTS=firefly\nVOLUME_LIMIT=12000\nSHARED_VOLUME_LIMIT=30KB")
    try:
        yield base, workdir
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_volume_limit(capped_server):
    """A client that has been sent its day's volume is refused until the day has passed."""
    base, workdir = capped_server
    (workdir / "TAP" / "big.txt").write_text("x" * 5000)
    get = lambda who: requests.get(base + "/workspace/TAP/big.txt", headers={"X-Client": who})

    # 5,000 bytes a time against 12,000: the third takes carol over, the fourth is refused.
    assert [get("carol").status_code for _ in range(4)] == [200, 200, 200, 429]
    r = get("carol")
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 3600
    assert "carol" in r.text and "12 KB in a day" in r.text and "15 KB" in r.text

    # Refused for queries too, not only for files; a HEAD sends nothing and is let by.
    ask = {"query": "select l0filename from data_l0", "format": "ipac"}
    assert requests.post(base + "/TAP/sync", data=ask, headers={"X-Client": "carol"}).status_code == 429
    assert requests.head(base + "/workspace/TAP/big.txt", headers={"X-Client": "carol"}).status_code == 200

    # Someone else is not affected; a portal has its own, larger share; an exempt client has none.
    assert requests.post(base + "/TAP/sync", data=ask, headers={"X-Client": "bob"}).status_code == 200
    assert [get("firefly").status_code for _ in range(7)] == [200] * 6 + [429]
    assert "this portal" in get("firefly").text
    assert [get("portal").status_code for _ in range(8)] == [200] * 8
    assert not (workdir / "TAP" / ".volume" / "portal").exists()

    # The count is not served.
    hour = next((workdir / "TAP" / ".volume" / "carol").iterdir()).name
    assert requests.get(base + f"/workspace/TAP/.volume/carol/{hour}").status_code == 404


def test_what_a_query_sent_is_counted(capped_server):
    """An answer from the service itself counts, as a file does."""
    base, workdir = capped_server
    sizes = {}
    for fmt in ("votable", "ipac", "csv"):
        r = requests.post(base + "/TAP/sync", data={"query": "select * from data_l1", "format": fmt}, headers={"X-Client": "erin"})
        assert r.status_code == 200
        sizes[fmt] = len(r.content)
        if len(r.content) >= 4096:
            break
    print(sizes)
    assert len(r.content) >= 4096, sizes
    counted = sum(int(line) for f in (workdir / "TAP" / ".volume" / "erin").iterdir() for line in f.read_text().split())
    assert abs(counted - len(r.content)) < 1000        # the headers are counted with it


def test_register_of_running_jobs_is_not_served(fork_server):
    base, workdir = fork_server
    hidden = workdir / "TAP" / ".running"
    hidden.mkdir(exist_ok=True)
    (hidden / "tap_x").write_text("10.1.2.3\n")
    assert requests.get(base + "/workspace/TAP/.running/tap_x").status_code == 404


# ---- text longer than the result writer's old fixed buffers ---------------

LONG_NAME = "a_column_name_" + "x" * 300          # names were copied into 40 bytes
LONG_VALUE = "v" * 5000                           # string values into 1024


@pytest.mark.parametrize("fmt", ["csv", "ipac", "votable", "json", "tsv"])
def test_long_column_names_and_values_do_not_corrupt_memory(fork_server, fmt):
    """
    A result column is named by its expression unless the query gives an
    alias, so the client chooses its length; the writer wrote past its
    buffers and the process died (seen as 502, or a lost async job).
    """
    base, _ = fork_server
    r = requests.post(base + "/TAP/sync", data={
        "query": f"select l0filename as {LONG_NAME}, '{LONG_VALUE}' as longtext from data_l0",
        "format": fmt})
    if fmt == "ipac":
        # Fixed-width output has no room for the value and says so; with
        # the name alone it is written.
        assert r.status_code == 400 and "overflows column width" in r.text
        r = requests.post(base + "/TAP/sync", data={
            "query": f"select l0filename as {LONG_NAME} from data_l0", "format": fmt})
        assert r.status_code == 200 and LONG_NAME in r.text
        return

    assert r.status_code == 200, r.text[:300]
    assert LONG_NAME in r.text
    assert r.text.count(LONG_VALUE) == 6


def test_sigterm_stops_the_server_promptly(fixture_root: Path):
    """A container's first process must act on SIGTERM itself."""
    proc, _, _ = _serve(fixture_root, "term")
    proc.terminate()
    assert proc.wait(timeout=5) == 0


def test_csv_doubles_quotes_inside_a_value(fork_server):
    """A value holding a quote must come back as that value from any CSV reader."""
    import csv
    import io
    base, _ = fork_server
    r = requests.post(base + "/TAP/sync", data={
        "query": "select 'J 20mag/sq.\" isophotal, with a comma' as descr, l0filename from data_l0", "format": "csv"})
    assert r.status_code == 200, r.text[:300]
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert len(rows) == 6
    assert all(row["descr"] == 'J 20mag/sq." isophotal, with a comma' for row in rows)
    assert all(row["l0filename"] for row in rows)


def _records(log: Path, word: str):
    import json
    return [json.loads(line.split(" ", 1)[1]) for line in log.read_text().splitlines()
            if line.startswith(word + " ")]


def test_every_request_leaves_a_record(fixture_root: Path):
    """What an administrator counts queries from: one TAPQ line a request, one TAPV line at start."""
    log = fixture_root / "record-server.log"
    port = _free_port()
    workdir = fixture_root / "record-workdir"
    (workdir / "TAP").mkdir(parents=True, exist_ok=True)
    conf = fixture_root / "TAP-record.conf"
    conf.write_text((FIXTURES / "TAP.conf.template").read_text().format(
        TEST_WORKDIR=str(workdir), TEST_HTTP_HOST="127.0.0.1", TEST_HTTP_PORT=str(port),
        TEST_DB_PATH=str(fixture_root / "test_data.db"), TEST_TAP_SCHEMA=str(fixture_root / "tap_schema.db")))

    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        [str(TESTS_DIR.parent), str(STUBS)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))

    with open(log, "w") as err:
        proc = subprocess.Popen(
            [sys.executable, "-m", "TAP.forkserver", "--conf", str(conf), "--port", str(port)],
            env=env, cwd=str(fixture_root), stderr=err)
    base = f"http://127.0.0.1:{port}"

    try:
        for _ in range(100):
            try:
                requests.get(base + "/nothing", timeout=1)
                break
            except requests.ConnectionError:
                assert proc.poll() is None
                time.sleep(0.1)

        ok = requests.post(base + "/TAP/sync", data={"QUERY": "select l0filename\n from   data_l0", "format": "csv"})
        assert ok.status_code == 200
        bad = requests.post(base + "/TAP/sync", data={"query": "select nothing from nowhere", "format": "csv"})
        assert bad.status_code != 200

        r = requests.post(base + "/TAP/async",
                          data={"query": "select l1filename from data_l1", "format": "ipac", "phase": "RUN"},
                          allow_redirects=False)
        job = r.headers["Location"]
        for _ in range(100):
            if requests.get(job + "/phase").text.strip() in ("COMPLETED", "ERROR", "ABORTED"):
                break
            time.sleep(0.1)
        time.sleep(0.5)
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    # Looking at a job must not fill the log with a parser's advice.
    assert "XMLParsedAsHTMLWarning" not in log.read_text()

    versions = _records(log, "TAPV")
    assert len(versions) == 1 and versions[0]["python"]

    recs = _records(log, "TAPQ")
    sync = [r for r in recs if r["path"] == "/sync"]
    assert len(sync) == 2

    good, failed = sync
    assert good["phase"] == "COMPLETED" and good["rows"] == 6 and good["fmt"] == "csv"
    assert good["q"] == "select l0filename from data_l0"          # white space folded to one line
    assert good["client"] == "127.0.0.1" and good["ms"] >= 0 and good["job"] is False
    assert failed["phase"] == "ERROR" and failed["err"] and "rows" not in failed

    done = [r for r in recs if r["job"]]
    assert len(done) == 1 and done[0]["phase"] == "COMPLETED" and done[0]["rows"] == 10
    assert done[0]["id"] == job.rsplit("/", 1)[1]
    assert all(r["id"] == done[0]["id"] for r in recs if "/async/" in r["path"])

    # Looking at a job is a request too, but not a query.
    looks = [r for r in recs if r["path"].endswith("/phase")]
    assert looks and all("q" not in r and "phase" not in r for r in looks)


# ---- all clients together cannot take every place -------------------------

@pytest.fixture(scope="module")
def bounded_server(fixture_root: Path):
    proc, base, _ = _serve(fixture_root, "bounded", "CLIENT_HEADER=X-Client\nCLIENT_LIMIT=2\nTOTAL_LIMIT=3")
    try:
        yield base
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_total_limit(bounded_server):
    """Three requests in progress from three clients, each within its own limit: a fourth client is refused."""
    base = bounded_server
    ask = {"query": "select l0filename from data_l0", "format": "ipac"}
    held = [_stalled_request(base, who) for who in ("ann", "ben", "cy")]
    try:
        time.sleep(0.5)

        r = requests.post(base + "/TAP/sync", data=ask, headers={"X-Client": "dee"})
        assert r.status_code == 429 and r.headers["Retry-After"]
        assert "handling 3 requests" in r.text and 'value="ERROR"' in r.text

        # The task's own health check is neither counted nor refused, and
        # asking after a job takes no place.
        assert requests.post(base + "/TAP/sync", data=ask, headers={"X-Client": "health"}).status_code == 200
        assert requests.get(base + "/TAP/async/tap_nosuchjob/phase", headers={"X-Client": "dee"}).status_code != 429
    finally:
        for s in held:
            s.close()

    for _ in range(50):
        r = requests.post(base + "/TAP/sync", data=ask, headers={"X-Client": "dee"})
        if r.status_code == 200:
            break
        time.sleep(0.1)
    assert r.status_code == 200


# ---- a query nobody is waiting for is stopped ------------------------------

def test_a_closed_connection_stops_the_query():
    """The watch on the client's connection calls for the query to stop when the other end closes."""
    import socket
    import threading

    from TAP import duckdbsupport, forkserver

    called = threading.Event()
    real = duckdbsupport.abandon
    duckdbsupport.abandon = called.set
    ours, theirs = socket.socketpair()
    try:
        gone = []
        stop = forkserver._watch_for_hangup(ours.fileno(), gone)
        time.sleep(1.5)
        assert not gone and not called.is_set()      # an open, quiet connection is left alone
        theirs.close()
        assert called.wait(5) and gone
    finally:
        stop.set()
        time.sleep(0.7)
        duckdbsupport.abandon = real
        ours.close()

    # Not a socket (an async job's /dev/null):  nothing is watched and nothing fails.
    with open(os.devnull, "w") as null:
        assert forkserver._watch_for_hangup(null.fileno(), []) is None


# ---- from the security review of 23 November 2026 ---------------------------

def test_a_form_that_is_not_an_upload_has_a_size(fork_server):
    """A body read as a form costs fifty times its size in memory;  only an upload may be large."""
    fork_server, _ = fork_server
    big = "query=select+1&" + "a=1&" * 600000                 # 2.4 MB
    r = requests.post(fork_server + "/TAP/sync", data=big, headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 413
    # Many fields in a small body are refused by the form reader, and the server lives.
    many = "query=select+1&" + "a=1&" * 5000
    r = requests.post(fork_server + "/TAP/sync", data=many, headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code != 200
    ok = requests.post(fork_server + "/TAP/sync", data={"query": "select l0filename from data_l0", "format": "ipac"})
    assert ok.status_code == 200


def test_a_job_document_escapes_what_the_client_sent(fork_server):
    """LANG went into the job document as written: a script in a document served from this site."""
    fork_server, _ = fork_server
    evil = 'ADQL</uws:parameter><x:script xmlns:x="http://www.w3.org/1999/xhtml">alert(1)</x:script><uws:parameter id="z">'
    r = requests.post(fork_server + "/TAP/async", data={"query": "select l0filename from data_l0", "lang": evil},
                      allow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    doc = requests.get(r.headers["Location"]).text
    assert "<x:script" not in doc and "&lt;x:script" in doc
    import xml.etree.ElementTree as ET
    ET.fromstring(doc)


def test_a_client_cannot_be_named_for_a_directory_above():
    from TAP import forkserver

    class H(forkserver.Handler):
        def __init__(self, named):
            self.headers = {"X-Client": named}
            self.client_address = ("192.0.2.1", 1)
    H.client_header = "X-Client"
    assert H("..")._client() == "192.0.2.1"
    assert H("...")._client() == "192.0.2.1"
    assert H("../../etc")._client() == "etc"
    assert H("10.0.0.7")._client() == "10.0.0.7"
    assert H("health")._client() == "health"


# ---- what the review of 23 November 2026 listed as larger items A, B and C ----

def _stalled_download(base: str, client: str, path: str):
    """A file asked for and never read."""
    import socket
    host, port = base.replace("http://", "").split(":")
    s = socket.create_connection((host, int(port)))
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nX-Client: {client}\r\n\r\n".encode())
    return s


def test_everyone_together_has_a_volume(fixture_root: Path):
    """The caps by client bound one address; this bounds them all."""
    proc, base, workdir = _serve(fixture_root, "allcap", "CLIENT_HEADER=X-Client\nTOTAL_VOLUME_LIMIT=12000\nTOTAL_EXEMPT=health")
    try:
        (workdir / "TAP" / "big.txt").write_text("x" * 5000)
        get = lambda who: requests.get(base + "/workspace/TAP/big.txt", headers={"X-Client": who})
        assert [get(who).status_code for who in ("ann", "ben", "cat")] == [200, 200, 200]
        r = get("dan")                          # who has been sent nothing
        assert r.status_code == 503 and int(r.headers["Retry-After"]) > 3600
        assert "all its users together" in r.text and "12 KB in a day" in r.text
        assert 'name="QUERY_STATUS" value="ERROR"' in r.text
        ask = {"query": "select l0filename from data_l0", "format": "ipac"}
        assert requests.post(base + "/TAP/sync", data=ask, headers={"X-Client": "dan"}).status_code == 503
        # The health check is answered whatever has been sent.
        assert requests.get(base + "/TAP/availability", headers={"X-Client": "health"}).status_code == 200
        # The count is one folder, not served.
        assert (workdir / "TAP" / ".volume" / "-everyone-").is_dir()
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_a_download_takes_a_place(fixture_root: Path):
    """Files being fetched are counted by client, apart from its requests."""
    proc, base, workdir = _serve(fixture_root, "dlplace", "CLIENT_HEADER=X-Client\nCLIENT_LIMIT=2")
    try:
        with open(workdir / "TAP" / "huge.txt", "wb") as f:
            f.write(b"x" * (64 << 20))
        (workdir / "TAP" / "small.txt").write_text("hello")
        held = [_stalled_download(base, "alice", "/workspace/TAP/huge.txt") for _ in range(2)]
        try:
            time.sleep(1)
            r = requests.get(base + "/workspace/TAP/small.txt", headers={"X-Client": "alice"})
            assert r.status_code == 429 and "files being fetched" in r.text and "alice" in r.text
            # Her queries are not refused for it, and nobody else is affected.
            ask = {"query": "select l0filename from data_l0", "format": "ipac"}
            assert requests.post(base + "/TAP/sync", data=ask, headers={"X-Client": "alice"}).status_code == 200
            assert requests.get(base + "/workspace/TAP/small.txt", headers={"X-Client": "bob"}).status_code == 200
        finally:
            for s in held:
                s.close()
        time.sleep(1)
        assert requests.get(base + "/workspace/TAP/small.txt", headers={"X-Client": "alice"}).status_code == 200
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_a_full_server_says_so_at_once(fixture_root: Path):
    """With every process busy the next request is refused, not left waiting."""
    proc, base, workdir = _serve(fixture_root, "full", "CLIENT_HEADER=X-Client", args=("--max-children", "3"))
    try:
        held = [_stalled_request(base, f"c{i}") for i in range(3)]
        try:
            time.sleep(0.7)
            began = time.time()
            r = requests.get(base + "/TAP/availability", timeout=10)
            assert r.status_code == 503 and r.headers["Retry-After"] == "5"
            assert "as busy as it can be" in r.text and time.time() - began < 3
        finally:
            for s in held:
                s.close()
        for _ in range(20):
            time.sleep(0.5)
            if requests.get(base + "/TAP/availability", timeout=10).status_code == 200:
                break
        else:
            raise AssertionError("the server did not take requests again")
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_a_sync_query_leaves_nothing_behind(fixture_root: Path):
    proc, base, workdir = _serve(fixture_root, "tidy")
    try:
        ask = {"query": "select l0filename from data_l0", "format": "ipac"}
        r = requests.post(base + "/TAP/sync", data=ask)
        assert r.status_code == 200 and "l0filename" in r.text
        # A failed one too.
        requests.post(base + "/TAP/sync", data={"query": "select nothing from nowhere"})
        time.sleep(0.5)
        assert [p.name for p in (workdir / "TAP").iterdir() if p.name.startswith("tap_")] == []
        # An async job's result is what the client comes back for: kept.
        r = requests.post(base + "/TAP/async", data=dict(ask, phase="RUN"), allow_redirects=False)
        job = r.headers["Location"].rstrip("/").split("/")[-1]
        for _ in range(60):
            if requests.get(base + f"/TAP/async/{job}/phase").text.strip() in ("COMPLETED", "ERROR"):
                break
            time.sleep(0.5)
        assert (workdir / "TAP" / job).is_dir()
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_a_result_has_a_size(fixture_root: Path):
    proc, base, workdir = _serve(fixture_root, "sized", environ={"TAP_RESULT_BYTES": "1KB"})
    try:
        r = requests.post(base + "/TAP/sync", data={"query": "select * from data_l1", "format": "csv"})
        assert "larger than 1 KB" in r.text and "fewer rows or fewer columns" in r.text, r.text[:400]
        # A small one is untouched.
        r = requests.post(base + "/TAP/sync", data={"query": "select count(*) from data_l1", "format": "csv"})
        assert r.status_code == 200 and "larger than" not in r.text
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def _fake_s3(tables, files):
    """A stand-in for S3:  lists a catalog folder if the table is served, and answers HEAD for the files it has."""
    import http.server
    import threading
    from urllib.parse import parse_qs, urlsplit

    class S3(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            key = urlsplit(self.path).path.split('/', 2)[-1]
            if 'prefix' not in parse_qs(urlsplit(self.path).query) and key in files:      # the file itself:  its bytes, or a range
                data = bytes(i % 251 for i in range(files[key]))
                m = re.fullmatch(r'bytes=(\d+)-(\d+)', self.headers.get('Range', '') or '')
                if m:
                    a, b = int(m.group(1)), min(int(m.group(2)), len(data) - 1)
                    self.send_response(206); self.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}'); data = data[a:b + 1]
                else:
                    self.send_response(200)
                self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
                return
            prefix = parse_qs(urlsplit(self.path).query).get('prefix', [''])[0]
            found = prefix.rstrip('/').rsplit('/', 1)[-1] in tables
            body = ('<?xml version="1.0"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                    f'<Name>b</Name><Prefix>{prefix}</Prefix><KeyCount>{int(found)}</KeyCount><MaxKeys>1</MaxKeys><IsTruncated>false</IsTruncated>'
                    + (f'<Contents><Key>{prefix}part-00.parquet</Key><Size>5</Size></Contents>' if found else '')
                    + '</ListBucketResult>').encode()
            self.send_response(200); self.send_header('Content-Type', 'application/xml')
            self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)

        def do_HEAD(self):
            key = urlsplit(self.path).path.split('/', 2)[-1]
            if key in files:
                self.send_response(200); self.send_header('Content-Length', str(files[key]))
            else:
                self.send_response(404)
            self.end_headers()

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), S3)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_a_file_of_a_served_table_is_a_redirect_counted_against_the_volume(fixture_root: Path):
    """/data/<table>/<path>:  302 to a signed address for a served table's file, 404 for anything else,
    its size counted against the client's volume for the day, and a refusal once the volume is spent."""
    pytest.importorskip("boto3")
    s3 = _fake_s3({'hops'}, {'images/hops/t/a.fits': 600_000, 'images/hidden/t/a.fits': 10, 'images/hops/earlier/a.fits': 10})
    environ = {'DATA_FILES': 's3://b/images/', 'CATALOG_PREFIX': 's3://b/catalogs/', 'AWS_ACCESS_KEY_ID': 'AKIAEXAMPLE',
               'AWS_SECRET_ACCESS_KEY': 'x', 'AWS_DEFAULT_REGION': 'us-west-2',
               'AWS_ENDPOINT_URL_S3': f'http://127.0.0.1:{s3.server_address[1]}'}
    # A file is handed out only if a served image table names it, so the service needs such a table.
    duckdb = pytest.importorskip("duckdb")
    there = fixture_root / "datafiles-catalog"
    there.mkdir(exist_ok=True)
    con = duckdb.connect()
    con.execute("""CREATE TABLE hops(obs_publisher_did VARCHAR, obs_collection VARCHAR, obs_id VARCHAR, dataproduct_type VARCHAR,
                   calib_level BIGINT, access_url VARCHAR, access_format VARCHAR, ra DOUBLE, dec DOUBLE, s_ra DOUBLE, s_dec DOUBLE,
                   s_fov DOUBLE, s_region VARCHAR, hdu BIGINT)""")
    con.execute("INSERT INTO hops VALUES ('ivo://t/a#0', 'T', 'a', 'image', 2, 'https://127.0.0.1/data/hops/t/a.fits', 'image/fits', "
                "150, 20, 150, 20, 0.5, 'POLYGON ICRS 150.2 19.8 150.2 20.2 149.8 20.2 149.8 19.8', 0)")
    con.execute(f"COPY hops TO '{there}/hops.parquet' (FORMAT parquet)")
    con.close()
    subprocess.run([sys.executable, str(TESTS_DIR.parent / 'tools' / 'make_duckdb_catalog.py'), '--db', str(there / 'catalog.duckdb'),
                    '--table', f'hops={there}/hops.parquet'], check=True, capture_output=True)
    proc, base, workdir = _serve(fixture_root, "datafiles", web_extra="CLIENT_HEADER=X-Viewer-IP\nVOLUME_LIMIT=1MB\nSHARED_CLIENTS=10.7.7.7\n", environ=environ,
                                 dbms=f"[DBMS]\n    DBMS=duckdb\n    DB={there}/catalog.duckdb\n    ALLOWED_DIRECTORIES={there}/\n"
                                      "[SPTIND]\n    MODE=HPX\n    LEVEL=14\n    XCOL=aiab_x\n    YCOL=aiab_y\n    ZCOL=aiab_z\n"
                                      "    COLNAME=hpx14\n    ENCODING=BASE10\n")
    try:
        who = {'X-Viewer-IP': '10.1.2.3'}
        r = requests.get(base + "/data/hops/t/a.fits", headers=who, allow_redirects=False, timeout=20)
        assert r.status_code == 302 and '/images/hops/t/a.fits?' in r.headers['Location']
        assert 'X-Amz-Expires=15' in r.headers['Location'] and r.headers['Cache-Control'] == 'no-store'
        ranged = requests.get(base + "/data/hops/t/a.fits", headers=dict(who, Range='bytes=0-99'), allow_redirects=False, timeout=20)
        assert ranged.status_code == 302 and 'range' in ranged.headers['Location'].split('X-Amz-SignedHeaders=')[1].split('&')[0]
        head = requests.head(base + "/data/hops/t/a.fits", headers=who, allow_redirects=False, timeout=20)
        assert head.status_code == 302
        # ... and a file of an earlier ingest, which lies in the served table's folder and which no row names
        for missing in ("/data/hops/t/none.fits", "/data/hidden/t/a.fits", "/data/hops/../catalogs/x", "/data/hops", "/data/hops/earlier/a.fits"):
            assert requests.get(base + missing, headers=who, allow_redirects=False, timeout=20).status_code == 404, missing
        assert requests.post(base + "/data/hops/t/a.fits", headers=who, timeout=20).status_code == 404
        # 600,000 and 100 bytes are counted;  the next whole file passes 1 MB, and the one after is refused
        assert requests.get(base + "/data/hops/t/a.fits", headers=who, allow_redirects=False, timeout=20).status_code == 302
        over = requests.get(base + "/data/hops/t/a.fits", headers=who, allow_redirects=False, timeout=20)
        assert over.status_code == 429 and 'in a day' in over.text
        assert requests.get(base + "/data/hops/t/a.fits", headers={'X-Viewer-IP': '10.9.9.9'}, allow_redirects=False, timeout=20).status_code == 302
        # The portal is sent the file itself, not a redirect:  it carries its bearer header on to the bucket,
        # which refuses a signed address with one (security review of 12 December 2026;  seen live).
        portal = {'X-Viewer-IP': '10.7.7.7', 'Authorization': 'Bearer alice@example.edu'}
        whole = requests.get(base + "/data/hops/t/a.fits", headers=portal, allow_redirects=False, timeout=20)
        assert whole.status_code == 200 and len(whole.content) == 600_000 and whole.content[:3] == bytes([0, 1, 2])
        part = requests.get(base + "/data/hops/t/a.fits", headers=dict(portal, Range='bytes=10-19'), allow_redirects=False, timeout=20)
        assert part.status_code == 206 and part.content == bytes(range(10, 20)) and part.headers['Content-Range'] == 'bytes 10-19/600000'
        head = requests.head(base + "/data/hops/t/a.fits", headers=portal, allow_redirects=False, timeout=20)
        assert head.status_code == 200 and head.headers['Content-Length'] == '600000'
        assert requests.get(base + "/data/hops/t/none.fits", headers=portal, allow_redirects=False, timeout=20).status_code == 404
    finally:
        proc.terminate(); proc.wait(timeout=10); s3.shutdown()



def _private_images(fixture_root, name):
    """A catalog of two image tables, one public and one private to group g, each naming one file."""
    duckdb = pytest.importorskip("duckdb")
    there = fixture_root / name
    for table, label in (('hops', None), ('secret', ['g'])):
        (there / table).mkdir(parents=True, exist_ok=True)
        con = duckdb.connect()
        con.execute("""CREATE TABLE t(obs_publisher_did VARCHAR, obs_collection VARCHAR, obs_id VARCHAR, dataproduct_type VARCHAR,
                       calib_level BIGINT, access_url VARCHAR, access_format VARCHAR, ra DOUBLE, dec DOUBLE, s_ra DOUBLE, s_dec DOUBLE,
                       s_fov DOUBLE, s_region VARCHAR, hdu BIGINT)""")
        con.execute(f"INSERT INTO t VALUES ('ivo://t/{table}#0', '{table.upper()}', 'a', 'image', 2, 'https://127.0.0.1/data/{table}/t/a.fits', "
                    "'image/fits', 150, 20, 150, 20, 0.5, 'POLYGON ICRS 150.2 19.8 150.2 20.2 149.8 20.2 149.8 19.8', 0)")
        con.execute(f"COPY t TO '{there / table}/p.parquet' (FORMAT parquet)")
        con.close()
        if label:
            (there / table / '_access.json').write_text(json.dumps({'groups': label}))
    subprocess.run([sys.executable, str(TESTS_DIR.parent / 'tools' / 'make_duckdb_catalog.py'), '--db', str(there / 'catalog.duckdb'),
                    '--table', f'hops={there}/hops/*.parquet', '--table', f'secret={there}/secret/*.parquet'], check=True, capture_output=True)
    return there


@pytest.mark.parametrize('setting', ['stream', 'redirect'])
def test_a_private_collections_file_is_sent_by_the_server_to_its_group_only(fixture_root: Path, setting):
    """A file of a private collection is streamed by the server (PRIVATE_FILES=stream):  no bucket address that its
    holder could use again leaves the service, and what is counted is what went out.  "redirect" goes back."""
    pytest.importorskip("boto3")
    s3 = _fake_s3({'hops', 'secret'}, {'images/hops/t/a.fits': 1000, 'images/secret/t/a.fits': 600_000})
    environ = {'DATA_FILES': 's3://b/images/', 'CATALOG_PREFIX': 's3://b/catalogs/', 'AWS_ACCESS_KEY_ID': 'AKIAEXAMPLE',
               'AWS_SECRET_ACCESS_KEY': 'x', 'AWS_DEFAULT_REGION': 'us-west-2', 'PRIVATE_FILES': setting,
               'AWS_ENDPOINT_URL_S3': f'http://127.0.0.1:{s3.server_address[1]}'}
    there = _private_images(fixture_root, f"private-files-{setting}")
    proc, base, workdir = _serve(fixture_root, f"privatefiles-{setting}", web_extra="CLIENT_HEADER=X-Viewer-IP\nUSER_HEADER=X-User\n", environ=environ,
                                 dbms=f"[DBMS]\n    DBMS=duckdb\n    DB={there}/catalog.duckdb\n    ALLOWED_DIRECTORIES={there}/\n"
                                      "[SPTIND]\n    MODE=HPX\n    LEVEL=14\n    XCOL=aiab_x\n    YCOL=aiab_y\n    ZCOL=aiab_z\n"
                                      "    COLNAME=hpx14\n    ENCODING=BASE10\n")
    try:
        member = {'X-Viewer-IP': '10.1.2.3', 'X-User': 'alice@example.edu', 'X-Groups': 'g'}
        outsider = {'X-Viewer-IP': '10.1.2.4', 'X-User': 'bob@example.edu', 'X-Groups': 'other'}
        # A public file:  the redirect, for anyone.
        assert requests.get(base + "/data/hops/t/a.fits", headers=outsider, allow_redirects=False, timeout=20).status_code == 302
        # The private one:  not there for anyone outside its group, nor for nobody.
        for who in (outsider, {'X-Viewer-IP': '10.1.2.5'}):
            assert requests.get(base + "/data/secret/t/a.fits", headers=who, allow_redirects=False, timeout=20).status_code == 404
        r = requests.get(base + "/data/secret/t/a.fits", headers=member, allow_redirects=False, timeout=20)
        if setting == 'stream':
            assert r.status_code == 200 and len(r.content) == 600_000 and 'Location' not in r.headers
            assert r.headers['Cache-Control'] == 'no-store'
            part = requests.get(base + "/data/secret/t/a.fits", headers=dict(member, Range='bytes=10-19'), allow_redirects=False, timeout=20)
            assert part.status_code == 206 and part.content == bytes(range(10, 20))
            head = requests.head(base + "/data/secret/t/a.fits", headers=member, allow_redirects=False, timeout=20)
            assert head.status_code == 200 and head.headers['Content-Length'] == '600000'
        else:
            assert r.status_code == 302 and '/images/secret/t/a.fits?' in r.headers['Location']
    finally:
        proc.terminate(); proc.wait(timeout=10); s3.shutdown()

def test_the_image_search_offers_a_member_their_private_collections_and_a_cutout_takes_an_id_without_its_hdu(fixture_root: Path):
    """The image search's own description (MAXREC=0) lists the collections as the person asking sees them, so a
    member is offered their private ones (Firefly's menu;  seen 13 December 2026, offered public ones only).  And
    an ID that lost its "#0" on the way (Firefly's "Prepare Download") still names the file's first image."""
    pytest.importorskip("boto3")
    s3 = _fake_s3({'hops', 'secret'}, {'images/hops/t/a.fits': 1000, 'images/secret/t/a.fits': 1000})
    environ = {'DATA_FILES': 's3://b/images/', 'CATALOG_PREFIX': 's3://b/catalogs/', 'AWS_ACCESS_KEY_ID': 'AKIAEXAMPLE',
               'AWS_SECRET_ACCESS_KEY': 'x', 'AWS_DEFAULT_REGION': 'us-west-2',
               'AWS_ENDPOINT_URL_S3': f'http://127.0.0.1:{s3.server_address[1]}'}
    there = _private_images(fixture_root, "private-choices")
    proc, base, workdir = _serve(fixture_root, "privatechoices", web_extra="CLIENT_HEADER=X-Viewer-IP\nUSER_HEADER=X-User\n", environ=environ,
                                 dbms=f"[DBMS]\n    DBMS=duckdb\n    DB={there}/catalog.duckdb\n    ALLOWED_DIRECTORIES={there}/\n"
                                      "[SPTIND]\n    MODE=HPX\n    LEVEL=14\n    XCOL=aiab_x\n    YCOL=aiab_y\n    ZCOL=aiab_z\n"
                                      "    COLNAME=hpx14\n    ENCODING=BASE10\n")
    try:
        member = {'X-Viewer-IP': '10.1.2.3', 'X-User': 'alice@example.edu', 'X-Groups': 'g'}
        outsider = {'X-Viewer-IP': '10.1.2.4', 'X-User': 'bob@example.edu', 'X-Groups': 'other'}

        def offered(who):
            text = requests.get(base + "/sia/query", params={'MAXREC': '0'}, headers=who, timeout=30).text
            part = text[text.index('<PARAM name="COLLECTION"'):]
            return set(re.findall(r'<OPTION[^>]*value="([^"]*)"', part[:part.index('</PARAM>')]))
        assert offered(member) == {'HOPS', 'SECRET'}
        assert offered(outsider) == {'HOPS'} and offered({'X-Viewer-IP': '10.1.2.5'}) == {'HOPS'}

        def cutout(ident, who):
            return requests.get(base + "/soda/sync", params={'ID': ident, 'CIRCLE': '150 20 0.01'}, headers=who, timeout=30)
        missing = 'No image of this service has that ID'
        assert missing not in cutout('ivo://t/hops', outsider).text             # found as ivo://t/hops#0
        assert missing not in cutout('ivo://t/secret', member).text
        assert missing in cutout('ivo://t/secret', outsider).text               # still nothing to anyone else
        assert missing in cutout('ivo://t/none', member).text
    finally:
        proc.terminate(); proc.wait(timeout=10); s3.shutdown()


def _other_sig(sig):
    until, mac = sig.split('.')
    return f'{until}.{mac[::-1]}'


def test_the_links_sign_a_private_images_pictures_for_whoever_fetches_them(fixture_root: Path):
    """The links give each picture an address signed for a while (Handler._preview_sig):  Firefly's "Prepare
    Download" fetches it from inside the task with nobody named (seen 13 December 2026).  Without the
    signature, or with a forged one, a private image's picture is still nobody's but its group's."""
    pytest.importorskip("boto3")
    s3 = _fake_s3({'hops', 'secret'}, {'images/hops/t/a.fits': 1000, 'images/secret/t/a.fits': 1000})
    environ = {'DATA_FILES': 's3://b/images/', 'CATALOG_PREFIX': 's3://b/catalogs/', 'AWS_ACCESS_KEY_ID': 'AKIAEXAMPLE',
               'AWS_SECRET_ACCESS_KEY': 'x', 'AWS_DEFAULT_REGION': 'us-west-2',
               'AWS_ENDPOINT_URL_S3': f'http://127.0.0.1:{s3.server_address[1]}'}
    there = _private_images(fixture_root, "private-pictures")
    proc, base, workdir = _serve(fixture_root, "privatepictures", web_extra="CLIENT_HEADER=X-Viewer-IP\nUSER_HEADER=X-User\n", environ=environ,
                                 dbms=f"[DBMS]\n    DBMS=duckdb\n    DB={there}/catalog.duckdb\n    ALLOWED_DIRECTORIES={there}/\n"
                                      "[SPTIND]\n    MODE=HPX\n    LEVEL=14\n    XCOL=aiab_x\n    YCOL=aiab_y\n    ZCOL=aiab_z\n"
                                      "    COLNAME=hpx14\n    ENCODING=BASE10\n")
    try:
        member = {'X-Viewer-IP': '10.1.2.3', 'X-User': 'alice@example.edu', 'X-Groups': 'g'}
        nobody = {'X-Viewer-IP': '127.0.0.1'}
        text = requests.get(base + "/datalink/links", params={'ID': 'ivo://t/secret#0'}, headers=member, timeout=30).text
        pictures = re.findall(r'<TD>([^<]*/preview/image\?[^<]*)</TD>', text)
        assert len(pictures) == 2 and all('&amp;SIG=' in p for p in pictures)
        signed = pictures[0].replace('&amp;', '&')
        sig = re.search(r'SIG=([^&]*)', signed).group(1)
        missing = 'No image of this service has that ID'

        def picture(params, who):
            return requests.get(base + "/preview/image", params=params, headers=who, timeout=30).text
        assert missing not in picture({'ID': 'ivo://t/secret#0', 'SIG': sig}, nobody)
        assert missing in picture({'ID': 'ivo://t/secret#0'}, nobody)
        until, mac = sig.split('.')
        assert missing in picture({'ID': 'ivo://t/secret#0', 'SIG': f'{int(until) + 1}.{mac}'}, nobody)   # a later end, forged
        assert missing in picture({'ID': 'ivo://t/secret#0', 'SIG': f'{until}.{"0" * 32}'}, nobody)
        assert missing in picture({'ID': 'ivo://t/secret#0', 'SIG': _other_sig(sig)}, nobody)      # signed for another image
        # The key is the work area's own, never served.
        assert (Path(workdir) / '.preview-key').exists()
        assert requests.get(base + "/workspace/.preview-key", timeout=10).status_code == 404
    finally:
        proc.terminate(); proc.wait(timeout=10); s3.shutdown()

def test_the_account_api_answers_only_a_signed_in_post(fork_server):
    """/account/api (TAP/account.py):  a POST with a sign-in of the service's pool, nothing else.  (A real sign-in is seen live.)"""
    base = fork_server[0]
    assert requests.get(f"{base}/account/api", timeout=10).status_code == 405
    assert requests.post(f"{base}/account/api", data=b"", timeout=10).status_code == 400
    assert requests.post(f"{base}/account/api", data=b"not json", timeout=10).status_code == 400
    # No sign-in, a forged one, and the door's word for a user:  none of them is a person here.
    for headers in ({}, {"X-Account-Token": "a.b.c"}, {"X-User": "alice@example.edu"},
                    {"Authorization": "Bearer aiab_whatever"}):
        r = requests.post(f"{base}/account/api", json={"action": "list"}, headers=headers, timeout=10)
        assert r.status_code == 401 and r.json()["error"] and "no-store" in r.headers["Cache-Control"]


def test_a_signed_in_persons_job_is_theirs_alone(owner_server):
    """A job started for an account answers to that account only, as if it did not exist to anyone else."""
    base, workdir = owner_server
    alice = {"X-Client": "131.215.1.1", "X-Owner": "alice@example.edu"}
    r = requests.post(base + "/TAP/async", data={"query": "select l0filename from data_l0", "format": "ipac", "phase": "RUN"},
                      headers=alice, allow_redirects=False, timeout=30)
    assert r.status_code in (200, 303), r.text
    job = r.headers["Location"].rstrip("/").split("/")[-1]
    assert (workdir / "TAP" / job / ".owner").read_text().strip() == "alice@example.edu"
    for _ in range(100):
        r = requests.get(f"{base}/TAP/async/{job}/phase", headers=alice, timeout=10)
        if r.text.strip() in ("COMPLETED", "ERROR"):
            break
        time.sleep(0.1)
    assert r.status_code == 200 and r.text.strip() == "COMPLETED"
    for other in ({"X-Client": "131.215.1.1", "X-Owner": "bob@example.edu"}, {"X-Client": "131.215.1.1"}, {}):
        for path in ("", "/phase", "/results", "/results/result"):
            assert requests.get(f"{base}/TAP/async/{job}{path}", headers=other, timeout=10).status_code == 404
    # Its files in the work area too.
    files = [p.name for p in (workdir / "TAP" / job).iterdir() if p.is_file() and not p.name.startswith(".")]
    assert files
    for name in files:
        assert requests.get(f"{base}/workspace/TAP/{job}/{name}", headers={"X-Client": "131.215.1.1"}, timeout=10).status_code == 404
    assert requests.get(f"{base}/TAP/async/{job}/results/result", headers=alice, timeout=10).status_code == 200


# ---- phase 3:  a portal's signed-in person, their groups and their jobs -----

def _said(headers, peer="127.0.0.1"):
    """Which client and which groups the server takes a request with these headers to be from."""
    import os as _os
    from TAP import forkserver
    h = forkserver.Handler.__new__(forkserver.Handler)
    h.headers, h.client_address = dict(headers), (peer, 0)
    h.client_header, h.user_header = "X-Viewer-IP", "X-User"
    h.shared_clients, h.unlimited_clients, h.total_exempt = {"127.0.0.1"}, set(), {"health"}
    client = h._client()
    return client, forkserver._FOR, _os.environ.get("TAP_GROUPS"), _os.environ.get("TAP_SEE_ALL")


def test_a_portal_passes_on_its_signed_in_persons_groups(monkeypatch):
    """Through Firefly a person's groups are theirs, as at the door, and nobody else can name any."""
    monkeypatch.delenv("TAP_GROUPS", raising=False)
    monkeypatch.delenv("TAP_SEE_ALL", raising=False)
    alice = {"Authorization": "Bearer alice@example.edu", "X-Portal-Groups": "hops_team,cosmos"}
    assert _said(alice) == ("127.0.0.1", "alice@example.edu", "cosmos,hops_team", None)
    # Each request is judged afresh:  the next one, with no groups, has none.
    assert _said({"Authorization": "Bearer alice@example.edu"})[2] == ""
    # A person browsing anonymously is named by address, and no address has groups.
    assert _said({"Authorization": "Bearer 131.215.1.1", "X-Portal-Groups": "hops_team"})[2] is None
    # From anything but the portal, the header is nothing:  a client at the door, or the door's own owner.
    assert _said({"X-Viewer-IP": "131.215.1.1", "Authorization": "Bearer alice@example.edu",
                  "X-Portal-Groups": "hops_team"})[2] is None
    owner = _said({"X-Viewer-IP": "131.215.1.1", "X-User": "bob@example.edu", "X-Groups": "a",
                   "X-Portal-Groups": "hops_team"})
    assert owner[0] == "bob@example.edu" and owner[2] == "a"
    # Only plain names, and the portal never sees everything.
    odd = _said({"Authorization": "Bearer alice@example.edu", "X-Portal-Groups": "a'; drop table x; --,b c"})
    assert odd[2] == "" and odd[3] is None             # a name that is not well formed names no group (13 December 2026)


def test_a_portal_persons_job_is_theirs_alone(owner_server):
    """A job Firefly starts for a signed-in person answers to that person only;  one for an address to anyone."""
    base, workdir = owner_server
    via = lambda user: {"X-Client": "firefly", "Authorization": f"Bearer {user}"}
    ask = {"query": "select l0filename from data_l0", "format": "ipac", "phase": "RUN"}
    r = requests.post(base + "/TAP/async", data=ask, headers=via("alice@example.edu"), allow_redirects=False, timeout=30)
    assert r.status_code in (200, 303), r.text
    job = r.headers["Location"].rstrip("/").split("/")[-1]
    assert (workdir / "TAP" / job / ".owner").read_text().strip() == "alice@example.edu"
    for _ in range(100):
        r = requests.get(f"{base}/TAP/async/{job}/phase", headers=via("alice@example.edu"), timeout=10)
        if r.text.strip() in ("COMPLETED", "ERROR"):
            break
        time.sleep(0.1)
    assert r.text.strip() == "COMPLETED"
    for other in (via("bob@example.edu"), via("131.215.1.1"), {"X-Client": "firefly"}, {"X-Client": "131.215.1.1"}):
        assert requests.get(f"{base}/TAP/async/{job}/results/result", headers=other, timeout=10).status_code == 404
    # The same person at the door is the same person.
    alice = {"X-Client": "131.215.1.1", "X-Owner": "alice@example.edu"}
    assert requests.get(f"{base}/TAP/async/{job}/results/result", headers=alice, timeout=10).status_code == 200
    assert requests.get(f"{base}/TAP/async/{job}/results/result", headers=via("alice@example.edu"), timeout=10).status_code == 200

    # Someone browsing anonymously, named by address, starts a job anyone with its id may read, as before.
    r = requests.post(base + "/TAP/async", data=ask, headers=via("131.215.1.1"), allow_redirects=False, timeout=30)
    job = r.headers["Location"].rstrip("/").split("/")[-1]
    assert not (workdir / "TAP" / job / ".owner").exists()


def test_only_the_front_door_is_answered_when_a_secret_is_asked(fixture_root: Path):
    # Security review of 12 December 2026, item 4:  Firefly, beside the server, could ask its port directly.
    secret = fixture_root / "proxy-secret"
    secret.write_text("s3cret-for-the-proxy-only-0123456789\n")
    proc, base, _ = _serve(fixture_root, "doored", environ={"PROXY_SECRET_FILE": str(secret)})
    try:
        good = {"X-Proxy-Secret": "s3cret-for-the-proxy-only-0123456789"}
        for headers in ({}, {"X-Proxy-Secret": "wrong"}, {"X-Proxy-Secret": ""}):
            r = requests.get(base + "/TAP/availability", headers=headers, timeout=10)
            assert r.status_code == 403 and "front door" in r.text, headers
            assert requests.head(base + "/workspace/x", headers=headers, timeout=10).status_code == 403
            r = requests.post(base + "/TAP/sync", data={"QUERY": "select 1"}, headers=headers, timeout=10)
            assert r.status_code == 403
        assert requests.get(base + "/TAP/availability", headers=good, timeout=10).status_code == 200
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_a_named_secret_that_is_missing_stops_the_server(fixture_root: Path):
    conf = fixture_root / "TAP-fork.conf"           # any configuration;  the secret is read first
    env = dict(os.environ, PROXY_SECRET_FILE=str(fixture_root / "no-such-secret"),
               PYTHONPATH=os.pathsep.join([str(TESTS_DIR.parent), str(STUBS)]))
    proc = subprocess.run([sys.executable, "-m", "TAP.forkserver", "--conf", str(conf), "--port", str(_free_port())],
                          env=env, cwd=str(fixture_root), capture_output=True, timeout=60)
    assert proc.returncode != 0


def test_the_service_host_sets_the_session_only_for_the_account_hosts_page(fixture_root: Path):
    # Security review of 12 December 2026, item 2:  the account page has a host of its own, and the
    # service's host sets the session's cookie when that page (and no other) hands it a code.
    proc, base, _ = _serve(fixture_root, "accounthost", environ={"ACCOUNT_HOST": "acct.example.edu"})
    try:
        page = {"Origin": "https://acct.example.edu"}
        assert requests.get(base + "/account/session", headers=page, timeout=10).status_code == 405
        for other in ({}, {"Origin": "https://evil.example.com"}, {"Origin": "http://acct.example.edu"}):
            r = requests.post(base + "/account/session", data={"end": "1"}, headers=other, timeout=10)
            assert r.status_code == 403 and "Set-Cookie" not in r.headers and "Access-Control-Allow-Origin" not in r.headers
        r = requests.post(base + "/account/session", data={"end": "1"}, headers=page, timeout=10)
        assert r.status_code == 200 and r.headers["Set-Cookie"].startswith("__Host-aiab_session=;")
        assert r.headers["Access-Control-Allow-Origin"] == "https://acct.example.edu"
        assert r.headers["Access-Control-Allow-Credentials"] == "true"
        # No store in this test:  a code cannot be redeemed, and nothing is set.
        r = requests.post(base + "/account/session", data={"code": "x" * 43}, headers=page, timeout=10)
        assert r.status_code == 503 and "Set-Cookie" not in r.headers
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    proc, base, _ = _serve(fixture_root, "noaccounthost")
    try:
        r = requests.post(base + "/account/session", data={"end": "1"}, headers={"Origin": "https://x"}, timeout=10)
        assert r.status_code == 404
    finally:
        proc.terminate()
        proc.wait(timeout=10)
