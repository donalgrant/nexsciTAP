"""
The time axis and the light-curve VOTable (TAP/timeseries.py;  TIMESERIES-DESIGN.md, phase 1).
"""
import io
import json
import warnings

import numpy as np
import pytest
from astropy.io import fits
from astropy.io.votable import parse
from astropy.time import Time

from TAP import timeseries as ts


def _header(**kw):
    h = fits.Header()
    for k, v in kw.items():
        h[k] = v
    return h


def test_btjd_becomes_mjd_in_its_own_system():
    h = _header(BJDREFI=2457000, BJDREFF=0.0, TIMESYS='TDB', TIMEREF='SOLARSYSTEM')
    btjd = np.array([1683.3549, 2000.0, 2500.123456])
    mjd = ts.to_mjd(btjd, ts.jd_reference(h))
    want = Time(btjd + 2457000.0, format='jd', scale='tdb').mjd
    assert np.allclose(mjd, want, atol=1e-9, rtol=0)
    assert ts.timesys_of_header(h) == {'timescale': 'TDB', 'refposition': 'BARYCENTER', 'timeorigin': 'MJD-origin'}


def test_bkjd_with_a_fraction_becomes_mjd():
    h = _header(BJDREFI=2454833, BJDREFF=0.25)
    bkjd = np.array([131.5, 1590.0])
    assert np.allclose(ts.to_mjd(bkjd, ts.jd_reference(h)), bkjd + 2454833.25 - 2400000.5, atol=1e-9, rtol=0)


def test_named_reference_keys_and_mjd_references():
    assert ts.jd_reference(_header(A=10.0, B=0.5), keys=['A', 'B']) == 10.5
    assert ts.jd_reference(_header(MJDREFI=50000, MJDREFF=0.5)) == 50000.5 + 2400000.5
    assert ts.jd_reference(_header(MJDREFI=50000), keys=['MJDREFI']) == 50000 + 2400000.5
    assert ts.jd_reference(_header(OTHER=1)) is None
    assert ts.jd_reference(_header(A=1.0), keys=['A', 'B']) is None


def test_jd_and_mjd_origins():
    assert ts.to_mjd(2459000.5, origin='JD') == 59000.0
    assert ts.to_mjd(59000.0) == 59000.0
    with pytest.raises(ts.LightCurveError):
        ts.to_mjd(1.0, origin='HJD-ish')


def test_time_systems_are_checked():
    assert ts.timesys('utc', 'spacecraft')['refposition'] == 'TOPOCENTER'
    with pytest.raises(ts.LightCurveError):
        ts.timesys('martian', 'GEOCENTER')
    with pytest.raises(ts.LightCurveError):
        ts.timesys('TDB', 'the moon')


def _points():
    return [{'mjd': 59001.0, 'value': 12.5, 'err': 0.02, 'band': 'W2', 'flags': 0, 'source': 'b', 'dist': 0.4},
            {'mjd': 59000.0, 'value': 12.1, 'err': 0.01, 'band': 'W1', 'flags': 0, 'source': 'a', 'dist': 0.2},
            {'mjd': 59002.0, 'value': float('nan'), 'err': None, 'band': 'W1', 'flags': 5, 'bad': True, 'source': 'c<&>', 'dist': 1.1}]


def _read(data):
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        return parse(io.BytesIO(data))


def test_the_votable_reads_back_with_its_time_system_ucds_and_hints():
    data = ts.votable(_points(), 'A light curve <test>', ts.timesys('UTC', 'TOPOCENTER'), kind='mag', unit='mag',
                      ra=270.0, dec=66.5, bands={'W1': {'identifier': 'WISE/WISE.W1', 'wavelength': 3.35, 'system': 'Vega'}},
                      warnings_=['one "warning"'], has_distance=True)
    v = _read(data)
    t = v.get_first_table()
    tab = t.to_table()
    assert list(tab['mjd']) == [59000.0, 59001.0, 59002.0]          # sorted by time
    assert list(tab['band']) == ['W1', 'W2', 'W1']
    assert list(tab['band_index']) == [0, 1, 0]
    assert tab['mag'].mask[2] and tab['bad'][2] and tab['source'][2] == 'c<&>'
    ucd = {f.name: f.ucd for f in t.fields}
    assert ucd['mjd'] == 'time.epoch;meta.main' and ucd['mag'] == 'phot.mag' and ucd['mag_err'] == 'stat.error;phot.mag'
    assert [f.name for f in t.fields].index('mag') < [f.name for f in t.fields].index('mag_err')
    assert t.get_field_by_id('mjd').ref == 'time_frame'
    sys_ = v.time_systems[0]
    assert (sys_.timescale, sys_.refposition, sys_.timeorigin) == ('UTC', 'TOPOCENTER', 'MJD-origin')
    infos = {i.name: i.value for i in t.infos}
    assert infos['ts_timeCName'] == 'mjd' and infos['ts_fluxCName'] == 'mag' and infos['ts_errorCName'] == 'mag_err'
    assert infos['TSDatasetId'] == 'other'
    c = json.loads(infos['defaultChartDef'])
    assert c['layout']['yaxis']['autorange'] == 'reversed'
    assert c['data'][0]['y'] == 'tables::mag' and c['data'][0]['marker']['color'] == 'tables::band_index'
    assert b'one &quot;warning&quot;' in data
    assert b'WISE/WISE.W1' in data and b'effectiveWavelength' in data


def test_a_flux_light_curve_of_one_band_is_not_upside_down():
    data = ts.votable([{'mjd': 1.0, 'value': 100.0, 'err': 1.0, 'band': 'TESS'}], 'x', ts.timesys('TDB', 'SOLARSYSTEM'),
                      kind='flux', unit='electron/s')
    t = _read(data).get_first_table()
    assert [f.name for f in t.fields][:3] == ['mjd', 'flux', 'flux_err']
    assert t.get_field_by_id('flux').unit.to_string() in ('electron / s', 'electron/s')
    c = json.loads({i.name: i.value for i in t.infos}['defaultChartDef'])
    assert 'autorange' not in c['layout']['yaxis'] and 'color' not in c['data'][0]['marker']
    assert 'dist' not in [f.name for f in t.fields]


def test_the_tool_link_encodes_the_table_address():
    u = ts.tool_link('https://aiab.ipac.caltech.edu/firefly/', 'http://localhost/lightcurve?POS=270 66.5&TABLE=x')
    assert u.startswith('https://aiab.ipac.caltech.edu/firefly/ts.html?api=lc&dataset=other&execute=true&url=')
    assert 'http%3A%2F%2Flocalhost%2Flightcurve%3FPOS%3D270%2066.5%26TABLE%3Dx' in u.replace('+', '%20')


def test_units_are_written_as_vounits_where_they_can_be():
    from TAP import spectral as sp
    assert sp.vounit('erg/s/cm2/Angstrom') == 'erg.Angstrom**-1.s**-1.cm**-2'
    assert sp.vounit('MJy/sr') == 'MJy.sr**-1' and sp.vounit('mag') == 'mag'
    assert sp.vounit('e-/s') == 'e-/s' and sp.vounit('') == '' and sp.vounit('no such unit') == 'no such unit'
    data = ts.votable([{'mjd': 1.0, 'value': 1.0, 'band': 'x'}], 'x', ts.timesys('UTC', 'TOPOCENTER'), kind='flux', unit='erg/s/cm2/Angstrom')
    assert b'unit="erg.Angstrom**-1.s**-1.cm**-2"' in data
