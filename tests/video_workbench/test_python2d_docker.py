import json
from time import time
from unittest.mock import Mock

import pytest

from agent_service.contracts import ServiceError
from video_workbench import python2d_docker as adapter
from video_workbench.python2d_renderer import example_recipe

IMAGE = 'sha256:' + 'c' * 64
CID = '3' * 64


@pytest.fixture
def runner(monkeypatch):
    calls = []
    details = {}

    def check(args, deadline):
        calls.append(args)
        if args[0] == 'image':
            return json.dumps(dict(image_id=IMAGE, repo_digests=['myapp@' + IMAGE]))
        name = args[args.index('--name') + 1]
        labels = [v.split('=', 1)[1] for k, v in zip(args, args[1:]) if k == '--label']
        details.update(name='/' + name, id=CID, image=IMAGE, owner=labels[0], capture=labels[1],
                       running=False, exit_code=0, oom_killed=False)
        return CID

    cleanup = Mock()
    monkeypatch.setattr(adapter.docker, '_checked', check)
    monkeypatch.setattr(adapter.docker, '_container', lambda *a: details)
    monkeypatch.setattr(adapter.docker, '_cleanup', cleanup)
    monkeypatch.setattr(adapter, '_attach', lambda *a: iter([b'frame'] * a[2]))
    return calls, details, cleanup


@pytest.mark.parametrize('image', ['myapp:latest', '--help', 'sha256:' + 'f' * 63, 'r:other@' + IMAGE])
def test_renderer_rejects_unpinned_images(image):
    with pytest.raises(ServiceError, match='python2d_image_invalid'):
        adapter.DockerRenderer(image)


def test_isolated_creation_is_removed_on_success(runner):
    calls, _, cleanup = runner
    renderer = adapter.DockerRenderer('myapp:latest@' + IMAGE)
    assert list(renderer.frames(example_recipe(), 96, 98, time() + 10)) == [b'frame'] * 2
    create = calls[-1]
    assert create[:2] == ['container', 'create']
    assert {'--read-only', '--cap-drop=ALL', '--user=10001:10001', '--security-opt=no-new-privileges',
            '--pull=never', '--network=none', '--memory=384m', '--pids-limit=32', '--cpus=0.5'} <= set(create)
    assert not any(a.startswith(('--mount', '--volume', '--privileged')) for a in create)
    assert create[-4:] == ['--start', '96', '--end', '98']
    assert cleanup.call_count == 1 and cleanup.call_args.kwargs['container_id'] == CID


def test_mismatched_image_or_expired_task_never_creates(runner):
    calls, _, cleanup = runner
    for img, stop, error in [('other:latest@' + IMAGE, time() + 10, 'python2d_image_unavailable'),
                             (IMAGE, time() - 1, 'python2d_stopped')]:
        with pytest.raises(ServiceError, match=error):
            next(adapter.DockerRenderer(img).frames(example_recipe(), 0, 1, stop))
    assert all(c[0] == 'image' for c in calls)
    cleanup.assert_not_called()


@pytest.mark.parametrize('confirmed', [True, False])
def test_early_close_requires_stop_proof(runner, confirmed):
    _, _, cleanup = runner
    process = adapter.DockerRenderer(IMAGE).frames(example_recipe(), 0, 2, time() + 10)
    assert next(process) == b'frame'
    if confirmed:
        process.close()
    else:
        cleanup.side_effect = TimeoutError()
        with pytest.raises(ServiceError, match='python2d_stop_unknown'):
            process.close()
    cleanup.assert_called_once()


@pytest.mark.parametrize('failure', ['oom_killed', 'running', 'exit_code', 'owner'])
def test_cannot_commit_bad_exit(runner, failure):
    _, details, cleanup = runner
    process = adapter.DockerRenderer(IMAGE).frames(example_recipe(), 0, 1, time() + 10)
    assert next(process) == b'frame'
    details[failure] = 1
    with pytest.raises(ServiceError, match='python2d_render_failed'):
        next(process)
    cleanup.assert_called_once()


def test_ambiguous_creation_requires_cleanup_by_name(runner, monkeypatch):
    _, _, cleanup = runner
    monkeypatch.setattr(adapter.docker, '_checked', Mock(side_effect=[
        json.dumps(dict(image_id=IMAGE)), TimeoutError()]))
    cleanup.side_effect = ValueError('ambiguous')
    with pytest.raises(ServiceError, match='python2d_stop_unknown'):
        next(adapter.DockerRenderer(IMAGE).frames(example_recipe(), 0, 1, time() + 10))
    assert cleanup.call_args.kwargs['container_id'] is None
    assert cleanup.call_args.kwargs['name'].startswith('python2d-')
