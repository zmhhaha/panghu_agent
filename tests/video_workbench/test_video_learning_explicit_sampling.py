"""Explicit analysis samples retain source clocks and content identities."""
import pytest

from agent_service.contracts import ServiceError
from video_workbench.video_learning_service import VideoLearningService
from video_workbench.visual_sampling import VisualSamplingService
from test_picture_learning_service import Renderer
from test_remote_reference_services import Remote
from test_video_learning_service import real_mp4


@pytest.fixture
def service(tmp_path):
    renderer = Renderer(tmp_path / 'renderer')
    renderer.sampling_service = VisualSamplingService(tmp_path / 'sampler')
    return VideoLearningService(tmp_path / 'learning', author_gateway=None, review_gateway=None,
        renderer=renderer, remote_media_adapter=Remote())


def test_local_explicit_times_use_actual_pts_and_replay_one_operation(service, real_mp4, monkeypatch):
    sha = service.store.blob(real_mp4)
    args = dict(media_sha256=sha, start_seconds=.5, end_seconds=1.75, store=service.store)
    path = service.store.blob_path(sha)
    times = [.51, .515, .515, 1.25]
    observed = service._sample_media('owner', 'explicit', path, times=times, **args)
    frames, coverage = observed['frames'], observed['coverage']
    assert [r['actual_pts'] for r in frames] == pytest.approx([13 / 24, 1.25])
    assert frames[0]['clip_time'] == pytest.approx(1 / 24)
    assert coverage['aliased_samples'] == 2
    assert [r['requested_time'] for r in coverage['requests']] == times
    assert [r['alias'] for r in coverage['requests']] == [False, True, True, False]
    for r in coverage['requests']:
        assert r['actual_pts'] == r['pts_ticks'] * r['time_base'][0] / r['time_base'][1]
    assert service.renderer.sampling_service.get('owner', 'explicit')['policy']['targets'] == times
    monkeypatch.setattr(service.media, '_decode', lambda *a, **kw: pytest.fail('re-decoded'))
    assert service._sample_media('owner', 'explicit', path, times=times, **args) == observed
    with pytest.raises(ServiceError, match='operation_conflict'):
        service._sample_media('owner', 'explicit', path, times=[.51, 1.4], **args)


def test_local_single_supplement_and_half_open_end(service, real_mp4):
    sha = service.store.blob(real_mp4)
    path = service.store.blob_path(sha)
    args = dict(media_sha256=sha, start_seconds=0, end_seconds=1., store=service.store)
    observed = service.media.sample(path, times=[.11], **args)
    assert observed['frames'][0]['actual_pts'] == .125
    with pytest.raises(ServiceError, match='frame_outside_clip'):
        service.media.sample(path, times=[.99], **args)


def test_remote_selection_replays_the_same_measured_frames(service):
    remote = service.remote_media
    ref = dict(owner='owner', id='remote-video', duration_seconds=90, source=remote.source)
    times = [1.5, 2., 2.999]

    def sample():
        return service._remote_sample_reference(ref, 1., 3., times=times, observation_scope='analysis')

    observed = sample()
    assert [r['actual_pts'] for r in observed['frames']] == pytest.approx([1.5, 2., 3 - 1 / 24])
    assert observed['coverage']['time_selection']['requested_times'] == times
    assert all(r['actual_pts'] < 3 and r['clip_time'] == r['actual_pts'] - 1 for r in observed['frames'])
    assert sample() == observed
    assert len(remote.reads) == 1


@pytest.mark.parametrize('times', [[], [0.] * 25, [0, .5, .25], [True], [-.01], [1.], [float('nan')]])
def test_invalid_times_are_rejected_before_decoding_or_remote_access(service, times):
    with pytest.raises(ServiceError, match='video_learning_sampling_'):
        service._sample_media('owner', 'explicit', None, times=times,
            media_sha256='f'*64, start_seconds=0., end_seconds=1., store=service.store)
    with pytest.raises(ServiceError, match='video_learning_sampling_'):
        service._remote_sample_reference({}, 0, 1, times=times, observation_scope='analysis')
    assert not service.remote_media.reads
