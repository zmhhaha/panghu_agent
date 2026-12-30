"""The original admission is immutable, even for a derived renderer image."""
import json

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench import hyperframes_film_execution as E
from video_workbench import hyperframes_film_k8s as K
from test_hyperframes_film_execution import arguments, fixture_export
from test_hyperframes_film_k8s import setup as film_setup
from test_hyperframes_film_snapshot import snapshot_fixture


def profile_for(renderer):
    source = renderer.image.split(':latest@')[0]
    p = dict(image=source + ':stable@sha256:' + '9' * 64,
        source_admission_sha256=renderer.admission['sha256'], probe_sha256='8' * 64)
    return dict(p, sha256=digest(p))


def test_derived_release_and_legacy_durable_jobs(tmp_path, monkeypatch):
    snap, release, journal, _, renderer, key = film_setup(tmp_path, monkeypatch)
    old, handle, _ = renderer._context(snap, key)
    profile = profile_for(renderer)
    monkeypatch.setenv('VIDEO_FILM_CAPTURE_PROFILES', json.dumps({renderer.image:profile}))
    renderer.capture_profile = K._capture_profile(renderer.image, renderer.admission)
    new, _, _ = renderer._context(snap, key)
    assert new['binding'] != old['binding']
    assert renderer.release == release and new['identity']['image'] == snap['image']
    container = new['job']['spec']['template']['spec']['containers'][0]
    assert container['image'] == profile['image']
    assert container['args'][-4:] == ['--source-image', renderer.image,
        '--capture-profile-sha256', profile['sha256']]
    assert new['identity']['capture_profile']['image'] == profile['image']
    journal.scene_intent(handle, old['binding'], old['job']['metadata']['name'])
    assert renderer._context(snap, key)[0] == old


@pytest.mark.parametrize('change', ['foreign', 'subpath', 'same', 'modified', 'wrong_source'])
def test_reject_mismatched_profile(tmp_path, monkeypatch, change):
    _, _, _, _, renderer, _ = film_setup(tmp_path, monkeypatch)
    p = profile_for(renderer)
    del p['sha256']
    if change == 'foreign':
        p['image'] = 'foreign.example/test:latest@sha256:' + '9' * 64
    if change == 'subpath':
        p['image'] = p['image'].replace(':stable@', ':stable/foreign@')
    if change == 'same':
        p['image'] = renderer.image
    if change == 'wrong_source':
        p['source_admission_sha256'] = '2' * 64
    p['sha256'] = digest(p)
    if change == 'modified':
        p['probe_sha256'] = '1' * 64
    monkeypatch.setenv('VIDEO_FILM_CAPTURE_PROFILES', json.dumps({renderer.image:p}))
    with pytest.raises(ServiceError, match='capture_profile_invalid'):
        K._capture_profile(renderer.image, renderer.admission)


def test_recovered_output_binds_to_derived_image(tmp_path):
    snapshot, _, release = snapshot_fixture()
    args = arguments(snapshot, release)
    staged = E.stage_film_execution_snapshot(tmp_path.resolve(), snapshot, **args)
    scratch, output = tmp_path/'scratch', tmp_path/'result'
    scratch.mkdir()
    output.mkdir()
    profile = dict(image=release['image'].split(':latest@')[0] + ':stable@sha256:' + '9' * 64,
                   source_image=release['image'], profile_sha256='a' * 64)
    result = E.run_staged_film(staged, output, scratch, capture_profile=profile,
        exporter=lambda *a, **kw: fixture_export(snapshot), **args)
    assert result['capture_profile'] == profile
    assert E.run_staged_film(staged, output, scratch, capture_profile=profile, **args) == result
    with pytest.raises(ServiceError, match='capture_profile_mismatch'):
        E.run_staged_film(staged, output, scratch, **args)


def test_failure_keeps_only_bounded_evidence(tmp_path):
    snapshot, _, release = snapshot_fixture()
    args = arguments(snapshot, release)
    staged = E.stage_film_execution_snapshot(tmp_path.resolve(), snapshot, **args)
    scratch, output = tmp_path/'scratch', tmp_path/'result'
    scratch.mkdir()
    output.mkdir()
    def fail(*a, **kw):
        data = dict(schema='video.render-failure.v1', stage='capture',
            code='film_capture_repeat_mismatch', comparison='repeat', frame=12,
            max_delta=80, changed_pixels=20, secret='untrusted')
        (scratch/'render-failure.json').write_text(json.dumps(data))
        (scratch/'failure-before.png').write_bytes(b'\x89PNG\r\n\x1a\n' + bytes(12))
        (scratch/'failure-after.png').write_bytes(b'not a png')
        raise ServiceError('fixture_export_failed', 502)
    with pytest.raises(ServiceError, match='fixture_export_failed'):
        E.run_staged_film(staged, output, scratch, exporter=fail, **args)
    assert {p.name for p in output.iterdir()} == {'render-failure.json', 'failure-before.png'}
    report = json.loads((output/'render-failure.json').read_bytes())
    assert report['snapshot_sha256'] == snapshot['sha256'] and 'secret' not in report
    assert report['frame'] == 12 and report['comparison'] == 'repeat'
    assert report['frames']['failure-before.png'] == E.sha((output/'failure-before.png').read_bytes())
