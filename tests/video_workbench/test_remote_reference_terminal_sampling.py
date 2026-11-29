"""Rounded terminal requests stay inside the clip with measured PTS intact."""
from copy import deepcopy
import math
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.video_learning_service import VideoLearningService
from video_workbench.visual_sampling import VisualSamplingService
from test_remote_reference_services import Remote, OWNER, register
from test_video_learning_service import Gateway


class QuantizedRemote(Remote):
    def __init__(self):
        super().__init__()
        self.source['duration_seconds'] = 150.
        self.source['quality']['selected']['fps'] = 30
        self.source.pop('source_snapshot_sha256')
        self.source['source_snapshot_sha256'] = digest(self.source)
        self.force_outside = False

    def observe(self, source, *, times, **kwargs):
        observed = super().observe(source, times=times, **kwargs)
        for frame, request in zip(observed['frames'], observed['coverage']['requests']):
            ticks = 3390 if self.force_outside else math.ceil(frame['requested_time'] * 30)
            for row in (frame, request):
                row.update(actual_pts=ticks / 30, pts_ticks=ticks, time_base=[1, 30])
        return observed


def system(tmp_path):
    remote = QuantizedRemote()
    service = VideoLearningService(tmp_path / 'learning', author_gateway=Gateway(),
        review_gateway=Gateway(), renderer=object(), remote_media_adapter=remote)
    service.sampling_service = VisualSamplingService(tmp_path / 'sampling')
    ref, _ = register(service, picture=False)
    return service, remote, ref


def test_terminal_supplemental_request_retains_intent_and_measured_last_frame(tmp_path):
    service, remote, ref = system(tmp_path)
    project = service.start(OWNER, dict(request_id=uuid4().hex, title='Last in-scope frame',
        goal='Inspect the final gate count.', reference_ids=[ref['id']],
        start_seconds=109, end_seconds=113, use_wikiskill=False))
    run = service.store.read('experiments', OWNER, project['latest_experiment_id'])
    frozen = deepcopy(run['frozen'])
    original = [109.5, 110.7667, 111.2667, 112.2333, 112.5, 112.9667]
    request = dict(reference_id=ref['id'], times=original, quality='detail',
        reason='Inspect the final in-scope gate count.')
    run['remote_observation_pending'] = dict(operation_id=run['id'] + '-reference-1',
        source_operation_id=run['id'] + '-1', request=deepcopy(request), stage='author')
    service.store.put('experiments', run)

    assert service._resume_remote_observation(run) is True
    retained = run['remote_observations'][0]
    assert retained['request'] == request
    frame = retained['observation']['frames'][-1]
    assert frame['actual_pts'] == 3389 / 30 < 113
    assert frame['pts_ticks'] == 3389 and frame['time_base'] == [1, 30]
    assert frame['requested_time'] <= frame['actual_pts']
    assert remote.reads[-1]['times'][:-1] == original[:-1]
    selection = retained['observation']['coverage']['time_selection']
    assert selection['requested_times'] == original
    assert selection['effective_requested_times'] == remote.reads[-1]['times']
    assert run['frozen'] == frozen
    assert not service.author.submissions and not service.reviewer.submissions

    sampler = service.sampling_service
    with sampler._db(readonly=True) as db:
        ids = [row[0] for row in db.execute('SELECT operation_id FROM samples')]
    manifests = [sampler.get(OWNER, identity) for identity in ids]
    manifest = next(row for row in manifests if row['source_ref']['business_operation_id']
        == retained['operation_id'])
    assert manifest['policy']['requested_times'] == original
    assert manifest['policy']['effective_requested_times'] == remote.reads[-1]['times']
    assert manifest['source']['observation'] == retained['observation']
    assert sampler.read_frames(OWNER, manifest['operation_id'])[-1]['actual_pts'] == 3389 / 30


@pytest.mark.parametrize('missing_fps', [False, True])
def test_selection_never_accepts_a_measured_frame_outside_the_clip(tmp_path, missing_fps):
    service, remote, ref = system(tmp_path)
    reference = service._reference(OWNER, ref['id'])
    if missing_fps:
        reference['source']['quality']['selected'].pop('fps')
    remote.force_outside = True
    with pytest.raises(ServiceError, match='remote_reference_frame_outside_scope'):
        service._observe_remote(reference, times=[112.9667], start_seconds=109,
            end_seconds=113, observation_scope='terminal-rejected')
    assert len(remote.reads) == 1
    if missing_fps:
        assert remote.reads[0]['times'] == [112.9667]
    with service.sampling_service._db(readonly=True) as db:
        states = [row[0] for row in db.execute('SELECT status FROM samples')]
    assert states == ['failed']


def test_outside_request_is_rejected_before_fetching_or_sampling(tmp_path):
    service, remote, ref = system(tmp_path)
    with pytest.raises(ServiceError, match='remote_reference_observation_outside_scope'):
        service._observe_remote(service._reference(OWNER, ref['id']), times=[113],
            start_seconds=109, end_seconds=113, observation_scope='outside-request')
    assert remote.reads == []
