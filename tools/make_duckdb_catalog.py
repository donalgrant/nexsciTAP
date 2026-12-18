#!/usr/bin/env python
# Copyright (c) 2020, Caltech IPAC.
# This code is released with a BSD 3-clause license. License information is at
#   https://github.com/Caltech-IPAC/nexsciTAP/blob/master/LICENSE

"""
Build the small DuckDB database file nexsciTAP uses to serve Parquet catalogs.

The file holds no catalog data.  For each --table it creates a view over the
Parquet files (local path or s3:// URL, globs allowed) and registers the table
and its columns in TAP_SCHEMA, taking names and types from the Parquet schema.

Units, UCDs and descriptions of the columns, and the table's description, are
taken from the Parquet files when they carry them the IVOA way (written by
make_parquet_catalog.py; see votable_metadata.py).  --describe overrides the
table description.

Each view adds the unit-vector columns aiab_x, aiab_y, aiab_z that the ADQL
translator's exact cone test needs, computed from the RA and Dec columns, so
the Parquet files only have to carry RA, Dec and one spatial index column.
The names carry the service's prefix so that a catalog's own x, y or z (a
quasar catalog's redshift, for one) is left alone; the service's SPTIND
settings XCOL, YCOL and ZCOL must name the same three.

Example:

    make_duckdb_catalog.py --db pilot.duckdb \\
        --table "allwise=s3://my-bucket/catalogs/allwise/*.parquet" \\
        --table "euclid_q1=s3://my-bucket/catalogs/euclid_q1/*.parquet" \\
        --init-sql-file s3_init.sql \\
        --describe "allwise=AllWISE Source Catalog (subset)"

With --discover PREFIX, every folder directly under PREFIX that holds Parquet
files becomes a table named after the folder, unless a --table already covers
it.  A folder that cannot be served (a name that is not a plain identifier, or
files without the position and index columns) is reported and skipped, so one
bad upload does not take the other tables down.

The database is written beside its final name and moved into place, so a
service reading it never sees it half built.  With --if-changed the work is
skipped when the tables and their files (names, sizes, row counts and column
types) are the same as last time, which makes
the tool cheap to run on a timer:  new folders then appear in the service, and
removed ones disappear, without a restart.

A discovered folder that holds a file _access.json, {"groups": ["a", "b"]},
is a private table (AUTH-DESIGN.md, phase 2):  its view returns rows only to
a connection whose variable aiab_groups shares a group with the label (or
whose aiab_all is true), and TAP_SCHEMA lists it only to such a connection,
so to everyone else it does not exist.  The service sets the two variables
on each connection from the request (TAP/duckdbsupport.py);  a query cannot,
being one SELECT.  A label that cannot be read keeps the table out of
service altogether, never public.

A label may end:  {"groups": [...], "until": "2027-06-01"} is a proprietary
period.  From 00:00 UTC on that date the label counts for nothing and the
table is public, as if the file were not there;  this tool, run on its
timer, makes the catalog again within its interval of the date.  A date that
cannot be read is a label that cannot be read.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time

import duckdb
import votable_metadata

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))      # (TAP/timeseries.py)


# What each column of the TAP_SCHEMA tables holds, in the words of the TAP standard.
TAP_SCHEMA_COLUMNS = {
    ('schemas', 'schema_name'): 'schema name for reference to tap_schema.schemas',
    ('schemas', 'utype'): 'lists the utypes of schemas in the tableset',
    ('schemas', 'description'): 'describes schemas in the tableset',
    ('schemas', 'schema_index'): 'recommended order of schemas in a list',
    ('tables', 'schema_name'): 'the schema this table belongs to',
    ('tables', 'table_name'): 'the fully qualified table name',
    ('tables', 'table_type'): 'one of: table view',
    ('tables', 'utype'): 'lists the utype of tables in the tableset',
    ('tables', 'description'): 'describes tables in the tableset',
    ('tables', 'table_index'): 'recommended order of tables in a list',
    ('columns', 'table_name'): 'the table this column belongs to',
    ('columns', 'column_name'): 'the column name',
    ('columns', 'datatype'): 'an ADQL datatype',
    ('columns', 'arraysize'): 'length of variable length datatypes',
    ('columns', 'xtype'): 'extended type of the column, where it has one',
    ('columns', 'size'): 'length of variable length datatypes (TAP 1.0 name of arraysize)',
    ('columns', '"size"'): 'length of variable length datatypes (TAP 1.0 name of arraysize)',
    ('columns', 'description'): 'describes the column',
    ('columns', 'utype'): 'lists the utypes of columns in the tableset',
    ('columns', 'unit'): 'the unit of the column, in VO standard format',
    ('columns', 'ucd'): 'the UCD of the column',
    ('columns', 'indexed'): 'an indexed column; 1 means true, 0 means false',
    ('columns', 'principal'): 'a principal column; 1 means true, 0 means false',
    ('columns', 'std'): 'a standard column; 1 means true, 0 means false',
    ('columns', 'format'): 'the format the service writes the column in, for fixed-width output',
    ('columns', 'column_index'): 'recommended order of columns in a list',
    ('keys', 'key_id'): 'unique key identifier',
    ('keys', 'from_table'): 'fully qualified table name',
    ('keys', 'target_table'): 'fully qualified table name',
    ('keys', 'description'): 'description of this key',
    ('keys', 'utype'): 'utype of this key',
    ('key_columns', 'key_id'): 'key identifier from tap_schema.keys',
    ('key_columns', 'from_column'): 'key column name in the from_table',
    ('key_columns', 'target_column'): 'key column name in the target_table',
}

# The columns every view adds.  TAP.conf's XCOL, YCOL and ZCOL name the same three.
UNIT_VECTOR = ('aiab_x', 'aiab_y', 'aiab_z')

# Private tables.  The label is a small file in the table's folder;  the
# condition is on two variables of the connection that reads the catalog.
ACCESS_FILE = '_access.json'
ACCESS_SCHEMA = 'aiab'          # where the unfiltered listings and the labels are:  in no TAP listing, so no query reaches them
GROUP = re.compile(r'[A-Za-z0-9_-]{1,40}')


def sees(groups_sql):
    """SQL true when the connection may see what is open to these groups."""
    return ("(coalesce(getvariable('aiab_all'), false) OR "
            f"coalesce(list_has_any({groups_sql}, getvariable('aiab_groups')), false))")


def groups_sql(groups):
    return '[' + ', '.join("'" + g + "'" for g in groups) + ']::VARCHAR[]'


ENDED = 'ended'             # what parse_access gives for a label whose proprietary period is over:  the table is public
UNTIL = re.compile(r'\d{4}-\d{2}-\d{2}')


def quoted(name):
    """
    A column's name as SQL takes it, whatever characters it holds.  Names come from files someone
    uploaded;  one with a double quote in it closed the quotation and went on as SQL of its own,
    run by this tool, which sees every table (found by a reviewer that was not Claude, 14 December 2026).
    """
    return '"' + str(name).replace('"', '""') + '"'


class UnreadableLabel(ValueError):
    """A table whose label is there and cannot be read:  it is not served, and that never stops a run."""


def explicit_label(path, files_of, read):
    """
    (whether a table named with --table has a label, what it says) from the
    folder of its files.  A label that cannot be read says None:  the table
    is not served.  **So does a folder that cannot be listed.**  Until
    14 December 2026 a failed listing was taken for "no label" and the
    table was served to everyone for that run:  a private table public on
    a passing fault of the store (found by a reviewer that was not Claude).
    An empty listing is the only thing that means there is no label.
    """
    # (A pattern, not the name itself:  on S3 a glob of a plain name answers the name whether or
    # not the file is there, which on 12 December 2026 stopped every table being served.)
    pattern = path.rsplit('/', 1)[0] + '/[_]' + ACCESS_FILE[1:]
    try:
        there = files_of(pattern)
    except Exception:
        return True, None
    if not there:
        return False, None
    try:
        return True, parse_access(read(there[0]))
    except Exception:
        return True, None


def parse_access(text, now=None):
    """
    The groups of a label, or ValueError:  {"groups": [...]} of plain names, at most 20.
    With "until": "YYYY-MM-DD" the label holds only before 00:00 UTC of that date;  from
    then on this gives ENDED, and the table is served to everyone.
    """
    held = json.loads(text)
    groups = held.get('groups') if isinstance(held, dict) else None
    if not isinstance(groups, list) or len(groups) > 20 or not all(isinstance(g, str) and GROUP.fullmatch(g) for g in groups):
        raise ValueError('not a label of groups')
    until = held.get('until')
    if until is not None:
        if not isinstance(until, str) or not UNTIL.fullmatch(until):
            raise ValueError('its "until" is not a date written YYYY-MM-DD')
        time.strptime(until, '%Y-%m-%d')                # a real date, or ValueError
        if time.strftime('%Y-%m-%d', time.gmtime(time.time() if now is None else now)) >= until:
            return ENDED
    return sorted(set(groups))


# The wall (security review of 13 December 2026).  A private table's view does not name its
# files:  it reads the path held in a variable of the connection, and where that is not set, an
# empty file of the same columns kept beside the catalog (a "stand-in").  The service sets the
# variable only for a connection whose person may see the table, and allows that connection to
# open only the folders of the tables it may see (TAP/duckdbsupport.py, see_groups and connect).
# So a query that gets past every check of its text still cannot open a private table's files:
# the engine itself refuses them.  The condition on the view stays, as the second lock.
def path_variable(name):
    return 'aiab_path_' + name


def folder_of(path):
    """The directory a table's files are in, with its slash:  the path up to the first part that holds a pattern."""
    parts = path.split('/')
    for i, part in enumerate(parts):
        if any(ch in part for ch in '*?['):
            return '/'.join(parts[:i]) + '/'
    return '/'.join(parts[:-1]) + '/'


def stubs_dir(db):
    return os.path.abspath(db) + '.stubs'


def stand_in(con, db, name, path):
    """An empty Parquet file with the columns of the table at path, beside the catalog;  its path.  Made once for each shape."""
    shape = hashlib.sha256(repr(con.execute(f"DESCRIBE SELECT * FROM read_parquet('{path}')").fetchall()).encode()).hexdigest()[:16]
    there = stubs_dir(db)
    os.makedirs(there, exist_ok=True)
    file = os.path.join(there, f'{name}-{shape}.parquet')
    if not os.path.exists(file):
        new = f'{file}.{os.getpid()}'
        con.execute(f"COPY (SELECT * FROM read_parquet('{path}') LIMIT 0) TO '{new}' (FORMAT parquet)")
        os.replace(new, file)
    else:
        os.utime(file)                      # in use:  old_stand_ins leaves it
    return file


def old_stand_ins(db, days=2):
    """Remove stand-ins no catalog of the last days was made with (a running query may still hold the one before)."""
    there = stubs_dir(db)
    try:
        for f in os.listdir(there):
            full = os.path.join(there, f)
            if time.time() - os.path.getmtime(full) > days * 86400:
                os.remove(full)
    except OSError:
        pass


def open_paths(con):
    """For this tool's own connection on a made catalog:  every private table's path, so its view reads its files."""
    if not con.execute(f"SELECT count(*) FROM duckdb_tables() WHERE schema_name = '{ACCESS_SCHEMA}' AND table_name = 'folders'").fetchone()[0]:
        return {}
    folders = {n: (path, bool(private)) for n, path, private in
               con.execute(f'SELECT table_name, path, private FROM {ACCESS_SCHEMA}.folders').fetchall()}
    for name, (path, private) in folders.items():
        if private:
            con.execute(f"SET VARIABLE {path_variable(name)} = '" + path.replace("'", "''") + "'")
    return folders


def seal(con, ts, access, folders=None, db=None):
    """
    Make TAP_SCHEMA's tables and columns listings per connection:  the rows
    move to ACCESS_SCHEMA, and TAP_SCHEMA gets views that leave out the
    private tables this connection may not see.  access is {table: groups};
    folders is {table: (path of its files, whether it is private)}.
    """
    con.execute(f'CREATE SCHEMA IF NOT EXISTS {ACCESS_SCHEMA}')
    con.execute(f'CREATE OR REPLACE TABLE {ACCESS_SCHEMA}.access (table_name VARCHAR, groups VARCHAR[])')
    for name, groups in sorted(access.items()):
        con.execute(f'INSERT INTO {ACCESS_SCHEMA}.access VALUES (?, ?)', [name, list(groups)])
    # Where each table's files are, and where the stand-ins:  what the service allows a connection to open.
    if folders is not None:
        con.execute(f'CREATE OR REPLACE TABLE {ACCESS_SCHEMA}.folders (table_name VARCHAR, path VARCHAR, private BOOLEAN)')
        for name, (path, private) in sorted(folders.items()):
            con.execute(f'INSERT INTO {ACCESS_SCHEMA}.folders VALUES (?, ?, ?)', [name, path, bool(private)])
        con.execute(f'CREATE OR REPLACE TABLE {ACCESS_SCHEMA}.stubs AS SELECT ? AS path', [stubs_dir(db) + '/'])
    for t in ('tables', 'columns'):
        con.execute(f'CREATE TABLE {ACCESS_SCHEMA}.{t} AS SELECT * FROM {ts}.{t}')
        con.execute(f'DROP TABLE {ts}.{t}')
        con.execute(f'CREATE VIEW {ts}.{t} AS SELECT x.* FROM {ACCESS_SCHEMA}.{t} x WHERE NOT EXISTS '
                    f'(SELECT 1 FROM {ACCESS_SCHEMA}.access a WHERE a.table_name = x.table_name AND NOT {sees("a.groups")})')
    # And the schemas:  "ivoa" is listed only to those who are listed its one table.  With every image
    # collection private, the schema's name alone said that there are some (review of 13 December 2026).
    con.execute(f'CREATE TABLE {ACCESS_SCHEMA}.schemas AS SELECT * FROM {ts}.schemas')
    con.execute(f'DROP TABLE {ts}.schemas')
    con.execute(f'CREATE VIEW {ts}.schemas AS SELECT x.* FROM {ACCESS_SCHEMA}.schemas x WHERE NOT EXISTS '
                f"(SELECT 1 FROM {ACCESS_SCHEMA}.access a WHERE x.schema_name = 'ivoa' AND a.table_name = 'ivoa.obscore' AND NOT {sees('a.groups')})")


def unseal(con, ts):
    """The reverse of seal, for a catalog being changed in place.  Returns its labels, {table: groups}."""
    if not con.execute(f"SELECT count(*) FROM duckdb_tables() WHERE schema_name = '{ACCESS_SCHEMA}' AND table_name = 'tables'").fetchone()[0]:
        return {}
    access = {n: list(g) for n, g in con.execute(f'SELECT table_name, groups FROM {ACCESS_SCHEMA}.access').fetchall()}
    sealed = {r[0] for r in con.execute(f"SELECT table_name FROM duckdb_tables() WHERE schema_name = '{ACCESS_SCHEMA}'").fetchall()}
    for t in ('tables', 'columns', 'schemas'):
        if t not in sealed:
            continue                        # (schemas:  not in a catalog made before 13 December 2026)
        con.execute(f'DROP VIEW {ts}.{t}')
        con.execute(f'CREATE TABLE {ts}.{t} AS SELECT * FROM {ACCESS_SCHEMA}.{t}')
        con.execute(f'DROP TABLE {ACCESS_SCHEMA}.{t}')
    return access


def obscore_label(access, members):
    """
    The label ivoa.obscore itself takes:  when every image collection in it is
    private, the groups of them all, so that to anyone else it is not listed
    and the capabilities do not name it (security review of 12 December 2026,
    item 5);  None when any is public.  access is {table: groups}.
    """
    if not members or any(access.get(t) is None for t in members):
        return None
    return sorted({g for t in members for g in access[t]})


def write_markers(db, members, access):
    """
    Beside the catalog:  db.obscore lists the image collections of
    ivoa.obscore (the service's image search, links and cutouts read it);
    db.obscore.public lists the public ones, which decide whether the
    capabilities name ObsCore.  Without members, neither file.
    """
    for path, names in ((db + '.obscore', list(members)), (db + '.obscore.public', [t for t in members if access.get(t) is None])):
        if names or (path.endswith('.public') and members):
            with open(path + '.new', 'w') as f:
                f.write(''.join(n + '\n' for n in names))
            os.replace(path + '.new', path)
        elif os.path.exists(path):
            os.remove(path)


# ObsCore 1.1's columns (IVOA ObsCore, table 6), in its order:  name, type
# here, unit, utype, UCD, and what it is.  ivoa.obscore has every one of
# them;  one that an image table lacks is null there.
OBSCORE = [
    ('dataproduct_type', 'VARCHAR', '', 'ObsDataset.dataProductType', 'meta.code.class', 'Type of product:  image, cube, spectrum or timeseries'),
    ('calib_level', 'INTEGER', '', 'ObsDataset.calibLevel', 'meta.code;obs.calib', 'Calibration level, 0 to 4'),
    ('obs_collection', 'VARCHAR', '', 'DataID.collection', 'meta.id', 'Data collection'),
    ('obs_id', 'VARCHAR', '', 'DataID.observationID', 'meta.id', 'Observation identifier'),
    ('obs_publisher_did', 'VARCHAR', '', 'Curation.publisherDID', 'meta.ref.ivoid', 'Identifier of this product in this service'),
    ('access_url', 'VARCHAR', '', 'Access.reference', 'meta.ref.url', 'Address of the file'),
    ('access_format', 'VARCHAR', '', 'Access.format', 'meta.code.mime', 'File format'),
    ('access_estsize', 'BIGINT', 'kbyte', 'Access.size', 'phys.size;meta.file', 'File size'),
    ('target_name', 'VARCHAR', '', 'Target.name', 'meta.id;src', 'Target or field name'),
    ('s_ra', 'DOUBLE', 'deg', 'Char.SpatialAxis.Coverage.Location.Coord.Position2D.Value2.C1', 'pos.eq.ra',
     'Right ascension of the center (ICRS)'),
    ('s_dec', 'DOUBLE', 'deg', 'Char.SpatialAxis.Coverage.Location.Coord.Position2D.Value2.C2', 'pos.eq.dec',
     'Declination of the center (ICRS)'),
    ('s_fov', 'DOUBLE', 'deg', 'Char.SpatialAxis.Coverage.Bounds.Extent.diameter', 'phys.angSize;instr.fov',
     'Diameter of the circle that bounds the product'),
    ('s_region', 'VARCHAR', '', 'Char.SpatialAxis.Coverage.Support.Area', 'pos.outline;obs.field',
     'Footprint:  the four corners (ICRS)'),
    ('s_resolution', 'DOUBLE', 'arcsec', 'Char.SpatialAxis.Resolution.Refval.value', 'pos.angResolution', 'Angular resolution'),
    ('s_xel1', 'BIGINT', '', 'Char.SpatialAxis.numBins1', 'meta.number', 'Pixels along the first axis'),
    ('s_xel2', 'BIGINT', '', 'Char.SpatialAxis.numBins2', 'meta.number', 'Pixels along the second axis'),
    ('t_min', 'DOUBLE', 'd', 'Char.TimeAxis.Coverage.Bounds.Limits.StartTime', 'time.start;obs.exposure',
     'Start of the observation, MJD'),
    ('t_max', 'DOUBLE', 'd', 'Char.TimeAxis.Coverage.Bounds.Limits.StopTime', 'time.end;obs.exposure',
     'End of the observation, MJD'),
    ('t_exptime', 'DOUBLE', 's', 'Char.TimeAxis.Coverage.Support.Extent', 'time.duration;obs.exposure', 'Exposure time'),
    ('t_resolution', 'DOUBLE', 's', 'Char.TimeAxis.Resolution.Refval.value', 'time.resolution', 'Time resolution'),
    ('t_xel', 'BIGINT', '', 'Char.TimeAxis.numBins', 'meta.number', 'Elements along the time axis'),
    ('em_min', 'DOUBLE', 'm', 'Char.SpectralAxis.Coverage.Bounds.Limits.LoLimit', 'em.wl;stat.min', 'Shortest wavelength'),
    ('em_max', 'DOUBLE', 'm', 'Char.SpectralAxis.Coverage.Bounds.Limits.HiLimit', 'em.wl;stat.max', 'Longest wavelength'),
    ('em_res_power', 'DOUBLE', '', 'Char.SpectralAxis.Resolution.ResolPower.refVal', 'spect.resolution',
     'Spectral resolving power'),
    ('em_xel', 'BIGINT', '', 'Char.SpectralAxis.numBins', 'meta.number', 'Elements along the spectral axis'),
    ('o_ucd', 'VARCHAR', '', 'Char.ObservableAxis.ucd', 'meta.ucd', 'What the values measure'),
    ('pol_states', 'VARCHAR', '', 'Char.PolarizationAxis.stateList', 'meta.code;phys.polarization', 'Polarization states'),
    ('pol_xel', 'BIGINT', '', 'Char.PolarizationAxis.numBins', 'meta.number', 'Elements along the polarization axis'),
    ('facility_name', 'VARCHAR', '', 'Provenance.ObsConfig.Facility.name', 'meta.id;instr.tel', 'Telescope'),
    ('instrument_name', 'VARCHAR', '', 'Provenance.ObsConfig.Instrument.name', 'meta.id;instr', 'Instrument'),
]

# A served table is part of ivoa.obscore when it has these.
OBSCORE_NEEDS = ('obs_publisher_did', 'obs_collection', 'obs_id', 'dataproduct_type', 'calib_level',
                 'access_url', 'access_format', 's_ra', 's_dec', 's_fov', 's_region')

OBSCORE_ABOUT = ('The collections of images, cubes and spectra of this service as one table, in the columns of the IVOA '
                 'Observation Core data model (ObsCore 1.1).  One row for each image, cube or spectrum.')


def where_images(con, table):
    """
    " (255 images, most near RA 150.1, Dec 2.2)":  how many images a collection has, and a place that has some.

    The place is where the images crowd most:  the mean center of those in the fullest tenth of a degree.
    A person who is not told looks at M51 and concludes the service is empty.  Words only, so any trouble
    with them leaves them out and the catalog is made all the same.
    """
    try:
        n, at = con.execute(f'SELECT count(*), count(s_ra + s_dec) FROM main."{table}"').fetchone()
        if not at:
            return ''
        x, y, here = con.execute(f"""SELECT avg(s_ra), avg(s_dec), count(*) AS here FROM main."{table}"
                                     WHERE s_ra IS NOT NULL AND s_dec IS NOT NULL
                                     GROUP BY floor(s_ra * 10), floor(s_dec * 10)
                                     ORDER BY here DESC, 1, 2 LIMIT 1""").fetchone()
        return f" ({n:,} image{'' if n == 1 else 's'}, {'most' if 2 * here > n else 'some'} near RA {x:.2f}, Dec {y:.2f})"
    except Exception:
        return ''


def obscore_view(con, ts, members, ra, dec, index, tindex, private=()):
    """
    ivoa.obscore:  every image table's ObsCore columns as one view, and its
    entries in TAP_SCHEMA.  `members` is [(table, its column names)].

    Beside the standard's columns the view carries the ones the service
    searches by (the center as it is indexed, the index, the unit vector),
    so that a cone search and a search by footprint (TAP/footprint.py) work
    on it as on the tables themselves, and which header-data unit of its
    file an image is (hdu), which a cutout needs.  They are not principal columns.
    """
    extras = [c for c in [ra, dec] + ([index] if index else []) + list(UNIT_VECTOR) + ['hdu']      # (hdu:  for cutouts)
              if all(c in have for _, have in members)]

    def select(table, have):
        # TRY_CAST:  a value that is not of the standard's type is null, where CAST failed every query
        # that read the column, for every collection in the view.
        cols = [(f'TRY_CAST("{n}" AS {t})' if n in have else f'CAST(NULL AS {t})') + f' AS "{n}"' for n, t, *_ in OBSCORE]
        # Which table a row is of:  a cube's or a spectral image's spectral axis and companion planes
        # are in its own table (a few kilobytes a row, not for every SELECT * of this view).
        own = [f"'{table}' AS aiab_table"]
        return 'SELECT ' + ', '.join(cols + [quoted(c) for c in extras] + own) + f' FROM main."{table}"'

    con.execute('CREATE SCHEMA ivoa')
    con.execute('CREATE VIEW ivoa.obscore AS ' + ' UNION ALL '.join(select(t, have) for t, have in members))

    con.execute(f"INSERT INTO {ts}.schemas VALUES ('ivoa', NULL, 'Tables of the IVOA data models.', 3)")
    con.execute(f'INSERT INTO {ts}.tables VALUES (?, ?, ?, ?, ?, ?)',
                ['ivoa', 'ivoa.obscore', 'view', 'obscore:ObsDataset',
                 OBSCORE_ABOUT + '  From:  ' + (', '.join(t + where_images(con, t) for t, _ in members if t not in private) or 'collections not listed')
                 + '.', tindex])     # (a private collection is not named to everyone)

    standard = {n: rest for n, *rest in OBSCORE}
    names = [t for t, _ in members]

    for i, (cname, ctype) in enumerate((r[0], r[1]) for r in con.execute('DESCRIBE ivoa.obscore').fetchall()):
        dtype, fmt = tap_type(ctype)
        if dtype == 'char':
            # As wide as the widest of the PUBLIC tables it is made of, and never less than a floor.  A
            # private collection's widths do not count at all:  rounded up to a power of two, as they
            # were, they still changed the public listing when a private collection came (review of
            # 13 December 2026).  The floor is room for a private one's values in fixed-width output;
            # with no public collection the listing is for its groups alone, and every width counts.
            def widest(among):
                if not among:
                    return 0
                return con.execute(f"SELECT max(TRY_CAST(replace(format, 's', '') AS INTEGER)) FROM {ts}.columns "
                                   f"WHERE column_name = ? AND datatype = 'char' AND table_name IN ({', '.join('?' for _ in among)})",
                                   [cname] + among).fetchone()[0] or 0
            open_to_all = [t for t in names if t not in private]
            floor = 512 if cname in ('s_region', 'access_url') else 128 if cname in ('obs_publisher_did', 'obs_id', 'target_name', 'obs_title') else 64
            fmt = f'{max(widest(open_to_all or names), floor)}s'
        if cname in (ra, dec, 's_ra', 's_dec'):
            fmt = '14.8f'
        if cname in standard:
            _, unit, utype, ucd, description = standard[cname]
            row = [description, 'obscore:' + utype, unit, ucd, 1, 1]
        elif cname == 'aiab_table':
            row = ['The table of this service the row is of', None, '', 'meta.id;meta.table', 0, 0]
        else:
            row = con.execute(f'SELECT description, utype, unit, ucd, 0, 0 FROM {ts}.columns '
                              f'WHERE table_name = ? AND column_name = ?',
                              [([t for t in names if t not in private] or names)[0], cname]).fetchone()      # a public member's words, if there is one
        con.execute(f'INSERT INTO {ts}.columns VALUES (?, ?, ?, NULL, NULL, NULL, ?, ?, ?, ?, 0, ?, ?, ?, ?)',
                    ['ivoa.obscore', cname, dtype] + list(row) + [fmt, i + 1])


def tap_type(duck_type):
    """(TAP_SCHEMA datatype, output format) for a DuckDB column type."""

    t = duck_type.upper()

    if t.startswith('DECIMAL') or t in ('DOUBLE', 'FLOAT', 'REAL'):
        return 'double', '22.14e'

    if t in ('BIGINT', 'UBIGINT', 'UINTEGER', 'HUGEINT'):
        return 'long', '20d'

    if t in ('INTEGER', 'SMALLINT', 'TINYINT', 'USMALLINT', 'UTINYINT', 'BOOLEAN'):
        return 'int', '11d'

    return 'char', None


STATUS_WORD = 'TAPC'


def say(name, path, served, why='', warnings=()):
    """One line a table for whoever watches the service: TAPC + JSON, on standard error."""
    import json
    print(STATUS_WORD + ' ' + json.dumps({'table': name, 'path': path, 'served': served, 'why': why,
                                          'warnings': list(warnings)}, separators=(',', ':')),
          file=sys.stderr, flush=True)


def check_index(con, path, ra, dec, index):
    """
    Can searches on these files be trusted?  The service finds rows by the
    index column alone, so files whose index does not match their positions
    give wrong answers with no error.  Files made by make_parquet_catalog.py
    are right by construction; this is for files that reach the folder some
    other way.  It reads little: the footers, and the first rows of up to
    eight files.

    Raises ValueError if the index is wrong.  Returns warnings for what
    makes searches slow but not wrong.
    """
    warnings = []

    try:
        groups = con.execute(
            'SELECT file_name, row_group_id, TRY_CAST(stats_min AS BIGINT), TRY_CAST(stats_max AS BIGINT) '
            'FROM parquet_metadata(?) WHERE path_in_schema = ? ORDER BY 1, 2', [path, index]).fetchall()
    except Exception as e:
        groups = []
        warnings.append(f'the files\' statistics could not be read ({e})')

    if groups:
        if any(lo is None or hi is None for _, _, lo, hi in groups):
            warnings.append(f'some row groups have no statistics for {index}, so searches cannot skip them')
        else:
            back = sum(1 for (f0, _, _, hi0), (f1, _, lo1, _) in zip(groups, groups[1:]) if f0 == f1 and lo1 < hi0)
            if back:
                warnings.append(f'the rows are not in {index} order ({back} of {len(groups)} row groups overlap '
                                'the one before), so searches will be slow')

    try:
        import numpy as np
        from astropy import units as u
        from astropy_healpix import lonlat_to_healpix
    except ImportError:
        warnings.append('the index could not be checked against the positions (no HEALPix library here)')
        return warnings

    files = [r[0] for r in con.execute('SELECT file FROM glob(?) ORDER BY 1', [path]).fetchall()]
    step = max(1, len(files) // 8)
    checked = wrong = 0
    for f in files[::step][:8]:
        rows = con.execute(f'SELECT "{ra}", "{dec}", "{index}" FROM read_parquet(?) '
                           f'WHERE "{ra}" IS NOT NULL AND "{dec}" IS NOT NULL LIMIT 2000', [f]).fetchnumpy()
        if not len(rows[ra]):
            continue
        right = lonlat_to_healpix(np.asarray(rows[ra], dtype=float) * u.deg, np.asarray(rows[dec], dtype=float) * u.deg,
                                  2 ** 29, order='nested')
        checked += len(rows[ra])
        wrong += int(np.sum(np.asarray(right, dtype=np.int64) != np.asarray(rows[index], dtype=np.int64)))
    if wrong:
        raise ValueError(f'the {index} column does not match the positions ({wrong:,} of {checked:,} rows looked at); '
                         'searches would give wrong answers')
    return warnings


def drop_missing(args):
    """
    Take out of the catalog the tables whose files are gone, and nothing
    else:  a copy of the catalog is changed and put in its place.  For the
    moment a query has met such a table (TAP/duckdbsupport.py):  making the
    whole catalog again reads every file's footer and takes half a minute,
    and the query waits for it;  this lists each table's folder and takes a
    second or two.  The next full run puts right anything else that changed.
    Returns the names taken out.
    """
    import shutil
    if not os.path.exists(args.db):
        return []
    ts = args.tap_schema
    tmp = args.db + '.dropping'
    shutil.copyfile(args.db, tmp)
    con = duckdb.connect(tmp)
    try:
        if args.init_sql_file:
            for stmt in open(args.init_sql_file).read().split(';'):
                if stmt.strip():
                    con.execute(stmt)
        gone = []
        con.execute('SET VARIABLE aiab_all = true')
        folders = open_paths(con)
        access = unseal(con, ts)
        for name, sql in con.execute("SELECT view_name, sql FROM duckdb_views() WHERE schema_name = 'main' AND NOT internal").fetchall():
            m = re.search(r"read_parquet\('([^']+)'\)", sql or '')
            where = folders[name][0] if name in folders else m.group(1) if m else None
            if where and not con.execute('SELECT count(*) FROM glob(?)', [where]).fetchone()[0]:
                gone.append((name, where))
        if not gone:
            return []
        for name, path in gone:
            con.execute(f'DROP VIEW IF EXISTS main."{name}"')
            for t in ('tables', 'columns'):
                con.execute(f'DELETE FROM {ts}.{t} WHERE table_name = ?', [name])
            print(f'dropped {name}: no files at {path}', file=sys.stderr)
            say(name, path, False, 'its files are gone')

        # The image collections together, made again from the ones that are left.
        marker = args.db + '.obscore'
        members = [t for t in (open(marker).read().split() if os.path.exists(marker) else []) if t not in {n for n, _ in gone}]
        had = con.execute("SELECT count(*) FROM duckdb_views() WHERE schema_name = 'ivoa'").fetchone()[0]
        if had:
            con.execute('DROP SCHEMA IF EXISTS ivoa CASCADE')
            for t in ('schemas', 'tables', 'columns'):
                key = 'schema_name' if t == 'schemas' else 'table_name'
                con.execute(f"DELETE FROM {ts}.{t} WHERE {key} IN ('ivoa', 'ivoa.obscore')")
            images = []
            for t in members:
                cols = {r[0] for r in con.execute("SELECT column_name FROM duckdb_columns() WHERE schema_name = 'main' AND table_name = ?", [t]).fetchall()}
                if cols and all(c in cols for c in OBSCORE_NEEDS):
                    images.append((t, cols))
            if images:
                tindex = (con.execute(f'SELECT max(table_index) FROM {ts}.tables').fetchone()[0] or 0) + 1
                obscore_view(con, ts, images, args.racol, args.deccol, (args.require_column or [None])[0], tindex, access)
            members = [t for t, _ in images]
        labels = {n: g for n, g in access.items() if n not in {m for m, _ in gone} and n != 'ivoa.obscore'}
        shut = obscore_label(labels, members) if had else access.get('ivoa.obscore')
        seal(con, ts, dict(labels, **({'ivoa.obscore': shut} if shut is not None else {})),
             {n: f for n, f in folders.items() if n not in {m for m, _ in gone}} if folders else None, args.db)
        con.execute('CHECKPOINT')
    finally:
        con.close()
        if not locals().get('gone'):
            for leftover in (tmp, tmp + '.wal'):
                if os.path.exists(leftover):
                    os.remove(leftover)
    os.replace(tmp, args.db)
    if os.path.exists(args.db + '.files'):
        os.remove(args.db + '.files')               # what is served is no longer what the last full run listed
    if had:
        write_markers(args.db, members, labels)
    print('dropped from ' + args.db + ': ' + ', '.join(n for n, _ in gone))
    return [n for n, _ in gone]


def main():

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--db', required=True, help='DuckDB database file to create (overwritten).')
    p.add_argument('--table', action='append', default=[], metavar='NAME=PARQUET',
                   help='Table name and Parquet path or glob.  Repeat for more tables.')
    p.add_argument('--discover', metavar='PREFIX',
                   help='Also serve every folder of Parquet files directly under this '
                        'directory or URL prefix, as a table named after the folder.')
    p.add_argument('--require-column', action='append', default=[], metavar='COL',
                   help='Column a discovered folder must have besides the position columns '
                        '(the spatial index column).  Repeatable.')
    p.add_argument('--no-index-check', action='store_true',
                   help='Do not check the index column of each table against its positions.')
    p.add_argument('--if-changed', action='store_true',
                   help='Do nothing if the tables and their files are unchanged since the last run.')
    p.add_argument('--drop-missing', action='store_true',
                   help='Only take out of the existing catalog the tables whose files are gone, which is quick.')
    p.add_argument('--describe', action='append', default=[], metavar='NAME=TEXT',
                   help='Description for a table.')
    p.add_argument('--racol', default='ra')
    p.add_argument('--deccol', default='dec')
    p.add_argument('--tap-schema', default='tap_schema')
    p.add_argument('--init-sql-file', help='SQL to run first (e.g. LOAD httpfs; CREATE SECRET ...).')
    args = p.parse_args()

    if args.drop_missing:
        drop_missing(args)
        return

    if not args.table and not args.discover:
        p.error('give at least one --table, or --discover')

    tmp = args.db + '.new'
    if os.path.exists(tmp):
        os.remove(tmp)

    con = duckdb.connect(tmp)

    if args.init_sql_file:
        for stmt in open(args.init_sql_file).read().split(';'):
            if stmt.strip():
                con.execute(stmt)

    # This tool sees every table, private ones too, to check and measure them.
    con.execute('SET VARIABLE aiab_all = true')

    def files_of(pattern):
        return [r[0] for r in con.execute('SELECT file FROM glob(?) ORDER BY 1', [pattern]).fetchall()]

    # (name, glob, discovered)
    tables = [tuple(spec.split('=', 1)) + (False,) for spec in args.table]

    if args.discover:
        prefix = args.discover if args.discover.endswith('/') else args.discover + '/'
        covered = [path for _, path, _ in tables]
        folders = sorted({f[len(prefix):].split('/', 1)[0] for f in files_of(prefix + '*/*.parquet')})

        for folder in folders:
            if any(path.startswith(prefix + folder + '/') for path in covered):
                continue
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', folder):
                print(f'skipped {prefix}{folder}/: the folder name cannot be a table name', file=sys.stderr)
                say(folder, prefix + folder + '/', False, 'the folder name cannot be a table name')
                continue
            if any(folder.lower() == name.lower() for name, _, _ in tables):
                print(f'skipped {prefix}{folder}/: a table named {folder} already exists', file=sys.stderr)
                continue
            tables.append((folder, prefix + folder + '/*.parquet', True))

    # The labels of private tables, {table: groups};  a label that cannot be
    # read is {table: None}, and that table is not served at all.
    access = {}
    if args.discover:
        for f in files_of(prefix + '*/' + ACCESS_FILE):
            folder = f[len(prefix):].split('/', 1)[0]
            try:
                access[folder] = parse_access(con.execute('SELECT content FROM read_text(?)', [f]).fetchone()[0])
            except Exception as e:
                print(f'{folder}: its label {f} cannot be read ({e}), so it is not served', file=sys.stderr)
                access[folder] = None
    # And a table named with --table, from a label in its files' folder (until 12 December 2026 such
    # a label was ignored and the table served to everyone:  security review, item 5).
    for name, path, discovered in tables:
        if discovered:
            continue
        # Its label is the one in its own files' folder, whatever a folder of the table's name may say:
        # 'alias=.../secret/*.parquet' took the label of a folder called alias, if there was one, and
        # opened secret's files to alias's groups (found by a reviewer that was not Claude, 14 December 2026).
        access.pop(name, None)
        # (A pattern, not the name itself:  on S3 a glob of a plain name answers the name whether or
        # not the file is there, which on 12 December stopped every table being served.)
        found, groups = explicit_label(path, files_of, lambda f: con.execute('SELECT content FROM read_text(?)', [f]).fetchone()[0])
        if found:
            access[name] = groups
            if groups is None:
                print(f'{name}: its label cannot be looked for or read, so it is not served', file=sys.stderr)

    # A label whose proprietary period is over is no label:  the table is public from here on.  (And the
    # run's signature below changes with it, so the catalog is made again when the date comes.)
    for name in [n for n, g in access.items() if g == ENDED]:
        print(f'{name}: its private period has ended;  it is public')
        del access[name]

    # What is being served: the tables and every file behind them.
    # Sizes, row counts and column types come from each file's footer, so
    # a file replaced under the same name is noticed too.
    def footers_of(pattern):
        try:
            sizes = con.execute('SELECT file_name, num_rows, file_size_bytes, footer_size '
                                'FROM parquet_file_metadata(?) ORDER BY 1', [pattern]).fetchall()
            schema = con.execute("SELECT file_name, md5(string_agg(name || ':' || coalesce(type, '') || ':' || "
                                 "coalesce(logical_type, ''), ',' ORDER BY column_id)) "
                                 'FROM parquet_schema(?) GROUP BY 1 ORDER BY 1', [pattern]).fetchall()
            # What the columns mean is served too, so a change to it counts.
            meta = con.execute('SELECT file_name, md5(string_agg(md5(key) || md5(value), \',\' ORDER BY key)) '
                               'FROM parquet_kv_metadata(?) GROUP BY 1 ORDER BY 1', [pattern]).fetchall()
            return sizes, schema, meta
        except Exception as e:
            return str(e)

    listing = [(name, path, files_of(path), footers_of(path)) for name, path, _ in tables]
    # (and what this tool makes of them:  raise the number when that changes.)
    signature = hashlib.sha256((repr(listing) + repr(sorted(access.items())) + ' made:7').encode()).hexdigest()
    signature_file = args.db + '.files'

    if (args.if_changed and os.path.exists(args.db) and os.path.exists(signature_file)
            and open(signature_file).read().strip() == signature):
        con.close()
        os.remove(tmp)
        return

    ts = args.tap_schema
    descriptions = dict(d.split('=', 1) for d in args.describe)

    con.execute(f'CREATE SCHEMA {ts}')
    con.execute(f"""CREATE TABLE {ts}.schemas (schema_name VARCHAR, utype VARCHAR,
                    description VARCHAR, schema_index INTEGER)""")
    con.execute(f"""CREATE TABLE {ts}.tables (schema_name VARCHAR, table_name VARCHAR,
                    table_type VARCHAR, utype VARCHAR, description VARCHAR, table_index INTEGER)""")
    con.execute(f"""CREATE TABLE {ts}.columns (table_name VARCHAR, column_name VARCHAR,
                    datatype VARCHAR, arraysize VARCHAR, xtype VARCHAR, "size" INTEGER,
                    description VARCHAR, utype VARCHAR, unit VARCHAR, ucd VARCHAR,
                    indexed INTEGER, principal INTEGER, std INTEGER, format VARCHAR,
                    column_index INTEGER)""")
    con.execute(f"""CREATE TABLE {ts}.keys (key_id VARCHAR, from_table VARCHAR,
                    target_table VARCHAR, utype VARCHAR, description VARCHAR)""")
    con.execute(f"""CREATE TABLE {ts}.key_columns (key_id VARCHAR, from_column VARCHAR,
                    target_column VARCHAR)""")

    con.execute(f"INSERT INTO {ts}.schemas VALUES ('main', NULL, 'Catalogs served from Parquet files.', 1)")
    con.execute(f"INSERT INTO {ts}.schemas VALUES ('{ts}', NULL, 'Standard TAP schema description tables.', 2)")

    tindex = 0
    ra, dec = args.racol, args.deccol
    images = []         # the tables that are image collections

    # What was found of each table last time, kept beside the catalog and used again while the table's
    # files are the same:  the check of its index and the widths of its text columns, which read the
    # files and are most of the time a catalog takes to make (17 of 25 s for eleven tables, seen 11
    # December 2026).  So when one table comes or goes, the others cost a listing and no more.
    kept_file = args.db + '.checked'
    same = {name: hashlib.sha256(repr((path, files, footers, ra, dec, args.require_column, args.no_index_check, 'made:1'))
                                 .encode()).hexdigest() for name, path, files, footers in listing}
    try:
        kept = json.load(open(kept_file))
    except (OSError, ValueError):
        kept = {}
    keep = {}
    folders_served = {}         # {table: (path, private)} of the tables served, for the wall
    series = {}                 # {table: its time-series descriptor, JSON} of the catalogs of detections
    astro = {}                  # {table: its astrometry descriptor, JSON} (TAP/astrometry.py)

    for name, path, discovered in tables:

        try:
            if name in access and access[name] is None:
                raise UnreadableLabel('its access label cannot be read, so it is not served')
            have = {c[0] for c in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{path}')").fetchall()}

            missing = [c for c in [ra, dec] + args.require_column if c not in have]
            if missing:
                raise ValueError('no column ' + ', '.join(missing))

            clash = [c for c in UNIT_VECTOR if c in have]
            if clash:
                raise ValueError('columns named ' + ', '.join(clash) + ' clash with the ones the service adds')

            # A private table's rows are only for a connection that may see them.
            guard = f'\n                WHERE {sees(groups_sql(access[name]))}' if access.get(name) is not None else ''
            # And its files are not named in the view, but in a variable only its people's connections have
            # (the wall, above);  this tool's own has every one.
            source = f"'{path}'"
            if access.get(name) is not None:
                con.execute(f"SET VARIABLE {path_variable(name)} = '" + path.replace("'", "''") + "'")
                source = f"coalesce(getvariable('{path_variable(name)}'), '{stand_in(con, args.db, name, path)}')"
            con.execute(f"""CREATE VIEW {name} AS
                SELECT *,
                       cos(radians({dec})) * cos(radians({ra})) AS {UNIT_VECTOR[0]},
                       cos(radians({dec})) * sin(radians({ra})) AS {UNIT_VECTOR[1]},
                       sin(radians({dec}))                      AS {UNIT_VECTOR[2]}
                FROM read_parquet({source}){guard}""")

            cols = con.execute(f'DESCRIBE {name}').fetchall()

            # The index is checked only where the service is told which column it is.
            warnings = []
            known = kept.get(name) if isinstance(kept.get(name), dict) and kept[name].get('same') == same.get(name) else None
            if known:
                warnings = list(known.get('warnings') or [])
                for w in warnings:
                    print(f'warning: {path}: {w}', file=sys.stderr)
            elif args.require_column and not args.no_index_check:
                try:
                    warnings = check_index(con, path, ra, dec, args.require_column[0])
                except ValueError:
                    if discovered:
                        raise
                    # A table the operator named is served as asked, but not quietly.
                    import traceback
                    warnings = [traceback.format_exc().strip().splitlines()[-1].replace('ValueError: ', '')]
                for w in warnings:
                    print(f'warning: {path}: {w}', file=sys.stderr)

            # Units and descriptions, from the first file that carries them.
            row = con.execute('SELECT value FROM parquet_kv_metadata(?) WHERE key = ? ORDER BY file_name LIMIT 1',
                              [path, votable_metadata.CONTENT_KEY.encode()]).fetchone()
            about_table, about = votable_metadata.parse(bytes(row[0]).decode('utf-8', 'replace')) if row else ('', {})

            # A catalog of detections marked as time series (TIMESERIES-DESIGN.md):  which columns are
            # time, values and quality, checked against the table's own;  listed in aiab.timeseries.
            row = con.execute('SELECT value FROM parquet_kv_metadata(?) WHERE key = ? ORDER BY file_name LIMIT 1',
                              [path, b'aiab.timeseries']).fetchone()
            if row:
                from TAP import timeseries as tsm
                try:
                    series[name] = json.dumps(tsm.check_descriptor(json.loads(bytes(row[0]).decode('utf-8', 'replace')), have),
                                              separators=(',', ':'))
                except (ValueError, tsm.LightCurveError) as e:
                    warnings.append(f'its time-series descriptor is not used:  {e}')
                    print(f'warning: {path}: its time-series descriptor is not used:  {e}', file=sys.stderr)

            # How good its positions are, when, and how its objects move (XMATCH-DESIGN.md);  listed in aiab.astrometry.
            row = con.execute('SELECT value FROM parquet_kv_metadata(?) WHERE key = ? ORDER BY file_name LIMIT 1',
                              [path, b'aiab.astrometry']).fetchone()
            if row:
                from TAP import astrometry as asm
                try:
                    astro[name] = json.dumps(asm.check_descriptor(json.loads(bytes(row[0]).decode('utf-8', 'replace')), have),
                                             separators=(',', ':'))
                except (ValueError, asm.AstrometryError) as e:
                    warnings.append(f'its astrometry descriptor is not used:  {e}')
                    print(f'warning: {path}: its astrometry descriptor is not used:  {e}', file=sys.stderr)

            # String widths from a sample, so fixed-width (IPAC) output has room.
            strcols = [c[0] for c in cols if tap_type(c[1])[0] == 'char']
            widths = {}
            if known and set(known.get('widths') or {}) == set(strcols):
                widths = {c: int(w) for c, w in known['widths'].items()}
            elif strcols:
                exprs = ', '.join(f'max(length(CAST({quoted(c)} AS VARCHAR)))' for c in strcols)
                row = con.execute(f'SELECT {exprs} FROM (SELECT * FROM {name} LIMIT 20000)').fetchone()
                widths = {c: int((w or 1) * 1.5) + 2 for c, w in zip(strcols, row)}

        except Exception as e:
            # A folder someone uploaded must not be able to stop the service;
            # a table the operator named must not go missing silently.  But one whose label cannot be read
            # is left out and the run goes on:  stopping left the catalog in force as it was, with the table
            # in it as it stood before its label, which may be public (found by a reviewer that was not
            # Claude, 14 December 2026).
            if not discovered and not isinstance(e, UnreadableLabel):
                raise
            # (Quoted, and never the reason a run stops:  a folder called "select" could not be made a
            # view, and then could not be dropped either, which stopped every run while it was there.)
            try:
                con.execute(f'DROP VIEW IF EXISTS "{name}"')
            except Exception:
                pass
            print(f'skipped {path}: {e}', file=sys.stderr)
            say(name, path, False, str(e))
            continue

        keep[name] = {'same': same.get(name), 'warnings': warnings, 'widths': widths}
        folders_served[name] = (path, access.get(name) is not None)
        tindex += 1
        con.execute(f'INSERT INTO {ts}.tables VALUES (?, ?, ?, NULL, ?, ?)',
                    ['main', name, 'table', descriptions.get(name, about_table), tindex])

        for i, c in enumerate(cols):
            cname, ctype = c[0], c[1]
            dtype, fmt = tap_type(ctype)
            if dtype == 'char':
                fmt = f'{widths[cname]}s'
            if cname in (ra, dec):
                fmt = '14.8f'
            principal = 0 if cname in UNIT_VECTOR else 1
            known = about.get(cname, {})
            if cname in UNIT_VECTOR:
                known = {'description': f'{cname[-1]} component of the unit vector of (ra, dec); computed by the service'}
            con.execute(f'INSERT INTO {ts}.columns VALUES (?, ?, ?, NULL, NULL, NULL, ?, ?, ?, ?, ?, ?, 0, ?, ?)',
                        [name, cname, dtype, known.get('description', ''), known.get('utype'),
                         known.get('unit', ''), known.get('ucd'), 0, principal, fmt, i + 1])

        if all(c in have for c in OBSCORE_NEEDS):
            images.append((name, {c[0] for c in cols}))

        print(f'{name}: {len(cols)} columns from {path}' + ('  (discovered)' if discovered else ''))
        say(name, path, True, '', warnings)

    # The image collections together, under the name a client looks for.
    if images:
        try:
            tindex += 1
            obscore_view(con, ts, images, ra, dec, (args.require_column or [None])[0], tindex,
                         {n for n, g in access.items() if g is not None})
            print('ivoa.obscore: ' + ', '.join(t for t, _ in images))
        except Exception as e:
            # The tables themselves are served all the same.
            con.execute('DROP SCHEMA IF EXISTS ivoa CASCADE')
            for t in ('schemas', 'tables', 'columns'):
                key = 'schema_name' if t == 'schemas' else 'table_name'
                con.execute(f"DELETE FROM {ts}.{t} WHERE {key} IN ('ivoa', 'ivoa.obscore')")
            images = []
            print(f'no ivoa.obscore: {e}', file=sys.stderr)

    for i, t in enumerate(['schemas', 'tables', 'columns', 'keys', 'key_columns']):
        con.execute(f'INSERT INTO {ts}.tables VALUES (?, ?, ?, NULL, ?, ?)',
                    [ts, f'{ts}.{t}', 'table', f'TAP_SCHEMA {t}', tindex + i + 1])

        # TAP_SCHEMA describes itself too (TAP 1.1, section 4):  a client, or a
        # validator, that asks what columns tap_schema.tables has gets an answer.
        for j, (cname, ctype) in enumerate((r[0], r[1]) for r in con.execute(f'DESCRIBE {ts}.{t}').fetchall()):
            dtype, fmt = tap_type(ctype)
            if dtype == 'char':
                fmt = '256s' if cname == 'description' else '64s'
            con.execute(f'INSERT INTO {ts}.columns VALUES (?, ?, ?, NULL, NULL, NULL, ?, NULL, ?, NULL, 0, 1, 1, ?, ?)',
                        [f'{ts}.{t}', cname, dtype, TAP_SCHEMA_COLUMNS.get((t, cname), ''), '', fmt, j + 1])

    # The listings, per connection.  Only labels of tables served count.
    served = {r[0] for r in con.execute(f"SELECT table_name FROM {ts}.tables WHERE schema_name = 'main'").fetchall()}
    labels = {n: g for n, g in access.items() if g is not None and n in served}
    shut = obscore_label(labels, [t for t, _ in images])
    seal(con, ts, dict(labels, **({'ivoa.obscore': shut} if shut is not None else {})), folders_served, args.db)
    con.execute(f'CREATE OR REPLACE TABLE {ACCESS_SCHEMA}.timeseries (table_name VARCHAR, descriptor VARCHAR)')
    for name, d in sorted(series.items()):
        if name in served:
            con.execute(f'INSERT INTO {ACCESS_SCHEMA}.timeseries VALUES (?, ?)', [name, d])
    con.execute(f'CREATE OR REPLACE TABLE {ACCESS_SCHEMA}.astrometry (table_name VARCHAR, descriptor VARCHAR)')
    for name, d in sorted(astro.items()):
        if name in served:
            con.execute(f'INSERT INTO {ACCESS_SCHEMA}.astrometry VALUES (?, ?)', [name, d])

    con.close()
    old_stand_ins(args.db)

    # Into place in one step: a reader has either the old file or the new one.
    os.replace(tmp, args.db)
    if os.path.exists(tmp + '.wal'):
        os.remove(tmp + '.wal')
    try:
        with open(kept_file + '.tmp', 'w') as f:
            json.dump(keep, f)
        os.replace(kept_file + '.tmp', kept_file)
    except OSError:
        pass                            # only the next run's time is lost
    with open(signature_file, 'w') as f:
        f.write(signature + '\n')

    # Whether the service has ivoa.obscore, for the capabilities document,
    # which is written without opening the database (TAP/obscore.py).
    write_markers(args.db, [t for t, _ in images], labels)

    print(f'wrote {args.db}')


if __name__ == '__main__':
    main()
