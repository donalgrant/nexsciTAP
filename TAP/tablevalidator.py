# Copyright (c) 2020, Caltech IPAC.
# This code is released with a BSD 3-clause license. License information is at
#   https://github.com/Caltech-IPAC/nexsciTAP/blob/master/LICENSE


import logging
import re


class TableValidationError(Exception):
    """
    Raised when an ADQL query references a table that is not registered
    in TAP_SCHEMA. Distinct from a generic Exception so callers can
    return HTTP 403 (access denied) rather than HTTP 400 (bad request).
    """
    pass


class TableValidator:
    """
    Validates that table names in an ADQL query are registered in
    the TAP_SCHEMA tables table, preventing access to unauthorized
    database objects.
    """

    def __init__(self, conn, connectInfo=None, debug=0):

        self.conn = conn
        self.debug = debug

        self.tap_schema = 'TAP_SCHEMA'
        self.tables_table = 'tables'

        if connectInfo is not None:
            # `tap_schema_file` is the ATTACH-AS name for SQLite ATTACHed
            # schemas (set in tapquery.py:395). For Oracle/Postgres/MySQL
            # there's no ATTACH and `tap_schema` is the schema name itself.
            # For SQLite, `tap_schema` is the FILE PATH and using it directly
            # in a `SELECT ... FROM <path>.tables` reference produces a SQL
            # syntax error. So `tap_schema_file` is used only for SQLite
            # (dbms == 'sqlite3'); other databases use `tap_schema`.
            if connectInfo.get('dbms') == 'sqlite3' and 'tap_schema_file' in connectInfo:
                self.tap_schema = connectInfo['tap_schema_file']
            elif 'tap_schema' in connectInfo:
                self.tap_schema = connectInfo['tap_schema']
            if 'tables_table' in connectInfo:
                self.tables_table = connectInfo['tables_table']

        self.allowed_tables = set()
        self.allowed_bare = set()
        self.allowed_schemas = set()
        # Names listed with no schema, and the schema such a name may be
        # written with:  the engine's default, where it has one name.
        self.listed_bare = set()
        self.exact = (connectInfo or {}).get('dbms') == 'duckdb'
        self.default_schemas = {'main'} if self.exact else set()

        self._load_allowed_tables()

    def _load_allowed_tables(self):

        cursor = self.conn.cursor()

        tables_ref = self.tap_schema + '.' + self.tables_table

        cursor.execute('SELECT table_name FROM ' + tables_ref)
        rows = cursor.fetchall()
        cursor.close()

        for row in rows:
            full_name = row[0].strip().lower()
            self.allowed_tables.add(full_name)

            if '.' in full_name:
                schema, bare = full_name.split('.', 1)
                self.allowed_bare.add(bare)
                self.allowed_schemas.add(schema)
            else:
                self.allowed_bare.add(full_name)
                self.listed_bare.add(full_name)

        if self.debug:
            logging.debug('')
            logging.debug(
                f'TableValidator: loaded {len(self.allowed_tables)} '
                f'allowed tables: {self.allowed_tables}')

    def validate(self, table_names):

        if not table_names:
            # Empty list means extraction failed — reject rather than pass through.
            raise Exception('No table names found in query. Unable to verify table access.')

        for tname in table_names:
            tname_lower = tname.strip().lower()

            # Exact match against full table names (e.g. "tap_schema.columns")
            if tname_lower in self.allowed_tables:
                continue

            if '.' in tname_lower:
                schema, bare = tname_lower.split('.', 1)

                # With DuckDB, a schema-qualified table must be listed
                # under that very name.  A known schema joined to a known
                # name is another object:  with "stars" and
                # "TAP_SCHEMA.tables" listed, "TAP_SCHEMA.stars" used to
                # pass (found in review, 14 December 2026).  The one alias
                # is a name listed with no schema, written with the
                # engine's default schema.
                if self.exact:
                    if schema in self.default_schemas and bare in self.listed_bare:
                        continue

                # With the other databases, as upstream has it (its tests
                # hold it so):  the schema is one we know about AND the
                # bare name is allowed.  This prevents
                # "information_schema.tables" from matching just because
                # "tables" is a bare name in TAP_SCHEMA.
                elif schema in self.allowed_schemas and \
                        bare in self.allowed_bare:
                    continue
            else:
                # Unqualified query table: bare-name match is fine
                # (e.g. query says "columns", whitelist has
                # "tap_schema.columns")
                if tname_lower in self.allowed_bare:
                    continue

            raise TableValidationError(
                f'Table \'{tname}\' is not available for querying. '
                f'Use {self.tap_schema}.{self.tables_table} to see available tables.')

        if self.debug:
            logging.debug('')
            logging.debug(
                f'TableValidator: all tables validated: {table_names}')

    # DML/DDL keywords that must never appear in a TAP query.
    # TAP is a read-only protocol (IVOA TAP 1.1).  The ADQL translator
    # already rejects non-SELECT at the parser level, but this check
    # runs before ADQL translation as an additional layer of defense.
    _FORBIDDEN_RE = re.compile(
        r'\b('
        r'INSERT|UPDATE|DELETE|DROP|CREATE|ALTER|TRUNCATE|'
        r'EXEC|EXECUTE|GRANT|REVOKE|COMMIT|ROLLBACK|MERGE|'
        r'CALL|DECLARE|SET\b\s|BEGIN|'
        r'INTO\s+OUTFILE|LOAD\s+DATA'
        r')\b',
        re.IGNORECASE
    )

    # Oracle-specific functions that should never be called through TAP.
    # These are dangerous even in a SELECT context: UTL_HTTP enables SSRF,
    # UTL_FILE enables filesystem access, DBMS_SQL enables dynamic SQL.
    _DANGEROUS_FUNCTIONS_RE = re.compile(
        r'\b('
        r'UTL_HTTP|UTL_TCP|UTL_SMTP|UTL_FILE|UTL_INADDR|'
        r'HTTPURITYPE|DBMS_LDAP|DBMS_SQL|DBMS_SCHEDULER|'
        r'DBMS_JOB|DBMS_METADATA|DBMS_XMLGEN|'
        r'SYS_CONTEXT|XMLTYPE'
        r')\b',
        re.IGNORECASE
    )

    # Oracle system catalog views and tables that should never be
    # referenced in a TAP query.  The TableValidator.validate() method
    # already blocks these (they are not in TAP_SCHEMA), but this is
    # an additional layer that catches them before any database
    # connection is made.  Added after an external vulnerability report
    # used ALL_USERS to enumerate Oracle accounts via UNION ALL bypass.
    _SYSTEM_OBJECTS_RE = re.compile(
        r'\b('
        r'ALL_USERS|DBA_USERS|ALL_TAB_PRIVS|ALL_TAB_COLUMNS|'
        r'ALL_TABLES|ALL_OBJECTS|ALL_SOURCE|ALL_VIEWS|'
        r'DBA_TAB_PRIVS|DBA_SYS_PRIVS|DBA_ROLE_PRIVS|'
        r'DBA_TABLES|DBA_OBJECTS|DBA_SOURCE|DBA_VIEWS|'
        r'USER_TABLES|USER_TAB_PRIVS|USER_SYS_PRIVS|'
        r'USER_OBJECTS|USER_SOURCE|USER_ROLE_PRIVS|'
        r'V\$SESSION|V\$INSTANCE|V\$DATABASE|V\$PARAMETER|'
        r'INFORMATION_SCHEMA|PG_CATALOG|PG_TABLES|PG_ROLES'
        r')\b',
        re.IGNORECASE
    )

    _NAME_THEN_PAREN = r'(?:lateral\s+)?(?:[A-Za-z_][\w$]*|"[^"]*")(?:\s*\.\s*(?:[A-Za-z_][\w$]*|"[^"]*"))*\s*\('
    _TABLE_FUNCTION_RE = re.compile(
        r'\b(?:from|join)\b\s*(?:\(\s*)*' + _NAME_THEN_PAREN
        + r'|\bfrom\b(?:(?!\b(?:where|group|order|having|limit|offset|on|using|join|union|intersect|except|select|from)\b)[^()])*?,\s*'
        + _NAME_THEN_PAREN,
        re.IGNORECASE)

    @staticmethod
    def _code_of(query):
        """The query without its quoted strings and comments, read as the engine reads them, for the
        semicolon check.  (A UCD has semicolons:  `ucd LIKE '%stat.error;pos%'` is one statement.
        Changed 18 December 2026;  before, any semicolon at all was refused.)

        Where the reading could differ from the engine's, the whole query is returned, so that any
        semicolon in it is refused:  a backslash (DuckDB's E'...' strings escape a quote with one) or a
        dollar sign (dollar quoting), an unclosed string or comment.  A double-quoted name is kept, so a
        semicolon in one is refused.  Line comments end at a carriage return as well as a new line, and
        block comments nest, as DuckDB's do (checked against DuckDB 2.0.1).
        """
        if '\\' in query or '$' in query:
            return query
        out, i, n = [], 0, len(query)
        while i < n:
            c = query[i]
            if c == "'":
                i += 1
                while True:
                    if i >= n:
                        return query                    # unclosed
                    if query[i] == "'":
                        if query[i + 1:i + 2] == "'":
                            i += 2
                            continue
                        i += 1
                        break
                    i += 1
                out.append("''")
            elif c == '"':
                j = i + 1
                while True:
                    if j >= n:
                        return query
                    if query[j] == '"':
                        if query[j + 1:j + 2] == '"':
                            j += 2
                            continue
                        break
                    j += 1
                out.append(query[i:j + 1])
                i = j + 1
            elif query.startswith('--', i):
                while i < n and query[i] not in '\r\n':
                    i += 1
                out.append(' ')
            elif query.startswith('/*', i):
                depth, i = 1, i + 2
                while depth:
                    if i >= n:
                        return query
                    if query.startswith('/*', i):
                        depth, i = depth + 1, i + 2
                    elif query.startswith('*/', i):
                        depth, i = depth - 1, i + 2
                    else:
                        i += 1
                out.append(' ')
            else:
                out.append(c)
                i += 1
        return ''.join(out)

    @staticmethod
    def validate_statement(query, debug=False):
        """Reject queries containing DML, DDL, or dangerous Oracle functions.

        TAP is a read-only protocol.  This method blocks statement types
        and function calls that should never appear in a TAP query,
        regardless of whether the database user has the privileges to
        execute them.  This is defense-in-depth: even if database
        privileges are misconfigured, the application layer rejects
        the query before it reaches the DBMS.

        Scanning runs on raw query text before ADQL parsing, so
        forbidden keywords inside quoted string values will also be
        rejected.  This is by design: blocking a rare legitimate
        query is safer than allowing a real attack through.

        Raises Exception if the query contains forbidden content.
        """

        # Semicolons indicate statement stacking.  TAP accepts a single
        # statement per request.  Reject before any other check so that
        # chained statements cannot bypass keyword scanning.
        if ';' in TableValidator._code_of(query):
            if debug:
                logging.debug(
                    'TableValidator: rejected semicolon (statement stacking)')
            raise Exception(
                'Query rejected: semicolons are not permitted. '
                'TAP accepts a single statement per request.')

        # A function where a table belongs (FROM read_text('...'), JOIN
        # duckdb_settings(), FROM query('select ...')) is not ADQL, and the
        # table check below does not see one that has no alias.  The engine's
        # own lock-down is what keeps such a function from files and other
        # buckets;  this keeps it from being called at all, so that a query
        # cannot list the catalog folder, read the engine's settings or see
        # the name of its key (found in review, 23 November 2026).
        bare = re.sub(r"'(?:[^']|'')*'", "''", query)
        bare = re.sub(r'/\*.*?\*/|--[^\n]*', ' ', bare, flags=re.DOTALL)
        if TableValidator._TABLE_FUNCTION_RE.search(bare):
            if debug:
                logging.debug('TableValidator: rejected a function in FROM')
            raise Exception(
                'Query rejected: a function cannot stand where a table '
                'belongs (after FROM, JOIN or a comma in the FROM list).')

        forbidden = TableValidator._FORBIDDEN_RE.search(query)
        if forbidden:
            keyword = forbidden.group(1).strip().upper()
            if debug:
                logging.debug(
                    f'TableValidator: rejected forbidden keyword: {keyword}')
            raise Exception(
                f'Query rejected: \'{keyword}\' statements are not '
                f'permitted. TAP only supports SELECT queries.')

        dangerous = TableValidator._DANGEROUS_FUNCTIONS_RE.search(query)
        if dangerous:
            func = dangerous.group(1).upper()
            if debug:
                logging.debug(
                    f'TableValidator: rejected dangerous function: {func}')
            raise Exception(
                f'Query rejected: \'{func}\' is not permitted in '
                f'TAP queries.')

        system_obj = TableValidator._SYSTEM_OBJECTS_RE.search(query)
        if system_obj:
            obj = system_obj.group(1).upper()
            if debug:
                logging.debug(
                    f'TableValidator: rejected system catalog '
                    f'reference: {obj}')
            raise TableValidationError(
                f'Table \'{obj}\' is not available for querying.')
