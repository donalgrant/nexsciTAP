#!/usr/bin/env python
"""
Make the maps of where each served table has data (TAP/coverage.py), those that are not made yet.

    make_coverage.py --db CATALOG.duckdb --out DIRECTORY [--init-sql-file FILE]

For every table of the catalog:  a PNG of the whole sky, a MOC in FITS, and a few words in JSON, named for
the table and for its files as they are now (the mark make_duckdb_catalog.py keeps of them in
CATALOG.duckdb.checked).  So a map is made once for each set of files, and where DIRECTORY is shared, once
for every copy of the service.  CATALOG.duckdb.coverage then says which map is each table's:  the server
reads that, and gives a private table's only to who may see the table.

It reads one column of each table whole, so it runs beside the service and not before it, gently.
"""
import argparse
import hashlib
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from TAP import coverage  # noqa: E402

KEPT_DAYS = 30                  # a map no table has used for so long is removed


def put(path, data):
    """Whole or not at all."""
    tmp = f'{path}.{os.getpid()}.new'
    with open(tmp, 'wb') as f:
        f.write(data)
    os.replace(tmp, path)


def make(con, path, index):
    """
    (order, cells, whether only points, 'images' or 'sources', (cells of order FINEST, rows in each)) of
    the table whose files are at `path`.
    """
    import numpy as np
    cols = {r[0] for r in con.execute('DESCRIBE SELECT * FROM read_parquet(?)', [path]).fetchall()}
    if {'s_region', 's_fov', 'ra', 'dec'} <= cols:
        rows = con.execute('SELECT s_region, ra, dec, s_fov FROM read_parquet(?)', [path]).fetchall()
        cells, counts = coverage.outlines([r[0] for r in rows], [(r[1], r[2]) for r in rows], [r[3] for r in rows], counts=True)
        return coverage.FINEST, cells, False, 'images', (cells, counts)
    shift = 2 * (29 - coverage.FINEST)
    got = con.execute(f'SELECT "{index}" >> {shift} AS c, count(*) AS n FROM read_parquet(?) WHERE "{index}" IS NOT NULL GROUP BY 1', [path]).fetchnumpy()
    c, n = np.asarray(got['c'], dtype=np.int64), np.asarray(got['n'], dtype=np.int64)
    return (*coverage.moc(c, n), 'sources', (c, n))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--db', required=True)
    p.add_argument('--out', required=True)
    p.add_argument('--init-sql-file')
    p.add_argument('--index', default='hpx29', help='the nested HEALPix index of order 29')
    args = p.parse_args()

    import duckdb
    try:
        marks = json.load(open(args.db + '.checked'))
    except (OSError, ValueError):
        return
    catalog = duckdb.connect(args.db, read_only=True)
    paths = dict(catalog.execute('SELECT table_name, path FROM aiab.folders').fetchall())
    catalog.close()

    os.makedirs(args.out, exist_ok=True)
    said, con = {}, None
    index_file = args.db + '.coverage'
    for table, path in sorted(paths.items()):
        mark = (marks.get(table) or {}).get('same')
        if not mark:
            continue
        base = os.path.join(args.out, table + '-' + hashlib.sha256(f'{mark} v{coverage.VERSION}'.encode()).hexdigest()[:20])
        if not os.path.exists(base + '.json'):
            started = time.time()
            try:
                if con is None:
                    con = duckdb.connect()
                    for stmt in (open(args.init_sql_file).read() if args.init_sql_file else '').split(';'):
                        if stmt.strip():
                            con.execute(stmt)
                    con.execute('SET threads = 1')
                order, cells, points, kind, rows = make(con, path, args.index)
                if not len(cells):
                    raise ValueError('no positions')
                put(base + '.fits', coverage.fits(order, cells, table))
                put(base + '.png', coverage.picture(order, cells, points, rows, kind == 'images'))
                about = {'table': table, 'kind': kind, 'order': order, 'points': points, 'fraction': coverage.fraction(order, cells)}
                if not points:
                    _, _, about['light'], about['dark'] = coverage.shading(order, cells, rows, kind == 'images')
                put(base + '.json', json.dumps(about).encode())         # last:  a map is there when this is
                print(f'coverage: {table}, {coverage.in_words(about)}, cells of order {order}, {time.time() - started:.1f} s', flush=True)
            except Exception as e:
                print(f'coverage: no map of {table}: {type(e).__name__}: {e}', file=sys.stderr, flush=True)
                continue
        else:
            os.utime(base + '.json')
        said[table] = base
        put(index_file, json.dumps(said).encode())                      # as each is ready
    put(index_file, json.dumps(said).encode())

    # Maps of files that are gone.  (One in use is touched at each look, by every copy of the service.)
    in_use = {os.path.basename(b) for b in said.values()}
    for name in os.listdir(args.out):
        base = os.path.join(args.out, name.split('.', 1)[0])
        try:
            newest = os.path.getmtime(base + '.json') if os.path.exists(base + '.json') else os.path.getmtime(os.path.join(args.out, name))
            if os.path.basename(base) not in in_use and time.time() - newest > KEPT_DAYS * 86400:
                for end in ('.fits', '.png', '.json') if os.path.exists(base + '.json') else ('',):
                    os.remove(base + end if end else os.path.join(args.out, name))
        except OSError:
            pass


if __name__ == '__main__':
    main()
