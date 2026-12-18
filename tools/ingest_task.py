#!/usr/bin/env python
# Copyright (c) 2020, Caltech IPAC.
# This code is released with a BSD 3-clause license. License information is at
#   https://github.com/Caltech-IPAC/nexsciTAP/blob/master/LICENSE

"""
One ingest, start to finish, for the control panel (deploy/panel).

Run as a one-off task in the service's own image.  It fetches a table from
S3, converts it with make_parquet_catalog.py (or, for a catalog already
served, rewrites its metadata with describe_parquet_catalog.py), checks the
result, and leaves it, with a report, for the panel to put in a staging
folder.  It never writes to the folder the service reads, nor to staging;
publishing is a separate step, taken by a person who has read the report.

One run is one job, and a job has the use of its own files only.  The job's
name is the task's own identity as AWS gives it, "<the role's id>:<the task's
id>", and the task's role lets it write only under jobs/<job>/ of the panel's
bucket and read only objects the panel has tagged with that name.  The panel
says what those are in a manifest, jobs/<job>/job.json, which it writes once
they are tagged:  the task waits for it, and fetches the objects it lists by
their keys.  It lists no bucket.

    {"job": "<job>", "mode": "convert", "name": "<table>", "source": "<key or folder, for the report>",
     "folder": true if the source is a folder of files,
     "inputs": [{"role": "table" | "schema" | "mapping" | "image" | "urls",
                 "bucket": ..., "key": ..., "size": ..., "name": "<its name below its folder>"}, ...],
     "images": {"folder": "images/<table>/<time>/", "base": "<address the copied files will be handed out under>"}}

What the inputs are, by MODE:

    convert     "table":  one file, or the files of a folder (all CSV, all Parquet, or a HATS catalog);
                "schema" (optional):  the CSV of column types and metadata
    describe    "table":  the Parquet files of a served catalog;  "schema" (required unless RENAME or
                ROW_GROUP is given)
    check       "table":  the Parquet files of a served catalog
    images      "image":  the FITS files of a folder, which are copied, or "urls":  a text file of http(s)
                addresses, one a line, of FITS files that stay where they are;  "mapping" (optional):  a
                JSON file of header keywords, constants and bands

The rest is given in the environment:

    MODE            convert | describe | check | images
    NAME            table name, for the report
    JOB_BUCKET      the panel's bucket, where jobs/<job>/ is
    JOB_ID          the job's name, if it is not to be asked of AWS (tests)
    MANIFEST_WAIT   seconds to wait for the manifest (default 600)
    COLLECTION      images: the collection's name (default NAME)
    CALIB_LEVEL     images: ObsCore calibration level, 0 to 4 (default 2)
    SKIP_BAD        images: 1 to leave out files that fail a check, where the default is to stop
    RENAME          describe: columns to rename, as old=new,old=new
    ROW_GROUP       describe: rows in a row group, a number or "auto"
    DESCRIPTION     what the table is (optional)
    RA, DEC         names of the position columns in the input (default ra, dec)
    TASK_MEMORY_MB  the task's memory; the conversion keeps to half of it
    WORK            a local directory with room for input and output (default /tmp/ingest)

What it leaves is under jobs/<job>/out/:  the table's Parquet files and
"_report.json".  The report is written whether the ingest worked or not, so
the panel always has something to show; "ok" says which.  The exit status
is 0 only if it worked.  The panel moves the result to staging once the
task has ended, and removes jobs/<job>/.

MODE=images describes a collection of FITS images as a table with a row for
each image (make_image_table.py), reading only the headers, and then
converts and checks that table as any other.  Files given as a folder are
copied, unchanged, to jobs/<job>/images/, from where the panel moves them to
the folder the manifest names, images/NAME/<the time of this ingest>/, a new
folder each time, so that a table already served never loses its files.
The table and the report name that final folder.

MODE=check converts nothing and stores no table.  It fetches a catalog as
it is served and runs the same checks on it, leaving only the report, so
the checks can be run again on a table at any time, and on a table that
was put in the bucket by hand.
"""

import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback

REPORT = '_report.json'
HERE = os.path.dirname(os.path.abspath(__file__))

# The input is somebody else's catalog:  its text goes into the report cut to size, and the report
# itself has a size, since the panel answers its page with every staged report at once.
REPORT_MOST = 1_000_000             # bytes of a report
COLUMNS_MOST = 2000                 # columns listed in one
TEXT_MOST = 4000                    # characters of any one text in it, where nothing smaller is set
NAME_MOST, UNIT_MOST, DESCRIPTION_MOST, NOTE_MOST, ERROR_MOST = 128, 64, 2000, 500, 1000
NOTES_MOST = 200

# The only names a table's files may have:  a name goes into paths and into SQL.
FILE_NAME = re.compile(r'[A-Za-z0-9._=-]+\.parquet')

JOB_FILE = 'job.json'               # the manifest, under jobs/<job>/
MANIFEST_WAIT = 600                 # seconds:  the panel writes it within seconds of starting the task
INPUTS_MOST = 5000                  # objects one job reads (the panel refuses more)
ROLES = ('table', 'schema', 'mapping', 'image', 'urls')


def env(name, default=''):
    return os.environ.get(name, default).strip()


def short(text, most):
    """`text` as a string of at most `most` characters."""
    text = '' if text is None else str(text)
    return text if len(text) <= most else text[:max(0, most - 4)] + ' ...'


def lit(text):
    """A string as SQL writes one."""
    return "'" + str(text).replace("'", "''") + "'"


def ident(name):
    """A column's name as SQL writes one, whatever is in it."""
    return '"' + str(name).replace('"', '""') + '"'


def stays_inside(name):
    """Is `name`, a file's name below a folder with "/" between its parts, sure to stay in that folder?"""
    return bool(name) and '\\' not in name and '\x00' not in name and all(part not in ('', '.', '..') for part in name.split('/'))


def job_id():
    """This job's name:  who AWS says the task is, "<the role's id>:<the task's id>".  Its role is written with the same words."""
    if env('JOB_ID'):
        return env('JOB_ID')
    import boto3
    return boto3.client('sts').get_caller_identity()['UserId']


def checked_manifest(m, job):
    """
    The manifest as it may be used, or an error.  It is the panel's, and is checked all the same:
    every input has a name that stays below its folder and is the end of its key, and the files of
    a table, or of a collection of images, are in one folder.
    """
    if not isinstance(m, dict):
        raise RuntimeError('The list of what this conversion may read is not a list of anything.')
    if m.get('error'):
        raise RuntimeError(short(m['error'], ERROR_MOST))       # the panel could not make the inputs ready, and says why
    if m.get('job') != job:
        raise RuntimeError('The list of what this conversion may read was written for another conversion.')
    inputs = m.get('inputs')
    if not isinstance(inputs, list) or len(inputs) > INPUTS_MOST:
        raise RuntimeError(f'The list of what this conversion may read is missing, or names more than {INPUTS_MOST:,} files.')
    for i in inputs:
        fine = (isinstance(i, dict) and i.get('role') in ROLES and all(isinstance(i.get(k), str) and i[k] for k in ('bucket', 'key', 'name'))
                and isinstance(i.get('size'), int) and not isinstance(i.get('size'), bool) and i['size'] >= 0)
        if not fine:
            raise RuntimeError(f'An entry of the list of what this conversion may read cannot be used:  {short(repr(i), 200)}')
        if not stays_inside(i['name']) or not stays_inside(i['key']) or not (i['key'] == i['name'] or i['key'].endswith('/' + i['name'])):
            raise RuntimeError('A file is listed under a name that would put it outside its own folder, '
                               f"and nothing was fetched:  {short(repr(i['name']), 200)} for {short(repr(i['key']), 200)}")
    for role in ('table', 'image'):
        if len({(i['bucket'], i['key'][:len(i['key']) - len(i['name'])]) for i in inputs if i['role'] == role}) > 1:
            raise RuntimeError('The files listed for this conversion are not all in one folder, and nothing was fetched.')
    for role in ('schema', 'mapping', 'urls'):
        if sum(i['role'] == role for i in inputs) > 1:
            raise RuntimeError(f'More than one {role} file is listed for this conversion.')
    about = m.get('images')
    if about is not None and not (isinstance(about, dict) and all(isinstance(about.get(k), str) and 0 < len(about[k]) <= 2000
                                                                    for k in ('folder', 'base'))):
        raise RuntimeError('The place the copied image files will be served from is not given as it should be.')
    return m


def read_manifest(s3, bucket, home, job):
    """Wait for the panel to say what this job may read (it writes the manifest last, once all of it can be read), and return it."""
    wait = float(env('MANIFEST_WAIT') or MANIFEST_WAIT)
    until, last = time.time() + wait, None
    while True:
        try:
            body = s3.get_object(Bucket=bucket, Key=home + JOB_FILE)['Body'].read(20_000_000)
            break
        except Exception as e:                  # not there yet
            last = e
        if time.time() >= until:
            raise RuntimeError(f'The panel did not say what this conversion may read within {wait:,.0f} seconds, '
                               f'so nothing was read.  Start it again.  ({short(last, 200)})')
        time.sleep(min(3.0, max(0.05, wait / 20)))
    try:
        m = json.loads(body)
    except ValueError:
        raise RuntimeError('The list of what this conversion may read cannot be read.')
    return checked_manifest(m, job)


def fetch(s3, item, path):
    """One listed input, to a local file."""
    print(f"fetching s3://{item['bucket']}/{item['key']} ({item['size']:,} bytes)", flush=True)
    s3.download_file(item['bucket'], item['key'], path)


def under(path, folder):
    """Is `path`, once every ".." and link in it is followed, inside `folder`?"""
    return os.path.realpath(path).startswith(os.path.realpath(folder) + os.sep)


def parquet_files(outdir):
    """The Parquet files of a table's folder, by name;  a name the checks could not handle safely stops them."""
    files = sorted(f for f in os.listdir(outdir) if f.endswith('.parquet'))
    odd = [f for f in files if not FILE_NAME.fullmatch(f)]
    if odd:
        raise RuntimeError(f'A file of the table has a name with characters other than letters, digits, ".", "_", "=" and "-", '
                           f'and the table is not checked:  {short(repr(odd[0]), 200)}')
    return files


def files_sql(outdir, files):
    """The table as SQL reads it:  its files by name, not by a pattern."""
    return 'read_parquet([' + ', '.join(lit(os.path.join(outdir, f)) for f in files) + '])'


def engine_for(outdir):
    """
    A DuckDB connection that can open the files of `outdir`, a place to spill to, and nothing else:
    no other file, and no address.  The table's names and metadata are its author's, and the
    task holds credentials of its own.
    """
    import duckdb

    work = os.environ.get('WORK_DIR') or ''
    spill = os.path.realpath(tempfile.mkdtemp(prefix='check-spill-', dir=work if os.path.isdir(work) else None))
    con = duckdb.connect()
    con.execute(f'SET temp_directory = {lit(spill)}')
    con.execute(f'SET allowed_directories = [{lit(os.path.realpath(outdir))}, {lit(spill)}]')
    con.execute('SET enable_external_access = false')
    return con


def converter_counts(output, outdir):
    """
    (rows kept, rows dropped for want of a position) as make_parquet_catalog.py itself says at its
    end, or None if it does not.  Only its own line, whole, and about this run's output folder:
    its output also carries text of the input (a catalog's name, its headings), which is not believed.
    """
    line = re.compile(r'^([\d,]*\d) rows in \d+ file\(s\) under ' + re.escape(outdir)
                      + r'(?:  \(([\d,]*\d) rows without a position dropped\))?$', re.M)
    said = {(int(m.group(1).replace(',', '')), int((m.group(2) or '0').replace(',', ''))) for m in line.finditer(output)}
    if len(said) > 1:
        raise RuntimeError("The conversion's output says more than once how many rows it wrote, and not the same each time.")
    return said.pop() if said else None


def tidy(value, most=TEXT_MOST):
    """
    A report, or a part of one, as it may be written:  numbers that are not numbers (NaN, infinity)
    become null, which is all JSON has for them, every text has a length, and a note and the error their own.
    """
    if isinstance(value, dict):
        out = {short(k, NAME_MOST): tidy(v) for k, v in value.items()}
        if isinstance(out.get('notes'), list):
            notes = [short(n, NOTE_MOST) for n in out['notes']]
            out['notes'] = notes[:NOTES_MOST] + ([f'{len(notes) - NOTES_MOST:,} more notes are left out.'] if len(notes) > NOTES_MOST else [])
        if isinstance(out.get('error'), str):
            out['error'] = short(out['error'], ERROR_MOST)
        return out
    if isinstance(value, (list, tuple)):
        return [tidy(v) for v in value]
    if isinstance(value, bool) or value is None or isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return short(value, most)
    if hasattr(value, 'item') and not hasattr(value, '__len__'):       # a numpy number
        return tidy(value.item())
    return short(value, most)


def report_bytes(report):
    """The report as it is stored:  strict JSON, and never over REPORT_MOST bytes, whatever went into it."""
    def written(r):
        return json.dumps(r, allow_nan=False, default=str).encode()

    r = tidy(report)
    body = written(r)
    if len(body) <= REPORT_MOST:
        return body
    was = len(body)

    def less_of_columns(r):
        for c in r.get('columns') or []:
            if isinstance(c, dict):
                c.update({k: short(c.get(k), 200) for k in ('description', 'unitProblem', 'ucdProblem') if c.get(k)})

    def fewer_columns(r):
        cols = r.get('columns') or []
        if len(cols) > 200:
            r['columnsLeftOut'] = (r.get('columnsLeftOut') or 0) + len(cols) - 200
            r['columns'] = cols[:200]

    def less_of_the_rest(r):
        r.pop('sample', None)
        r['toolOutput'] = short(r.get('toolOutput'), 1000) if r.get('toolOutput') else ''
        r['notes'] = (r.get('notes') or [])[:20]
        if isinstance(r.get('images'), dict):
            r['images']['left_out'] = (r['images'].get('left_out') or [])[:20]
        for c in r.get('checks') or r.get('imageChecks') or []:
            if isinstance(c, dict):
                c['detail'] = short(c.get('detail'), 200)

    def the_bare_facts(r):
        for k in [k for k in r if k not in ('ok', 'name', 'mode', 'started', 'ended', 'error', 'rows', 'bytes', 'kept', 'dropped',
                                            'inputBytes', 'running', 'notes')]:
            del r[k]
        r.update(name=short(r.get('name'), NAME_MOST), notes=[])

    for step in (less_of_columns, fewer_columns, less_of_the_rest, the_bare_facts):
        step(r)
        said = f'The report was too large to store whole ({was:,} bytes) and is shortened;  the table itself is as it was.'
        r['notes'] = [n for n in r.get('notes') or [] if not n.startswith('The report was too large')] + [said]
        body = written(r)
        if len(body) <= REPORT_MOST:
            break
    return body


def put_report(s3, bucket, prefix, report):
    try:
        body = report_bytes(report)
    except Exception as e:                  # never no report at all
        traceback.print_exc()
        body = json.dumps({'ok': False, 'name': short(env('NAME'), NAME_MOST),
                           'error': f'The report could not be written:  {short(e, 300)}', 'notes': []}).encode()
    s3.put_object(Bucket=bucket, Key=prefix + REPORT, Body=body, ContentType='application/json')


def run_tool(args, report):
    """Run one of the tools beside this file; its output goes to the log and its tail to the report."""
    cmd = [sys.executable, os.path.join(HERE, args[0])] + args[1:]
    print('+', ' '.join(cmd), flush=True)
    # Run where there is room: the tools sort on disk when memory runs out,
    # in the directory they are started from.
    done = subprocess.run(cmd, cwd=os.environ.get('WORK_DIR') or HERE,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    print(done.stdout, flush=True)
    report['toolOutput'] = done.stdout[-4000:]
    report['dropped'] = 0
    if done.returncode != 0:
        last = [line for line in done.stdout.strip().splitlines() if line.strip()][-1:] or ['no output']
        raise RuntimeError(f'The conversion failed: {last[0]}')
    if args[0] == 'make_parquet_catalog.py':
        # How many rows it kept, for check() to hold the files to, and how many it left out.
        counts = converter_counts(done.stdout, args[2])
        if not counts:
            raise RuntimeError('The conversion did not say how many rows it wrote.')
        report['kept'], report['dropped'] = counts


def check(outdir, report):
    """What an administrator should see before publishing.  Each check stands alone."""
    sys.path.insert(0, HERE)
    import votable_metadata

    outdir = os.path.realpath(outdir)
    files = parquet_files(outdir)
    if not files:
        raise RuntimeError('There are no Parquet files to check.')

    report['files'] = [{'name': f, 'bytes': os.path.getsize(os.path.join(outdir, f))} for f in files]
    report['bytes'] = sum(f['bytes'] for f in report['files'])

    con = engine_for(outdir)
    src = files_sql(outdir, files)
    notes = report.setdefault('notes', [])

    def one(sql):
        return con.execute(sql).fetchone()

    report['rows'] = one(f'SELECT count(*) FROM {src}')[0]
    if report['rows'] == 0:
        notes.append('The table has no rows.')
    # The converter says how many rows it kept;  files that hold more or fewer are not what it meant to write.
    if report.get('kept') is not None and report['kept'] != report['rows']:
        raise RuntimeError(f"The files hold {report['rows']:,} rows, and the conversion said it wrote {report['kept']:,}.")
    if report.get('dropped'):
        notes.append(f"{report['dropped']:,} rows of the input had no position and were left out; "
                     f"{report['rows']:,} of {report['rows'] + report['dropped']:,} remain.")

    described = con.execute(f'DESCRIBE SELECT * FROM {src}').fetchall()
    names = [d[0] for d in described]

    about_table, about = '', {}
    try:
        row = con.execute("SELECT value FROM parquet_kv_metadata(?) WHERE key = ?",
                          [os.path.join(outdir, files[0]), votable_metadata.CONTENT_KEY.encode()]).fetchone()
        if row:
            about_table, about = votable_metadata.parse(bytes(row[0]).decode('utf-8', 'replace'))
    except Exception as e:
        notes.append(f'The column metadata could not be read back: {short(e, 300)}')
    report['description'] = short(about_table, DESCRIPTION_MOST)

    nulls = {}
    try:
        counts = one('SELECT ' + ', '.join(f'count({ident(n)})' for n in names) + f' FROM {src}')
        nulls = {n: report['rows'] - c for n, c in zip(names, counts)}
    except Exception as e:
        notes.append(f'Empty values could not be counted: {short(e, 300)}')

    # A name, a unit, a description are whatever the table's author wrote, of any length.
    report['columns'] = [{
        'name': short(n, NAME_MOST), 'type': short(t, NAME_MOST),
        'unit': short(about.get(n, {}).get('unit', ''), UNIT_MOST), 'ucd': short(about.get(n, {}).get('ucd', ''), UNIT_MOST),
        'description': short(about.get(n, {}).get('description', ''), DESCRIPTION_MOST),
        'nulls': nulls.get(n),
    } for n, t in ((d[0], d[1]) for d in described)]

    # Units and UCDs are stored as given; say which ones other software may not understand.
    for kind, problem in (('unit', unit_problem), ('ucd', ucd_problem)):
        bad = []
        for c in report['columns']:
            try:
                why = problem(c[kind])
            except Exception as e:
                why = None
                print(f'could not check the {kind} of {c["name"]}: {e!r}', flush=True)
            if why:
                c[kind + 'Problem'] = why
                bad.append(f"{c['name']} ({c[kind]})")
        report['bad' + kind.capitalize() + 's'] = len(bad)
        if bad:
            word = 'units' if kind == 'unit' else 'UCDs'
            notes.append(f"{len(bad)} {word} are not written as the IVOA standard has them: "
                         + ', '.join(bad[:8]) + (' ...' if len(bad) > 8 else ''))

    own = [c for c in report['columns'] if c['name'] != 'hpx29']
    report['noDescription'] = sum(1 for c in own if not c['description'])
    report['noUnit'] = sum(1 for c in own if not c['unit'])
    empty = [c['name'] for c in own if report['rows'] and c['nulls'] == report['rows']]
    if empty:
        notes.append(f'{len(empty)} column(s) have no values at all: ' + ', '.join(empty[:12])
                     + (' ...' if len(empty) > 12 else ''))
    if report['noDescription']:
        notes.append(f"{report['noDescription']} of {len(own)} columns {'has' if report['noDescription'] == 1 else 'have'} no description.")

    if len(report['columns']) > COLUMNS_MOST:
        report['columnsLeftOut'] = len(report['columns']) - COLUMNS_MOST
        notes.append(f"Only the first {COLUMNS_MOST:,} columns are listed here;  the table has {report['columnsLeftOut']:,} more.")
        report['columns'] = report['columns'][:COLUMNS_MOST]

    for need in ('ra', 'dec', 'hpx29'):
        if need not in names:
            raise RuntimeError(f'The result has no "{need}" column; the service could not serve it.')
    kind = dict((d[0], d[1]) for d in described)['hpx29']
    if kind.upper() != 'BIGINT':
        raise RuntimeError(f'The index column hpx29 is of type {short(kind, 40)}, not BIGINT;  the service could not search by it.')

    # Every row needs a position that is one, and an index.  A row without is served and never found:
    # NaN passes the comparisons below (it gives the same wrong index each time it is worked out).
    try:
        ok = 'isfinite(ra::DOUBLE) AND isfinite(dec::DOUBLE) AND ra BETWEEN 0 AND 360 AND dec BETWEEN -90 AND 90'
        r = one(f'SELECT count(*) FILTER (ra IS NULL OR dec IS NULL), count(*) FILTER (hpx29 IS NULL), count(*) FILTER (NOT ({ok})), '
                f'min(ra) FILTER ({ok}), max(ra) FILTER ({ok}), min(dec) FILTER ({ok}), max(dec) FILTER ({ok}) FROM {src}')
    except Exception as e:
        raise RuntimeError(f'The positions could not be read:  {short(e, 300)}')
    if r[0]:
        raise RuntimeError(f'{r[0]:,} row(s) have no position (ra or dec is empty);  the service could never find them.')
    if r[2]:
        raise RuntimeError(f'{r[2]:,} row(s) have a position that is not a number or is outside RA 0 to 360, Dec -90 to 90.  '
                           'Are the columns in degrees?')
    if r[1]:
        raise RuntimeError(f"{r[1]:,} row(s) have no index (hpx29 is empty);  the service's searches would never return them.")
    report['position'] = {'raMin': r[3], 'raMax': r[4], 'decMin': r[5], 'decMax': r[6]}
    if r[4] is not None and r[4] <= 24.0 and report['rows'] > 100:
        notes.append('No right ascension is above 24.  Is the column in hours instead of degrees?')

    try:
        same = one(f'SELECT count(*) - count(DISTINCT (ra, dec)) FROM {src}')[0]
        report['samePosition'] = same
        if same:
            notes.append(f'{same:,} rows share their exact position with another row.')
    except Exception as e:
        notes.append(f'Repeated positions could not be counted: {short(e, 300)}')

    search_test(con, src, outdir, files, report)

    try:
        cur = con.execute(f'SELECT * EXCLUDE (hpx29) FROM {src} LIMIT 8')
        heads = [short(d[0], NAME_MOST) for d in cur.description][:12]
        report['sample'] = {'columns': heads,
                            'rows': [[None if v is None else str(v)[:40] for v in row[:12]] for row in cur.fetchall()]}
    except Exception as e:
        notes.append(f'No sample rows: {short(e, 300)}')


def unit_problem(text):
    """None if `text` is a unit as the IVOA writes them (VOUnits), else what is wrong with it."""
    import warnings

    from astropy import units as u

    if not text:
        return None

    def reads(fmt):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('error')
                u.Unit(text, format=fmt) if fmt else u.Unit(text)
            return True
        except Exception:
            return False

    if reads('vounit'):
        return None
    for fmt, name in (('cds', "the CDS form"), ('fits', "the FITS form"), (None, "astropy's own form")):
        if reads(fmt):
            return f'not a VOUnits unit (it is a unit in {name})'
    return 'not a unit any reader here understands'


def ucd_problem(text):
    """None if `text` is a valid UCD1+ from the IVOA's list of words, else what is wrong."""
    from astropy.io.votable import ucd

    if not text:
        return None
    try:
        return None if ucd.check_ucd(text, check_controlled_vocabulary=True, has_colon=False) else \
            'not a UCD the IVOA list allows (an unknown word, or words in the wrong order)'
    except Exception as e:
        return f'could not be checked ({short(e, 200)})'


def cone_cover(lon, lat, radius):
    """
    HEALPix cells sure to hold every point within `radius` degrees of a
    position, as (order, cells): the cell the position is in and its eight
    neighbours, at an order whose cells are at least four radii across.
    (The library's own cone search leaves out about one point in 500.)
    """
    import math

    import numpy as np
    from astropy import units as u
    from astropy_healpix import HEALPix

    order = int(max(0, min(20, math.floor(math.log2(58.6 / (4 * radius))))))     # a cell is about 58.6 deg / 2**order across
    hp = HEALPix(nside=2 ** order, order='nested')
    cell = int(hp.lonlat_to_healpix(lon * u.deg, lat * u.deg))
    with np.errstate(invalid='ignore'):
        around = np.ravel(hp.neighbours(cell))
    return order, sorted({cell} | {int(c) for c in around if c >= 0})


def search_test(con, src, outdir, files, report):
    """
    Would searches on these files give right answers?  The service finds
    rows by the index column alone, so a wrong index, or rows out of order,
    gives wrong or slow results with no error.  Three checks; any failure
    fails the ingest:

      * within each file, and from file to file, rows are in index order;
      * for a sample of rows, the index is the one their position gives;
      * a set of cone searches gives the same rows whether found through
        the index, as the service does, or by measuring the distance from
        every row in the table.
    """
    import numpy as np
    from astropy import units as u
    from astropy_healpix import lonlat_to_healpix

    test = report['searchTest'] = {}

    def one(sql):
        return con.execute(sql).fetchone()

    spans = []
    for f in files:
        path = os.path.join(outdir, f)
        back = one(f"SELECT count(*) FROM (SELECT hpx29, lag(hpx29) OVER (ORDER BY file_row_number) AS before "
                   f"FROM read_parquet({lit(path)}, file_row_number=true)) WHERE hpx29 < before")[0]
        if back:
            raise RuntimeError(f'The rows of {f} are not in index order ({back:,} places where the index goes down).')
        spans.append(one(f"SELECT min(hpx29), max(hpx29) FROM read_parquet({lit(path)})"))
    for (_, hi), (lo, _), f in zip(spans, spans[1:], files[1:]):
        if lo < hi:
            raise RuntimeError(f'{f} starts before the file ahead of it ends, in index order.')
    test['sorted'] = True

    sample = con.execute(f'SELECT ra, dec, hpx29 FROM {src} USING SAMPLE 20000 ROWS').fetchnumpy()
    n = len(sample['ra'])
    if n:
        right = lonlat_to_healpix(sample['ra'] * u.deg, sample['dec'] * u.deg, 2 ** 29, order='nested')
        wrong = int(np.sum(np.asarray(right, dtype=np.int64) != sample['hpx29']))
        test['indexChecked'], test['indexWrong'] = n, wrong
        if wrong:
            raise RuntimeError(f'The index column does not match the positions: {wrong:,} of {n:,} sampled rows are wrong.')

    radii = [5 / 3600, 30 / 3600, 0.05, 0.2, 1.0]
    picks = np.linspace(0, n - 1, min(n, 25)).astype(int) if n else []
    cones = []
    for i, at in enumerate(picks):
        lon, lat, radius = float(sample['ra'][at]), float(sample['dec'][at]), radii[i % len(radii)]
        near = (f'2 * asin(sqrt(pow(sin(radians(dec - ({lat!r})) / 2), 2) + cos(radians({lat!r})) * cos(radians(dec)) '
                f'* pow(sin(radians(ra - ({lon!r})) / 2), 2))) <= radians({radius!r})')
        order, cells = cone_cover(lon, lat, radius)
        shift = 2 * (29 - order)
        through = ' OR '.join(f'hpx29 BETWEEN {c << shift} AND {((c + 1) << shift) - 1}' for c in cells)
        tally = 'count(*), coalesce(sum(hpx29 % 1000003), 0)'
        every = one(f'SELECT {tally} FROM {src} WHERE {near}')
        index = one(f'SELECT {tally} FROM {src} WHERE ({through}) AND {near}')
        cones.append({'ra': lon, 'dec': lat, 'radius': radius, 'count': int(every[0])})
        if tuple(every) != tuple(index):
            raise RuntimeError(f'A cone search of {radius * 3600:.0f} arcsec at RA {lon:.5f}, Dec {lat:.5f} finds '
                               f'{index[0]:,} rows through the index and {every[0]:,} by measuring every row.')
    test['cones'] = len(cones)
    test['rowsFound'] = sum(c['count'] for c in cones)
    # One of them, for the panel to ask the service once the table is published.
    middling = [c for c in cones if 0 < c['count'] < 200000 and c['radius'] >= 0.05] or cones
    report['checkCone'] = middling[len(middling) // 2] if middling else None


def hats_tree(names, text_of):
    """
    If the names in a folder are a HATS catalog, where it is and what to fetch:
    (root, [names]), root being '' or a sub-folder ending in '/'.  A HATS
    catalog has a properties file and Parquet files under dataset/Norder=.../;
    a HATS collection has collection.properties, which names its primary
    catalog among the tables beside it (margins, indexes), and only that
    catalog is wanted.  text_of(name) reads a small file.  None if not HATS.
    """
    names, root = set(names), ''
    if 'collection.properties' in names:
        primary = ''
        for line in text_of('collection.properties').splitlines():
            key, _, value = line.partition('=')
            if key.strip() == 'hats_primary_table_url':
                primary = value.strip().strip('/')
        if not primary or '..' in primary or '://' in primary:
            return None
        root = primary + '/'
    # _common_metadata is the catalog's schema, and the one place IRSA writes
    # each column's unit and description; the data files do not repeat them.
    props = [root + n for n in ('properties', 'hats.properties', 'dataset/_common_metadata') if root + n in names]
    data = sorted(n for n in names if n.startswith(root + 'dataset/') and '/Norder=' in '/' + n[len(root):]
                  and n.endswith('.parquet'))
    return (root, props + data) if props and data else None


CHECK_BYTES = 8 * 1024 * 1024       # as much of the chosen file as is read, here and after publishing
FITS_BLOCK = 2880                   # what the canary reads of it, every few minutes


def check_file(source, rows):
    """
    One file of the collection, for the check after publishing:  its address
    as the table gives it, its size, and the SHA-256 of its first bytes (all
    of it, if it is no larger than CHECK_BYTES) and of its first FITS block.
    The smallest file, so that fetching it again and again costs little.
    """
    import hashlib

    row = min((r for r in rows if r.get('access_estsize')), key=lambda r: (r['access_estsize'], r['file']), default=None)
    if not row:
        raise RuntimeError('no file of known size')
    f = next((f for f in source.files() if f.get('address', f['name']) in (row['access_url'], row['file'])), None)
    if not f:
        raise RuntimeError(f"{row['file']} is no longer listed")
    first = source.read(f, 0, CHECK_BYTES - 1)          # a source that learns sizes on reading (addresses) learns this one here
    size = f.get('size')
    if not size or len(first) != min(size, CHECK_BYTES):
        raise RuntimeError(f"{row['file']}:  {len(first):,} bytes read of a file said to hold {size or 0:,}")
    return {'url': row['access_url'], 'file': row['file'], 'size': size, 'bytes': len(first),
            'sha256': hashlib.sha256(first).hexdigest(), 'head': hashlib.sha256(first[:FITS_BLOCK]).hexdigest()}


def footprint_test(outdir, searches=25):
    """
    Search by extent, found two ways (check 10 of the image design).  For
    positions in and around the collection's images, the rows the service's
    own conditions return (TAP/footprint.py:  its SQL, run on the converted
    files) must be the rows whose footprint this measures, one by one, to
    cover the position or to come within the radius of it.  Returns the
    check as the report lists it;  raises if any search differs.
    """
    import math
    import random

    sys.path.insert(0, os.path.dirname(HERE))
    from TAP import footprint as fp

    outdir = os.path.realpath(outdir)
    con = engine_for(outdir)
    con.execute(f"""CREATE VIEW t AS SELECT *, cos(radians(dec)) * cos(radians(ra)) AS aiab_x,
                    cos(radians(dec)) * sin(radians(ra)) AS aiab_y, sin(radians(dec)) AS aiab_z
                    FROM {files_sql(outdir, parquet_files(outdir))}""")
    rows = con.execute('SELECT file, hdu, ra, dec, s_fov, s_region FROM t ORDER BY file, hdu').fetchall()
    shaped = [(f"{r[0]}[{r[1]}]", fp._vec(r[2], r[3]), r[4], fp.corners_of(r[5])) for r in rows]
    odd = sum(1 for r in shaped if r[3] is None)
    if not rows or odd == len(rows):
        raise RuntimeError('No row has a footprint of four corners to search by.')

    def offset(lon, lat, bearing, dist):
        a, d, b, s = (math.radians(v) for v in (lon, lat, bearing, dist))
        d2 = math.asin(max(-1.0, min(1.0, math.sin(d) * math.cos(s) + math.cos(d) * math.sin(s) * math.cos(b))))
        a2 = a + math.atan2(math.sin(b) * math.sin(s) * math.cos(d), math.cos(s) - math.sin(d) * math.sin(d2))
        return math.degrees(a2) % 360.0, math.degrees(d2)

    rng = random.Random(len(rows))
    names = {'xcol': 'aiab_x', 'ycol': 'aiab_y', 'zcol': 'aiab_z'}
    found = far = 0
    for n in range(2 * searches):
        _, _, lon0, lat0, fov, _ = rows[rng.randrange(len(rows))]
        # In the image, near its edge, or just outside it.
        lon, lat = offset(lon0, lat0, rng.uniform(0, 360), rng.uniform(0, 0.7) * fov)
        radius = 0.0 if n % 2 == 0 else rng.choice((0.02, 0.2, 1.0)) * fov
        adql = (f"SELECT file, hdu FROM t WHERE CONTAINS(POINT('ICRS', {lon!r}, {lat!r}), s_region) = 1" if n % 2 == 0 else
                f"SELECT file, hdu FROM t WHERE INTERSECTS(CIRCLE('ICRS', {lon!r}, {lat!r}, {radius!r}), s_region) = 1")
        got = {f'{f}[{h}]' for f, h in con.execute(fp.finish(*fp.prepare(adql, names))).fetchall()}
        p, want, by_center = fp._vec(lon, lat), set(), 0
        for name, center, size, corners in shaped:
            if corners is None:
                continue
            away = math.degrees(math.acos(max(-1.0, min(1.0, fp._dot(center, p)))))
            if away > size / 2 + radius + 0.01 + 0.01 * size:
                continue                                    # nowhere near;  the footprint is inside its bounding circle
            if fp.covers(corners, lon, lat) if n % 2 == 0 else fp.touches(corners, lon, lat, radius):
                want.add(name)
                by_center += away > max(radius, 1e-9)
        if got != want:
            a, b = sorted(got - want)[:3], sorted(want - got)[:3]
            raise RuntimeError(f"Search by footprint differs from a measurement of every row, at {lon:.6f} {lat:.6f}"
                               + (f" within {radius:.4g} degrees" if radius else '') + f":  the search alone found {a}, the measurement alone {b}.")
        found += len(want)
        far += by_center
    return {'key': 'img_search', 'name': 'Searches by footprint agree, found two ways', 'status': 'pass',
            'detail': f"{2 * searches} searches, by a position and by a circle, found the same {found:,} images as measuring every "
                      f"footprint;  {far:,} of them have their center outside the search, and a search by center would miss them."
                      + (f"  {odd:,} rows have no four-corner footprint and are never found this way." if odd else '')}


class ListedSource:
    """The FITS files among a job's listed inputs, read by their keys (make_image_table.S3Source lists a folder)."""

    def __init__(self, s3, items, fits_name):
        self.s3 = s3
        self.items = {i['name']: i for i in items if fits_name.search(i['name'])}

    def files(self):
        return [{'name': n, 'size': i['size'], 'etag': str(i.get('etag') or '')} for n, i in sorted(self.items.items())]

    def read(self, f, a, b):
        i = self.items[f['name']]
        return self.s3.get_object(Bucket=i['bucket'], Key=i['key'], Range=f'bytes={a}-{b}')['Body'].read()

    def url(self, f, base):
        return base.rstrip('/') + '/' + f['name']


def catalog_mapping(s3, inputs, indir, describe=False):
    """The converter's or describe tool's arguments from a catalog's mapping file:  its "timeseries"
    (TIMESERIES-DESIGN.md;  not for a rewrite) and its "astrometry" (XMATCH-DESIGN.md)."""
    args = []
    for i in inputs:
        if i['role'] != 'mapping':
            continue
        given = os.path.join(indir, 'mapping.json')
        fetch(s3, i, given)
        try:
            with open(given) as f:
                mapping = json.load(f)
            series, astro = mapping.get('timeseries'), mapping.get('astrometry')
        except (ValueError, AttributeError):
            raise RuntimeError('The mapping file is not a JSON object.')
        if describe:
            series = None
        if not isinstance(series, dict) and not isinstance(astro, dict):
            raise RuntimeError('The mapping for a catalog has "timeseries" or "astrometry" and nothing else that is used.'
                               if not describe else 'The mapping for a rewrite has "astrometry" and nothing else that is used.')
        if isinstance(series, dict):
            with open(os.path.join(indir, 'timeseries.json'), 'w') as f:
                json.dump(series, f)
            args += ['--timeseries', os.path.join(indir, 'timeseries.json')]
        if isinstance(astro, dict):
            with open(os.path.join(indir, 'astrometry.json'), 'w') as f:
                json.dump(astro, f)
            args += ['--astrometry', os.path.join(indir, 'astrometry.json')]
    return args


def images(s3, indir, outdir, work, report, manifest, bucket, home):
    """MODE=images:  the table of a collection of FITS images, and the files copied to where the panel will take them from."""
    sys.path.insert(0, HERE)
    import make_image_table as mit

    name, inputs = env('NAME'), manifest['inputs']
    mapping = None
    for i in inputs:
        if i['role'] == 'mapping':
            mapping = json.loads(s3.get_object(Bucket=i['bucket'], Key=i['key'])['Body'].read())
    listed = [i for i in inputs if i['role'] == 'urls']
    copied = not listed
    if copied:
        about = manifest.get('images')
        if not about:
            raise RuntimeError('The place the copied image files will be served from was not given.')
        source = ListedSource(s3, [i for i in inputs if i['role'] == 'image'], mit.FITS_NAME)
        folder, base = about['folder'], about['base']
    else:
        text = s3.get_object(Bucket=listed[0]['bucket'], Key=listed[0]['key'])['Body'].read(20_000_000).decode('utf-8', 'replace')
        source = mit.UrlSource([ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith('#')])
        folder = base = None
    settings = mit.settings_from(env('COLLECTION') or name, int(env('CALIB_LEVEL', '2')), mapping, base,
                                 service_url=env('SERVICE_URL') or None)
    rows, about = mit.describe(source, settings, skip_bad=env('SKIP_BAD') == '1')
    report['images'] = {k: about[k] for k in ('files', 'images', 'left_out')}
    report['images']['left_out'] = [short(n, 300) for n in about['left_out'][:200]]
    report['notes'] += about['notes']
    report['imageChecks'] = [
        {'key': 'img_' + c['key'], 'name': c['name'], 'status': c['status'],
         'detail': short((f"{c['failed']:,} failed.  " + ';  '.join(short(x, 300) for x in c['examples'][:3]))
                         if c['failed'] else c['what'], 1000)}
        for c in about['checks']]
    if not about['ok']:
        failed = [c for c in about['checks'] if c['status'] == 'fail']
        raise RuntimeError(about.get('error') or ('The collection fails a check:  ' + ';  '.join(
            f"{c['name']} ({c['failed']:,}, e.g. {c['examples'][0]})" for c in failed))[:900])

    if copied:
        kept = {r['file'] for r in rows}
        total = 0
        # To this job's own folder, from where the panel moves them to `folder` once the task has ended.  Without the
        # source's tags:  the one that lets this job read a file is not for the copy, and copying a tag takes a permission.
        for n, f in enumerate([f for f in source.files() if f['name'] in kept], 1):
            i = source.items[f['name']]
            s3.copy({'Bucket': i['bucket'], 'Key': i['key']}, bucket, home + 'images/' + f['name'],
                    ExtraArgs={'TaggingDirective': 'REPLACE'})
            total += f['size']
            if n % 200 == 0:
                print(f'{n:,} files copied', flush=True)
        report['images'].update(folder=folder, bytes=total)
        print(f'{len(kept):,} files ({total:,} bytes) copied, for {folder}', flush=True)

    try:
        found = check_file(source, rows)
        if max(len(str(found['url'])), len(str(found['file']))) > 2000:
            raise RuntimeError('its address is too long to keep')
        report['checkFile'] = found
    except Exception as e:
        report['notes'].append(f'No file was read to be compared after publishing:  {str(e)[:200]}')

    table, columns = os.path.join(indir, 'images.csv'), os.path.join(indir, 'images_columns.csv')
    mit.write(rows, table, columns)
    args = ['make_parquet_catalog.py', table, outdir, '--ra', 'ra', '--dec', 'dec', '--work', os.path.join(work, 'scratch'),
            '--schema', columns]
    if env('DESCRIPTION'):
        args += ['--description', env('DESCRIPTION')]
    run_tool(args, report)
    report['imageChecks'].append(footprint_test(outdir))


def main():
    import boto3

    s3 = boto3.client('s3')
    mode = env('MODE', 'convert')
    bucket = env('JOB_BUCKET')
    work = env('WORK', '/tmp/ingest')
    indir, outdir = os.path.join(work, 'in'), os.path.join(work, 'out')
    # Both start empty:  whatever is in the output folder at the end is checked and left as the table.
    for folder in (indir, outdir):
        shutil.rmtree(folder, ignore_errors=True)
        os.makedirs(folder)
    os.environ['WORK_DIR'] = work

    if not bucket:
        sys.exit('JOB_BUCKET is required.')
    # Everything this job writes is under its own folder:  its role allows nothing else.
    job = job_id()
    home = f'jobs/{job}/'
    dest = home + 'out/'

    report = {'ok': False, 'name': env('NAME'), 'mode': mode, 'started': time.time(), 'notes': [], 'source': ''}
    status = 1

    try:
        manifest = read_manifest(s3, bucket, home, job)
        report['source'] = short(manifest.get('source') or '', 2000)
        inputs = manifest['inputs']
        tables = [i for i in inputs if i['role'] == 'table']

        schema = None
        for i in inputs:
            if i['role'] == 'schema':
                schema = os.path.join(indir, 'schema.csv')
                fetch(s3, i, schema)

        if mode == 'convert':
            if not tables:
                raise RuntimeError('Nothing is listed for this conversion to convert.')
            if manifest.get('folder'):
                # A folder of files that are one table: all CSV, or all Parquet;
                # or a HATS catalog, a tree, which is fetched as it stands.
                src = os.path.join(indir, 'table')
                os.makedirs(src, exist_ok=True)
                kinds, size = set(), 0
                listing = {i['name']: i for i in tables}

                def text_of(name):
                    i = listing[name]
                    return s3.get_object(Bucket=i['bucket'], Key=i['key'])['Body'].read(200_000).decode('utf-8', 'replace')

                tree = hats_tree(list(listing), text_of)
                if tree:
                    root, wanted = tree
                    # A file's name in the bucket is whatever its author made it, ".." and all.
                    for name in wanted:
                        if not stays_inside(name[len(root):]) or not under(os.path.join(src, name[len(root):]), src):
                            raise RuntimeError('The catalog has a file whose name would put it outside its own folder, '
                                               f'and nothing of it was fetched:  {short(repr(name), 200)}')
                    print(f"a HATS catalog at {report['source']}{root}:  {sum(n.endswith('.parquet') for n in wanted)} data files", flush=True)
                    for name in wanted:
                        local_name = os.path.join(src, name[len(root):])
                        os.makedirs(os.path.dirname(local_name), exist_ok=True)
                        fetch(s3, listing[name], local_name)
                        size += listing[name]['size']
                    listing, kinds = {}, {'hats'}
                for name, i in sorted(listing.items()):
                    low = name.lower()
                    kind = ('parquet' if low.endswith(('.parquet', '.pq')) else
                            'csv' if low.endswith(('.csv', '.csv.gz')) else None)
                    if '/' in name or not kind:
                        continue
                    kinds.add(kind)
                    size += i['size']
                    fetch(s3, i, os.path.join(src, name))
                if len(kinds) != 1:
                    raise RuntimeError('The folder must hold CSV files only, Parquet files only, or a HATS catalog; it holds '
                                       + (' and '.join(sorted(kinds)) if kinds else 'neither') + '.')
                local = src if kinds == {'hats'} else os.path.join(src, '*.parquet' if kinds == {'parquet'} else '*.csv*')
            else:
                if len(tables) != 1:
                    raise RuntimeError('One file was to be converted, and more than one is listed.')
                # Under a plain name of its own, in a folder of its own:  the name is the uploader's.
                os.makedirs(os.path.join(indir, 'one'), exist_ok=True)
                local = os.path.join(indir, 'one', re.sub(r'[^A-Za-z0-9._=-]', '_', os.path.basename(tables[0]['key'])).lstrip('.-') or 'input')
                size = tables[0]['size']
                fetch(s3, tables[0], local)
            report['inputBytes'] = size

            args = ['make_parquet_catalog.py', local, outdir, '--ra', env('RA', 'ra'), '--dec', env('DEC', 'dec'),
                    '--work', os.path.join(work, 'scratch')]
            # Half of the task's memory for DuckDB; the rest is for Python,
            # which holds five million positions at a time, and for the system.
            if env('TASK_MEMORY_MB').isdigit():
                args += ['--memory', f"{int(env('TASK_MEMORY_MB')) // 2}MB"]
            if schema:
                args += ['--schema', schema]
            if env('DESCRIPTION'):
                args += ['--description', env('DESCRIPTION')]
            # A mapping with "timeseries" (the table is a catalog of detections, TIMESERIES-DESIGN.md) and
            # or "astrometry" (how good its positions are, XMATCH-DESIGN.md).
            args += catalog_mapping(s3, inputs, indir)
            run_tool(args, report)

        elif mode in ('describe', 'check'):
            mapped = any(i['role'] == 'mapping' for i in inputs)
            if mode == 'describe' and not schema and not env('RENAME') and not env('ROW_GROUP') and not mapped:
                raise RuntimeError('Describing a catalog needs the list of column units and descriptions, columns to rename, '
                                   'a row-group size, or an astrometry descriptor.')
            src = os.path.join(indir, 'catalog')
            os.makedirs(src, exist_ok=True)
            mine = [i for i in tables if '/' not in i['name'] and i['name'].endswith('.parquet')]
            for i in mine:
                if not FILE_NAME.fullmatch(i['name']):
                    raise RuntimeError('A file of the catalog has a name with characters other than letters, digits, '
                                       f'".", "_", "=" and "-", and nothing was checked:  {short(repr(i["name"]), 200)}')
            for i in mine:
                fetch(s3, i, os.path.join(src, i['name']))

            if mode == 'check':
                outdir = src                    # the files as they are served
            else:
                args = ['describe_parquet_catalog.py', src, outdir] + (['--schema', schema] if schema else [])
                for pair in filter(None, (env('RENAME') or '').split(',')):
                    args += ['--rename', pair.strip()]
                if env('ROW_GROUP'):
                    args += ['--row-group', env('ROW_GROUP')]
                if env('DESCRIPTION'):
                    args += ['--description', env('DESCRIPTION')]
                if mapped:
                    args += catalog_mapping(s3, inputs, indir, describe=True)
                run_tool(args, report)

        elif mode == 'images':
            images(s3, indir, outdir, work, report, manifest, bucket, home)

        else:
            raise RuntimeError(f'Unknown MODE {mode!r}')

        check(outdir, report)
        if report.get('imageChecks'):
            report['checks'] = report.pop('imageChecks') + report.get('checks', [])
        if mode == 'check':
            report.pop('sample', None)            # nothing is left but the report
        else:
            # Left in this job's own folder.  The panel empties staging and moves these there once the task has ended.
            for f in report['files']:
                print(f'storing {f["name"]}', flush=True)
                s3.upload_file(os.path.join(outdir, f['name']), bucket, dest + f['name'])

        report['ok'] = True
        status = 0

    except Exception as e:
        traceback.print_exc()
        report['error'] = str(e)[:ERROR_MOST]

    report['ended'] = time.time()
    put_report(s3, bucket, dest, report)
    print((('checked ' if mode == 'check' else 'converted ') if status == 0 else 'failed ') + env('NAME'), flush=True)
    sys.exit(status)


if __name__ == '__main__':
    main()
