from copy import deepcopy
import hashlib
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_animation_review import REVIEW_PACKED_PROFILE
from video_workbench.production_refinement_driver import ProductionRefinementDriver
from test_film_creation_workflow import OWNER, env
from test_production_refinement_driver import baseline, state


def driver(env, tmp_path, *, sampling_client=None, timeline_review=False):
    reviewer = SimpleNamespace(profile=REVIEW_PACKED_PROFILE, preflight=lambda deadline: dict(ready=True))
    return ProductionRefinementDriver(env.store, env.workflow, reviewer, tmp_path / 'formal',
        sampling_client=sampling_client, timeline_review=timeline_review)


def test_timeline_freeze_uses_actual_film_clock_and_preserves_legacy_context(env, tmp_path):
    source = baseline(env)
    legacy = driver(env, tmp_path).freeze(OWNER, env.project['id'], source)
    real = driver(env, tmp_path, timeline_review=True)
    frozen = real.freeze(OWNER, env.project['id'], source)
    assert 'review_timeline' not in legacy and 'timeline_batch_seconds' not in legacy
    assert frozen['timeline_batch_seconds'] == 1200
    timeline = frozen['review_timeline']
    snapshot = env.workflow.render_snapshot(source['version_id'])
    assert timeline['fps'] == snapshot['clock']['fps']
    assert timeline['frame_count'] == snapshot['clock']['frame_count']
    assert timeline['shots'] == [
        dict(shot_id=scene['scene_id'], start_frame=round(scene['start_seconds'] * timeline['fps']),
             end_frame=round(scene['end_seconds'] * timeline['fps']))
        for scene in env.film['scenes']]
    assert timeline['state_windows'] == []
    output = dict(source=dict(source, version_id='new-render', sha256='f' * 64),
                  snapshot_sha256='a' * 64, review_timeline=deepcopy(timeline))
    verification = real.verification_context(frozen, output, [dict(time_seconds=[0, 1 / timeline['fps']])])
    assert verification['source'] == output['source']
    assert verification['snapshot_sha256'] == output['snapshot_sha256']
    assert 'review_timeline' not in verification and 'timeline_batch_seconds' not in verification
    assert timeline['state_windows'] == output['review_timeline']['state_windows'] == []


class TimelineSampler:
    def __init__(self):
        self.registered = None
        self.status = 'queued'
        self.downloads = 0

    def get(self, owner, identity):
        if self.registered is None:
            raise ServiceError('visual_sampling_not_found', 404)
        assert owner == OWNER and identity == self.registered['operation_id']
        return dict(self.registered, state=self.status, stop_proven=self.status == 'completed',
                    sampling_manifest_sha256='c' * 64)

    def prepare_media(self, owner, identity, source, policy, media, *, deadline_at):
        assert self.registered is None
        assert hashlib.sha256(media).hexdigest() == source['media_sha256']
        self.registered = dict(operation_id=identity, source=source, policy=deepcopy(policy), deadline_at=deadline_at)
        timeline = policy['timeline']
        self.rows = [dict(frame_index=shot['start_frame'], shot_id=shot['shot_id'],
            frame_id='timeline-%06d' % shot['start_frame'],
            timestamp_seconds=shot['start_frame'] / timeline['fps'], mime='image/jpeg',
            selection_reasons=['shot_start'], window_ids=[], raw=b'synthetic-bytes') for shot in timeline['shots']]
        return self.get(owner, identity)

    def manifest(self, owner, identity):
        current = self.get(owner, identity)
        return dict(manifest_sha256=current['sampling_manifest_sha256'], policy=current['policy'],
            source=dict(timeline_sha256=digest(current['policy']['timeline'])),
            frames=[dict(original={k: v for k, v in row.items() if k != 'raw'},
                bytes=len(row['raw']), sha256=hashlib.sha256(row['raw']).hexdigest()) for row in self.rows])

    def read_frames(self, owner, identity):
        self.get(owner, identity)
        self.downloads += 1
        return deepcopy(self.rows)


def test_timeline_driver_resumes_same_sampling_and_reuses_verified_local_frames(env, tmp_path, monkeypatch):
    sampler = TimelineSampler()
    real = driver(env, tmp_path, sampling_client=sampler, timeline_review=True)
    frozen = real.freeze(OWNER, env.project['id'], baseline(env))
    current = state(frozen)
    with pytest.raises(ServiceError, match='production_refinement_sampling_pending'):
        real._timeline_samples('timeline-key', frozen, current)
    assert sampler.registered['policy']['strategy'] == 'formal_timeline'
    assert sampler.registered['policy']['timeline'] == frozen['review_timeline']
    assert sampler.registered['source']['snapshot_sha256'] == frozen['snapshot_sha256']
    monkeypatch.setattr(real.film, 'video', lambda *a: pytest.fail('unexpected repeat media fetch'))
    with pytest.raises(ServiceError, match='production_refinement_sampling_pending'):
        real._timeline_samples('timeline-key', frozen, current)
    sampler.status = 'completed'
    manifest, rows = real._timeline_samples('timeline-key', frozen, current)
    assert rows == sampler.rows
    assert sampler.downloads == 1
    assert real._timeline_samples('timeline-key', frozen, current) == (manifest, rows)
    assert sampler.downloads == 1
    frame_id, checksum = rows[0]['frame_id'], manifest['frames'][0]['sha256']
    current['context'] = frozen
    assert real.timeline_review_frame(current, frame_id, checksum) == rows[0]['raw']
    with pytest.raises(ServiceError, match='production_refinement_evidence_frame_not_found'):
        real.timeline_review_frame(current, frame_id, 'a' * 64)
    (real.root / current['id'] / 'timeline-evidence' / '0').write_bytes(b'changed')
    with pytest.raises(ServiceError, match='production_refinement_sampling_identity_changed'):
        real._timeline_samples('timeline-key', frozen, current)
