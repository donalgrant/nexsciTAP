"""
Two comments of Copilot's second review that had been left unread (15 December 2026):  two people
who both pass the look at an unowned job, and a job stopped by a process number that may be another's.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

from TAP import jobworker

ROOT = Path(__file__).parent.parent


def test_the_one_who_loses_the_claim_is_told(tmp_path):
    """Both passed yours() while the job was nobody's;  the second went on to run it for the first's benefit."""
    assert jobworker.claim(tmp_path, 'first@example.edu') is True
    assert jobworker.claim(tmp_path, 'second@example.edu') is False
    assert jobworker.claim(tmp_path, 'first@example.edu') is True          # theirs already
    assert (tmp_path / jobworker.OWNER).read_text() == 'first@example.edu'


def test_someone_not_signed_in_claims_nothing_and_goes_on(tmp_path):
    assert jobworker.claim(tmp_path, '') is True
    assert jobworker.claim(tmp_path, 'panel') is True
    assert not (tmp_path / jobworker.OWNER).exists()


def test_a_claim_that_cannot_be_written_is_a_claim_lost(tmp_path):
    assert jobworker.claim(tmp_path / 'not-there', 'first@example.edu') is False


def test_an_owner_file_caught_empty_is_nobodys_to_see(tmp_path):
    """Between its making and its writing the file is empty, and '' is the name of someone not signed in."""
    (tmp_path / jobworker.OWNER).write_text('')
    assert jobworker.yours(tmp_path, '') is False
    assert jobworker.yours(tmp_path, 'first@example.edu') is False


def test_the_server_refuses_the_one_who_lost():
    text = (ROOT / 'TAP' / 'tap.py').read_text()
    assert re.search(r"if not jobworker\.claim\(.*\):\s*\n\s*self\.__printError__\('votable', 'Job not found: '", text)


def _bystander():
    return subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])


def test_a_job_whose_worker_is_not_known_is_asked_to_stop_and_nothing_is_killed(tmp_path):
    """With no worker file to read, the number in the status document was killed here, whichever host the job ran on."""
    other = _bystander()
    try:
        jobworker.stop(tmp_path, other.pid)
        time.sleep(0.3)
        assert other.poll() is None
        assert (tmp_path / jobworker.ABORT).exists()
    finally:
        other.kill()
        other.wait()


def test_a_worker_long_silent_is_not_killed_by_its_old_number(tmp_path):
    """A worker that died leaves its number behind, and the number may by now be another process's."""
    other = _bystander()
    try:
        (tmp_path / jobworker.WORKER).write_text(f'{jobworker._host()} {other.pid} {time.time() - jobworker.STALE - 5:.0f}\n')
        jobworker.stop(tmp_path, 0)
        time.sleep(0.3)
        assert other.poll() is None
        assert (tmp_path / jobworker.ABORT).exists()
    finally:
        other.kill()
        other.wait()


def test_a_worker_heard_from_lately_on_this_host_is_still_stopped_at_once(tmp_path):
    worker = _bystander()
    (tmp_path / jobworker.WORKER).write_text(f'{jobworker._host()} {worker.pid} {time.time():.0f}\n')
    jobworker.stop(tmp_path, 0)
    assert worker.wait(timeout=5) != 0
