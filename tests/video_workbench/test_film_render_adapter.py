"""HTTP custody tests; fixture MP4 bytes do not claim actual media execution."""
from copy import deepcopy
import hashlib
import json
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.film_creation_workflow import FilmCreationWorkflow
from video_workbench.film_render_adapter import RemoteFilmRenderer
from test_hyperframes_film_snapshot import snapshot_fixture

TOKEN = 'film-token-' + 't' * 40
VIDEO = b'fixture bytes only, never claimed as a real decoded MP4'


def test_default_long_film_polling_covers_frozen_job_deadline_without_overriding_explicit_recovery_limit():
    short = dict(clock=dict(frame_count=1440), timeout_seconds=600)
    long = dict(clock=dict(frame_count=7200), timeout_seconds=3600)
    renderer = RemoteFilmRenderer('http://executor.invalid', TOKEN)
    explicit = RemoteFilmRenderer('http://executor.invalid', TOKEN, wait_seconds=5)
    try:
        assert renderer._wait_budget(short) == 1800
        assert renderer._wait_budget(long) == 3750
        assert explicit._wait_budget(long) == 5
    finally:
        renderer.client.close()
        explicit.client.close()


def result_metadata(snapshot):
    count = snapshot['clock']['frame_count']
    return dict(sha256=hashlib.sha256(VIDEO).hexdigest(), bytes=len(VIDEO),
        duration_seconds=count / 24, expected_duration_seconds=count / 24,
        width=snapshot['width'], height=snapshot['height'], fps=24, video_codec='h264', audio_codec='aac',
        audio_sample_rate=48000, audio_channels=2,
        silent=snapshot['clock'].get('authority') == 'explicit_silent_intervals',
        contains_narration=snapshot['clock'].get('authority') != 'explicit_silent_intervals',
        subtitles=False, quality='draft',
        visual_mode='hyperframes-film', snapshot_sha256=snapshot['sha256'],
        runtime_fingerprint=deepcopy(snapshot['runtime_fingerprint']), elapsed_seconds=1,
        film_export=dict(bundle_sha256=snapshot['bundle_sha256'], film_sha256=snapshot['film_sha256'],
            project_manifest_sha256=snapshot['project_manifest_sha256'],
            clock=dict(fps=24, frame_count=count, sample_rate=48000, sample_count=count * 2000),
            export_receipt_sha256='1' * 64, capture_sha256='2' * 64, audio_mix_sha256='3' * 64,
            job_result_sha256='4' * 64, job_binding='5' * 64, admission_sha256='6' * 64,
            concatenated_scene_videos=False,
            **({'production_timeline_sha256': snapshot['production_timeline_sha256']}
               if snapshot.get('production_timeline_sha256') else {})))


class Peer:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.calls, self.exists, self.state = [], False, 'completed'
        self.metadata, self.video = result_metadata(snapshot), VIDEO

    def __call__(self, request):
        self.calls.append(request)
        assert request.headers['Authorization'] == 'Bearer ' + TOKEN
        assert request.headers['X-Video-Owner'] == hashlib.sha256(b'owner').hexdigest()
        path = request.url.path
        if path.endswith('/video'):
            assert request.method == 'GET'
            return httpx.Response(200, content=self.video)
        if request.method == 'GET' and not self.exists:
            return httpx.Response(404)
        if request.method == 'PUT':
            assert json.loads(request.content) == {'snapshot': self.snapshot}
            self.exists = True
        if path.endswith('/cancel'):
            self.state = 'cancelled'
        return httpx.Response(200, json=dict(operation_id='whole-film',
            snapshot_sha256=self.snapshot['sha256'], state=self.state, result=self.metadata))


def client_fixture():
    snapshot, _, release = snapshot_fixture()
    peer = Peer(snapshot)
    client = httpx.Client(transport=httpx.MockTransport(peer))
    renderer = RemoteFilmRenderer('http://executor.invalid', TOKEN, client=client, poll_seconds=0)
    return renderer, peer, snapshot, release


def render(renderer, snapshot, release, destination, **options):
    return renderer.render(snapshot, destination, expected_snapshot_sha256=snapshot['sha256'],
        operation_id='whole-film', owner='owner', **release, **options)


def test_new_snapshot_uses_same_owner_scoped_journal_and_fixed_download(tmp_path):
    renderer, peer, snapshot, release = client_fixture()
    result = render(renderer, snapshot, release, tmp_path)
    assert (tmp_path / 'video.mp4').read_bytes() == VIDEO
    assert result['film_export']['clock']['sample_rate'] == 48000
    assert [request.method for request in peer.calls] == ['GET', 'PUT', 'GET']
    assert [request.url.path for request in peer.calls] == ['/v1/renders/whole-film'] * 2 + ['/v1/renders/whole-film/video']


@pytest.mark.parametrize('change', ['snapshot', 'runtime', 'hosts', 'image'])
def test_external_release_custody_is_checked_before_any_http_or_output(tmp_path, change):
    renderer, peer, snapshot, release = client_fixture()
    if change == 'snapshot': snapshot['production_run_id'] = 'another-run'
    elif change == 'runtime': release['runtime_fingerprint']['browser'] = 'different-browser'
    elif change == 'hosts': release['trusted_host_sha256']['hyperframes_film.mjs'] = 'a' * 64
    else: release['image'] = release['image'].replace(':latest@', ':wrong@')
    with pytest.raises(ServiceError):
        render(renderer, snapshot, release, tmp_path / 'untouched')
    assert peer.calls == [] and not (tmp_path / 'untouched').exists()


@pytest.mark.parametrize('change', ['rate', 'channels', 'duration', 'fps', 'width', 'runtime', 'film', 'bundle', 'clock', 'concat', 'receipt', 'state'])
def test_completed_legacy_or_rebound_receipts_cannot_be_downloaded(tmp_path, change):
    renderer, peer, snapshot, release = client_fixture()
    row = peer.metadata
    if change == 'rate': row['audio_sample_rate'] = 24000
    elif change == 'channels': row['audio_channels'] = 1
    elif change == 'duration': row['duration_seconds'] += .1
    elif change == 'fps': row['fps'] = 30
    elif change == 'width': row['width'] += 2
    elif change == 'runtime': row['runtime_fingerprint']['browser'] = 'other'
    elif change == 'film': row['film_export']['film_sha256'] = 'a' * 64
    elif change == 'bundle': row['film_export']['bundle_sha256'] = 'a' * 64
    elif change == 'clock': row['film_export']['clock']['sample_count'] -= 1
    elif change == 'concat': row['film_export']['concatenated_scene_videos'] = True
    elif change == 'receipt': del row['film_export']['audio_mix_sha256']
    else: peer.state = 'unknown-state'
    with pytest.raises(ServiceError, match='film_render_response_invalid'):
        render(renderer, snapshot, release, tmp_path)
    assert not any(request.url.path.endswith('/video') for request in peer.calls)


@pytest.mark.parametrize('existing', [False, True])
def test_git_preview_cancel_reconciles_only_the_original_render(tmp_path, existing):
    renderer, peer, snapshot, _ = client_fixture()
    peer.exists, peer.state = existing, 'running'
    creation = SimpleNamespace(store=SimpleNamespace(path=tmp_path / 'workbench.sqlite'))
    workflow = FilmCreationWorkflow(creation, None, None, renderer)
    cancel = threading.Event()
    cancel.set()

    with pytest.raises(ServiceError, match='media_render_cancelled') as stopped:
        workflow.render_git_preview(snapshot, owner='owner', operation_id='whole-film',
            deadline_at=time.time() + 60, stopping=threading.Event(), cancel_event=cancel)

    assert stopped.value.stop_proven is True
    expected = [('GET', '/v1/renders/whole-film')]
    if existing:
        expected.append(('POST', '/v1/renders/whole-film/cancel'))
    assert [(request.method, request.url.path) for request in peer.calls] == expected
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('existing', [False, True])
def test_git_preview_shutdown_preserves_the_original_render(tmp_path, existing):
    renderer, peer, snapshot, _ = client_fixture()
    peer.exists, peer.state = existing, 'running'
    creation = SimpleNamespace(store=SimpleNamespace(path=tmp_path / 'workbench.sqlite'))
    workflow = FilmCreationWorkflow(creation, None, None, renderer)
    stopping = threading.Event()
    stopping.set()

    with pytest.raises(ServiceError, match='film_creation_restart_pending') as interrupted:
        workflow.render_git_preview(snapshot, owner='owner', operation_id='whole-film',
            deadline_at=time.time() + 60, stopping=stopping)

    assert not getattr(interrupted.value, 'stop_proven', False)
    assert [(request.method, request.url.path) for request in peer.calls] == [('GET', '/v1/renders/whole-film')]
    assert not list(tmp_path.iterdir())


def test_wrong_stream_digest_removes_the_partial_video(tmp_path):
    renderer, peer, snapshot, release = client_fixture()
    peer.video = b'x' * len(VIDEO)
    with pytest.raises(ServiceError, match='film_render_response_invalid'):
        render(renderer, snapshot, release, tmp_path)
    assert not (tmp_path / 'video.mp4').exists()


def test_existing_complete_operation_recovers_without_another_put(tmp_path):
    renderer, peer, snapshot, release = client_fixture()
    peer.exists = True
    render(renderer, snapshot, release, tmp_path)
    assert [request.method for request in peer.calls] == ['GET', 'GET']


def test_lost_admission_response_recovers_the_same_operation_without_a_second_put(tmp_path):
    snapshot, _, release = snapshot_fixture()
    peer = Peer(snapshot)
    def lose_admission_response(request):
        response = peer(request)
        if request.method == 'PUT':
            raise httpx.ReadError('fixture lost response after journal commit', request=request)
        return response
    renderer = RemoteFilmRenderer('http://executor.invalid', TOKEN,
        client=httpx.Client(transport=httpx.MockTransport(lose_admission_response)), poll_seconds=0)
    with pytest.raises(ServiceError, match='motion_render_service_unavailable'):
        render(renderer, snapshot, release, tmp_path)
    assert not (tmp_path / 'video.mp4').exists()
    render(renderer, snapshot, release, tmp_path)
    assert sum(request.method == 'PUT' for request in peer.calls) == 1
    assert (tmp_path / 'video.mp4').read_bytes() == VIDEO


def test_cancel_does_not_finish_until_the_existing_remote_operation_is_terminal(tmp_path):
    snapshot, _, release = snapshot_fixture()
    peer = Peer(snapshot)
    peer.exists, peer.state = True, 'running'
    cancel_requested = False
    def draining(request):
        nonlocal cancel_requested
        if request.method == 'POST':
            peer.calls.append(request)
            cancel_requested = True
            return httpx.Response(200, json=dict(operation_id='whole-film',
                snapshot_sha256=snapshot['sha256'], state='running'))
        if cancel_requested:
            peer.state = 'cancelled'
        return peer(request)
    renderer = RemoteFilmRenderer('http://executor.invalid', TOKEN,
        client=httpx.Client(transport=httpx.MockTransport(draining)), poll_seconds=0)
    event = threading.Event(); event.set()
    with pytest.raises(ServiceError, match='media_render_cancelled'):
        render(renderer, snapshot, release, tmp_path, cancel_event=event)
    assert [request.method for request in peer.calls] == ['GET', 'POST', 'GET']


def test_verified_explicit_short_stream_deadline_gets_matching_automatic_wait():
    from test_hyperframes_film_capture_modes import short_bundle
    from video_workbench.hyperframes_film_snapshot import freeze_film_execution_snapshot
    from video_workbench.hyperframes_film_limits import STREAM_MODE
    files, checksum, release = short_bundle(STREAM_MODE)
    snapshot = freeze_film_execution_snapshot(files, expected_bundle_sha256=checksum,
        project_revision=1, production_run_id='short-stream-wait', timeout_seconds=3600, **release)
    renderer = RemoteFilmRenderer('http://executor.invalid', TOKEN)
    try:
        assert renderer._wait_budget(snapshot) == 3750
    finally:
        renderer.client.close()


def test_historical_short_automatic_wait_and_explicit_caller_wait_stay_unchanged():
    snapshot, _, _ = snapshot_fixture()
    automatic = RemoteFilmRenderer('http://executor.invalid', TOKEN)
    bounded = RemoteFilmRenderer('http://executor.invalid', TOKEN, wait_seconds=30)
    try:
        assert automatic._wait_budget(snapshot) == 1800
        snapshot['timeout_seconds'] = 3600
        assert bounded._wait_budget(snapshot) == 30
    finally:
        automatic.client.close()
        bounded.client.close()


def test_a_rehashed_legacy_hour_budget_stops_before_any_execution_http_request(tmp_path):
    renderer, peer, snapshot, release = client_fixture()
    snapshot['timeout_seconds'] = 3600
    snapshot['sha256'] = digest({key: value for key, value in snapshot.items() if key != 'sha256'})
    with pytest.raises(ServiceError):
        render(renderer, snapshot, release, tmp_path)
    assert peer.calls == []
