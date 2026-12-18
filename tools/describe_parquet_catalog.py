#!/usr/bin/env python
# Copyright (c) 2020, Caltech IPAC.
# This code is released with a BSD 3-clause license. License information is at
#   https://github.com/Caltech-IPAC/nexsciTAP/blob/master/LICENSE

"""
Add column units and descriptions to a catalog that is already converted.

    describe_parquet_catalog.py INPUT OUTPUT_DIR [--schema FILE] [--description TEXT]
                                [--rename OLD=NEW ...]

INPUT is the catalog's folder of Parquet files (a local directory, or an
s3:// prefix DuckDB can read), as make_parquet_catalog.py wrote it.  Each file
is written again under the same name in OUTPUT_DIR with the same rows, in the
same order and the same row groups, and with the metadata recorded in it;
copy the files over the old ones and the service shows the units and
descriptions at its next look.  Nothing about the data changes, so a file can
replace its old version at any moment, one at a time.

Parquet keeps a file's metadata in its footer, which cannot be changed
without writing the file again; that is all this does.

FILE is the CSV make_parquet_catalog.py takes for --schema: a header, a
column of names, and any of unit, ucd, utype, description.  A type column is
ignored here, since the data is not touched.  Columns FILE does not list keep
whatever the files already say about them.

--row-group writes the same rows in the same order in row groups of another
size: "auto" is the size make_parquet_catalog.py now chooses from the table's
width, which is how a wide catalog converted before that rule is put right.

--rename gives a column another name, taking what the files say about it
along; FILE, if given, speaks of the new names.  It is how a column that an
earlier conversion renamed out of the way (z_in, say) gets its own name back.
"""

import argparse
import os
import re
import sys

import duckdb
import votable_metadata
from make_parquet_catalog import META_MOST, clean, lit, q, read_schema, row_group_size, tidy, tidy_meta


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('input', help='folder of Parquet files')
    p.add_argument('output_dir')
    p.add_argument('--schema', metavar='FILE')
    p.add_argument('--row-group', metavar='N|auto', default=None,
                   help='rows in a row group: a number, or "auto" for the size the converter would choose '
                        'for a table this wide (default: keep each file\'s own)')
    p.add_argument('--rename', metavar='OLD=NEW', action='append', default=[],
                   help='give a column another name; may be repeated')
    p.add_argument('--astrometry', metavar='FILE', default=None,
                   help='a JSON astrometry descriptor to give the table (TAP/astrometry.py);  without it, '
                        'the one the files have is kept')
    p.add_argument('--description', default=None, help='what the table is (default: keep what the files say)')
    args = p.parse_args()

    con = duckdb.connect()
    con.execute('SET preserve_insertion_order = true')

    if not args.schema and not args.rename and args.description is None and not args.row_group and not args.astrometry:
        sys.exit('Nothing to do: give --schema, --rename, --row-group, --description or --astrometry.')
    if args.row_group and args.row_group != 'auto' and not args.row_group.isdigit():
        sys.exit('--row-group takes a number or "auto"')
    _, declared = read_schema(args.schema) if args.schema else ({}, {})
    declared = {name.lower(): meta for name, meta in declared.items()}
    renames = dict(pair.split('=', 1) for pair in args.rename if '=' in pair)
    if len(renames) != len(args.rename):
        sys.exit('--rename takes OLD=NEW')

    prefix = args.input.rstrip('/')
    files = [r[0] for r in con.execute('SELECT file FROM glob(?) ORDER BY 1', [prefix + '/*.parquet']).fetchall()]
    if not files:
        sys.exit(f'No Parquet files in {args.input}')
    if os.path.abspath(args.output_dir) == os.path.abspath(prefix):
        sys.exit('OUTPUT_DIR must not be the input folder.')
    os.makedirs(args.output_dir, exist_ok=True)

    # A folder's name, a file's and a column's go into the SQL as text and as names, quotes doubled (lit and q):
    # a catalog placed in the bucket by hand need not have the names the converter would have given it.
    pattern = lit(prefix + '/*.parquet')
    cols = [(r[0], r[1]) for r in con.execute(f'DESCRIBE SELECT * FROM read_parquet({pattern})').fetchall()]
    have = [c for c, _ in cols]
    for old, new in renames.items():
        if old not in have:
            sys.exit(f'No column "{old}" to rename.  Columns: ' + ', '.join(have))
        if old in ('ra', 'dec', 'hpx29') or old.startswith('aiab_'):
            sys.exit(f'"{old}" is a column the searches depend on and keeps its name.')
        if new in ('ra', 'dec', 'hpx29') or new.startswith('aiab_'):
            sys.exit(f'"{new}" cannot be a column name here.')
        if not re.fullmatch(r'[a-z][a-z0-9_]*', new) or clean(new) != new:
            sys.exit(f'"{new}" is not a plain ADQL name (a letter first, then letters, digits and underscores, '
                     f'and not a word ADQL keeps for itself);  "{clean(new)}" would do.')
        if new in have or list(renames.values()).count(new) > 1:
            sys.exit(f'There is already a column "{new}".')
    select = '*' + (' RENAME (' + ', '.join(f'{q(o)} AS {q(n)}' for o, n in renames.items()) + ')' if renames else '')
    cols = [(renames.get(c, c), t) for c, t in cols]

    # What the files say already, which the schema file adds to or replaces.
    row = con.execute('SELECT value FROM parquet_kv_metadata(?) WHERE key = ? ORDER BY file_name LIMIT 1',
                      [files[0], votable_metadata.CONTENT_KEY.encode()]).fetchone()
    was_table, was = votable_metadata.parse(bytes(row[0]).decode('utf-8', 'replace')) if row else ('', {})
    was = {renames.get(c, c): m for c, m in was.items()}

    meta = {c: tidy_meta({**was.get(c, {}), **declared.get(c.lower(), {})}) for c, _ in cols}
    for pos in ('ra', 'dec'):
        if pos in meta:
            meta[pos].setdefault('unit', 'deg')
    if 'hpx29' in meta:
        meta['hpx29'].setdefault('description', 'Nested HEALPix index of (ra, dec) at order 29, added on conversion; '
                                                'the files are sorted by it')

    text_cols = [c for c, t in cols if t.upper() == 'VARCHAR']
    if text_cols:
        widths = con.execute('SELECT ' + ', '.join(f'max(length({q(c)}))' for c in text_cols)
                             + f' FROM (SELECT {select} FROM read_parquet({pattern}))').fetchone()
        for c, w in zip(text_cols, widths):
            meta[c]['width'] = max(1, w or 1)

    description = tidy(was_table if args.description is None else args.description, META_MOST['description'])
    votable = votable_metadata.build([(c, t, meta[c]) for c, t in cols], description)
    # Read back as the service will read it;  the counts printed at the end are of that.
    back = votable_metadata.parse(votable)[1]
    if set(back) != {c for c, _ in cols}:
        sys.exit('The units and descriptions of the columns could not be read back from what was to be written '
                 '(a column\'s name may hold a character XML cannot carry).  Nothing was written.')
    # A time-series descriptor (TAP/timeseries.py) goes with the table, its columns renamed with it.
    series = ''
    row = con.execute('SELECT value FROM parquet_kv_metadata(?) WHERE key = ? ORDER BY file_name LIMIT 1',
                      [files[0], b'aiab.timeseries']).fetchone()
    if row:
        import json
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from TAP import timeseries as tsm
        try:
            d = tsm.check_descriptor(tsm.renamed(json.loads(bytes(row[0]).decode('utf-8', 'replace')), renames), [c for c, _ in cols])
        except (ValueError, KeyError, tsm.LightCurveError) as e:
            sys.exit(f'The table\'s time-series descriptor would not hold after this:  {e}.  Nothing was written.')
        series = f", 'aiab.timeseries': {lit(json.dumps(d, separators=(',', ':')))}"
    # The astrometry descriptor (TAP/astrometry.py):  the one given, or the one the files have, renamed.
    import json
    from TAP import astrometry as asm
    given = None
    if args.astrometry:
        try:
            with open(args.astrometry) as f:
                given = json.load(f)
        except (OSError, ValueError) as e:
            sys.exit(f'The astrometry descriptor could not be read:  {e}.  Nothing was written.')
    else:
        row = con.execute('SELECT value FROM parquet_kv_metadata(?) WHERE key = ? ORDER BY file_name LIMIT 1',
                          [files[0], asm.KEY.encode()]).fetchone()
        if row:
            given = asm.renamed(json.loads(bytes(row[0]).decode('utf-8', 'replace')), renames)
    if given is not None:
        try:
            d = asm.check_descriptor(given, [c for c, _ in cols])
        except (ValueError, KeyError, asm.AstrometryError) as e:
            sys.exit(f'The table\'s astrometry descriptor would not hold:  {e}.  Nothing was written.')
        series += f", 'aiab.astrometry': {lit(json.dumps(d, separators=(',', ':')))}"
        print(f'astrometry:  {d["kind"]}, error {json.dumps(d["error"])}, epoch {json.dumps(d["epoch"])}', flush=True)
    kv = (f"KV_METADATA {{{lit(votable_metadata.VERSION_KEY)}: '1.0', "
          f"{lit(votable_metadata.CONTENT_KEY)}: {lit(votable)}{series}}}")

    for path in files:
        # The row groups are what make positional searches fast; keep their size unless asked.
        if args.row_group == 'auto':
            group = row_group_size(len(cols))
        elif args.row_group:
            group = int(args.row_group)
        else:
            group = con.execute('SELECT max(row_group_num_rows) FROM parquet_metadata(?)', [path]).fetchone()[0]
        out = os.path.join(args.output_dir, os.path.basename(path))
        con.execute(f"""COPY (SELECT {select} FROM read_parquet({lit(path)}))
                        TO {lit(out)} (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE {int(group)}, {kv})""")
        rows = con.execute('SELECT count(*) FROM read_parquet(?)', [out]).fetchone()[0]
        print(f'{os.path.basename(path)}: {rows:,} rows' + (f', {group:,} to a row group' if args.row_group else ''), flush=True)

    named = [c for c, _ in cols]
    unknown = sorted(set(declared) - {c.lower() for c in named})
    if renames:
        print('renamed: ' + ', '.join(f'{o} -> {n}' for o, n in renames.items()))
    described = sum(1 for c in named if back[c].get('description'))
    with_unit = sum(1 for c in named if back[c].get('unit'))
    print(f'{described} of {len(named)} columns have a description, {with_unit} a unit'
          + (f';  {len(unknown)} columns in {args.schema} are not in the catalog' if unknown else ''))


if __name__ == '__main__':
    main()
