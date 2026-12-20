"""Exercise both commissions with real validators, painter compiler and snapshot boundaries."""
from copy import deepcopy
from hashlib import sha256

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

    def execute(self, mode, system, task, poster):
        self.prompts.append((system, deepcopy(task), bool(poster)))
        evidence = []
        if poster:
            evidence.append(dict(sha256=sha256(poster).hexdigest(), model_request_completed=True))
        return next(self.answers), dict(model_image_evidence=dict(images=evidence))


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
    from video_workbench import character_quality
    assert [p[0] for p in model.prompts] == [studio.acting.ACTING_PROMPT + character_quality.CRAFT,
                                            studio.acting.ACTING_REVIEW + character_quality.STANDARD]*2
    assert all(row[2] for row in model.prompts)
    assert model.prompts[2][1]['review'] == FAIL
    assert role['design'] == dict(painted['design'], acting=corrected)
    assert role['revisions'] == 1 and role['review']['passed']
    role.update(artwork_candidate_id=painted['id'], artwork_sha256=painted['design_sha256'])
    manifest, files = package('test',role)
    validate_package(manifest, files)
    assert 'actingFrame' in manifest['modules'][0]['interface']['guide']
    assert files['character.mjs'] == studio.rig.compile_module(role['design']).encode()


def test_missing_evidence_cannot_start_another_paid_redraw_or_pass(painted, monkeypatch):
    monkeypatch.setattr(studio, 'render_rehearsal', lambda d: (b'acting', b'film'))
    review = dict(summary='需要上下文', passed=False, issues=['【补看】补充停下前后的呼吸动作'])
    for performance in [False, True]:
        model = Model(keys() if performance else artwork(), review)
        role = (studio.perform_artwork('storybook', 0, base=painted, client=model) if performance
                else studio.design_artwork('storybook', 0, client=model))
        assert len(model.prompts) == 2 and role['revisions'] == 0
        assert role['review'] == review and not role['history']
    assert studio._needs_redraw(review, dict(passed=False))
    mixed = dict(review, issues=review['issues'] + ['【修订】握笔时手与笔分开'])
    assert studio._needs_redraw(mixed, dict(passed=True))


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
        def execute(self, *args):
            return super().execute(*args)[0], {}
    monkeypatch.setattr(studio, 'art_sheet', lambda d: b'art')
    with pytest.raises(ServiceError, match='review_evidence_missing'):
        studio.design_artwork('storybook', 0, client=Missing(artwork(),PASS))
