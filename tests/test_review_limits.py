"""
The limits, as GitHub Copilot's second round of reviews found them wanting on 14 December 2026
(donalgrant/nexsciTAP#5 and #13 to #15).  Each test failed on the code before its fix.
"""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_forkserver import _serve, _stalled_download, _stalled_request  # noqa: E402
from conftest import TESTS_DIR  # noqa: E402

sys.path.insert(0, str(TESTS_DIR.parent))
from TAP import jobworker, volume  # noqa: E402


# ---- the volume count ---------------------------------------------------------

def test_a_count_that_cannot_be_read_is_not_a_count_of_nothing(tmp_path):
    """A client over its volume was let through whenever its count could not be read:  the count read as zero."""
    w = str(tmp_path)
    assert volume.used(w, 'nobody-yet') == (0, 0)                       # no folder:  nothing sent, truly
    volume.add(w, 'ann', 50_000, now=1_800_000_000)
    folder = Path(volume._folder(w, 'ann'))
    hour = next(folder.iterdir())
    hour.unlink()
    hour.mkdir()                                                        # an hour that cannot be read as a file
    with pytest.raises(OSError):
        volume.used(w, 'ann', now=1_800_000_000)
    (tmp_path / volume.FOLDER / 'ben').write_text('not a folder')
    with pytest.raises(OSError):
        volume.used(w, 'ben')


def test_two_accounts_do_not_share_one_count(tmp_path):
    """a+b@x and a_b@x were one folder, so one account could use up the other's day."""
    w = str(tmp_path)
    volume.add(w, 'a+b@example.edu', 50_000)
    assert volume.used(w, 'a_b@example.edu')[0] == 0 and volume.used(w, 'a+b@example.edu')[0] == 50_000
    for name in ('../../etc', '..', 'a/b', 'a\\b', ''):
        assert os.path.dirname(volume._folder(w, name)) == os.path.join(w, volume.FOLDER)


def test_the_server_refuses_when_it_cannot_read_a_count(fixture_root: Path):
    proc, base, workdir = _serve(fixture_root, 'blindcount', 'CLIENT_HEADER=X-Client\nVOLUME_LIMIT=10000')
    try:
        (workdir / 'TAP' / 'f.txt').write_text('x' * 5000)
        assert requests.get(base + '/workspace/TAP/f.txt', headers={'X-Client': 'ann'}).status_code == 200
        counts = workdir / 'TAP' / '.volume' / 'ann'
        hour = next(counts.iterdir())
        hour.unlink()
        hour.mkdir()
        r = requests.get(base + '/workspace/TAP/f.txt', headers={'X-Client': 'ann'})
        assert r.status_code == 503 and 'Retry-After' in r.headers and 'could not' in r.text
        # Nobody else is refused for it.
        assert requests.get(base + '/workspace/TAP/f.txt', headers={'X-Client': 'ben'}).status_code == 200
    finally:
        proc.terminate()
        proc.wait(timeout=10)


# ---- the job register ---------------------------------------------------------

def test_a_workers_sign_of_life_is_never_seen_half_written(tmp_path):
    """Rewritten in place every three seconds, it read as "no worker" to a job counting at that instant, which then removed its place."""
    job = tmp_path / 'tap_x'
    job.mkdir()
    path = str(job / jobworker.WORKER)
    jobworker._beat(path)
    stop, missing = threading.Event(), []

    def beat():
        while not stop.is_set():
            jobworker._beat(path)
    t = threading.Thread(target=beat)
    t.start()
    try:
        for _ in range(20000):
            if jobworker.owner(str(job)) is None:
                missing.append(1)
    finally:
        stop.set()
        t.join()
    assert not missing, f'{len(missing)} of 20000 looks found no worker'
    assert [p.name for p in job.iterdir()] == [jobworker.WORKER]         # and nothing is left beside it


def test_a_register_that_cannot_be_used_admits_no_job(tmp_path):
    """A limit that could not be checked stopped nothing:  every job went in uncounted."""
    tap = tmp_path / 'TAP'
    tap.mkdir()
    (tap / jobworker.RUNNING).write_text('a file where the register should be')
    said = jobworker.admit(str(tap), 'tap_1', 'ann', total=2, per_client=1)
    assert said and 'again' in said
    # With no limit set there is nothing to check, and nothing is refused.
    assert jobworker.admit(str(tap), 'tap_2', 'ann') is None


def test_a_place_that_cannot_be_read_is_still_a_place(tmp_path, monkeypatch):
    tap = tmp_path / 'TAP'
    register = tap / jobworker.RUNNING
    register.mkdir(parents=True)
    for name in ('tap_a', 'tap_b'):
        (tap / name).mkdir()
        jobworker._beat(str(tap / name / jobworker.WORKER))
        (register / name).mkdir()                                       # a place that is there and cannot be read as one
    monkeypatch.setattr(jobworker, '_registered', None)
    said = jobworker.admit(str(tap), 'tap_c', 'ann', total=2, per_client=0)
    assert said and 'most it runs at once' in said


# ---- the server ---------------------------------------------------------------

def _job(base, headers=None):
    r = requests.post(base + '/TAP/async', data={'query': 'select l0filename from data_l0', 'format': 'ipac'},
                      headers=headers or {}, allow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    return r.headers['Location']


def _wait(job, headers=None):
    for _ in range(150):
        phase = requests.get(job + '/phase', headers=headers or {}).text.strip()
        if phase in ('COMPLETED', 'ERROR', 'ABORTED'):
            return phase
        time.sleep(0.1)
    return phase


def test_a_job_is_run_once(fixture_root: Path):
    """A second PHASE=RUN started a second worker under the first one's place in the count."""
    proc, base, workdir = _serve(fixture_root, 'runonce')
    try:
        job = _job(base)
        first = requests.post(job + '/phase', data={'PHASE': 'RUN'}, allow_redirects=False)
        assert first.status_code == 303
        assert _wait(job) == 'COMPLETED'
        result = workdir / 'TAP' / job.rsplit('/', 1)[1] / 'result.tbl'
        files = [p for p in (workdir / 'TAP' / job.rsplit('/', 1)[1]).iterdir() if p.name.startswith('result')]
        assert files, 'no result file'
        before = {p.name: p.stat().st_mtime_ns for p in files}
        time.sleep(1.1)
        again = requests.post(job + '/phase', data={'PHASE': 'RUN'}, allow_redirects=False)
        assert again.status_code == 303 and again.headers['Location'].rstrip('/') == job.rstrip('/')
        time.sleep(1.5)
        assert requests.get(job + '/phase').text.strip() == 'COMPLETED'
        assert {p.name: p.stat().st_mtime_ns for p in files} == before, 'the job ran a second time'
        del result
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_files_being_fetched_have_a_total_too(fixture_root: Path):
    """Each client had its own count of downloads and nothing bounded them all, so they could take every process the server has."""
    proc, base, workdir = _serve(fixture_root, 'dltotal', 'CLIENT_HEADER=X-Client\nCLIENT_LIMIT=2\nTOTAL_LIMIT=4\nTOTAL_EXEMPT=health')
    try:
        with open(workdir / 'TAP' / 'huge.txt', 'wb') as f:
            f.write(b'x' * (64 << 20))
        (workdir / 'TAP' / 'small.txt').write_text('hello')
        held = [_stalled_download(base, who, '/workspace/TAP/huge.txt') for who in ('ann', 'ben')]     # half of TOTAL_LIMIT
        try:
            time.sleep(1)
            r = requests.get(base + '/workspace/TAP/small.txt', headers={'X-Client': 'cat'})
            assert r.status_code == 429 and 'files' in r.text and 'Retry-After' in r.headers, r.text[:200]
            # Queries are another count, and the health check is always answered.
            ask = {'query': 'select l0filename from data_l0', 'format': 'ipac'}
            assert requests.post(base + '/TAP/sync', data=ask, headers={'X-Client': 'cat'}).status_code == 200
            assert requests.get(base + '/TAP/availability', headers={'X-Client': 'health'}).status_code == 200
        finally:
            for s in held:
                s.close()
        time.sleep(1)
        assert requests.get(base + '/workspace/TAP/small.txt', headers={'X-Client': 'cat'}).status_code == 200
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_files_have_a_total_when_a_client_has_no_limit_of_its_own(fixture_root: Path):
    """With no limit for a client, a download was let in without a look at any count, the total among them."""
    proc, base, workdir = _serve(fixture_root, 'dlnoclient', 'CLIENT_HEADER=X-Client\nCLIENT_LIMIT=0\nTOTAL_LIMIT=4\nTOTAL_EXEMPT=health')
    try:
        with open(workdir / 'TAP' / 'huge.txt', 'wb') as f:
            f.write(b'x' * (64 << 20))
        (workdir / 'TAP' / 'small.txt').write_text('hello')
        held = [_stalled_download(base, 'ann', '/workspace/TAP/huge.txt') for _ in range(2)]        # one client, half of TOTAL_LIMIT
        try:
            time.sleep(1)
            for who in ('ann', 'ben'):
                r = requests.get(base + '/workspace/TAP/small.txt', headers={'X-Client': who})
                assert r.status_code == 429 and 'the most it sends at once' in r.text, (who, r.text[:200])
            assert requests.get(base + '/TAP/availability', headers={'X-Client': 'health'}).status_code == 200
        finally:
            for s in held:
                s.close()
        time.sleep(1)
        assert requests.get(base + '/workspace/TAP/small.txt', headers={'X-Client': 'ben'}).status_code == 200
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def _stalled_download_for(base, client, user, path):
    """A file asked for through a portal for one of its users, and never read."""
    import socket
    host, port = base.replace('http://', '').split(':')
    s = socket.create_connection((host, int(port)))
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.sendall(f'GET {path} HTTP/1.1\r\nHost: {host}\r\nX-Client: {client}\r\nAuthorization: Bearer {user}\r\n\r\n'.encode())
    return s


def test_a_portal_user_has_a_share_of_the_files_being_fetched(fixture_root: Path):
    """Downloads were counted for the portal alone, so one of its users could hold every place it has."""
    proc, base, workdir = _serve(fixture_root, 'dlusershare',
                                 'CLIENT_HEADER=X-Client\nSHARED_CLIENTS=firefly\nSHARED_CLIENT_LIMIT=4\nSHARED_USER_LIMIT=2')
    try:
        with open(workdir / 'TAP' / 'huge.txt', 'wb') as f:
            f.write(b'x' * (64 << 20))
        (workdir / 'TAP' / 'small.txt').write_text('hello')
        held = [_stalled_download_for(base, 'firefly', 'ann@example.edu', '/workspace/TAP/huge.txt') for _ in range(2)]
        try:
            time.sleep(1)
            get = lambda who: requests.get(base + '/workspace/TAP/small.txt',
                                           headers={'X-Client': 'firefly', 'Authorization': f'Bearer {who}'})
            r = get('ann@example.edu')
            assert r.status_code == 429 and 'ann@example.edu' in r.text and 'files' in r.text, r.text[:200]
            assert get('ben@example.edu').status_code == 200            # the portal has places left, and they are ben's to use
        finally:
            for s in held:
                s.close()
        time.sleep(1)
        assert get('ann@example.edu').status_code == 200
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_a_portal_users_share_holds_when_the_portal_has_no_limit_of_its_own(fixture_root: Path):
    """With no limit for the portal and none in all, the check returned before it looked at the user's own."""
    proc, base, _ = _serve(fixture_root, 'usershare', 'CLIENT_HEADER=X-Client\nSHARED_CLIENTS=firefly\nSHARED_USER_LIMIT=1')
    try:
        held = [_stalled_request(base, 'firefly', 'ann@example.edu')]
        try:
            time.sleep(1)
            ask = {'query': 'select l0filename from data_l0', 'format': 'ipac'}
            r = requests.post(base + '/TAP/sync', data=ask, headers={'X-Client': 'firefly', 'Authorization': 'Bearer ann@example.edu'})
            assert r.status_code == 429 and 'ann@example.edu' in r.text, r.text[:200]
            assert requests.post(base + '/TAP/sync', data=ask, headers={'X-Client': 'firefly', 'Authorization': 'Bearer ben@example.edu'}).status_code == 200
        finally:
            for s in held:
                s.close()
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_a_form_is_a_form_whatever_its_type_goes_on_to_say(fixture_root: Path):
    """`application/x-www-form-urlencoded; note=multipart/form-data` passed for an upload and escaped the size a form may have."""
    proc, base, _ = _serve(fixture_root, 'formtype')
    try:
        big = 'query=select+1&' + 'a=1&' * 600000
        r = requests.post(base + '/TAP/sync', data=big, headers={'Content-Type': 'application/x-www-form-urlencoded; note=multipart/form-data'})
        assert r.status_code == 413
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_a_signature_is_kept_out_of_the_log_however_its_name_is_written():
    from TAP import forkserver
    lines = []

    class H(forkserver.Handler):
        def __init__(self):
            pass

        def address_string(self):
            return '127.0.0.1'

        def log_date_time_string(self):
            return 'now'
    import io
    err, sys.stderr = sys.stderr, io.StringIO()
    try:
        for name in ('SIG', 'sig', '%53IG', '%73%69%67', 'S%49G'):
            H().log_message('"%s" %s', f'GET /preview/image?ID=x&{name}=1797000000.abcdef0123 HTTP/1.1', '200')
        lines = sys.stderr.getvalue().splitlines()
    finally:
        sys.stderr = err
    assert len(lines) == 5 and not [line for line in lines if 'abcdef0123' in line], lines
