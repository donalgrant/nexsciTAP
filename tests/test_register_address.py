"""A task tells the address check its own address (deploy/ec2/register_address.py), and the check that reads it."""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "deploy" / "ec2"))
import register_address as ra  # noqa: E402


class Store:
    def __init__(self, items=None, conflicts=0):
        self.items, self.conflicts, self.etag = dict(items or {}), conflicts, 1

    def describe_key_value_store(self, KvsARN):
        return {'ETag': str(self.etag)}

    def list_keys(self, KvsARN):
        return {'Items': [{'Key': k, 'Value': v} for k, v in self.items.items()]}

    def get_key(self, KvsARN, Key):
        if Key not in self.items:
            raise type('ResourceNotFoundException', (Exception,), {})('NotFound')
        return {'Value': self.items[Key]}

    def update_keys(self, KvsARN, IfMatch, Puts, Deletes):
        if self.conflicts:
            self.conflicts -= 1
            self.etag += 1
            raise type('ConflictException', (Exception,), {})('changed')
        assert IfMatch == str(self.etag)
        for p in Puts:
            self.items[p['Key']] = p['Value']
        for d in Deletes:
            del self.items[d['Key']]
        self.etag += 1


def test_the_address_is_written_with_the_time_and_long_unwritten_ones_go():
    s = Store({'44-1-1-1': '1000', '44-2-2-2': str(10_000 - 100), '44-9-9-9': 'x', 'junk': 'x'})
    gone = ra.write(s, 'arn', '44.3.3.3', now=10_000)
    # Only addresses are its to remove:  the store holds other things (access tokens).
    assert s.items == {'44-2-2-2': '9900', '44-3-3-3': '10000', 'junk': 'x'} and sorted(gone) == ['44-1-1-1', '44-9-9-9']


def test_another_task_writing_first_is_tried_again():
    s = Store(conflicts=2)
    ra.write(s, 'arn', '44.3.3.3', now=5)
    assert s.items == {'44-3-3-3': '5'}


def test_the_check_lets_a_task_in_for_data_only_and_only_lately():
    """The function's text in the template:  the tasks' store is read only for /data/, the address is
    counted as the portal's, and fifteen minutes is the limit.  (Its behavior was tried in CloudFront itself.)"""
    text = (ROOT / "deploy" / "fargate" / "stack.yaml").read_text()
    code = text[text.index("async function handler(event)"):text.index("  Distribution:")]
    task = code[code.index("if (((/^\\/data\\/"):]
    # Only a path of plain file names:  "/data/../firefly/x" starts with /data/ and is routed elsewhere.
    gate = re.search(r"if \(\(\((/\^.*?/)\.test\(u\) && u\.indexOf\('\.\.'\) < 0\)", task).group(1)
    # Or an image's picture, by its one exact path;  and only fetched.
    assert "|| u === '/preview/image')" in task and "&& (request.method === 'GET' || request.method === 'HEAD')" in task
    pattern = re.compile(gate[1:-1].replace('\\/', '/'))
    assert pattern.match('/data/hops/20261211T000000Z/sub/a+b.fits.gz')
    for bad in ('/data/%2e%2e/firefly/x', '/data/', '/data/.hidden', '/data/a b', '/datax/a', '/data/a?b', '/data/a\\b'):
        assert not pattern.match(bad), bad
    assert "await kept(event.viewer.ip.replace(/\\./g, '-'))" in task and "< 420" in task          # seven minutes;  the task writes every five
    assert "value: '127.0.0.1'" in task and task[:task.index("var open")].count("return request") == 1
    # The store is read for the ranges kept there (only outside the two), for a task's address (only
    # under the /data/ test) and for an opening (only with OutsideAccess=panel):  17 December 2026.
    assert code.count("await kept(") == 3 and "cf.kvs()" not in code
    assert code.index("if (!inside)") < code.index("await kept('a-ranges')")
    assert code.index("=== 'panel'") < code.index("await kept('a-open')")
    assert re.search(r"return \{ statusCode: 403", code)
    assert ra.key_of('44.1.2.3') == '44-1-2-3'
