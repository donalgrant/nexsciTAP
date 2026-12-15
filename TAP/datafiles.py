# This code is released with a BSD 3-clause license. License information is at
#   https://github.com/Caltech-IPAC/nexsciTAP/blob/master/LICENSE

"""
Files that belong to a served table:  the FITS images of an image collection.

They are in a bucket, under DATA_FILES (s3://bucket/images/), in a folder
named for the table.  This service never sends their bytes.  Asked for
/data/<table>/<path>, it checks that the table is served and the file is
there, lets the caller apply its limits and count the file against the
client's volume, and answers with a redirect to an address in the bucket
that is signed and good for a minute.  So the limits and the record cover
every file handed out, and no file passes through this server.

A request that names a byte range is signed for that range and no other,
and is counted as that many bytes.
"""

import os
import re
import time

EXPIRES = 15                        # seconds a signed address is good for:  long enough to follow a redirect, and
                                    # short, because the bucket sends the file to whoever holds the address, as often
                                    # as asked, and only the first sending is counted
SERVED_FOR = 60                     # seconds an answer to "is this table served?" is kept
_PATH = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.\-]*(/[A-Za-z0-9_][A-Za-z0-9_.+\-]*)+')
_TABLE = re.compile(r'[a-z_][a-z0-9_]{0,62}')
_RANGE = re.compile(r'bytes=(\d*)-(\d*)$')

_client = None


def configured():
    """(bucket, prefix) of the files, or None when this service has none."""
    where = os.environ.get('DATA_FILES', '').strip()
    m = re.fullmatch(r's3://([^/]+)/(.+?)/?', where)
    return (m.group(1), m.group(2) + '/') if m else None


def client():
    """The S3 client, made once (in the parent, before requests fork)."""
    global _client
    if _client is None:
        import boto3
        from botocore.config import Config
        _client = boto3.client('s3', config=Config(signature_version='s3v4', connect_timeout=5, read_timeout=10,
                                                   retries={'max_attempts': 2}))
    return _client


def key_of(rel):
    """(table, key under the files' prefix) for the path after /data/, or ValueError."""
    # (The length first, so the pattern never runs on a long string.)
    if len(rel) > 900 or '..' in rel or not _PATH.fullmatch(rel):
        raise ValueError('not a path of a file')
    table = rel.split('/', 1)[0]
    if not _TABLE.fullmatch(table):
        raise ValueError('not a table name')
    return table, rel


def is_served(table, workdir, s3=None, catalogs=None):
    """Is there a served table of this name?  Its folder under the catalogs has files.  Remembered for a minute."""
    catalogs = catalogs or os.environ.get('CATALOG_PREFIX', '')
    m = re.fullmatch(r's3://([^/]+)/(.*?)/?', catalogs)
    if not m:
        return False
    note = os.path.join(workdir, 'TAP', '.served', table)
    try:
        if time.time() - os.path.getmtime(note) < SERVED_FOR:
            with open(note) as f:
                return f.read() == '1'
    except OSError:
        pass
    prefix = (m.group(2) + '/' if m.group(2) else '') + table + '/'
    found = bool((s3 or client()).list_objects_v2(Bucket=m.group(1), Prefix=prefix, MaxKeys=1).get('Contents'))
    if not found:
        return False                                    # not remembered:  anyone can ask after any name
    try:
        os.makedirs(os.path.dirname(note), exist_ok=True)
        with open(note + f'.{os.getpid()}', 'w') as f:
            f.write('1')
        os.replace(note + f'.{os.getpid()}', note)
    except OSError:
        pass
    return found


def size_of(key, s3=None):
    """Bytes of the file, or None if it is not there."""
    bucket, prefix = configured()
    try:
        return int((s3 or client()).head_object(Bucket=bucket, Key=prefix + key)['ContentLength'])
    except Exception as e:
        code = getattr(e, 'response', {}).get('Error', {}).get('Code', '')
        if code in ('404', 'NoSuchKey', 'NotFound', '403'):
            return None
        raise


def asked(range_header, size):
    """(the Range to sign or None, bytes that will be sent) for a request's Range header."""
    m = _RANGE.fullmatch((range_header or '').strip())
    if not m or (not m.group(1) and not m.group(2)):
        return None, size
    if not m.group(1):                                  # the last n bytes
        n = min(int(m.group(2)), size)
        return f'bytes=-{n}', n
    a = int(m.group(1))
    b = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
    if a > b:
        return None, size                               # not a range of this file:  S3 will say so
    return f'bytes={a}-{b}', b - a + 1


def impossible(range_header, size):
    """Is this a range of bytes that the file has none of (416)?  A header that is no single range is not one:  the whole file answers it."""
    m = _RANGE.fullmatch((range_header or '').strip())
    if not m or (not m.group(1) and not m.group(2)):
        return False
    if not m.group(1):
        return int(m.group(2)) == 0 or size == 0
    a = int(m.group(1))
    return a >= size or (bool(m.group(2)) and a > int(m.group(2)))


def opened(key, byte_range=None, s3=None):
    """The file itself, from the bucket:  get_object's answer (Body, ContentLength, ContentRange when a range)."""
    bucket, prefix = configured()
    params = {'Bucket': bucket, 'Key': prefix + key}
    if byte_range:
        params['Range'] = byte_range
    return (s3 or client()).get_object(**params)


def signed(key, method='GET', byte_range=None, s3=None):
    """An address in the bucket for this file, good for EXPIRES seconds, for this method and range only."""
    bucket, prefix = configured()
    params = {'Bucket': bucket, 'Key': prefix + key}
    if byte_range and method == 'GET':
        params['Range'] = byte_range
    return (s3 or client()).generate_presigned_url('head_object' if method == 'HEAD' else 'get_object',
                                                   Params=params, ExpiresIn=EXPIRES, HttpMethod=method)
