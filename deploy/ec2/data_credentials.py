#!/usr/bin/env python
"""
Take the data role, and leave its temporary credentials for the rest of this container.

    data_credentials.py <target file> [<seconds to keep trying, default 0>]

The role of an ECS task belongs to all its containers, and Firefly, in the
same task, fetches any address its users give it.  So the task's own role may
read no catalog;  what may is a second role (DataRole in
deploy/fargate/stack.yaml), which the task's role can take only with a secret
that ECS gives to this container alone.  This script is the one place that
takes it.  The entry point runs it before anything else needs AWS, and every
few minutes after:  a role taken from another role lasts an hour at most.

    DATA_ROLE_ARN            the role
    DATA_ROLE_EXTERNAL_ID    the secret
    AWS_CONTAINER_CREDENTIALS_RELATIVE_URI    where the task's own credentials
                             are had;  ECS sets it
    AWS_REGION               the region whose STS is asked

The target is written in the form botocore's credential_process reads
(deploy/ec2/aws-config), beside itself and moved into place, so no reader
sees half of it, and only the service's user can read it.

The entry point runs this as root, so that no process of the service's user,
which runs people's queries, ever has the secret in its environment.  It goes
down to that user before it writes, since the folder is that user's to change.

A failure leaves the file as it was, says why on standard error and exits 1.
What it says is the kind of error and AWS's code for it, never the message:  nothing
here may put the secret, a key or the credentials' address in the log.
"""

import datetime
import json
import os
import pwd
import sys
import tempfile
import time

USER = 'www-data'
SESSION_SECONDS = 3600          # the most AWS allows a role taken from another role
PAUSE = 3                       # seconds between tries at the start


def task_credentials():
    """The task's own credentials, from ECS and from nowhere else (not a file, not the environment)."""
    from botocore.credentials import ContainerProvider
    creds = ContainerProvider().load()
    if creds is None:
        raise LookupError('ECS gave no address for the task\'s credentials')
    return creds.get_frozen_credentials()


def sts_client(region):
    import boto3
    from botocore.config import Config
    own = task_credentials()
    return boto3.client('sts', region_name=region, aws_access_key_id=own.access_key,
                        aws_secret_access_key=own.secret_key, aws_session_token=own.token,
                        config=Config(connect_timeout=5, read_timeout=10, retries={'max_attempts': 2}))


def take(sts, role, external_id):
    """The role's temporary credentials, as credential_process wants them."""
    c = sts.assume_role(RoleArn=role, RoleSessionName='tap', ExternalId=external_id,
                        DurationSeconds=SESSION_SECONDS)['Credentials']
    until = c['Expiration'].astimezone(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    return {'Version': 1, 'AccessKeyId': c['AccessKeyId'], 'SecretAccessKey': c['SecretAccessKey'],
            'SessionToken': c['SessionToken'], 'Expiration': until}


def become(user):
    """Go down from root to the service's user, for good.  Anyone else stays who they are."""
    if os.geteuid() != 0:
        return
    who = pwd.getpwnam(user)
    os.initgroups(user, who.pw_gid)
    os.setgid(who.pw_gid)
    os.setuid(who.pw_uid)


def write(target, found):
    """Put the credentials in place whole, readable by their owner only."""
    # (mkstemp makes the file 0600, under a name nothing else has.)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(target)), prefix='.data-credentials')
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(found, f)
        os.replace(tmp, target)
    except BaseException:
        os.unlink(tmp)
        raise


def reason(e):
    """What may be said of a failure:  its kind, and AWS's code if AWS refused.  Not its message."""
    code = (getattr(e, 'response', None) or {}).get('Error', {}).get('Code', '')
    return type(e).__name__ + (f' ({code})' if code else '')


def main(argv, environ=os.environ, client=sts_client, sleep=time.sleep, clock=time.monotonic):
    target = argv[0]
    until = clock() + (float(argv[1]) if len(argv) > 1 else 0)
    role, external_id = environ.get('DATA_ROLE_ARN', ''), environ.get('DATA_ROLE_EXTERNAL_ID', '')
    if not role or not external_id:
        print('data role: DATA_ROLE_ARN and DATA_ROLE_EXTERNAL_ID are both needed', file=sys.stderr, flush=True)
        return 1
    said = None
    while True:
        try:
            found = take(client(environ.get('AWS_REGION') or 'us-west-2'), role, external_id)
            break
        except Exception as e:
            # A role or a secret just made takes seconds to be known everywhere in AWS.
            why = reason(e)
            last = clock() + PAUSE > until
            if why != said or last:
                print(f'data role: not taken: {why}' + ('' if last else ';  trying again'), file=sys.stderr, flush=True)
            said = why
            if last:
                return 1
            sleep(PAUSE)
    try:
        become(USER)
        write(target, found)
    except Exception as e:
        print(f'data role: taken, but its credentials could not be written: {reason(e)}', file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
