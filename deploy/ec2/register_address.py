#!/usr/bin/env python
"""
Tell the address check at CloudFront this task's public address, and keep telling it.

The portal beside this service fetches the files of image collections
itself.  Its requests leave the task and come back to the service's public
name from the task's own address, which the address check would refuse.
So each task writes its address to a small key-value store that the check
reads, with the time;  the check lets such an address in for /data/ only,
counted as the portal's, and only while the time written is less than
fifteen minutes old (deploy/fargate/stack.yaml, AccessFunction).

    register_address.py KVS_ARN [SECONDS BETWEEN WRITES, default 300]

A failure is said on standard error and tried again;  it never stops the service.
"""
import re
import sys
import time
import urllib.request

STALE = 3600                    # an address not written for this long is removed, for tidiness


def my_address():
    with urllib.request.urlopen('https://checkip.amazonaws.com', timeout=10) as r:
        ip = r.read().decode().strip()
    parts = ip.split('.')
    if len(parts) != 4 or not all(p.isdigit() and int(p) < 256 for p in parts):
        raise RuntimeError(f'not an IPv4 address: {ip[:40]!r}')
    return ip


def key_of(ip):
    return ip.replace('.', '-')


def write(kvs, arn, ip, now=None):
    """Write this address with the time, and remove addresses long unwritten.  Returns what it removed."""
    now = int(now or time.time())
    for _ in range(5):
        etag = kvs.describe_key_value_store(KvsARN=arn)['ETag']
        # (The store also holds access tokens, under "t-";  only addresses are this script's.)
        stale = [i['Key'] for i in kvs.list_keys(KvsARN=arn).get('Items', [])
                 if re.fullmatch(r'\d+(-\d+){3}', i['Key']) and i['Key'] != key_of(ip) and not (i['Value'].isdigit() and now - int(i['Value']) < STALE)]
        try:
            kvs.update_keys(KvsARN=arn, IfMatch=etag, Puts=[{'Key': key_of(ip), 'Value': str(now)}],
                            Deletes=[{'Key': k} for k in stale])
            return stale
        except Exception as e:                      # another task wrote first:  read again
            if 'ConflictException' not in type(e).__name__ and 'Conflict' not in str(e):
                raise
            time.sleep(1)
    raise RuntimeError('the store kept changing under five tries')


def main():
    import boto3
    arn, every = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 300
    kvs = boto3.client('cloudfront-keyvaluestore', region_name='us-east-1')
    said = None
    while True:
        try:
            ip = my_address()
            gone = write(kvs, arn, ip)
            if ip != said or gone:
                print(f'address check told of {ip}' + (f';  removed {", ".join(gone)}' if gone else ''), flush=True)
            said = ip
        except Exception as e:
            print(f'WARNING: address not registered: {e!r}', file=sys.stderr, flush=True)
            said = None
        time.sleep(every if said else 30)


if __name__ == '__main__':
    main()
