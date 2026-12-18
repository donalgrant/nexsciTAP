"""
Releases and the instance's own tag (INSTANCES-DESIGN.md, phase 1, 18 December 2026).  A build makes a
release (tests/test_build_images.py);  an instance runs the images tagged at-<instance>, and its panel
moves that tag, on all three images, to a release on purpose, and no other instance's.
"""
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_panel_rewrite import panel  # noqa: E402,F401


class ECR:
    """A stand-in for ECR and ECS:  images by digest, each with its tags."""
    def __init__(self):
        self.repos = {
            'aiab-tap': {'d1': ['aaaaaaa', 'at-pilot'], 'd2': ['bbbbbbb', 'at-demo'], 'd3': ['ccccccc']},
            'aiab-proxy': {'p1': ['aaaaaaa', 'at-pilot'], 'p2': ['bbbbbbb', 'at-demo'], 'p3': ['ccccccc']},
            'aiab-firefly': {'f1': ['2026.4.1-aiab-aaaaaaa', 'at-pilot'], 'f2': ['2026.4.1-aiab-bbbbbbb', 'at-demo'],
                             'f3': ['2026.4.1-aiab-ccccccc'], 'f0': ['2026.4.1']},
        }
        self.restarts = []

    def _find(self, repo, tag):
        return next((d for d, tags in self.repos[repo].items() if tag in tags), None)

    def describe_images(self, repositoryName, imageIds):
        d = self._find(repositoryName, imageIds[0]['imageTag'])
        return {'imageDetails': [{'imageTags': self.repos[repositoryName][d], 'imageDigest': 'sha256:' + d * 10,
                                  'imagePushedAt': datetime(2026, 12, 18, tzinfo=timezone.utc)}]}

    def get_paginator(self, name):
        ecr = self

        class P:
            def paginate(self, repositoryName):
                yield {'imageDetails': [{'imageTags': list(t), 'imagePushedAt': datetime(2026, 12, 18, i, tzinfo=timezone.utc)}
                                        for i, t in enumerate(ecr.repos[repositoryName].values())]}
        return P()

    def batch_get_image(self, repositoryName, imageIds, acceptedMediaTypes):
        d = self._find(repositoryName, imageIds[0]['imageTag'])
        return {'images': [{'imageManifest': d, 'imageManifestMediaType': 'x'}] if d else []}

    def put_image(self, repositoryName, imageManifest, imageManifestMediaType, imageTag):
        for tags in self.repos[repositoryName].values():
            if imageTag in tags:
                tags.remove(imageTag)
        self.repos[repositoryName][imageManifest].append(imageTag)

    def update_service(self, **kw):
        self.restarts.append(kw)


@pytest.fixture
def ecr(panel, monkeypatch):
    e, rec = ECR(), []
    monkeypatch.setattr(panel, 'aws', lambda name, region=None: e)
    monkeypatch.setattr(panel, 'INSTANCE', 'pilot')
    monkeypatch.setattr(panel, 'AT', 'at-pilot')
    monkeypatch.setattr(panel, 'ECR_PREFIX', 'aiab')
    monkeypatch.setattr(panel, 'ecs_service', lambda: {'desiredCount': 1})
    monkeypatch.setattr(panel, 'record', lambda who, action, detail: rec.append((action, detail)))
    return panel, e, rec


def test_running_a_release_moves_this_instances_tag_on_all_three_images_and_no_other(ecr):
    panel, e, rec = ecr
    out = panel.roll_back('ccccccc', 'me')
    assert out['moved'] == ['aiab-tap', 'aiab-proxy', 'aiab-firefly'] and out['restarted']
    assert 'at-pilot' in e.repos['aiab-tap']['d3'] and 'at-pilot' in e.repos['aiab-proxy']['p3']
    assert 'at-pilot' in e.repos['aiab-firefly']['f3']
    assert 'at-demo' in e.repos['aiab-tap']['d2'] and 'at-demo' in e.repos['aiab-firefly']['f2'], 'the other instance is untouched'
    assert rec[0][0] == 'rollback' and rec[0][1]['instance'] == 'pilot' and rec[0][1]['after'] == 'ccccccc'


def test_the_release_list_says_which_runs_here_and_where_else(ecr):
    panel, e, _ = ecr
    got = {i['tag']: i for i in panel.earlier_images()}
    assert set(got) == {'aaaaaaa', 'bbbbbbb', 'ccccccc'}
    assert got['aaaaaaa']['live'] and not got['bbbbbbb']['live']
    assert got['bbbbbbb']['elsewhere'] == ['demo'] and got['aaaaaaa']['elsewhere'] == []
    assert panel.image_tags('aiab-tap')['tags'] == ['aaaaaaa']


@pytest.mark.parametrize('tag, says', [('live', 'commit'), ('at-demo', 'commit'), ('', 'commit'), ('ddddddd', 'no Firefly image')])
def test_only_a_release_that_exists_can_be_run(ecr, tag, says):
    panel, e, _ = ecr
    with pytest.raises(panel.Refused, match=says):
        panel.roll_back(tag, 'me')
    assert 'at-pilot' in e.repos['aiab-tap']['d1'] and not e.restarts
