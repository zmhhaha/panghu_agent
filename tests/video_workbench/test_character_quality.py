from hashlib import sha256
from io import BytesIO
import json
from types import SimpleNamespace

import pytest
from PIL import Image

from agent_service.contracts import ServiceError
from video_workbench import character_quality as quality, character_studio as studio
from test_character_studio import Model, artwork, FAIL, PASS


def png(size, color):
    buf = BytesIO()
    Image.new('RGB', size, color).save(buf, 'PNG')
    return buf.getvalue()


@pytest.fixture
def reference(monkeypatch):
    data = png((1228, 240), 'red')
    pin = dict(commit='d'*40, sha256=sha256(data).hexdigest())
    monkeypatch.setenv('VIDEO_ART_REVIEW_REFERENCES', json.dumps({'pid':pin}))
    calls = []

    def fetch(commit, path):
        calls.append((commit, path))
        return {'quality.png': data}

    repo = SimpleNamespace(git=SimpleNamespace(read_files=fetch))
    assert quality.load_reference(repo, 'other') is None and not calls
    result = quality.load_reference(repo, 'pid')
    assert calls == [('d'*40, 'projects/pid/review-reference')]
    return result


def test_pinned_comparison_in_review_only(monkeypatch, reference):
    poster = png((1228,476), 'blue')
    monkeypatch.setattr(studio, 'art_sheet', lambda design: poster)
    ok = dict(PASS, summary='【轮廓】肩线比参照清楚【光影】眼下层次相当【表情】惊喜更鲜明')
    images = []

    class Agent(Model):
        def execute(self, mode, system, task, image):
            images.append(image)
            return super().execute(mode, system, task, image)

    agent = Agent(artwork(), FAIL, artwork(), ok)
    agent.reference = reference
    result = studio.design_artwork('student', 0, client=agent)
    assert images[0] is None and images[2] == poster == result['poster']
    assert images[1] == images[3] and images[1] != poster
    composite = Image.open(BytesIO(images[1]))
    assert composite.size == (1228,728)
    assert composite.getpixel((0,0)) == (0,0,255)
    assert composite.getpixel((0,727)) == (255,0,0)
    fact = result['review']['comparison']
    assert fact['candidate_sha256'] == result['poster_sha256']
    assert fact['sheet_sha256'] == sha256(images[1]).hexdigest()
    assert fact['sha256'] == reference.sha256
    assert result['history'][0]['review']['issues'] == FAIL['issues']


def test_missing_comparison_never_passes(monkeypatch, reference):
    monkeypatch.setattr(studio, 'art_sheet', lambda d: png((1228,476), 'blue'))
    model = Model(artwork(), PASS)
    model.reference = reference
    with pytest.raises(ServiceError, match='evidence_incomplete'):
        studio.design_artwork('student', 0, client=model)


@pytest.mark.parametrize('data', [None, b'wrong', png((10,10),'red')])
def test_broken_pin_fails_closed(reference, data):
    repo = SimpleNamespace(git=SimpleNamespace(read_files=lambda *_: {'quality.png':data}))
    with pytest.raises(ServiceError, match='reference_invalid'):
        quality.load_reference(repo, 'pid')
