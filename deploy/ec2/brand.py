#!/usr/bin/env python
"""
Keep the instance's look level with what its administrators set (INSTANCES-DESIGN.md, 18 December 2026).

    brand.py <catalog prefix> <target folder> [<seconds between looks>]

An instance's brand is <catalog prefix>_brand/:  brand.json and the picture files it names.  The control
panel's "Look" card writes them.  This copies them, checked, to <target folder> in the work area, which the
service serves (/workspace/brand/), where the pages' brand.js fetches them.  No brand.json:  the folder is
emptied, and the pages keep what they say themselves (the pilot's look).

Only the fields of FIELDS are copied, each plain text cut to its length;  colors are #rrggbb;  links are
https;  pictures are PNG, JPEG or WebP by their first bytes, at most MAX_PICTURE bytes, at most MAX_PICTURES.
No SVG:  served from the service's own host, an SVG could carry a script.  The pages write every field as
text, never as markup.
"""

import json
import os
import re
import sys
import tempfile
import time

FOLDER = '_brand/'
TEXT = {'title': 80, 'short': 24, 'tagline': 400, 'status': 600, 'credit': 600, 'contact': 200, 'homeName': 40,
        'about': 1200}
COLORS = ('dark', 'accent', 'link', 'background')
SIZES = ('small', 'large')       # a logo's size beside the others;  none:  the usual
MAX_PICTURE = 300_000
MAX_PICTURES = 12
MAX_LINKS = 8
NAME = re.compile(r'[a-z0-9][a-z0-9_.-]{0,60}\.(png|jpg|jpeg|webp)')
COLOR = re.compile(r'#[0-9a-fA-F]{6}')
MAGIC = {b'\x89PNG\r\n\x1a\n': 'png', b'\xff\xd8\xff': 'jpg'}


def text(v, most):
    return ' '.join(str(v).split())[:most] if isinstance(v, (str, int, float)) and not isinstance(v, bool) else ''


def https(v):
    v = str(v or '')
    return v if re.fullmatch(r'https://[A-Za-z0-9.-]+(/[^\s<>"\'`]*)?', v) and len(v) <= 300 else ''


def picture_kind(data):
    for magic, kind in MAGIC.items():
        if data.startswith(magic):
            return kind
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    return None


def brand(given, have):
    """The brand as the pages are given it, from brand.json's text and the pictures that are there
    ({name: bytes}):  None for no brand."""
    try:
        d = json.loads(given)
    except ValueError:
        return None
    if not isinstance(d, dict):
        return None
    out = {k: text(d.get(k), n) for k, n in TEXT.items() if text(d.get(k), n)}
    t = str(d.get('exampleTable') or '')
    if re.fullmatch(r'[a-z_][a-z0-9_]{0,62}', t):
        out['exampleTable'] = t          # a table of the instance's own, for the pages' examples
    out['colors'] = {k: d['colors'][k] for k in COLORS
                     if isinstance(d.get('colors'), dict) and COLOR.fullmatch(str(d['colors'].get(k, '')))}

    def logos(key):
        got = []
        for g in (d.get(key) or [])[:MAX_PICTURES] if isinstance(d.get(key), list) else []:
            if not isinstance(g, dict) or not NAME.fullmatch(str(g.get('file', ''))) or g['file'] not in have:
                continue
            got.append({'file': g['file'], 'alt': text(g.get('alt'), 120), 'href': https(g.get('href')),
                        'size': g.get('size') if g.get('size') in SIZES else ''})
        return got
    out['header'], out['footer'] = logos('header'), logos('footer')
    out['links'] = [{'text': text(x.get('text'), 80), 'href': https(x.get('href'))}
                    for x in (d.get('links') or [])[:MAX_LINKS] if isinstance(d.get('links'), list) and isinstance(x, dict)
                    and text(x.get('text'), 80) and https(x.get('href'))]
    return out


def _write(path, data):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.brand')
    with os.fdopen(fd, 'wb') as f:
        f.write(data)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def keep(target, found, pictures):
    """Make the target folder hold the brand (None:  nothing).  True if anything changed."""
    os.makedirs(target, exist_ok=True)
    want = {}
    if found:
        used = {g['file'] for g in found['header'] + found['footer']}
        want = {n: b for n, b in pictures.items() if n in used}
        want['brand.json'] = json.dumps(found, sort_keys=True).encode()
    changed = False
    for name in os.listdir(target):
        if name.startswith('.'):
            continue
        if name not in want:
            os.unlink(os.path.join(target, name))
            changed = True
    for name, data in want.items():
        path = os.path.join(target, name)
        try:
            with open(path, 'rb') as f:
                if f.read() == data:
                    continue
        except OSError:
            pass
        _write(path, data)
        changed = True
    return changed


def split(prefix):
    """('bucket', 'prefix of the brand folder') from s3://bucket/catalogs/."""
    rest = prefix[len('s3://'):] if prefix.startswith('s3://') else prefix
    bucket, _, path = rest.partition('/')
    path = path.strip('/')
    return bucket, (path + '/' if path else '') + FOLDER


def look(s3, bucket, folder, target):
    try:
        given = s3.get_object(Bucket=bucket, Key=folder + 'brand.json')['Body'].read(20000).decode('utf-8', 'replace')
    except Exception as e:
        code = getattr(e, 'response', {}).get('Error', {}).get('Code', '')
        if code not in ('NoSuchKey', '404'):
            raise                   # not "there is none":  leave the brand as it is
        given = ''
    pictures = {}
    if given:
        try:
            names = [g.get('file') for k in ('header', 'footer') for g in (json.loads(given).get(k) or [])
                     if isinstance(g, dict)][:MAX_PICTURES]
        except (ValueError, AttributeError):
            names = []
        for n in names:
            if not NAME.fullmatch(str(n)) or n in pictures:
                continue
            try:
                body = s3.get_object(Bucket=bucket, Key=folder + n)['Body'].read(MAX_PICTURE + 1)
            except Exception:
                continue
            if len(body) <= MAX_PICTURE and picture_kind(body):
                pictures[n] = body
    if keep(target, brand(given, pictures) if given else None, pictures):
        print('brand: changed', flush=True)


def main():
    import boto3
    prefix, target = sys.argv[1], sys.argv[2]
    every = float(sys.argv[3]) if len(sys.argv) > 3 else 0
    bucket, folder = split(prefix)
    s3 = boto3.client('s3', region_name=os.environ.get('AWS_REGION') or None)
    while True:
        try:
            look(s3, bucket, folder, target)
        except Exception as e:
            print(f'WARNING: could not read the brand: {e!r}', file=sys.stderr, flush=True)
        if not every:
            break
        time.sleep(every)


if __name__ == '__main__':
    main()
