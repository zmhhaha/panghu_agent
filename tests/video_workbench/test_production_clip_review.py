from copy import deepcopy
import hashlib
from uuid import UUID

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.profiles import video_animation_review as visual
from video_workbench.production_clip_review import ProductionClipReview
from test_visual_sampling_http import OWNER, env, fake_decoder


class ReviewPeer:
    profile = visual.REVIEW_PACKED_PROFILE

    def __init__(self):
        self.jobs = {}
        self.ambiguous = False
        self.submissions = 0
        self.cancellations = []
        self.current = {}

    def for_context(self, owner, project_id, source, *, source_sha256):
        return self

    def lookup(self, identity):
        if identity not in self.jobs:
            raise ServiceError('film_review_not_found', 404)
        return dict(job_id=identity, state='completed', stop_proven=True)

    def status(self, identity):
        if identity not in self.current:
            raise ServiceError('film_review_not_found', 404)
        return self.current[identity]

    def cancel_operation(self, identity):
        self.cancellations.append(identity)
        return self.status(identity)

    def prepare_submission(self, identity, document, deadline, files, *, evaluation_skill_binding):
        visual.validate_review_input(document)
        assert evaluation_skill_binding['skill_id'] == 'production-review'

        def submit():
            self.submissions += 1
            self.jobs[identity] = deepcopy(document), files
            if self.ambiguous:
                raise ServiceError('film_review_transport_unavailable', 503)
            return self.lookup(identity)
        return submit

    def collect(self, identity, checksum, document):
        assert (document, checksum) == (self.jobs[identity][0], digest(document))
        frame = document['observation']['frames'][0]
        return dict(summary='Visible edge', issues=[dict(issue_id='first-edge', severity='minor',
            kind='composition', start_seconds=0, end_seconds=0, problem='Weak edge',
            change_target='Retain edge contrast', frame_ids=[frame['frame_id']])],
            limitations=document['observation']['limitations'], evidence_scope='visual_only')

    def model_frame_receipt(self, identity):
        document, files = self.jobs[identity]
        rows = [dict(sha256=frame['sha256'], media_type='image/jpeg', model_request_completed=True,
            model_request_sha256='b' * 64, byte_length=len(files[frame['file_name']]),
            input_item_index=0, part_index=index) for index, frame in enumerate(document['observation']['frames'])]
        return dict(schema='agent-model-image-evidence.v1', job_id=str(UUID(int=1)), attempt_id=str(UUID(int=2)),
            request_sha256='c' * 64, evidence_scope='completed_upstream_transport', images=rows)


def metadata(raw, version='render-first', offset=6):
    return dict(run_id='original-run', version_id=version, sha256=hashlib.sha256(raw).hexdigest(),
        source_sha256='a' * 64, duration_seconds=1, offset_seconds=offset)


def freeze(adapter, env, source, baseline=None):
    return adapter.freeze(OWNER, 'project-1', 'durable-review-1', source, baseline=baseline,
        narration='阳光离开日缘。', visual_relation='光点向画面右方离开。', deadline_at=env.deadline)


def test_shared_evidence_and_ambiguous_admission_recover_once(env, monkeypatch, tmp_path):
    fake_decoder(monkeypatch)
    raw = b'candidate-mp4-sha-test'
    path = tmp_path / 'render.mp4'
    path.write_bytes(raw)
    peer = ReviewPeer()
    adapter = ProductionClipReview(env.client, peer)
    intent = freeze(adapter, env, metadata(raw))
    status = adapter.advance(intent, path)
    assert status['state'] == 'sampling' and peer.submissions == 0
    env.service.advance(OWNER, status['sampling_id'])
    assert adapter.advance(intent, path)['state'] == 'review_ready'
    peer.ambiguous = True
    with pytest.raises(ServiceError, match='film_review_transport_unavailable'):
        adapter.advance(intent, path, submit=True)
    output = adapter.advance(intent, path)
    assert peer.submissions == 1 and output['state'] == 'completed'
    clip = output['clip']
    assert clip['issues'][0]['absolute_start_seconds'] == 6
    assert clip['issues'][0]['frames'][0]['absolute_seconds'] == 6
    assert not clip['audio_reviewed'] and not clip['continuous_playback_reviewed']
    frames = adapter.author_frames(intent, output, count=2)
    assert len(frames) == 2 and [frame['absolute_seconds'] for frame in frames] == [6, 6.666667]
    assert all(row['role'] == 'clip' and hashlib.sha256(row['raw']).hexdigest() == row['sha256'] for row in frames)


def test_baseline_is_separately_bound_and_compares_aligned_samples(env, monkeypatch):
    fake_decoder(monkeypatch)
    peer = ReviewPeer()
    adapter = ProductionClipReview(env.client, peer)
    raw, baseline = b'new', b'baseline'
    intent = freeze(adapter, env, metadata(raw), metadata(baseline, 'render-baseline'))
    with pytest.raises(ServiceError, match='production_clip_review_media_changed'):
        adapter.advance(intent, raw, baseline_media=b'wrong')
    progress = adapter.advance(intent, raw, baseline_media=baseline)
    env.service.advance(OWNER, progress['sampling_id'])
    progress = adapter.advance(intent, raw, baseline_media=baseline, submit=True)
    assert progress['target'] == 'baseline' and progress['state'] == 'sampling'
    env.service.advance(OWNER, progress['sampling_id'])
    outcome = adapter.advance(intent, raw, baseline_media=baseline, submit=True)
    comparison = outcome['comparison']
    assert peer.submissions == 2
    assert comparison['baseline']['source']['version_id'] == 'render-baseline'
    assert outcome['clip']['review_id'] != comparison['baseline']['review_id']
    assert comparison['aligned_frames'][0]['clip']['absolute_seconds'] == 6
    assert comparison['aligned_frames'][0]['baseline']['absolute_seconds'] == 6


def test_cancel_discovers_original_children_without_sampling_or_admitting(env):
    peer = ReviewPeer()
    adapter = ProductionClipReview(env.client, peer)
    raw, baseline = b'clip', b'baseline'
    intent = freeze(adapter, env, metadata(raw), metadata(baseline, 'render-baseline'))
    progress = adapter.advance(intent, raw, baseline_media=baseline)
    review_id = progress['review_id']
    peer.current[review_id] = dict(state='cancelling', stop_proven=False)
    first = adapter.cancel(intent)
    assert first['state'] == 'cancelling' and not first['stop_proven']
    assert [child['state'] for child in first['children']] == ['cancelled', 'cancelling', 'absent', 'absent']
    assert peer.cancellations == [review_id] and peer.submissions == 0
    peer.current[review_id] = dict(state='cancelled', stop_proven=True)
    reopened = ProductionClipReview(env.client, peer)
    second = reopened.cancel(intent)
    assert second['state'] == 'cancelled' and second['stop_proven']
    assert peer.cancellations == [review_id] and peer.submissions == 0


def test_cancel_uncertain_service_state_cannot_prove_stop(env, monkeypatch):
    peer = ReviewPeer()
    adapter = ProductionClipReview(env.client, peer)
    intent = freeze(adapter, env, metadata(b'clip'))

    def unreachable(identity):
        raise ServiceError('film_review_transport_unavailable', 503)

    monkeypatch.setattr(peer, 'status', unreachable)
    output = adapter.cancel(intent)
    assert output['state'] == 'cancelling' and not output['stop_proven']
    assert output['children'][1]['error'] == 'film_review_transport_unavailable'
    assert peer.cancellations == [] and peer.submissions == 0
