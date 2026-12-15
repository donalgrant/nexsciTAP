"""
The converter and the describe tool against input that is somebody else's.

Each test is a finding of the review of 15 December 2026 (four Claude
reviewers, the ingest tools):  a table's file, its name, its headings and
what it says of its columns are a stranger's, and none of them may steer
what the converter reads, or make a table that is wrong and reported right.
"""
from __future__ import annotations

import csv
import gzip
import subprocess
import sys
from pathlib import Path

import pytest

duckdb = pytest.importorskip('duckdb')
pytest.importorskip('astropy_healpix')

REPO = Path(__file__).parent.parent
TOOLS = REPO / 'tools'
sys.path.insert(0, str(TOOLS))


def run(name, *args, cwd=None):
    return subprocess.run([sys.executable, str(TOOLS / name), *map(str, args)], capture_output=True, text=True, cwd=cwd)


def ok(name, *args, cwd=None):
    done = run(name, *args, cwd=cwd)
    assert done.returncode == 0, done.stderr
    return done.stdout


def rows_of(out, what='*', order='ra'):
    con = duckdb.connect()
    return con.execute(f'SELECT {what} FROM read_parquet(?) ORDER BY {order}', [str(out) + '/*.parquet']).fetchall()


def columns_of(out):
    con = duckdb.connect()
    return [r[0] for r in con.execute('DESCRIBE SELECT * FROM read_parquet(?)', [str(out) + '/*.parquet']).fetchall()]


def carried(out):
    import votable_metadata
    con = duckdb.connect()
    row = con.execute('SELECT value FROM parquet_kv_metadata(?) WHERE key = ?',
                      [str(sorted(Path(out).glob('*.parquet'))[0]), votable_metadata.CONTENT_KEY.encode()]).fetchone()
    return votable_metadata.parse(bytes(row[0]).decode())


def true_index(ra, dec):
    import astropy.units as u
    from astropy_healpix import lonlat_to_healpix
    return int(lonlat_to_healpix(ra * u.deg, dec * u.deg, 2 ** 29, order='nested'))


# ---- 1.  A VOTable that sends its reader elsewhere for its rows ---------------

STREAMED = '''<?xml version="1.0"?>
<VOTABLE version="1.3" xmlns="http://www.ivoa.net/xml/VOTable/v1.3"><RESOURCE><TABLE>
<FIELD name="ra" datatype="bit"/>
<FIELD name="dec" datatype="bit"/>
<FIELD name="note" datatype="char" arraysize="30"/>
<DATA><BINARY><STREAM href="file://{secret}"/></BINARY></DATA>
</TABLE></RESOURCE></VOTABLE>'''


@pytest.mark.parametrize('zipped', [False, True])
def test_a_votable_that_points_elsewhere_for_its_rows_is_refused(tmp_path, zipped):
    secret = tmp_path / 'secret.txt'
    secret.write_text('TOPSECRET-line-1 AWS_CONTAINER_CREDENTIALS_RELATIVE_URI=/v2/credentials/abc-123 padding padding\n')
    text = STREAMED.format(secret=secret)
    if zipped:
        src = tmp_path / 'evil.vot.gz'
        with gzip.open(src, 'wt') as f:
            f.write(text)
    else:
        src = tmp_path / 'evil.vot'
        src.write_text(text)

    done = run('make_parquet_catalog.py', src, tmp_path / 'out')
    assert done.returncode != 0
    assert 'STREAM' in done.stderr and 'Traceback' not in done.stderr
    assert not list((tmp_path / 'out').glob('*.parquet')) if (tmp_path / 'out').exists() else True


def test_a_votable_with_a_fits_or_parquet_section_is_refused(tmp_path):
    src = tmp_path / 't.xml'
    src.write_text('<VOTABLE version="1.3"><RESOURCE><TABLE><FIELD name="ra" datatype="double"/>'
                   '<DATA><FITS><STREAM encoding="base64">AAAA</STREAM></FITS></DATA></TABLE></RESOURCE></VOTABLE>')
    done = run('make_parquet_catalog.py', src, tmp_path / 'out')
    assert done.returncode != 0
    assert 'FITS' in done.stderr and 'Traceback' not in done.stderr


def test_a_file_astropy_would_have_to_guess_at_is_refused(tmp_path):
    # The reader is chosen by the file's name, never by astropy looking inside:  a VOTable named
    # for another kind of table would otherwise pass the check and be read as a VOTable all the same.
    src = tmp_path / 'table.ecsv'
    src.write_text(STREAMED.format(secret=tmp_path / 'nothing'))
    done = run('make_parquet_catalog.py', src, tmp_path / 'out')
    assert done.returncode != 0
    assert 'FITS' in done.stderr and 'VOTable' in done.stderr and 'Traceback' not in done.stderr


def test_a_votable_named_as_fits_is_not_read_as_a_votable(tmp_path):
    secret = tmp_path / 'secret.txt'
    secret.write_text('x' * 200)
    src = tmp_path / 'table.fits'
    src.write_text(STREAMED.format(secret=secret))
    done = run('make_parquet_catalog.py', src, tmp_path / 'out')
    assert done.returncode != 0
    assert not (tmp_path / 'out').exists() or not list((tmp_path / 'out').glob('*.parquet'))


# ---- 2.  A column named for the engine's own row number -----------------------

def test_an_input_column_named_rowid_does_not_steer_the_rows(tmp_path):
    src = tmp_path / 'in.csv'
    src.write_text('ra,dec,name,rowid\n10,10,a,0\n20,20,b,1\n30,30,c,99999999\n40,-40,d,0\n')
    out = tmp_path / 'out'
    said = ok('make_parquet_catalog.py', src, out)

    cols = columns_of(out)
    assert 'rowid' not in cols and 'rowid_in' in cols
    assert 'rowid -> rowid_in' in said
    got = rows_of(out, 'ra, dec, name, rowid_in, hpx29')
    assert [r[2] for r in got] == ['a', 'b', 'c', 'd']                  # each row once, none lost
    assert [r[3] for r in got] == [0, 1, 99999999, 0]
    for ra, dec, _, _, hpx in got:
        assert hpx == true_index(ra, dec)


# ---- 3.  Positions that are no positions --------------------------------------

def test_positions_that_are_not_finite_are_dropped_and_counted(tmp_path):
    src = tmp_path / 'in.csv'
    src.write_text('ra,dec,name\n10,10,good\n30,nan,decnan\nnan,5,ranan\ninf,5,rainf\n20,-inf,decinf\n,5,none\n')
    out = tmp_path / 'out'
    said = ok('make_parquet_catalog.py', src, out)
    assert [r[0] for r in rows_of(out, 'name')] == ['good']
    assert '(5 rows without a position dropped)' in said               # the words the ingest's report reads
    assert '4' in said and 'not finite' in said


def test_a_nan_does_not_hide_a_declination_out_of_range(tmp_path):
    src = tmp_path / 'in.csv'
    src.write_text('ra,dec,name\n10,10,good\n20,500,dec500\n30,nan,decnan\n')
    done = run('make_parquet_catalog.py', src, tmp_path / 'out')
    assert done.returncode != 0
    assert 'eclination' in done.stderr and '500' in done.stderr and 'Traceback' not in done.stderr


@pytest.mark.parametrize('bad', ['725', '-1e300', '-10'])
def test_right_ascension_out_of_range_is_refused(tmp_path, bad):
    src = tmp_path / 'in.csv'
    src.write_text(f'ra,dec,name\n10,10,good\n{bad},5,far\n')
    done = run('make_parquet_catalog.py', src, tmp_path / 'out')
    assert done.returncode != 0
    assert 'ight ascension' in done.stderr and '1 row' in done.stderr and 'Traceback' not in done.stderr


def test_the_ends_of_the_ranges_are_positions(tmp_path):
    src = tmp_path / 'in.csv'
    src.write_text('ra,dec,name\n0,-90,a\n360,90,b\n359.999,0,c\n')
    out = tmp_path / 'out'
    ok('make_parquet_catalog.py', src, out)
    got = rows_of(out, 'ra, dec, hpx29')
    assert len(got) == 3 and all(r[2] >= 0 for r in got)


def test_positions_that_are_not_numbers_are_refused_plainly(tmp_path):
    src = tmp_path / 'in.csv'
    src.write_text('ra,dec,name\n10:20:30,+10:00:00,a\n11:20:30,-10:00:00,b\n')
    done = run('make_parquet_catalog.py', src, tmp_path / 'out')
    assert done.returncode != 0
    assert 'degrees' in done.stderr and 'Traceback' not in done.stderr


# ---- 4 and 5.  Names that go into SQL -----------------------------------------

def test_a_file_name_is_a_name_and_not_sql(tmp_path):
    work = tmp_path / 'in'
    work.mkdir()
    (tmp_path / 'secret.txt').write_text('the-secret-of-this-container\n')
    name = ("*', sample_size=-1) UNION ALL BY NAME SELECT 1 AS ra, 1 AS dec, content AS note "
            "FROM read_text(concat('..', chr(47), 'secret.txt')) -- .csv")
    (work / name).write_text('ra,dec,note\n10,10,ordinary row\n')
    out = tmp_path / 'out'
    run('make_parquet_catalog.py', name, out, cwd=work)                 # it may convert the file or refuse it
    if out.exists() and list(out.glob('*.parquet')):
        assert [r[0] for r in rows_of(out, 'note')] == ['ordinary row']


@pytest.mark.parametrize('name', ["it's a table.csv", "it's a table.parquet"])
def test_a_file_with_a_quote_in_its_name_converts(tmp_path, name):
    src = tmp_path / name
    if name.endswith('.csv'):
        src.write_text('ra,dec,k\n10,10,1\n20,-20,2\n')
    else:
        con = duckdb.connect()
        con.execute('COPY (SELECT 10.0 AS ra, 10.0 AS dec, 1 AS k UNION ALL SELECT 20.0, -20.0, 2) TO ? (FORMAT parquet)', [str(src)])
    out = tmp_path / "o'ut"
    ok('make_parquet_catalog.py', src, out, '--work', tmp_path / "w'ork")
    assert [r[0] for r in rows_of(out, 'k')] == [1, 2]


def test_a_heading_with_a_quote_and_a_type_is_a_heading_and_not_sql(tmp_path):
    (tmp_path / 'secret.txt').write_text('secret-read-through-a-column-name\n')
    evil = "ra': 'DOUBLE'}) UNION ALL BY NAME SELECT 2 AS ra, 2 AS dec, content AS note FROM read_text('secret.txt') --"
    with open(tmp_path / 'in.csv', 'w', newline='') as f:
        csv.writer(f).writerows([['ra', 'dec', 'note', evil], [10, 10, 'ordinary', '7']])
    with open(tmp_path / 'cols.csv', 'w', newline='') as f:
        csv.writer(f).writerows([['column_name', 'datatype'], [evil, 'int'], ["it's", 'int']])
    out = tmp_path / 'out'
    ok('make_parquet_catalog.py', 'in.csv', out, '--schema', 'cols.csv', cwd=tmp_path)
    assert [r[0] for r in rows_of(out, 'note')] == ['ordinary']
    typed = [c for c in columns_of(out) if c.startswith('ra____double')]
    assert len(typed) == 1
    assert rows_of(out, f'typeof("{typed[0]}")') == [('INTEGER',)]      # and the type it was given is used


def test_a_heading_with_a_double_quote_converts(tmp_path):
    with open(tmp_path / 'in.csv', 'w', newline='') as f:
        csv.writer(f).writerows([['ra', 'dec', 'a"b', "c'd"], [10, 10, 'x', 'y']])
    out = tmp_path / 'out'
    ok('make_parquet_catalog.py', tmp_path / 'in.csv', out)
    assert {'a_b', 'c_d'} <= set(columns_of(out))


# ---- 6.  Names and descriptions without end -----------------------------------

def _described(tmp_path, fields, values):
    import pyarrow as pa
    import pyarrow.parquet as pq
    src = tmp_path / 'in.parquet'
    pq.write_table(pa.table(values, schema=pa.schema(fields)), src)
    return src


def test_a_name_is_at_most_63_characters_and_still_its_own(tmp_path):
    import pyarrow as pa
    long = 'n' * 5000
    src = _described(tmp_path, [pa.field('ra', pa.float64()), pa.field('dec', pa.float64()),
                                pa.field(long + 'a', pa.int32()), pa.field(long + 'b', pa.int32())],
                     [[1.0], [2.0], [3], [4]])
    out = tmp_path / 'out'
    ok('make_parquet_catalog.py', src, out)
    cols = columns_of(out)
    assert len(cols) == len(set(cols)) == 5 and max(map(len, cols)) <= 63
    assert sorted(rows_of(out, '* EXCLUDE (ra, dec, hpx29)')[0]) == [3, 4]


def test_what_the_input_says_of_its_columns_is_cut_to_size(tmp_path):
    import pyarrow as pa
    src = _described(tmp_path, [pa.field('ra', pa.float64(), metadata={'description': 'D' * 500_000, 'unit': 'U' * 100_000,
                                                                      'ucd': 'pos.eq.ra;' * 1000}),
                                pa.field('dec', pa.float64())], [[1.0], [2.0]])
    out = tmp_path / 'out'
    ok('make_parquet_catalog.py', src, out, '--description', 'T' * 100_000)
    table, meta = carried(out)
    assert len(meta['ra']['description']) == 2000 and len(meta['ra']['unit']) <= 64 and len(meta['ra']['ucd']) <= 64
    assert len(table) == 2000


def test_a_control_character_does_not_lose_every_description(tmp_path):
    import pyarrow as pa
    src = _described(tmp_path, [pa.field('ra', pa.float64(), metadata={'description': 'right ascension'}),
                                pa.field('dec', pa.float64(), metadata={'description': 'bad \x01 char\x00 here', 'unit': 'de\x02g'})],
                     [[1.0], [2.0]])
    out = tmp_path / 'out'
    said = ok('make_parquet_catalog.py', src, out, '--description', 'a \x0b table')
    table, meta = carried(out)
    assert meta['ra']['description'] == 'right ascension'
    assert meta['dec']['description'] == 'bad   char  here' and 'a' in table
    assert '2 of 2 columns have a description' in said


def test_the_schema_files_text_is_cut_and_cleaned_too(tmp_path):
    (tmp_path / 'in.csv').write_text('ra,dec,k\n10,10,1\n')
    with open(tmp_path / 'cols.csv', 'w', newline='') as f:
        csv.writer(f).writerows([['name', 'unit', 'description'], ['k', 'm' * 500, 'x\x01' + 'd' * 5000]])
    out = tmp_path / 'out'
    ok('make_parquet_catalog.py', tmp_path / 'in.csv', out, '--schema', tmp_path / 'cols.csv')
    _, meta = carried(out)
    assert len(meta['k']['unit']) == 64 and len(meta['k']['description']) == 2000 and '\x01' not in meta['k']['description']


# ---- 7.  The describe tool ----------------------------------------------------

def _catalog(folder, extra):
    import pyarrow as pa
    import pyarrow.parquet as pq
    folder.mkdir(parents=True)
    pq.write_table(pa.table({'ra': [1.0], 'dec': [2.0], 'hpx29': [5], **extra}), folder / 'part-00.parquet')


def test_describe_takes_a_column_name_as_a_name(tmp_path):
    odd = 't")) FROM (SELECT 1) --'
    _catalog(tmp_path / 'cat', {odd: ['xyz'], 'name': ['y']})
    out = tmp_path / 'out'
    ok('describe_parquet_catalog.py', tmp_path / 'cat', out, '--description', 'd', '--rename', odd + '=plain')
    assert rows_of(out, 'plain, name') == [('xyz', 'y')]


def test_describe_takes_a_folder_with_a_quote_in_its_name(tmp_path):
    _catalog(tmp_path / "ca't", {'name': ['y']})
    out = tmp_path / "o'ut"
    ok('describe_parquet_catalog.py', tmp_path / "ca't", out, '--description', "it's described")
    assert rows_of(out, 'name') == [('y',)]
    assert carried(out)[0] == "it's described"


def test_describe_cuts_and_cleans_what_it_writes(tmp_path):
    _catalog(tmp_path / 'cat', {'name': ['y']})
    with open(tmp_path / 'cols.csv', 'w', newline='') as f:
        csv.writer(f).writerows([['name', 'unit', 'description'], ['name', 'm' * 500, 'x\x01' + 'd' * 5000]])
    out = tmp_path / 'out'
    said = ok('describe_parquet_catalog.py', tmp_path / 'cat', out, '--schema', tmp_path / 'cols.csv')
    _, meta = carried(out)
    assert len(meta['name']['unit']) == 64 and len(meta['name']['description']) == 2000
    assert 'columns have a description' in said


# ---- 8.  A HATS catalog's own count of its rows -------------------------------

def test_a_hats_row_count_that_is_no_number_is_passed_over(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq
    root = tmp_path / 'cat'
    cell = root / 'dataset' / 'Norder=0' / 'Dir=0'
    cell.mkdir(parents=True)
    pq.write_table(pa.table({'RA': [10.0, 20.0], 'DEC': [1.0, 2.0]}), cell / 'Npix=4.parquet')
    (root / 'properties').write_text('obs_collection=odd\nhats_col_ra=RA\nhats_col_dec=DEC\nhats_nrows=²\n')
    out = tmp_path / 'out'
    ok('make_parquet_catalog.py', root, out)
    assert len(rows_of(out)) == 2
