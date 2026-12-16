#!/usr/bin/env python
"""
Store the container's current AWS credentials as a DuckDB persistent secret.

    refresh_secret.py <secret directory> <region> [<credentials file>]

Resolving credentials through DuckDB's "aws" extension costs a request about
0.3 s (loading the AWS SDK and asking the instance metadata service).  This
does that work once, outside any request:  it writes the temporary keys to a
secret file that a query connection reads with only the "httpfs" extension
loaded.  Run it again before the keys expire (the entry point does so every
few minutes).

With a credentials file (the data role's, which data_credentials.py keeps)
the keys are taken from it and given to DuckDB as they are.  Without one,
DuckDB finds the container's own.

The file is written elsewhere and moved into place, so a request never sees
half of it.  It is readable only by the service's user, and holds nothing
that user could not already get from the metadata service or the
credentials file.
"""

import json
import os
import sys
import tempfile

import duckdb

NAME = 'catalog_s3'
EXTENSIONS = '/opt/duckdb_ext'


def quoted(text):
    """A string as SQL writes one."""
    return "'" + str(text).replace("'", "''") + "'"


def statement(region, found=None):
    """The statement that makes the secret:  from these credentials, or from what DuckDB finds."""
    if found is None:
        options = f'PROVIDER credential_chain, REGION {quoted(region)}'
    else:
        options = (f"KEY_ID {quoted(found['AccessKeyId'])}, SECRET {quoted(found['SecretAccessKey'])}, "
                   f"SESSION_TOKEN {quoted(found['SessionToken'])}, REGION {quoted(region)}")
    return f'CREATE OR REPLACE PERSISTENT SECRET {NAME} (TYPE s3, {options})'


def main():
    target, region = sys.argv[1], sys.argv[2]
    found = None
    if len(sys.argv) > 3:
        with open(sys.argv[3]) as f:
            found = json.load(f)
    os.makedirs(target, mode=0o700, exist_ok=True)

    # Beside the target, so the move stays on one file system.
    with tempfile.TemporaryDirectory(dir=os.path.dirname(os.path.abspath(target))) as tmp:
        con = duckdb.connect()
        con.execute(f"SET extension_directory={quoted(EXTENSIONS)}")
        con.execute(f"SET secret_directory={quoted(tmp)}")
        con.execute('LOAD httpfs')
        if found is None:
            con.execute('LOAD aws')
            con.execute(statement(region))
        else:
            try:
                con.execute(statement(region, found))
            except Exception as e:
                # DuckDB's message can quote the statement, and the keys are in it.
                sys.exit(f'refresh_secret: DuckDB would not take the credentials: {type(e).__name__}')
        con.close()

        fname = NAME + '.duckdb_secret'
        os.replace(os.path.join(tmp, fname), os.path.join(target, fname))


if __name__ == '__main__':
    main()
