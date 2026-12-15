"""
A request's body reaches the TAP server whole or not at all (Copilot's second review, 15 December 2026):
the server reads a body before it counts the request against any limit, so a body passed on as it came
could be trickled to hold one of its few processes.
"""
from pathlib import Path

CONF = (Path(__file__).parent.parent / 'deploy' / 'fargate' / 'nginx.conf.template').read_text()


def _directives():
    lines = (line.split('#')[0].strip() for line in CONF.splitlines())
    return [line for line in lines if line]


def test_no_route_passes_a_body_on_before_it_is_whole():
    assert not [d for d in _directives() if d.startswith('proxy_request_buffering')]


def test_an_upload_still_has_its_room():
    assert 'client_max_body_size ${TAP_BODY_MAX};' in _directives()
