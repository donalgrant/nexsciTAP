"""
The instance's look, from the panel's Look card (INSTANCES-DESIGN.md, phase 2):  what is written beside the
catalogs, and that the service's brand.py keeps all of it, so the two hold the same rules.
"""
import base64
import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_panel_rewrite import panel  # noqa: E402,F401

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('aiab_brand2', ROOT / 'deploy' / 'ec2' / 'brand.py')
brand = importlib.util.module_from_spec(spec)
spec.loader.exec_module(brand)

PNG = b'\x89PNG\r\n\x1a\n' + b'\0' * 50


class S3:
    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.objects[Key] = Body

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key)

    def get_object(self, Bucket, Key):
        return {'Body': io.BytesIO(self.objects[Key])}


@pytest.fixture
def look(panel, monkeypatch):
    s3, rec, told = S3(), [], []
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: s3)
    monkeypatch.setattr(panel, 'BRAND_PREFIX', 'catalogs/_brand/')
    monkeypatch.setattr(panel, 'brand_pictures', lambda: [{'file': k[len('catalogs/_brand/'):], 'bytes': len(v)}
                                                          for k, v in s3.objects.items() if not k.endswith('.json')])
    monkeypatch.setattr(panel, 'record', lambda who, action, detail: rec.append((action, detail)))
    monkeypatch.setattr(panel, 'announce', lambda subject, text: told.append(subject))
    return panel, s3, rec, told


def picture(panel, name='mark.png', data=PNG):
    return panel.look_control({'do': 'picture', 'file': name, 'data': base64.b64encode(data).decode()}, 'me')


def test_a_look_is_written_and_the_service_keeps_all_of_it(look):
    panel, s3, rec, told = look
    picture(panel)
    want = {'title': 'Palomar 200-inch Archive', 'tagline': 'Spectra and images from the Hale telescope',
            'homeName': 'Caltech', 'colors': {'dark': '#102030', 'accent': '#E07020'},
            'header': [{'file': 'mark.png', 'alt': 'Palomar', 'href': 'https://www.astro.caltech.edu/palomar/', 'size': 'small'}],
            'footer': [], 'links': [{'text': 'Help', 'href': 'https://example.org/help'}]}
    panel.look_control({'do': 'set', 'brand': want}, 'me')
    written = s3.objects['catalogs/_brand/brand.json']
    kept = brand.brand(written.decode(), {'mark.png': PNG})
    for k in ('title', 'tagline', 'homeName', 'colors', 'header', 'footer', 'links'):
        assert kept[k] == json.loads(written)[k], k
    assert [r[0] for r in rec] == ['look', 'look'] and len(told) == 2


@pytest.mark.parametrize('bad, says', [
    ({'title': 'x' * 81}, 'at most 80'),
    ({'colors': {'dark': 'red'}}, '#rrggbb'),
    ({'header': [{'file': 'nope.png'}]}, 'no picture'),
    ({'header': [{'file': 'mark.png', 'href': 'javascript:alert(1)'}]}, 'https'),
    ({'header': [{'file': 'mark.png'}] * 3}, 'at most 2'),
    ({'links': [{'text': 'Help', 'href': 'http://x'}]}, 'https'),
    ({'exampleTable': 'Gaia Bright'}, 'example table'),
    ({'header': [{'file': 'mark.png', 'size': 'huge'}]}, 'size'),
])
def test_a_wrong_look_is_refused_with_its_reason(look, bad, says):
    panel, s3, _, _ = look
    picture(panel)
    with pytest.raises(panel.Refused, match=says):
        panel.look_control({'do': 'set', 'brand': bad}, 'me')
    assert 'catalogs/_brand/brand.json' not in s3.objects


@pytest.mark.parametrize('name, data, says', [
    ('logo.svg', b'<svg><script>alert(1)</script></svg>', 'name'),
    ('logo.png', b'<svg><script>alert(1)</script></svg>', 'PNG, JPEG or WebP'),
    ('logo.jpg', PNG, 'PNG, JPEG or WebP'),
    ('logo.png', PNG + b'\0' * 300_001, 'at most'),
    ('../x.png', PNG, 'name'),
])
def test_only_a_real_small_picture_is_taken(look, name, data, says):
    panel, s3, _, _ = look
    with pytest.raises(panel.Refused, match=says):
        picture(panel, name, data)
    assert not s3.objects


def test_a_picture_is_removed(look):
    panel, s3, _, _ = look
    picture(panel)
    panel.look_control({'do': 'unpicture', 'file': 'mark.png'}, 'me')
    assert not s3.objects
    with pytest.raises(panel.Refused):
        panel.look_control({'do': 'unpicture', 'file': 'mark.png'}, 'me')
