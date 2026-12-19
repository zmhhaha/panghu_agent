"""Exercise both commissions with real validators, painter compiler and snapshot boundaries."""
import base64
from hashlib import sha256
import json

import pytest
from agent_service.contracts import ServiceError
from video_workbench import character_studio as studio
from video_workbench.character_studies import package
from video_workbench.art_library import validate_package
from test_character_art import artwork


def keys():
    return {'keys': [[t, 'happy', 1, 0, 0, 0, 0, 0, 1] for t in (0,10,20,30,40,70,80,95)]}


class Model:
    def __init__(self, *answers):
        self.answers, self.prompts = iter(answers), []

    def review(self, messages):
        text, *img = messages[-1]['content']
        self.prompts.append((messages[0]['content'], json.loads(text['text']), bool(img)))
        evidence = []
        if img:
            data = base64.b64decode(img[0]['image_url']['url'].split(',')[1])
            evidence.append(dict(sha256=sha256(data).hexdigest(), model_request_completed=True))
        return json.dumps(next(self.answers)), dict(model_image_evidence=dict(images=evidence))


PASS = dict(summary='造型完整', passed=True, issues=[])
FAIL = dict(summary='需要修改', passed=False, issues=['瞳孔变化不清楚'])


@pytest.fixture
def painted(monkeypatch):
    monkeypatch.setattr(studio, 'art_sheet', lambda d: b'art')
    return studio.design_artwork('storybook', 0, client=Model(artwork(), PASS))


def test_approved_artwork_rehearsal_and_repair_keep_exact_design(painted, monkeypatch):
    assert not painted['video'] and not painted['source']
    monkeypatch.setattr(studio, 'render_rehearsal', lambda d: (b'acting', b'film'))
    corrected = keys()
    corrected['keys'][2][1] = 'worried'
    model = Model(keys(), FAIL, corrected, PASS)
    role = studio.perform_artwork('storybook', 0, base=painted, client=model)
    assert [p[0] for p in model.prompts] == [studio.acting.ACTING_PROMPT, studio.acting.ACTING_REVIEW]*2
    assert all(row[2] for row in model.prompts)
    assert model.prompts[2][1]['review'] == FAIL
    assert role['design'] == dict(painted['design'], acting=corrected)
    assert role['revisions'] == 1 and role['review']['passed']
    role.update(artwork_candidate_id=painted['id'], artwork_sha256=painted['design_sha256'])
    manifest, files = package('test',role)
    validate_package(manifest, files)
    assert 'actingFrame' in manifest['modules'][0]['interface']['guide']
    assert files['character.mjs'] == studio.rig.compile_module(role['design']).encode()


def test_art_rejection_and_printer_changes_stop_before_performance(painted):
    painted['review'] = FAIL
    with pytest.raises(ServiceError, match='approval_required'):
        studio.perform_artwork('storybook', 0, base=painted, client=Model())
    painted['review'] = PASS
    painted['geometry']['module_sha256'] = 'e'*64
    with pytest.raises(ServiceError, match='snapshot_changed'):
        studio.perform_artwork('storybook', 0, base=painted, client=Model())


def test_no_repaint_through_acting_or_palette_only_variant(painted):
    with pytest.raises(ServiceError, match='acting_invalid'):
        studio.perform_artwork('storybook', 0, base=painted, client=Model(artwork(), artwork()))
    alternate = artwork()
    alternate['art']['colors']['a'] = '#980167'
    with pytest.raises(ServiceError, match='design_duplicate'):
        studio.design_artwork('storybook', 1, previous=painted['design'], client=Model(alternate, alternate))


def test_art_review_must_receive_actual_sheet(monkeypatch):
    # A broken transport cannot create an approved asset.
    class Missing(Model):
        def review(self, messages):
            return super().review(messages)[0], {}
    monkeypatch.setattr(studio, 'art_sheet', lambda d: b'art')
    with pytest.raises(ServiceError, match='review_evidence_missing'):
        studio.design_artwork('storybook', 0, client=Missing(artwork(),PASS))
