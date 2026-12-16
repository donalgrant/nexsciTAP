"""
The numbers of a search region (TAP/regions.py).  The ADQL translator drops every operator inside CIRCLE,
BOX, POLYGON and POINT, so that a radius of 10.0/3600 searched 10 degrees and a declination of "- 28.0" the
other side of the sky, with no word of it (found 16 December 2026).
"""
import math
import re
import time

import pytest

from TAP import regions

P = "POINT('ICRS',ra,dec)"


def q(region, point=P):
    return f'SELECT * FROM t WHERE CONTAINS({point},{region})=1'


def radius(text):
    out = regions.plain_numbers(q(f"CIRCLE('ICRS',52.0,-28.0,{text})"))
    return float(re.search(r"CIRCLE\('ICRS',52.0,-28.0,([-0-9.]+)\)", out).group(1))


@pytest.mark.parametrize('text, value', [
    ('10.0/3600', 10 / 3600), ('10/3600', 10 / 3600), ('(10.0 / 3600)', 10 / 3600), ('((10.0)/(60*60))', 10 / 3600),
    ('0.01*2', 0.02), ('0.02/2', 0.01), ('1 + 2 * 3', 7), ('(1+2)*3', 9), ('10-4-3', 3), ('8/2/2', 2), ('2 - -1', 3), ('-(-3)', 3),
    ('1e-3', 1e-3), ('1.5E-07', 1.5e-7), ('.5', .5), ('2.', 2), ('+3', 3), ('1/3', 1 / 3)])
def test_arithmetic_of_plain_numbers_is_worked_out(text, value):
    assert math.isclose(radius(text), value, rel_tol=1e-15)


def test_what_comes_out_has_no_operator_or_exponent_left():
    out = regions.plain_numbers(q("CIRCLE('ICRS', 50.0+2, - 28.0, 1.5E-07)"))
    assert "CIRCLE('ICRS', 52.0, -28.0, 0.00000015)" in out
    assert "BOX('ICRS',52.0,-28.0,0.01,0.01)" in regions.plain_numbers(q("BOX('ICRS',52.0,-28.0,36.0/3600,0.01)"))
    assert "POLYGON('ICRS',1,2,3,4.5,5,6)" in regions.plain_numbers(q("POLYGON('ICRS',1,2,3,9/2.0,5,6)"))


@pytest.mark.parametrize('query', [
    q("CIRCLE('ICRS',52.0,-28.0,0.5)"), q("circle( 'ICRS' , 52 , -28.0 , 0.5 )", "point('ICRS', t.ra, \"t\".\"dec\")"),
    "SELECT * FROM t WHERE CONTAINS(POINT('ICRS',ra,dec),CIRCLE('ICRS',u.ra,u.dec,0.001))=1",
    "SELECT 'CIRCLE(1,2/3)' AS a, \"point(1/2)\" FROM t -- CIRCLE(1,2/3)\n WHERE a/2 > 3/4 /* BOX(1/2) */",
    "SELECT * FROM t WHERE INTERSECTS(RANGE(10, +Inf, -Inf, 3), s_region)=1",
    "SELECT * FROM t WHERE DISTANCE(POINT('ICRS',ra,dec),POINT('ICRS',10,20)) < 10.0/3600",
    "SELECT * FROM t WHERE CONTAINS(POINT('ICRS',ra,dec),CIRCLE('ICRS',52.0,-28.0", "SELECT circle, box FROM point", 'SELECT 1', ''])
def test_a_query_with_nothing_to_work_out_is_not_touched(query):
    assert regions.plain_numbers(query) == query


@pytest.mark.parametrize('region, said', [
    ("CIRCLE('ICRS',52.0,-28.0,radius*2)", 'radius'), ("CIRCLE('ICRS',52.0,-28.0,RADIANS(1))", 'RADIANS'),
    ("CIRCLE('ICRS',52.0,-28.0,1/0)", 'zero'), ("CIRCLE('ICRS',52.0,-28.0,1 2)", 'number'), ("CIRCLE('ICRS',52.0,-28.0,1.0,0.5)", '3 numbers'),
    ("CIRCLE('ICRS',52.0,-28.0)", '3 numbers'), ("CIRCLE('ICRS',52.0,-28.0,)", 'empty'), ("CIRCLE('ICRS',52.0,-28.0,2**3)", 'number'),
    ("CIRCLE(POINT('ICRS',52.0,-28.0),1.0)", 'number'), ("BOX('ICRS',1,2,3)", '4 numbers'), ("POLYGON('ICRS',1,2,3,4,5)", 'pairs'),
    ("CIRCLE('ICRS',52.0,-28.0,1e308*1e308)", 'number'), ("CIRCLE('ICRS',52.0,-28.0,/*x*/1)", 'number')])
def test_what_cannot_be_honored_is_refused_and_says_why(region, said):
    with pytest.raises(regions.RegionError) as e:
        regions.plain_numbers(q(region))
    assert said in str(e.value) and region.split('(')[0] in str(e.value)


@pytest.mark.parametrize('point', ["POINT('ICRS',ra+10,dec)", "POINT('ICRS',ra,-dec)", "POINT('ICRS',- ra,dec)"])
def test_arithmetic_on_a_column_is_refused(point):
    with pytest.raises(regions.RegionError, match='column'):
        regions.plain_numbers(q("CIRCLE('ICRS',52.0,-28.0,1.0)", point))


def test_a_hostile_query_is_not_slow():
    for text in ('CIRCLE(' * 14000, "CIRCLE('ICRS'," + '(' * 90000 + ')' * 1000, q("CIRCLE('ICRS',1,2," + '-' * 90000 + '1)'),
                 q("CIRCLE('ICRS',1,2," + '1+' * 45000 + '1)'), "CIRCLE" + ' ' * 90000, "'" * 99999, '/*' * 50000, 'a' * 100000):
        start = time.time()
        try:
            regions.plain_numbers(text)
        except regions.RegionError:
            pass
        assert time.time() - start < 1


def test_the_translator_is_handed_the_numbers_the_query_means(monkeypatch):
    adql = pytest.importorskip('ADQL.adql')
    asked = []

    class Index:
        def cone_search(self, ra, dec, radius, *rest):
            asked.append((round(ra, 9), round(dec, 9), round(radius, 9)))
            return {'index_constraint': '1=1', 'geom_constraint': '1=1'}
    monkeypatch.setattr(adql, 'SpatialIndex', Index)

    def sent(text, through=True):
        a = adql.ADQL(dbms='oracle', mode=0, level=7, indxcol='htm', encoding=0, racol='ra', deccol='dec', xcol='x', ycol='y', zcol='z')
        query = q(f"CIRCLE('ICRS',{text})")
        a.sql(regions.plain_numbers(query) if through else query)
        return asked[-1]
    assert sent('50.0+2, - 28.0, 90.0/3600') == (52, -28, 0.025)
    assert sent('52.0,-28.0,.5') == (52, -28, 0.5) and sent('52,-28,1e-3') == (52, -28, 0.001)
    # What it does by itself, which is why this module is here.  If this ever fails, the package has been mended.
    assert sent('52.0,- 28.0,90.0/3600', through=False) == (52, 28, 90)


def test_both_ways_a_query_is_translated_go_through_it():
    from pathlib import Path
    tap = Path(regions.__file__).parent
    for name, before in (('tap.py', 'footprint.prepare('), ('tapquery.py', 'adql.sql(')):
        text = (tap / name).read_text()
        assert text.count('regions.plain_numbers(') == 1 and text.index('regions.plain_numbers(') < text.index(before)
