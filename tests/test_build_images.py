"""
deploy/fargate/build-images.sh, run whole with stand-ins for docker, aws and git that write down what they are asked.

On 16 December 2026 the build of Firefly's image failed after the other two had been pushed as "live", the tag a
starting task runs:  for some minutes a task that was replaced would have started on new images beside the old one.
"""
import os
import pathlib
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO / 'deploy' / 'fargate' / 'build-images.sh'

DOCKER = '''#!/bin/bash
echo "docker $*" >> "$CALLS"
if [ "$1" = login ]; then cat >/dev/null; fi
if [ -n "${FAIL:-}" ] && [[ "$*" == $FAIL ]]; then echo "the reason it failed"; exit 1; fi
exit 0
'''
OTHER = '''#!/bin/bash
echo "$(basename "$0") $*" >> "$CALLS"
case "$*" in *rev-parse*) echo abc1234;; esac
exit 0
'''


@pytest.fixture
def run(tmp_path):
    bin_ = tmp_path / 'bin'
    bin_.mkdir()
    for name, text in (('docker', DOCKER), ('aws', OTHER), ('git', OTHER)):
        (bin_ / name).write_text(text)
        (bin_ / name).chmod(0o755)

    def go(fail=''):
        calls = tmp_path / 'calls'
        calls.write_text('')
        env = {**os.environ, 'PATH': f'{bin_}:{os.environ["PATH"]}', 'CALLS': str(calls), 'FAIL': fail,
               'REGISTRY': 'reg', 'IMAGE_PREFIX': 'aiab', 'SPATIAL_REPO': 'x', 'SPATIAL_REF': 'y',
               'FIREFLY_SOURCE': 'ipac/firefly:9.9', 'ECS_CLUSTER': 'c', 'ECS_SERVICE': 's'}
        done = subprocess.run(['bash', str(SCRIPT)], cwd=tmp_path, env=env, capture_output=True, text=True)
        return done, calls.read_text().splitlines()
    return go


SWITCH = ('reg/aiab-tap:live', 'reg/aiab-proxy:live', 'reg/aiab-firefly:9.9-aiab')        # the tags a starting task reads


def pushes(calls):
    return [c.split()[-1] for c in calls if c.startswith('docker push')]


def test_the_tags_a_task_reads_are_moved_last_and_all_together(run):
    done, calls = run()
    assert done.returncode == 0, done.stderr
    sent = pushes(calls)
    assert sorted(sent[-3:]) == sorted(SWITCH)
    assert set(sent[:-3]) == {'reg/aiab-tap:abc1234', 'reg/aiab-proxy:abc1234', 'reg/aiab-firefly:9.9-aiab-abc1234'}
    first_push = next(i for i, c in enumerate(calls) if c.startswith('docker push'))
    assert not [c for c in calls[first_push:] if c.startswith('docker build')], 'every image is built before any is sent'
    assert 'force-new-deployment' in ' '.join(calls)


@pytest.mark.parametrize('fail', ['build*Dockerfile.tap*', 'build*Dockerfile.proxy*', 'build*Dockerfile.firefly*',
                                  'push*aiab-tap:abc1234', 'push*aiab-firefly:9.9-aiab-abc1234'])
def test_a_failure_leaves_what_the_service_runs_alone(run, fail):
    done, calls = run(fail)
    assert done.returncode != 0
    assert not set(pushes(calls)) & set(SWITCH)
    assert 'force-new-deployment' not in ' '.join(calls)


def test_a_failed_build_says_why(run):
    done, _ = run('build*Dockerfile.firefly*')
    assert 'the reason it failed' in done.stdout + done.stderr


def test_the_package_update_is_tried_again():
    for path in ('fargate/Dockerfile.firefly', 'ec2/Dockerfile.tap'):
        text = (REPO / 'deploy' / path).read_text()
        assert 'for try in 1 2 3' in text and '[ "$try" = 3 ] && exit 1' in text, path      # (a third failure still fails the build)
