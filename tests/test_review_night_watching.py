"""
The watching and the small things, as GitHub Copilot's second round of reviews found them (donalgrant/
nexsciTAP#8, #11, #16, #18 to #21), taken up on the night of 14 December 2026.  Each test failed on the
code before its fix.
"""
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_panel_rewrite import panel  # noqa: E402,F401
from test_private_tables import _folder, _as, _listed  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from TAP import footprint  # noqa: E402


# ---- the watcher ------------------------------------------------------------------

@pytest.fixture
def watcher(panel, monkeypatch):
    state, sent, ticks = {'watch': {}}, [], []
    monkeypatch.setattr(panel, 'load_state', lambda name, default=None: state.get(name, default))
    monkeypatch.setattr(panel, 'save_state', lambda name, value: state.__setitem__(name, value))
    monkeypatch.setattr(panel, 'gather', lambda watch: None)
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: type('C', (), {'put_metric_data': lambda self, **k: ticks.append(1)})())
    monkeypatch.setattr(panel, 'announce', lambda subject, text: sent.append((subject, text)))
    rule = next(iter(panel.RULES))
    return panel, state, sent, ticks, rule


def test_an_alert_that_could_not_be_sent_is_sent_at_the_next_run(watcher, monkeypatch):
    """The change was written down, the message failed, and nothing ever tried it again."""
    panel, state, sent, ticks, rule = watcher
    monkeypatch.setattr(panel, 'check_rules', lambda watch: {rule: (True, 'it is failing')})

    def broken(subject, text):
        raise RuntimeError('SNS is not answering')
    monkeypatch.setattr(panel, 'announce', broken)
    panel.keep_watch()
    assert len(state['watch']['unsent']) == 1 and not sent
    monkeypatch.setattr(panel, 'announce', lambda subject, text: sent.append((subject, text)))
    panel.keep_watch()                                  # the rule is as it was:  nothing new to say, one thing owed
    assert len(sent) == 1 and 'ALERT' in sent[0][0] and state['watch']['unsent'] == []
    panel.keep_watch()
    assert len(sent) == 1, 'and it is said once'


def test_a_run_that_could_not_look_does_not_say_that_it_ran(watcher, monkeypatch):
    """With its reading or its rules failing, the watcher still reported a good run, so its silence alarm never rang."""
    panel, state, sent, ticks, rule = watcher

    def broken(watch):
        raise RuntimeError('the log could not be read')
    monkeypatch.setattr(panel, 'check_rules', broken)
    panel.keep_watch()
    assert not ticks and not state['watch'].get('at')
    monkeypatch.setattr(panel, 'check_rules', lambda watch: {})
    panel.keep_watch()
    assert ticks == [1] and state['watch']['at']


def test_the_load_balancers_check_is_told_by_its_path_not_by_a_name_anyone_can_take(panel):
    source = Path(panel.__file__).read_text()
    assert "agent.startswith('ELB-HealthChecker') and path == '/healthz'" in source


def test_the_door_is_tried_with_something_nobody_outside_is_given(panel, monkeypatch):
    """/TAP/availability is open to all once outside access is on:  the rule would have alerted for ever, and seen nothing."""
    source = Path(panel.__file__).read_text()
    probe = source[source.index('# Ask as a stranger would'):][:1200]
    assert "/TAP/tables" in probe and "/TAP/availability'" not in probe and 'e.code not in (401, 403)' in probe


def test_requests_the_overall_rule_refuses_are_seen(panel, monkeypatch):
    """Only the rule's counted requests were read, and since 24 November it refuses."""
    class CW:
        def get_metric_data(self, MetricDataQueries, **k):
            names = [q['MetricStat']['Metric']['MetricName'] + '/' + q['MetricStat']['Metric']['Dimensions'][-1]['Value'].split('-')[-1]
                     for q in MetricDataQueries]
            return {'MetricDataResults': [{'Id': q['Id'], 'Values': [700] if n == 'BlockedRequests/Overall' else [0], 'Timestamps': []}
                                          for q, n in zip(MetricDataQueries, names)]}
    monkeypatch.setattr(panel, 'firewall_name', lambda: 'aiab-waf')
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: CW())
    monkeypatch.setattr(panel, 'sampled_refusals', lambda *a, **k: [])
    assert panel.firewall_lately(15)['overAll'] == 700


def test_image_files_are_not_deleted_when_what_uses_them_cannot_be_read(panel, monkeypatch):
    deleted = []
    where = 'images/my_images/20261211T015605Z/'
    monkeypatch.setattr(panel, 'keys_under', lambda prefix, bucket=None: [{'Key': where + 'a.fits', 'Size': 1}] if prefix == where else [])
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: type('S', (), {'delete_object': lambda self, Bucket, Key: deleted.append(Key)})())
    monkeypatch.setattr(panel, 'versions', lambda: {})

    def broken(name):
        raise RuntimeError('AccessDenied')
    monkeypatch.setattr(panel, 'state_or_none', broken)
    assert panel.drop_image_files('my_images', {'images': {'folder': where}}) is None and not deleted
    monkeypatch.setattr(panel, 'state_or_none', lambda name: None)
    assert panel.drop_image_files('my_images', {'images': {'folder': where}})['files'] == 1 and deleted == [where + 'a.fits']


def test_the_newest_of_the_account_pages_record_is_kept(panel, monkeypatch):
    """Reading stopped at the first few hundred of a busy day, which are its oldest."""
    pages = [[{'timestamp': (p * 1000 + i) * 1000, 'message': 'x {"keeper": "api", "status": 200, "act": "list", "user": "a@b.edu"}'}
              for i in range(1000)] for p in range(4)]

    class Logs:
        def filter_log_events(self, **k):
            n = int(k.get('nextToken') or 0)
            out = {'events': pages[n]}
            if n + 1 < len(pages):
                out['nextToken'] = str(n + 1)
            return out
    monkeypatch.setattr(panel, 'KEEPER_LOG', '/aws/lambda/keeper')
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: Logs())
    got = panel.account_activity(most=300)
    assert len(got) == 300 and got[0]['at'] == 3999, 'the latest event of the last page is first'


# ---- names that are somebody's text ---------------------------------------------

def _parquet(path, column):
    import duckdb
    quoted = '"' + column.replace('"', '""') + '"'
    duckdb.connect().execute(f"COPY (SELECT range AS id, (range % 360)::DOUBLE AS ra, ((range % 170) - 85)::DOUBLE AS dec, "
                             f"range::BIGINT AS hpx29, 'x' AS {quoted} FROM range(20)) TO '{path}' (FORMAT parquet)")


def test_a_column_named_with_a_quote_is_a_column_and_not_sql(tmp_path, monkeypatch):
    """A text column's name went into the builder's SQL between quotes it could close."""
    base = tmp_path / 'catalogs'
    (base / 'odd').mkdir(parents=True)
    marker = tmp_path / 'made-by-the-name.csv'
    _parquet(base / 'odd' / 'p.parquet', f'''a" AS VARCHAR))) FROM (SELECT 1 AS "a"); COPY (SELECT 1) TO '{marker}'; SELECT max(length(CAST("id''')
    _folder(base, 'plain', 10)
    db = tmp_path / 'catalog.duckdb'
    done = subprocess.run([sys.executable, str(ROOT / 'tools' / 'make_duckdb_catalog.py'), '--db', str(db), '--discover', str(base),
                           '--require-column', 'hpx29', '--no-index-check'], capture_output=True, text=True, cwd=str(ROOT / 'tools'))
    assert not marker.exists(), 'the name was run as SQL'
    assert done.returncode == 0, done.stderr[-500:]
    assert 'plain' in _listed(_as(db, monkeypatch, see_all=True))


def test_a_folder_named_for_a_word_of_sql_does_not_stop_the_run(tmp_path, monkeypatch):
    """'select' passed for a table name, could not be made a view, and then could not be dropped:  every run stopped there."""
    base = tmp_path / 'catalogs'
    base.mkdir()
    _folder(base, 'select', 10)
    _folder(base, 'plain', 10)
    db = tmp_path / 'catalog.duckdb'
    done = subprocess.run([sys.executable, str(ROOT / 'tools' / 'make_duckdb_catalog.py'), '--db', str(db), '--discover', str(base),
                           '--require-column', 'hpx29', '--no-index-check'], capture_output=True, text=True, cwd=str(ROOT / 'tools'))
    assert done.returncode == 0, done.stderr[-500:]
    assert _listed(_as(db, monkeypatch, see_all=True)) == ['plain']


def test_a_heading_with_a_quote_is_converted_as_a_column(tmp_path):
    """The converter wrote a heading into its SQL between quotes the heading could close."""
    marker = tmp_path / 'made-by-the-heading.csv'
    src = tmp_path / 'in.csv'
    src.write_text(f'''ra,dec,"x"" FROM rel; COPY (SELECT 1) TO '{marker}'; SELECT ""ra"\n10.0,20.0,1\n11.0,21.0,2\n''')
    done = subprocess.run([sys.executable, str(ROOT / 'tools' / 'make_parquet_catalog.py'), str(src), str(tmp_path / 'out')],
                          capture_output=True, text=True, cwd=str(ROOT / 'tools'))
    assert not marker.exists(), 'the heading was run as SQL'
    assert done.returncode == 0 and list((tmp_path / 'out').glob('*.parquet')), done.stderr[-500:] + done.stdout[-300:]


# ---- a slow pattern -----------------------------------------------------------------

def test_a_long_word_before_a_footprint_condition_costs_no_time():
    """The look at what stands before the condition took time as the square of a long run of letters."""
    adql = "SELECT '" + 'a' * 60000 + "' AS x FROM ivoa.obscore WHERE CONTAINS(POINT('ICRS', 1, 2), s_region) = 1"
    began = time.perf_counter()
    try:
        footprint.prepare(adql, {}) if footprint.prepare.__code__.co_argcount == 2 else footprint.prepare(adql)
    except footprint.FootprintError:
        pass
    assert time.perf_counter() - began < 0.5

    for bad in ("SELECT * FROM t WHERE glob CONTAINS(POINT('ICRS', 1, 2), s_region) = 1",
                'SELECT * FROM t WHERE "x" CONTAINS(POINT(\'ICRS\', 1, 2), s_region) = 1'):
        with pytest.raises(footprint.FootprintError):
            footprint.prepare(bad, {}) if footprint.prepare.__code__.co_argcount == 2 else footprint.prepare(bad)
