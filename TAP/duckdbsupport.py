# Copyright (c) 2020, Caltech IPAC.
# This code is released with a BSD 3-clause license. License information is at
#   https://github.com/Caltech-IPAC/nexsciTAP/blob/master/LICENSE

"""
DuckDB support for nexsciTAP.

DuckDB is used here as a query engine over Parquet files (local or in S3)
rather than as a database server.  The "database" is a small DuckDB file
that holds only

  - one view per catalog, each a SELECT over read_parquet(...), and
  - the TAP_SCHEMA tables, in a schema of that name.

so the data themselves stay in the Parquet files and nothing is loaded or
rebuilt when the service starts.
"""

import logging
import os
import time
import re


def adql_dialect(dbms):
    """
    Name of the SQL dialect to request from the ADQL translator.

    The translator knows 'oracle' (ROWNUM) and 'sqlite3' (LIMIT) forms of
    TOP n.  DuckDB takes LIMIT, so it is translated as 'sqlite3'.
    """

    if dbms is not None and dbms.lower() == 'duckdb':
        return 'sqlite3'

    return dbms


def connect(connectInfo, debug=0):
    """
    Open a read-only DuckDB connection described by connectInfo.

    connectInfo['db']             path of the DuckDB database file
    connectInfo['init_sql_file']  optional file of SQL statements to run on
                                  the new connection, separated by ';'
                                  (e.g. LOAD httpfs; CREATE SECRET ...)
    connectInfo['allowed_directories']
                                  directories or URL prefixes holding the
                                  Parquet files; nothing else can be read
    connectInfo['allowed_paths']  individual files that must stay readable
                                  (e.g. the CA certificate bundle that
                                  HTTPS access to S3 needs)
    connectInfo['query_timeout']  seconds after which whatever the connection
                                  is running is cancelled (None or 0: never)
    """

    import duckdb

    conn = duckdb.connect(connectInfo['db'], read_only=True)

    init_sql_file = connectInfo.get('init_sql_file')

    if init_sql_file:

        with open(init_sql_file) as f:
            statements = f.read()

        for stmt in statements.split(';'):

            stmt = stmt.strip()

            if stmt:
                if debug:
                    # Not the statement:  one may be a CREATE SECRET, with keys in it.
                    logging.debug('DuckDB init: ' + ' '.join(stmt.split()[:2]).upper()[:40] + ' ...')

                conn.execute(stmt)

    # Lock the engine down before any user SQL runs.  DuckDB can read any
    # file or URL named in a query (read_csv('/etc/passwd'), read_parquet
    # of someone else's bucket), and the TAP_SCHEMA table check does not
    # see table functions inside subqueries.  External access is therefore
    # switched off except for the directories or URL prefixes that hold
    # the catalogs, and the configuration is frozen so a query cannot
    # switch it back on.

    for setting in ('allowed_directories', 'allowed_paths'):

        allowed = connectInfo.get(setting) or []

        if isinstance(allowed, str):
            allowed = [allowed]

        allowed = [a.strip() for a in allowed if a.strip()]

        # With private tables, only the folders this request's person may see (the wall).
        if setting == 'allowed_directories':
            allowed = _allowed(conn, allowed)

        if allowed:
            quoted = ', '.join("'" + a.replace("'", "''") + "'" for a in allowed)
            conn.execute('SET ' + setting + ' = [' + quoted + ']')

    _own_temp_directory(conn)

    # Who this connection may see of the private tables (AUTH-DESIGN.md,
    # phase 2;  tools/make_duckdb_catalog.py):  the groups of the person the
    # request is for, as the server was told them (TAP_GROUPS), or everything
    # for the control panel's own questions (TAP_SEE_ALL).  A private table's
    # view, and the TAP_SCHEMA listings, test these.  A query cannot set them:
    # it is one SELECT, and SET is refused before it gets here.
    see_groups(conn)

    conn.execute('SET enable_external_access = false')
    conn.execute('SET lock_configuration = true')

    return Connection(conn, connectInfo.get('upload_tables'),
                      Deadline(conn, connectInfo.get('query_timeout')), connectInfo)


def see_groups(conn, environ=None):
    environ = os.environ if environ is None else environ
    groups = sorted({g for g in (environ.get('TAP_GROUPS') or '').split(',') if re.fullmatch(r'[A-Za-z0-9_-]{1,40}', g)})
    see_all = environ.get('TAP_SEE_ALL') == '1'
    conn.execute('SET VARIABLE aiab_groups = [' + ', '.join("'" + g + "'" for g in groups) + ']::VARCHAR[]')
    conn.execute('SET VARIABLE aiab_all = ' + ('true' if see_all else 'false'))
    # The wall (tools/make_duckdb_catalog.py):  a private table's view reads the path this variable
    # holds, and an empty stand-in file where it holds none.  Set for the tables this person may see.
    for name, path in _private_paths(conn, groups, see_all)[0].items():
        conn.execute(f'SET VARIABLE aiab_path_{name} = ' + ("'" + path.replace("'", "''") + "'" if path else 'NULL'))


def _private_paths(conn, groups, see_all):
    """
    ({private table: the path of its files, or None if this person may not see it},
     the directories this connection may open, or None for a catalog made without the wall).
    From the catalog's own aiab.folders, aiab.access and aiab.stubs.
    """
    # A catalog of before the wall, or not a catalog of this service, has none of the three
    # tables.  One that has any of them has the wall, and then a table that is missing or
    # cannot be read is an error of the connection:  to go on "as configured" would open the
    # whole prefix, the private folders with it (found in review, 14 December 2026).
    have = {r[0] for r in conn.execute("SELECT table_name FROM information_schema.tables "
                                       "WHERE table_schema = 'aiab'").fetchall()}
    if not have & {'folders', 'access', 'stubs'}:
        return {}, None
    rows = conn.execute('SELECT f.table_name, f.path, f.private, a.groups FROM aiab.folders f '
                        'LEFT JOIN aiab.access a ON a.table_name = f.table_name').fetchall()
    stubs = [r[0] for r in conn.execute('SELECT path FROM aiab.stubs').fetchall()]
    paths, open_dirs = {}, list(stubs)
    for name, path, private, label in rows:
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name or ''):
            continue
        seen = not private or see_all or bool(set(label or ()) & set(groups))
        if private:
            paths[name] = path if seen else None
        if seen:
            open_dirs.append(_folder_of(path))
    return paths, open_dirs


def _folder_of(path):
    parts = path.split('/')
    for i, part in enumerate(parts):
        if any(ch in part for ch in '*?['):
            return '/'.join(parts[:i]) + '/'
    return '/'.join(parts[:-1]) + '/'


def _allowed(conn, configured, environ=None):
    """
    The directories this connection may open:  with a catalog that has the wall, the folders of
    the tables its person may see, the stand-ins, and whatever else is configured that holds no
    table's folder (a work area, say);  the configured prefix that holds the catalogs is left out,
    since it holds the private ones too.  Otherwise, as configured.
    """
    environ = os.environ if environ is None else environ
    groups = {g for g in (environ.get('TAP_GROUPS') or '').split(',') if g}
    _, open_dirs = _private_paths(conn, groups, environ.get('TAP_SEE_ALL') == '1')
    if open_dirs is None:
        return configured
    every = [_folder_of(r[0]) for r in conn.execute('SELECT path FROM aiab.folders').fetchall()]
    kept = [c for c in configured
            if not any(f.startswith(c if c.endswith('/') else c + '/') or c.startswith(f) or c.rstrip('/') == f.rstrip('/') for f in every)]
    return sorted(set(kept + open_dirs))


# A table whose files have gone from under the catalog.  The catalog is made
# again every few minutes (tools/make_duckdb_catalog.py), and until then a
# table that was removed is still named in it.  For a table of its own that
# is only that table's error.  But ivoa.obscore is every image table at once:
# one removed collection made every image search, cutout, link and preview
# fail for four minutes (seen 11 December 2026).  So a query that meets
# missing files asks for the catalog to be made again now, waits a little
# for it, and runs once more on the new one.
REFRESH_FLAG = '.refresh'           # beside the catalog file;  the entry point watches for it
REFRESH_WAIT = 45.0                 # seconds a query waits for the new catalog (making one takes about 25, seen live)


BEING_CHANGED = 'A table this query reads is being changed.  Try again in a minute.'


class BeingChanged(Exception):
    """A table's files went from under the catalog, and a catalog made again did not cure it."""


def _files_gone(error):
    # The engine's own message, from its start:  a query can put the same words in a name or a string, which
    # the engine then quotes in another error, and so have the catalog made again at will.
    return re.match(r'\s*(IO Error:\s*)?No files found that match the pattern "', str(error)) is not None


def ask_for_refresh(db, wait=None):
    """Ask for the catalog to be made again, and wait for it.  True if a new one is there."""
    wait = REFRESH_WAIT if wait is None else wait
    try:
        before = os.stat(db).st_mtime_ns
        with open(db + REFRESH_FLAG, 'a'):
            pass
    except OSError:
        return False
    until = time.time() + wait
    while time.time() < until:
        time.sleep(0.25)
        try:
            if os.stat(db).st_mtime_ns != before:
                return True
        except OSError:
            pass
    return False


def _own_temp_directory(conn):
    """
    Give this process a spill directory of its own, inside the one
    configured.  DuckDB lets a query read its temp directory whatever else
    is locked, so with one directory for every request a query could list
    and read what another request had spilled there, an uploaded table
    among it (found in review, 23 November 2026).  Removed when the
    process ends.
    """
    import atexit
    import shutil
    try:
        base = conn.execute("SELECT current_setting('temp_directory')").fetchone()[0]
        if not base or not os.path.isdir(base):
            return
        mine = os.path.join(base, 'q%d' % os.getpid())
        os.makedirs(mine, mode=0o700, exist_ok=True)
        conn.execute("SET temp_directory = '" + mine.replace("'", "''") + "'")
        atexit.register(shutil.rmtree, mine, True)
    except Exception as e:
        logging.warning(f'DuckDB: no temp directory of its own: {e}')


class QueryTimeout(Exception):
    pass


class QueryAbandoned(Exception):
    pass


# The deadlines of this process's connections, so that abandon() can reach
# whatever is running.  A request is one process, so the list is short.
_deadlines = []


def abandon():
    """Stop this process's queries:  whoever asked is no longer there to read the answer."""
    for deadline in list(_deadlines):
        deadline.abandon()


class Deadline:
    """
    Cancels the connection's work once a time limit has passed.

    A signal cannot do this: Python runs signal handlers only between
    bytecodes, and a long query spends its time inside DuckDB.  A timer
    thread calls DuckDB's own interrupt instead, which makes the running
    statement raise; anything started afterwards is refused here.

    The clock starts when the connection is made.  Each request makes its
    own connection, so the limit is on the request's time in the engine,
    reading the result included.
    """

    def __init__(self, duck, seconds):
        import threading

        try:
            self.seconds = float(seconds or 0)
        except (TypeError, ValueError):
            self.seconds = 0

        self.expired = False
        self.gone = False
        self.started = time.time()
        _deadlines.append(self)

        # DuckDB interrupts one connection object at a time, and each
        # cursor is a connection of its own, so the ones in use are kept.
        self._targets = [duck]

        if self.seconds > 0:

            def expire():
                self.expired = True
                for target in list(self._targets):
                    try:
                        target.interrupt()
                    except Exception:
                        pass

            timer = threading.Timer(self.seconds, expire)
            timer.daemon = True
            timer.start()

    def watch(self, cursor):
        self._targets.append(cursor)

    def unwatch(self, cursor):
        if cursor in self._targets:
            self._targets.remove(cursor)

    def abandon(self):
        self.gone = True
        for target in list(self._targets):
            try:
                target.interrupt()
            except Exception:
                pass

    def error(self):
        if self.gone:
            return QueryAbandoned('The client went away before the query finished, so it was stopped.')
        return QueryTimeout('Query exceeded the time limit of %g seconds.' % self.seconds)

    def check(self):
        if self.expired or self.gone:
            raise self.error()

    def run(self, call, *args):
        """Run one DuckDB call, reporting an interrupt as a timeout."""

        self.check()

        try:
            return call(*args)
        except Exception:
            if self.expired or self.gone:
                raise self.error() from None
            raise


class Cursor:
    """
    DB-API 2.0 cursor over a DuckDB connection.

    DuckDB's own cursor objects have no settable `arraysize`, which the
    rest of nexsciTAP relies on to size its fetchmany() batches.
    """

    def __init__(self, duck, upload_tables=None, deadline=None, owner=None):
        self._owner = owner
        self._upload_tables = upload_tables
        self._decimal = []
        self.arraysize = 1
        self._open(duck, deadline)

    def _open(self, duck, deadline):
        self._cur = duck.cursor()
        # A cursor is a connection of its own, and the engine's variables are a connection's:  the
        # groups go on every cursor, or a private table is hidden from its own people (found in test).
        see_groups(self._cur)
        self._deadline = deadline or Deadline(duck, 0)
        self._deadline.watch(self._cur)

        # Uploaded tables (TAP_UPLOAD) are in-memory Arrow tables.  DuckDB
        # scopes a registration to one cursor, so each cursor gets its own;
        # nothing is copied.
        for name, table in (self._upload_tables or {}).items():
            self._cur.register(name, table)

    @property
    def description(self):
        return self._cur.description

    @property
    def rowcount(self):
        return -1

    def execute(self, sql, params=None):
        try:
            self._run(sql, params)
        except Exception as e:
            # Files gone from under the catalog:  once, on a catalog made again (see ask_for_refresh).
            if not _files_gone(e):
                raise
            # In the service's own words:  the engine's name the table's files, and a table being
            # taken away may be a private one (review of 13 December 2026).
            if self._owner is None or not self._owner.renewed():
                raise BeingChanged(BEING_CHANGED) from None
            self._open(self._owner._duck, self._owner._deadline)
            try:
                self._run(sql, params)
            except Exception as again:
                if _files_gone(again):
                    raise BeingChanged(BEING_CHANGED) from None
                raise

        # DECIMAL columns arrive as decimal.Decimal, which the result
        # writer cannot format; they are reported and returned as doubles.
        desc = self._cur.description or []
        self._decimal = [i for i, d in enumerate(desc)
                         if str(d[1]).upper().startswith('DECIMAL')]
        return self

    def _run(self, sql, params):
        if params is None:
            self._deadline.run(self._cur.execute, sql)
        else:
            self._deadline.run(self._cur.execute, sql, params)

    def _rows(self, rows):
        if not self._decimal:
            return rows
        out = []
        for row in rows:
            row = list(row)
            for i in self._decimal:
                if row[i] is not None:
                    row[i] = float(row[i])
            out.append(tuple(row))
        return out

    def fetchone(self):
        row = self._deadline.run(self._cur.fetchone)
        return None if row is None else self._rows([row])[0]

    def fetchmany(self, size=None):
        return self._rows(self._deadline.run(self._cur.fetchmany, self.arraysize if size is None else size))

    def fetchall(self):
        return self._rows(self._deadline.run(self._cur.fetchall))

    def close(self):
        self._deadline.unwatch(self._cur)
        self._cur.close()


_ALIAS_RE = re.compile(r'\s+AS\s+(?:"(?:[^"]|"")*"|[^\s"]+)\s*$', re.IGNORECASE)
_PART_RE = re.compile(r'"(?:[^"]|"")*"|[^."]+')


# What may stand where a table stands in a query, by the engine's own parse tree (query_tables):  a
# table by name, a join, a subquery, nothing, and a list of values.  Anything else is refused, a
# table function first of all:  read_parquet of a private table's files, duckdb_views(), query()
# and the like.  And the functions a query has no use for that tell it about the connection.
_TABLE_KINDS = {'BASE_TABLE', 'JOIN', 'SUBQUERY', 'EMPTY', 'EXPRESSION_LIST'}
_NO_FUNCTIONS = {'getvariable', 'getenv', 'current_setting', 'query', 'query_table', 'pg_sleep', 'sleep_ms'}
_NO_MACROS = None               # the engine's own macros no query may call (_no_macros), found once in each process


def _no_macros(duck):
    """
    The engine's built-in macros that read something of the engine's own.

    A macro is a function to the parse tree and a piece of SQL to the
    engine:  pg_get_viewdef(n) is `(SELECT sql FROM duckdb_views() WHERE
    view_oid = n)`, which the tree shows as one scalar function and nothing
    standing where a table does.  With it anyone could read a private
    table's view, and so its name, its groups and its stand-in's path
    (found on 14 December 2026 by a reviewer that was not Claude, on the
    fork's pull request 4;  no table was private).  So the engine is asked
    for its macros, and one is refused if its own text reads from anything,
    calls a function of _NO_FUNCTIONS, or calls a macro that is refused.
    The engine's list is the authority, not a list of names kept here:  a
    new release's macros are judged the same way.  If the list cannot be
    had, no query is read at all.  (A table macro needs no entry:  it
    stands where a table does, and is refused there.  One would also take
    the aggregate histogram() with it, which shares a table macro's name.)
    """
    rows = duck.execute("SELECT DISTINCT lower(function_name), lower(coalesce(macro_definition, '')) "
                        "FROM duckdb_functions() WHERE function_type = 'macro'").fetchall()
    if not rows:
        raise NotAllowed('The query could not be checked.')

    def calls(text, names):
        return any(re.search(r'(?<![\w.])' + re.escape(name) + r'\s*\(', text) for name in names)

    refused = {name for name, text in rows if re.search(r'\b(?:select|from)\b', text) or calls(text, _NO_FUNCTIONS)}
    while True:
        more = {name for name, text in rows if name not in refused and calls(text, refused)}
        if not more:
            return refused
        refused |= more


class NotAllowed(Exception):
    """A query that is read well enough, and holds what no query here may."""


def _read_tree(node, found):
    if isinstance(node, dict):
        kind = node.get('type')
        if isinstance(kind, str) and 'class' not in node and 'alias' in node and 'sample' in node:       # a table reference
            if kind not in _TABLE_KINDS:
                what = 'a function' if kind == 'TABLE_FUNCTION' else kind.lower().replace('_', ' ')
                raise NotAllowed(f'A query here reads tables by their names only:  {what} may not stand where a table does.')
            if kind == 'BASE_TABLE':
                found.append('.'.join(part for part in (node.get('catalog_name'), node.get('schema_name'), node.get('table_name')) if part))
        if node.get('class') == 'FUNCTION':
            name = str(node.get('function_name', '')).lower()
            if name in _NO_FUNCTIONS or name in (_NO_MACROS or ()):
                raise NotAllowed(f"The function {node.get('function_name')} is not available in queries here.")
        for value in node.values():
            _read_tree(value, found)
    elif isinstance(node, list):
        for value in node:
            _read_tree(value, found)


def query_tables(conn, sql):
    """
    Every table a query names, as the engine's own parser reads it, schema
    and all, without its alias:  'aiab.access', 'main.allwise', or a quoted
    path such as '/catalogs/x/*.parquet'.  The checks of a query's tables
    take these as well as what TAP/tablenames.py finds, which misses a
    subquery after ORDER BY, GROUP BY or HAVING (security review of
    12 December 2026, finding B1).  A name that is a path is never read
    here.  (conn is not used;  it is taken so a caller names the query's.)  A query the
    engine cannot parse raises.  It is asked of an empty connection of its
    own, with no access to files:  on the catalog's connection the engine
    looks through each view and names nothing (seen, DuckDB 2.0.1).

    The query is first read as a tree (json_serialize_sql, which parses and
    binds nothing), and refused (NotAllowed) if anything but a named table,
    a join, a subquery or a list of values stands where a table does, or if
    it calls a function that reads the connection's own variables.  Until
    13 December 2026 a table function after a comma was seen by no check:
    `FROM t AS x(a), query(CASE WHEN getvariable('aiab_all') IS NULL THEN
    '<harmless>' ELSE '<read_parquet of a private table's files>' END)` read
    one way here, where the variable is not set, and another on a request's
    connection, and so read a private table whole for anyone (review of
    13 December 2026, the critical finding).  The tree is the same for both.
    """
    duck = _bare()
    try:
        return _tables_read(duck, sql)
    finally:
        # Closed before the query runs.  Left open (12 to 15 December 2026) it
        # held about 150 MB of address space and its own threads in the
        # request's process.  The process's limit (TAP_PROCESS_MEMORY) counts
        # address space reserved, not memory used, and an uploaded cross-match
        # of scattered positions reserves about 1.85 GB of the 2 GB by itself:
        # with this engine open it passed the limit and failed "Out of
        # Memory" on every large table (measured in the service's image,
        # 15 December 2026).
        try:
            duck.close()
        except Exception:
            pass


def _bare():
    """An empty engine with no access to files, as small as one can be made."""
    import duckdb
    duck = duckdb.connect(':memory:', config={'threads': 1, 'memory_limit': '256MB'})
    duck.execute('SET enable_external_access = false')
    duck.execute('SET lock_configuration = true')
    return duck


def _tables_read(duck, sql):
    global _NO_MACROS
    if _NO_MACROS is None:
        _NO_MACROS = _no_macros(duck)
    import json
    tree = json.loads(duck.execute('SELECT json_serialize_sql(?)', [sql]).fetchone()[0])
    if tree.get('error') or len(tree.get('statements') or []) != 1:
        raise NotAllowed('A query here is one SELECT statement.' if not tree.get('error')
                         else str(tree.get('error_message') or 'The query could not be read.').split('\n')[0])
    found = []
    _read_tree(tree, found)
    known = {name.lower() for name in found}
    for name in duck.get_table_names(sql, qualified=True):
        name = _ALIAS_RE.sub('', name.strip())
        parts = []
        for part in _PART_RE.findall(name):
            if part.startswith('"'):
                part = part[1:-1].replace('""', '"')
            parts.append(part)
        if '.'.join(parts).lower() not in known:
            found.append('.'.join(parts))
    return found


class Connection:
    """DB-API 2.0 connection wrapper returning the Cursor above."""

    def __init__(self, duck, upload_tables=None, deadline=None, info=None):
        self._duck = duck
        self._upload_tables = upload_tables
        self._deadline = deadline
        self._info = info
        self._renewed = False

    def cursor(self):
        return Cursor(self._duck, self._upload_tables, self._deadline, self)

    def renewed(self):
        """
        Open the catalog again after asking for it to be made again.  True
        if this connection is now on a new catalog.  Once for a connection:
        a second failure is the query's own.
        """
        if self._renewed or not self._info or not self._info.get('db'):
            return False
        self._renewed = True
        if not ask_for_refresh(str(self._info['db'])):
            return False
        # The old one is closed first:  DuckDB keeps one database for a path
        # within a process, and would hand back the old catalog.
        try:
            self._duck.close()
        except Exception:
            pass
        # The request's time is one budget.  The wait for the catalog came out of
        # it, and the new connection gets what is left, not a whole new limit
        # (found in review, 14 December 2026).
        info, old = self._info, self._deadline
        if old is not None:
            if old.expired or old.gone:
                return False
            if old.seconds > 0:
                left = old.seconds - (time.time() - old.started)
                if left <= 0:
                    old.expired = True
                    return False
                info = dict(info, query_timeout=left)
        try:
            new = connect(info)
        except Exception as e:
            # Another connection of this process still holds the old one.  The
            # query fails as it would have;  the next request has the new catalog.
            logging.warning(f'DuckDB: the new catalog could not be opened here: {e}')
            return False
        self._duck, self._deadline = new._duck, new._deadline
        return True

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        self._duck.close()


def result_datatype(typecode):
    """
    Map a DuckDB cursor.description type to the type names writeResult
    already understands for other DBMSs.
    """

    name = str(typecode).upper()

    if name.startswith('DECIMAL') or name in ('DOUBLE', 'FLOAT', 'REAL'):
        return 'double'

    if name in ('BIGINT', 'UBIGINT', 'UINTEGER', 'HUGEINT', 'UHUGEINT'):
        return 'bigint'

    if name in ('INTEGER', 'SMALLINT', 'TINYINT', 'USMALLINT', 'UTINYINT',
                'BOOLEAN'):
        return 'integer'

    if name == 'DATE':
        return 'date'

    if name == 'TIME':
        return 'time'

    if name.startswith('TIMESTAMP'):
        return 'timestamp'

    return 'varchar'


def rescale_index_constraint(sql, colname, level, stored_level):
    """
    Rewrite spatial-index constraints computed at HEALPix `level` so they
    apply to a column that stores nested HEALPix indices at `stored_level`.

    The ADQL translator emits constraints such as

        (hpx BETWEEN 2355077129 AND 2355077135) OR (hpx = 2355077146)

    for cells at `level`.  In the nested scheme a cell c at `level` contains
    exactly the cells  c << s  ...  ((c+1) << s) - 1  at `stored_level`,
    where s = 2 * (stored_level - level).  The rewritten constraints are plain
    ranges on the stored column, so a B-tree, or Parquet row-group statistics
    on data sorted by that column, can prune on them directly.

    This lets a catalog carry a single deep index (for example the order-29
    index HATS calls _healpix_29) instead of one column per search level.

    Only the translator's own "(col BETWEEN a AND b)" and "(col = a)" forms
    are rewritten.
    """

    if stored_level is None:
        return sql

    shift = 2 * (int(stored_level) - int(level))

    if shift == 0:
        return sql

    if shift < 0:
        raise Exception('Spatial index STORED_LEVEL must not be lower than LEVEL.')

    col = re.escape(colname)

    def between(m):
        lo = int(m.group(1)) << shift
        hi = ((int(m.group(2)) + 1) << shift) - 1
        return '(' + colname + ' BETWEEN ' + str(lo) + ' AND ' + str(hi) + ')'

    def equal(m):
        lo = int(m.group(1)) << shift
        hi = ((int(m.group(1)) + 1) << shift) - 1
        return '(' + colname + ' BETWEEN ' + str(lo) + ' AND ' + str(hi) + ')'

    sql = re.sub(r'\(' + col + r' BETWEEN (\d+) AND (\d+)\)', between, sql)
    sql = re.sub(r'\(' + col + r' = (\d+)\)', equal, sql)

    return sql


_REGION = re.compile(r"\b(BOX|POLYGON)\s*\(\s*'([^']*)'\s*,([^()]*)\)", re.I)
MAX_REGION_RANGES = 300


def _index_clause(colname):
    col = re.escape(colname)
    term = r'\(' + col + r'\s+(?:BETWEEN\s+\d+\s+AND\s+\d+|=\s*\d+)\)'
    return re.compile(r'\s+AND\s+\(\s*' + term + r'(?:\s+OR\s+' + term + r')*\s*\)')


_HALF_SPACE = re.compile(r'\(([-+\d.eE]+)\*\w+\)\+\(([-+\d.eE]+)\*\w+\)\+\(([-+\d.eE]+)\*\w+\)\s*>=\s*0\.?(?![\d])')


def _bounding_cap(sql):
    """
    Center (lon, lat) and radius, in degrees, of a cap holding the region the
    translated query tests for.

    The translator turns a BOX or POLYGON into one condition per edge,
    "(a*x)+(b*y)+(c*z)>=0.", a half-space through the origin.  The region's
    corners are where consecutive edges meet, so they are read off the SQL
    itself rather than re-derived from the ADQL, whatever convention the
    translator used to build them.
    """
    import math

    normals = [tuple(float(v) for v in m) for m in _HALF_SPACE.findall(sql)]
    if len(normals) < 3:
        return None

    def cross(a, b):
        return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])

    def dot(a, b):
        return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]

    corners = []
    for k in range(len(normals)):
        v = cross(normals[k], normals[(k + 1) % len(normals)])
        norm = math.sqrt(dot(v, v))
        if norm < 1e-12:
            return None
        v = tuple(c / norm for c in v)
        inside = [w for w in (v, tuple(-c for c in v)) if all(dot(n, w) >= -1e-9 for n in normals)]
        if len(inside) != 1:
            return None
        corners.append(inside[0])

    c = tuple(sum(v[i] for v in corners) for i in range(3))
    norm = math.sqrt(dot(c, c))
    if norm < 1e-9:
        return None
    c = tuple(x / norm for x in c)
    radius = max(math.degrees(math.acos(max(-1.0, min(1.0, dot(c, v))))) for v in corners)

    # Edges are great-circle arcs, which stay inside a cap that holds their
    # ends only while the cap is smaller than a hemisphere.
    if radius >= 60.0:
        return None

    lon = math.degrees(math.atan2(c[1], c[0])) % 360.0
    lat = math.degrees(math.asin(max(-1.0, min(1.0, c[2]))))
    return lon, lat, radius * 1.01 + 1e-4


def _cap_ranges(lon, lat, radius, index_level):
    """Ranges of the nested index at `index_level` covering a cap, a few hundred at most."""
    import math

    import astropy.units as u
    from astropy_healpix import HEALPix

    # Cells about a tenth of the radius across: a few hundred of them.
    order = int(math.floor(math.log2(58.6 / max(radius / 10.0, 1e-6))))
    order = max(0, min(order, int(index_level), 14))

    while True:
        cells = sorted(int(c) for c in HEALPix(nside=2 ** order, order='nested')
                       .cone_search_lonlat(lon * u.deg, lat * u.deg, radius * u.deg))
        ranges = []
        for c in cells:
            if ranges and c == ranges[-1][1] + 1:
                ranges[-1][1] = c
            else:
                ranges.append([c, c])
        if len(ranges) <= MAX_REGION_RANGES or order == 0:
            break
        order -= 1

    shift = 2 * (int(index_level) - order)
    return [(lo << shift, ((hi + 1) << shift) - 1) for lo, hi in ranges]


def replace_region_cover(sql, adql, colname, index_level):
    """
    Replace the spatial-index constraint of a BOX or POLYGON search.

    For those two shapes the spatial index library returns, in HPX mode, a list
    of cells that covers only part of the region, so sources in the rest are
    never looked at even though the exact geometry test would accept them.
    (Cone searches are not affected.)  This takes the library's cells out and
    puts in ranges covering a cap that holds the whole region, computed with
    astropy_healpix.  The exact geometry test in the query is untouched, so
    the answer is decided by it alone and the ranges only limit what is read.

    `sql` is the translated query, after rescale_index_constraint; `index_level`
    is the HEALPix level of the values in the index column.

    Anything this does not fully understand (two geometry constraints, edge
    conditions it cannot read, a region wider than about a third of the sky)
    loses its index constraint altogether:  the query then scans the table
    and is still answered correctly.
    """

    regions = _REGION.findall(adql or '')
    if not regions:
        return sql

    clause = _index_clause(colname)
    if not clause.search(sql):
        return sql

    ranges = None
    geometry = len(re.findall(r'\bCONTAINS\s*\(', adql, re.I)) + len(re.findall(r'\bINTERSECTS\s*\(', adql, re.I))

    if len(regions) == 1 and geometry == 1:
        cap = _bounding_cap(sql)
        if cap:
            ranges = _cap_ranges(*cap, index_level)

    if ranges is None:
        return clause.sub('', sql)

    cover = ' AND (' + ' OR '.join('(' + colname + ' BETWEEN ' + str(lo) + ' AND ' + str(hi) + ')'
                                   for lo, hi in ranges) + ')'
    return clause.sub(lambda m: cover, sql, count=1)

