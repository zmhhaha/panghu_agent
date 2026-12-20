"""Trusted preview pixels must be present in the same attempt's completed upstream requests."""
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace
import time

import pytest

from agent_service.api import _usage
from agent_service.character_delivery import KEY, host_usage, verify_delivery
from agent_service.contracts import ServiceError, canonical_bytes
from agent_service.contracts import InlineFile, WorkerResult, sign_receipt
from agent_service.dispatcher import Dispatcher
from agent_service.profiles.video_animation_film_module_mixed import RESULT_NAME
from agent_service import film_preview_renderer as renderer

from test_model_proxy import execution
from test_character_study_preview import commission
from test_film_art_direction import render
from test_film_preview import session
from test_film_preview_renderer import chromium


def send(run, batches):
    history = [{'role':'user', 'content':'Compare these frames.'}]
    for i, images in enumerate(batches):
        history.append(dict(type='function_call', call_id=f'render{i}', name='inspect_frames', arguments='{}'))
        history.append(dict(type='function_call_output', call_id=f'render{i}', output=[
            dict(type='input_image',image_url='data:image/jpeg;base64,'+data) for data in images]))
    assert run.proxy.respond(run.token, dict(run.body,input=history))[0] == 200


def test_real_browser_to_proxy_ledger_with_mock_upstream(execution, session, tmp_path, chromium, monkeypatch):
    profile, preview, draft = session
    context = commission(preview, draft)
    monkeypatch.setattr(preview, '_render', renderer.render)
    raw = canonical_bytes(context)
    task = dict(input_sha256=sha256(raw).hexdigest())
    run = execution(task_document=task)
    ref = run.store.put_input('tenant', 'business', 'animation-film-module-input.json', raw)
    job = run.store.get_job('tenant', 'business', run.envelope.job_id)
    job['request']['inputs'] = [ref]
    env = SimpleNamespace(profile_revision='2', job_id=run.envelope.job_id,
        attempt_id=run.envelope.attempt_id, fence=run.envelope.fence,
        request_sha256=run.envelope.request_sha256, task=task)
    driver = SimpleNamespace(runtime=SimpleNamespace(profile=profile))
    board = render(preview, tmp_path, draft, components=['character'])
    scene = render(preview, tmp_path, draft)
    preview.verify_final()
    usage = host_usage(driver, env, dict(input_tokens=9))
    assert _usage(usage) == _usage(dict(input_tokens=9))
    assert {r['view'] for r in usage[KEY]['views']} == {'study','scene'}
    files = [dict(name=RESULT_NAME, content=canonical_bytes(dict(module=draft['module'], **task)))]

    def reject(meta=usage, current=job, envelope=env, outputs=files):
        with pytest.raises(ServiceError, match='film_character_delivery_unverified'):
            verify_delivery(run.store, current, envelope, meta, outputs)

    reject()  # Rendering and observing alone provide no delivery evidence.
    send(run, [board['images']])
    reject()
    send(run, [board['images'], scene['images']])
    verify_delivery(run.store,job,env,usage,files)
    reject(None)
    reject({})
    reject(current=dict(job, attempt_id='other'))
    reject(current=dict(job, job_id='other'))
    reject(current=dict(job, fence=job['fence']+1))
    reject(envelope=SimpleNamespace(attempt_id=env.attempt_id,job_id=env.job_id,fence=env.fence,
                                    request_sha256='1'*64))
    reject(outputs=[])
    for key, value in [('source_sha256','f'*64),('painted_frames',[]),
                       ('image_sha256s',['a'*64,'b'*64]),('frames',[4,4])]:
        changed = deepcopy(usage)
        changed[KEY]['views'][0][key] = value
        reject(changed)
    changed = deepcopy(usage)
    changed[KEY]['views'].append(deepcopy(changed[KEY]['views'][0]))
    reject(changed)  # Historical replay of the same tool turn cannot count twice.
    with pytest.raises(ServiceError,match='film_character_delivery_unverified'):
        host_usage(driver, env, usage)


def test_no_trigger_for_ordinary_frozen_task(execution):
    raw = canonical_bytes(dict(scene=dict(instruction='draw a character')))
    run = execution(task_document=dict(input_sha256=sha256(raw).hexdigest()))
    job = run.store.get_job('tenant','business',run.envelope.job_id)
    job['request']['inputs'] = [run.store.put_input('tenant','business','ordinary.json',raw)]
    verify_delivery(run.store, job, run.envelope, None, [])
    with pytest.raises(ServiceError,match='film_character_delivery_unverified'):
        verify_delivery(run.store, job, run.envelope, {KEY: {}}, [])


def test_dispatcher_denies_even_a_correctly_signed_worker_without_observations(execution, monkeypatch):
    raw = canonical_bytes(dict(art_direction=dict(assets=[dict(kind='character')])))
    run = execution(task_document=dict(input_sha256=sha256(raw).hexdigest()))
    env = run.envelope.model_copy(update=dict(profile='video.animation-film-module.v2', profile_revision='2'))
    job = run.store.get_job('tenant','business',env.job_id)
    job['request']['inputs'] = [run.store.put_input('tenant','business','actor.json',raw)]
    key = b'k' * 32
    result = WorkerResult(state='completed', artifacts=[InlineFile.from_bytes(RESULT_NAME,b'{}')])
    proof = sign_receipt(env, result, key, ('test-worker',), time.time())
    result = result.model_copy(update={'stop_receipt':proof})
    adapter = SimpleNamespace(receipt_key=key, inspect=lambda _:dict(state='completed',
        attempt_id=env.attempt_id, request_sha256=env.request_sha256), result=lambda _:result)
    monkeypatch.setattr('agent_service.dispatcher.sync_worker_events', lambda *_:dict(has_more=False))
    monkeypatch.setattr(run.store, 'get_job', lambda *_:job)
    monkeypatch.setattr(run.store, 'execution_envelope', lambda *_:env)
    monkeypatch.setattr(run.store, 'renew', lambda *_:True)
    monkeypatch.setattr(run.store, 'finish', lambda *args, stopped:(args[-2], args[-1], stopped))
    outcome, files, stopped = Dispatcher(run.store, {'pi':adapter}).poll(job)
    assert stopped and not files and outcome['state'] == 'failed'
    assert outcome['error_code'] == 'film_character_delivery_unverified'
