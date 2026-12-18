"""
A semicolon inside a quoted string is not a second statement (18 December 2026).

UCDs have semicolons (`stat.error;pos`), so `WHERE ucd LIKE '%stat.error;pos%'` asks an ordinary
question of the service's own metadata, and it was refused as statement stacking.  A semicolon that
the engine would read as the end of a statement must still be refused, however it is hidden.
"""
import duckdb
import pytest

from TAP.tablevalidator import TableValidator


ALLOWED = [
    "SELECT * FROM tap_schema.columns WHERE ucd LIKE '%stat.error;pos%'",
    "SELECT 'a;b' AS v",
    "SELECT 'it''s;' AS v",
    "SELECT 1 -- a comment; with a semicolon\n",
    "SELECT 1 /* a; comment */",
    "SELECT 1 /* nested /* ; */ still a comment; */",
]

REFUSED = [
    "SELECT 1; SELECT 2",
    "SELECT 1 ;",
    # A quote inside a comment must not open a string that hides what follows the comment.
    "SELECT 1 -- it's\n; SELECT 2 --'",
    "SELECT 1 -- it's\r; SELECT 2 --'",
    "SELECT 1 /* it's */ ; SELECT 2 /* ' */",
    # A backslash escape (E'...') read as two quotes would hide the rest.
    "SELECT E'\\'' ; SELECT 2 --'",
    "SELECT '\\' ; SELECT 2 --'",
    # Dollar quoting.
    "SELECT $$x$$; SELECT 2",
    "SELECT $q$;$q$",
    # A semicolon in a quoted identifier.
    'SELECT 1 AS "a;b"',
    # An unclosed string or comment.
    "SELECT 'abc; SELECT 2",
    "SELECT 1 /* ; SELECT 2",
]


@pytest.mark.parametrize('query', ALLOWED)
def test_a_semicolon_the_engine_does_not_read_as_an_end_is_allowed(query):
    TableValidator.validate_statement(query)
    # (and the engine itself reads it as one statement)
    assert len(duckdb.extract_statements(query)) == 1


@pytest.mark.parametrize('query', REFUSED)
def test_a_semicolon_that_may_end_a_statement_is_refused(query):
    with pytest.raises(Exception, match='semicolon'):
        TableValidator.validate_statement(query)


def test_every_refused_query_that_the_engine_splits_is_among_them():
    # The ones the engine itself reads as two statements are the dangerous ones:  make sure the
    # list above has them (so that the test is of something).
    two = [q for q in REFUSED if _statements(q) > 1]
    assert len(two) >= 5, two


def _statements(q):
    try:
        return len(duckdb.extract_statements(q))
    except Exception:
        return 0
