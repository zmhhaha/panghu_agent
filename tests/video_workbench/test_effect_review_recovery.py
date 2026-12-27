"""Exercise the real commission ledger, gallery and recovery with inert gateways."""
from copy import deepcopy
import hashlib
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError
from video_workbench import effect_review_sampling as sampling, effect_review_recovery as recovery
from video_workbench.animation_method_service import AnimationMethodService
from test_animation_method_service import work, start, finish
from test_animation_skill_method_service import work as skill_work
from test_animation_skill_method_retry import fail_review

OWNER = 'developer'


def new_frame(service, owner, run, parent):
    document = deepcopy(parent['input'])
    frames = document['observation']['frames']
    data = b'additional still from verified test sample'
    checksum = hashlib.sha256(data).hexdigest()
    (service.root / 'frame-inputs' / checksum).write_bytes(data)
    frames.append(dict(frames[-1], frame_id='c-extra-241', file_name='frame-c-extra-241.jpg',
                       sha256=checksum, timestamp_seconds=10))
    return document


def request(source):
    return dict(request_id=str(uuid4()), review_of_commission_id=source,
                budget=dict(max_rounds=1, max_seconds=1200))


def advance_until(service, identity, condition):
    for _ in range(35):
        run = service.commissions.get(OWNER, identity)
        if condition(run):
            return run
        service.advance(OWNER, identity)
    pytest.fail(str(run['summary']))


@pytest.mark.parametrize('still_missing', [True, False])
def test_pure_gap_one_recheck_restart_same_media_and_one_validation(skill_work, monkeypatch, still_missing):
    service, creator, reviewer, renderer = skill_work
    reviewer.incomplete = True
    monkeypatch.setattr(sampling, 'supplemental_review_document', new_frame)
    identity = start(service, budget=dict(max_rounds=3, max_seconds=600))['id']
    run = advance_until(service, identity, lambda r: any(recovery.supplemental(o) for o in r['operations']))
    parent, extra = [op for op in run['operations'] if op['stage'] == 'review']
    assert not run['reviews'] and not service.get(OWNER, identity)['validations']
    assert service.get(OWNER, identity)['evidence_state'] == 'supplementing'
    assert extra['input']['criteria'] == parent['input']['criteria']
    assert extra['input']['comparison'] == parent['input']['comparison']
    assert extra.get('evaluation_skill_binding') == parent.get('evaluation_skill_binding')
    assert len(extra['input']['observation']['frames']) == 3
    reviewer.incomplete = still_missing
    service = AnimationMethodService(service.root, author_gateway=creator, review_gateway=reviewer, renderer=renderer)
    detail = finish(service, identity)
    assert detail['usage'] == dict(creator=2, render=1, review=2)
    assert len(renderer.calls) == 1 and len(reviewer.submissions) == 2
    assert len(detail['reviews']) == len(detail['validations']) == 1
    assert detail['reviews'][0]['evidence']['parent_review']['id'] == parent['id']
    assert service.commissions.operation(OWNER, parent['id']) == parent
    assert detail['stop_reason'] == ('needs_evidence' if still_missing else 'goal_met')
    assert not detail['can_recheck_evidence']
    assert detail['validations'][0]['acceptance'] is None
    with pytest.raises(ServiceError, match='recheck_unavailable'):
        service.start(OWNER, request(identity))


def test_no_increment_stops_even_with_unused_creator_budget(work, monkeypatch):
    service, creator, reviewer, renderer = work
    reviewer.incomplete = True
    monkeypatch.setattr(sampling, 'supplemental_review_document', lambda *args: None)
    identity = start(service, budget=dict(max_rounds=3, max_seconds=600))['id']
    detail = finish(service, identity)
    assert detail['stop_reason'] == 'needs_evidence' and detail['evidence_reason'] == 'no_new_frames'
    assert detail['usage'] == dict(creator=2, render=1, review=1)
    assert not detail['can_retry'] and not detail['can_recheck_evidence']
    assert service.catalogue(OWNER)['effects'][0]['commissions'][0]['evidence_state'] == 'needs_evidence'


@pytest.mark.parametrize('with_base', [False, True])
def test_one_historical_recheck_preserves_validation_and_ledger(skill_work, monkeypatch, with_base):
    service, creator, reviewer, renderer = skill_work
    base = finish(service, start(service)['id'])['id'] if with_base else None
    if with_base:
        collect = reviewer.collect
        def neutral(*args):
            result = collect(*args)
            if result['review']['outcome'] == 'inconclusive':
                result['review']['preferred_candidate_id'] = None
            return result
        reviewer.collect = neutral
    reviewer.incomplete = True
    source = finish(service, start(service, base_commission_id=base)['id'])
    assert source['can_recheck_evidence']
    before = service.commissions.get(OWNER, source['id'])
    counts = len(creator.submissions), len(renderer.calls)
    body = request(source['id'])
    with pytest.raises(ServiceError, match='not_found'):
        service.start('other', body)
    with pytest.raises(ServiceError):
        service.start(OWNER, dict(body, goal='change'))
    with pytest.raises(ServiceError):
        service.start(OWNER, dict(body, budget=dict(max_rounds=2, max_seconds=1200)))
    reviewer.incomplete = False
    monkeypatch.setattr(sampling, 'supplemental_review_document', new_frame)
    child = service.start(OWNER, body)
    assert service.start(OWNER, body)['id'] == child['id']
    with pytest.raises(ServiceError, match='recheck_unavailable'):
        service.start(OWNER, request(source['id']))
    assert not service.get(OWNER, source['id'])['can_recheck_evidence']
    detail = finish(service, child['id'])
    assert detail['stop_reason'] == 'goal_met', detail['summary']
    assert detail['usage'] == dict(creator=0, render=0, review=1)
    assert (len(creator.submissions), len(renderer.calls)) == counts
    assert service.commissions.get(OWNER, source['id']) == before
    assert service.get(OWNER, source['id'])['validations'] == source['validations']
    assert detail['reviews'][0]['candidate_id'] == source['reviews'][0]['candidate_id']
    assert detail['effect']['commissions'][-1]['kind'] == 'evidence_review'
    # An inconclusive comparison retains the original cover. Its review
    # link must never point to a different sample that happened to beat it later.
    assert detail['effect']['review_commission_id'] == (base if with_base else child['id'])
    monkeypatch.setenv('VIDEO_EFFECT_EVIDENCE_RECHECK', '0')
    assert service.start(OWNER, body)['id'] == child['id']


def test_explicit_recheck_without_extra_frames_costs_nothing(work, monkeypatch):
    service, _, reviewer, _ = work
    reviewer.incomplete = True
    source = finish(service, start(service)['id'])
    monkeypatch.setattr(sampling, 'supplemental_review_document', lambda *args: None)
    detail = finish(service, service.start(OWNER, request(source['id']))['id'])
    assert detail['evidence_reason'] == 'no_new_frames'
    assert detail['usage'] == dict(creator=0, render=0, review=0)
    assert not detail['can_retry'] and not detail['can_recheck_evidence']


def test_failed_review_cannot_silently_re_render_or_start_twice(work):
    service, creator, reviewer, renderer = work
    failed = fail_review(service, start(service)['id'])
    identity = failed['id']
    assert service.get(OWNER, identity)['evidence_state'] == 'waiting_for_review'
    path = renderer.media_path(renderer.calls[-1])
    original = path.read_bytes()
    path.write_bytes(b'changed')
    with pytest.raises(ServiceError, match='media_changed'):
        start(service, retry_of_commission_id=identity)
    path.write_bytes(original)
    child = start(service, retry_of_commission_id=identity)
    with pytest.raises(ServiceError, match='retry_blocked'):
        start(service, retry_of_commission_id=identity)
    path.write_bytes(b'changed after preflight')
    detail = finish(service, child['id'])
    assert detail['state'] == 'failed' and detail['error'] == 'effect_review_retry_blocked'
    assert len(renderer.calls) == 1 and len(creator.submissions) == 2 and not reviewer.submissions


def test_preference_and_defect_veto_gap():
    selection = dict(insufficient_criterion_ids=['c'], unobserved_criterion_ids=[], reason_codes=[])
    assert recovery.pure_gap(selection)
    assert not recovery.pure_gap(dict(selection, failed_criterion_ids=['d']))
    assert not recovery.pure_gap(dict(selection, reason_codes=['developer_and_reviewer_disagree']))
    assert not recovery.pure_gap(dict(outcome='inconclusive'))


def test_failed_supplement_keeps_first_report_without_paid_retries(work, monkeypatch):
    service, _, reviewer, renderer = work
    reviewer.incomplete = True
    monkeypatch.setattr(sampling, 'supplemental_review_document', new_frame)
    identity = start(service, budget=dict(max_rounds=3, max_seconds=600))['id']
    run = advance_until(service, identity, lambda r: any(recovery.supplemental(o) for o in r['operations']))
    parent, extra = [op for op in run['operations'] if op['stage'] == 'review']
    service.commissions.claim(OWNER, extra['id'])
    service.commissions.fail(OWNER, extra['id'], 'animation_method_review_timeout')
    detail = finish(service, identity)
    assert detail['stop_reason'] == 'needs_evidence' and detail['evidence_reason'] == 'review_error'
    assert detail['reviews'][0]['operation_id'] == parent['id']
    assert not detail['can_retry'] and not detail['can_recheck_evidence']
    assert len(renderer.calls) == 1 and detail['usage']['review'] == 2


def test_restart_after_validation_cannot_purchase_a_late_supplement(work, monkeypatch):
    service, _, reviewer, _ = work
    reviewer.incomplete = True
    monkeypatch.setattr(sampling, 'supplemental_review_document', lambda *args: None)
    identity = start(service, budget=dict(max_rounds=3, max_seconds=600))['id']
    advance_until(service, identity, lambda r: any(op['stage'] == 'review' and op['status'] == 'completed'
                                                  for op in r['operations']))
    original = service.commissions.record_review
    def crash(*args):
        raise OSError('worker lost after unique validation')
    monkeypatch.setattr(service.commissions, 'record_review', crash)
    with pytest.raises(OSError):
        service.advance(OWNER, identity)
    monkeypatch.setattr(service.commissions, 'record_review', original)
    monkeypatch.setattr(sampling, 'supplemental_review_document', new_frame)
    detail = finish(service, identity)
    assert detail['evidence_reason'] == 'no_new_frames'
    assert len(reviewer.submissions) == len(detail['validations']) == 1
