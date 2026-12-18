"""An instance's look, brought from its bucket into the served pages (deploy/ec2/brand.py, INSTANCES-DESIGN.md)."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('aiab_brand', ROOT / 'deploy' / 'ec2' / 'brand.py')
brand = importlib.util.module_from_spec(spec)
spec.loader.exec_module(brand)

PNG = b'\x89PNG\r\n\x1a\n' + b'\0' * 50
JPG = b'\xff\xd8\xff\xe0' + b'\0' * 50
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'

GIVEN = {'title': 'Palomar  200-inch\nArchive', 'tagline': '<b>Spectra</b> and images', 'homeName': 'Caltech',
         'colors': {'dark': '#123456', 'accent': 'red', 'link': '#ABCDEF'},
         'header': [{'file': 'mark.png', 'alt': 'Palomar', 'href': 'https://www.astro.caltech.edu/palomar'},
                    {'file': 'evil.svg', 'alt': 'x'}, {'file': '../etc.png'}],
         'footer': [{'file': 'photo.jpg', 'alt': 'Dome', 'href': 'javascript:alert(1)'}],
         'links': [{'text': 'Help', 'href': 'https://example.org/help'}, {'text': 'Bad', 'href': 'http://x'}],
         'secret': 'not copied'}


def test_only_known_fields_are_kept_as_plain_text():
    got = brand.brand(json.dumps(GIVEN), {'mark.png': PNG, 'photo.jpg': JPG})
    assert got['title'] == 'Palomar 200-inch Archive'
    assert got['tagline'] == '<b>Spectra</b> and images'        # kept as text:  the pages write it as text
    assert 'secret' not in got
    assert got['colors'] == {'dark': '#123456', 'link': '#ABCDEF'}
    assert [g['file'] for g in got['header']] == ['mark.png']
    assert got['footer'] == [{'file': 'photo.jpg', 'alt': 'Dome', 'href': '', 'size': ''}], 'a link that is not https is dropped'
    assert got['links'] == [{'text': 'Help', 'href': 'https://example.org/help'}]


def test_long_text_is_cut():
    got = brand.brand(json.dumps({'title': 'x' * 500}), {})
    assert len(got['title']) == brand.TEXT['title']


def test_only_pictures_by_their_bytes_and_never_svg():
    assert brand.picture_kind(PNG) == 'png' and brand.picture_kind(JPG) == 'jpg'
    assert brand.picture_kind(b'RIFF\0\0\0\0WEBPVP8 ') == 'webp'
    assert brand.picture_kind(SVG) is None and brand.picture_kind(b'GIF89a') is None


class S3:
    def __init__(self, objects):
        self.objects = objects

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            e = Exception('no')
            e.response = {'Error': {'Code': 'NoSuchKey'}}
            raise e
        import io
        return {'Body': io.BytesIO(self.objects[Key])}


def test_the_folder_is_made_level_and_emptied(tmp_path):
    target = tmp_path / 'brand'
    s3 = S3({'catalogs/_brand/brand.json': json.dumps(GIVEN).encode(), 'catalogs/_brand/mark.png': PNG,
             'catalogs/_brand/photo.jpg': b'not a picture', 'catalogs/_brand/evil.svg': SVG})
    bucket, folder = brand.split('s3://b/catalogs/')
    assert (bucket, folder) == ('b', 'catalogs/_brand/')
    brand.look(s3, bucket, folder, str(target))
    assert sorted(p.name for p in target.iterdir()) == ['brand.json', 'mark.png']
    got = json.loads((target / 'brand.json').read_text())
    assert got['footer'] == [] and got['header'][0]['file'] == 'mark.png'
    # No brand.json any more:  the folder is emptied, and the pages keep their own look.
    brand.look(S3({}), bucket, folder, str(target))
    assert list(target.iterdir()) == []


def test_an_example_table_is_kept_only_as_a_plain_name():
    assert brand.brand(json.dumps({'exampleTable': 'gaia_bright'}), {})['exampleTable'] == 'gaia_bright'
    for bad in ('Gaia', 'x; drop', '<b>', 'a' * 70):
        assert 'exampleTable' not in brand.brand(json.dumps({'exampleTable': bad}), {})


def test_the_pages_examples_follow_the_example_table():
    site = Path(__file__).resolve().parent.parent / 'deploy' / 'fargate' / 'site'
    for page in ('index.html', 'about/examples.html'):
        text = (site / page).read_text()
        # Every AllWISE query names its table and columns in marked places the brand can change.
        assert 'FROM allwise' not in text and '<span data-brand-table>allwise</span>' in text
        assert 'SELECT designation' not in text
        for table in ('allwise', 'sdss_dr16q', 'heasarc_csc', 'gaia_bright', 'fp_xsc', 'euclid_q1'):
            # Any pilot table a query names is in a marked place.
            assert f'FROM {table}' not in text, (page, table)
    js = (site / 'about' / 'brand.js').read_text()
    assert "[data-brand-table]" in js and "[data-brand-cols]" in js and "[data-brand-pilot]" in js
