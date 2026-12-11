"""Files handed out by a signed address (TAP/datafiles.py):  which paths, which tables, which bytes are counted."""
from __future__ import annotations

import pytest

from TAP import datafiles


class FakeS3:
    def __init__(self, catalogs=(), files=None):
        self.catalogs, self.files, self.calls = set(catalogs), files or {}, []

    def list_objects_v2(self, Bucket, Prefix, MaxKeys):
        self.calls.append(('list', Prefix))
        return {'Contents': [{'Key': Prefix + 'part-00.parquet'}]} if Prefix in self.catalogs else {}

    def head_object(self, Bucket, Key):
        if Key not in self.files:
            err = Exception('missing')
            err.response = {'Error': {'Code': '404'}}
            raise err
        return {'ContentLength': self.files[Key]}

    def generate_presigned_url(self, op, Params, ExpiresIn, HttpMethod):
        return f"https://bucket.example/{Params['Key']}?op={op}&range={Params.get('Range', '')}&for={ExpiresIn}"


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv('DATA_FILES', 's3://the-bucket/images/')
    monkeypatch.setenv('CATALOG_PREFIX', 's3://the-bucket/catalogs/')
    (tmp_path / 'TAP').mkdir()
    return tmp_path


@pytest.mark.parametrize('rel', ['../catalogs/allwise/part-00.parquet', 'hops/../../secret', '/etc/passwd', 'hops', 'hops/',
                                 'Hops/x.fits', 'hops/.hidden/x.fits', 'hops/a b.fits', 'hops/x.fits?versionId=1', ''])
def test_only_a_plain_path_under_a_table_is_a_file(rel):
    with pytest.raises(ValueError):
        datafiles.key_of(rel)


def test_a_path_names_its_table_and_key():
    assert datafiles.key_of('hops_obscore/20261210T235730Z/PACS/Group_015_HPF_PACS70.fits') == \
        ('hops_obscore', 'hops_obscore/20261210T235730Z/PACS/Group_015_HPF_PACS70.fits')


def test_only_a_served_table_has_files_and_a_yes_is_kept_a_minute(env):
    s3 = FakeS3(catalogs={'catalogs/hops/'})
    assert datafiles.is_served('hops', str(env), s3) is True
    assert datafiles.is_served('hidden_one', str(env), s3) is False
    assert datafiles.is_served('hops', str(env), s3) is True and datafiles.is_served('hidden_one', str(env), s3) is False
    assert len(s3.calls) == 3                                   # the second yes came from the note;  a no is not kept,
    assert not (env / 'TAP' / '.served' / 'hidden_one').exists()   # or anyone could fill the work area with names


def test_the_size_of_a_file_and_of_one_that_is_not_there(env):
    s3 = FakeS3(files={'images/hops/t/a.fits': 12345})
    assert datafiles.size_of('hops/t/a.fits', s3) == 12345
    assert datafiles.size_of('hops/t/missing.fits', s3) is None


@pytest.mark.parametrize('header, signed, count', [
    (None, None, 1000), ('', None, 1000), ('bytes=0-99', 'bytes=0-99', 100), ('bytes=900-', 'bytes=900-999', 100),
    ('bytes=-50', 'bytes=-50', 50), ('bytes=0-5000', 'bytes=0-999', 1000), ('bytes=2000-3000', None, 1000),
    ('items=0-5', None, 1000), ('bytes=0-1,5-9', None, 1000)])
def test_a_range_is_counted_as_its_bytes_and_anything_else_as_the_whole_file(header, signed, count):
    assert datafiles.asked(header, 1000) == (signed, count)


def test_the_address_is_for_one_method_one_range_and_a_minute(env):
    s3 = FakeS3()
    assert datafiles.signed('hops/t/a.fits', 'GET', 'bytes=0-99', s3) == \
        'https://bucket.example/images/hops/t/a.fits?op=get_object&range=bytes=0-99&for=15'
    assert 'op=head_object&range=&' in datafiles.signed('hops/t/a.fits', 'HEAD', 'bytes=0-99', s3)


def test_a_real_signature_carries_the_range(env, monkeypatch):
    """With boto3 itself:  the range is among the signed headers, so the address serves that range only."""
    boto3 = pytest.importorskip('boto3')
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'AKIAEXAMPLE')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'secret')
    monkeypatch.setenv('AWS_DEFAULT_REGION', 'us-west-2')
    monkeypatch.setattr(datafiles, '_client', None)
    url = datafiles.signed('hops/t/a.fits', 'GET', 'bytes=0-99')
    assert 'X-Amz-SignedHeaders=host%3Brange' in url and 'X-Amz-Expires=15' in url and '/images/hops/t/a.fits?' in url
    assert 'range' not in datafiles.signed('hops/t/a.fits', 'GET').split('X-Amz-SignedHeaders=')[1].split('&')[0]
    monkeypatch.setattr(datafiles, '_client', None)


def test_without_the_setting_there_are_no_files(monkeypatch):
    monkeypatch.delenv('DATA_FILES', raising=False)
    assert datafiles.configured() is None
