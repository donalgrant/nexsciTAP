"""
The numbers of a search region.

The ADQL package collects the arguments of CIRCLE, BOX, POLYGON and POINT one
token at a time and drops every operator among them.  So a radius written
10.0/3600 was 10 degrees, a declination written "- 28.0" was +28, and -dec was
dec, each with an answer and no warning (found 16 December 2026).

plain_numbers() goes over a query before the translator sees it:  arithmetic
made of plain numbers is worked out and its value put in its place, a number or
a column is left as it is, and anything else is refused, since the translator
would not do what it says.  Division is of real numbers:  10/3600 is 0.00277...,
not 0.  RANGE, this service's own form, is read by TAP/footprint.py.
"""
import math
import re
from decimal import Decimal

MOST_ARGUMENT = 200         # characters of one number's arithmetic
MOST_DEPTH = 20             # brackets and signs within one another

_NAME = r'(?:[A-Za-z_][A-Za-z0-9_$#]*|"[^"]*")'
_COLUMN = re.compile(_NAME + r'(?:\s*\.\s*' + _NAME + r')*')
_SIMPLE = re.compile(r'-?\d+(?:\.\d+)?')
_SYSTEM = re.compile(r"'[^']*'|\"[^\"]*\"")
_TOKEN = re.compile(r'\s*(?:((?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)(?![A-Za-z0-9_.])|([-+*/()]))')
# What text may hold that is not the query's own words (a string, a quoted name, a comment), or a region's start.
_SKIP = r"'[^']*(?:'|$)|\"[^\"]*(?:\"|$)|--[^\n]*|/\*.*?(?:\*/|$)"
_START = re.compile(_SKIP + r'|(?<![A-Za-z0-9_$#.])(CIRCLE|BOX|POLYGON|POINT)(?![A-Za-z0-9_$#])\s*\(', re.I | re.S)
_INSIDE = re.compile(_SKIP + r'|[(),]', re.S)
_WANTS = {'CIRCLE': (3, 'a longitude, a latitude and a radius'), 'BOX': (4, 'a longitude, a latitude, a width and a height'),
          'POINT': (2, 'a longitude and a latitude')}


class RegionError(Exception):
    pass


def _value(text):
    """The value of arithmetic made of plain numbers, or None if it is something else."""
    tokens, at, text = [], 0, text.strip()
    if len(text) > MOST_ARGUMENT:
        return None
    while at < len(text):
        m = _TOKEN.match(text, at)
        if not m:
            return None
        tokens.append(float(m.group(1)) if m.group(1) else m.group(2))
        at = m.end()
    tokens.append(None)
    here = [0]

    def take():
        here[0] += 1
        return tokens[here[0] - 1]

    def factor(depth):
        t = take()
        if depth > MOST_DEPTH:
            raise ValueError
        if isinstance(t, float):
            return t
        if t in ('+', '-'):
            v = factor(depth + 1)
            return -v if t == '-' else v
        if t == '(':
            v = total(depth + 1)
            if take() == ')':
                return v
        raise ValueError

    def product(depth):
        v = factor(depth)
        while tokens[here[0]] in ('*', '/'):
            v = v * factor(depth) if take() == '*' else v / factor(depth)
        return v

    def total(depth):
        v = product(depth)
        while tokens[here[0]] in ('+', '-'):
            v = v + product(depth) if take() == '+' else v - product(depth)
        return v

    try:
        v = total(0)
    except ValueError:
        return None
    return v if tokens[here[0]] is None and math.isfinite(v) else None


def _argument(shape, text):
    """One argument as the translator can be given it."""
    bare = text.strip()
    if _SIMPLE.fullmatch(bare) or _COLUMN.fullmatch(bare):
        return text
    if not bare:
        raise RegionError(f'{shape} has an empty place where a number should be.')
    shown = bare if len(bare) <= 40 else bare[:40] + '...'
    try:
        v = _value(bare)
    except ZeroDivisionError:
        raise RegionError(f'{shape}:  "{shown}" divides by zero.') from None
    if v is None:
        raise RegionError(f'{shape}:  "{shown}" is not something a region can be given here.  Write a plain number '
                          '(arithmetic of plain numbers, as in 10.0/3600, is worked out), or a column by its name alone.')
    lead = text[:len(text) - len(text.lstrip())]
    return lead + format(Decimal(repr(v)), 'f') + text[len(text.rstrip()):]


def plain_numbers(adql):
    """The query with the arithmetic inside its regions worked out.  RegionError for what could not be honored."""
    out, done, at = [], 0, 0
    while True:
        m = _START.search(adql, at)
        if not m:
            break
        at = m.end()
        if not m.group(1):
            continue
        shape, depth, start, args = m.group(1).upper(), 1, m.end(), []
        while depth:
            t = _INSIDE.search(adql, at)
            if not t:
                # Never closed:  the translator says so.  (Nothing after it can be a region of its own.)
                return ''.join(out) + adql[done:]
            at = t.end()
            if t.group() == '(':
                depth += 1
            elif t.group() == ')':
                depth -= 1
            if depth == 0 or (t.group() == ',' and depth == 1):
                args.append((start, t.start()))
                start = t.end()
        # The coordinate system, if it is given, is a string (or, for the translator, in double quotes).
        a, b = args[0]
        if _SYSTEM.fullmatch(adql[a:b].strip()) and (adql[a:b].strip()[0] == "'" or len(args) % 2 == (0 if shape == 'CIRCLE' else 1)):
            args = args[1:]
        new = [_argument(shape, adql[a:b]) for a, b in args]
        if shape == 'POLYGON':
            if len(args) < 6 or len(args) % 2:
                raise RegionError('POLYGON takes its corners as pairs, a longitude and a latitude for each, and at least three of them.')
        elif len(args) != _WANTS[shape][0]:
            raise RegionError(f'{shape} takes {_WANTS[shape][0]} numbers after the coordinate system ({_WANTS[shape][1]});  this one has {len(args)}.')
        for (a, b), text in zip(args, new):
            out += [adql[done:a], text]
            done = b
    return ''.join(out) + adql[done:]
