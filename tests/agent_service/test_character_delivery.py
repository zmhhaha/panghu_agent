"""Trusted preview pixels must be present in the same attempt's completed upstream requests."""
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace
import time

import pytest

from agent_service.api import _usage
from agent_service.character_delivery import KEY, host_usage, verify_delivery, without_views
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
    context['art_direction']['character_windows'] = {'motion':[4,12]}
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
    matched = verify_delivery(run.store,job,env,usage,files)
    assert matched['job_id']==job['job_id'] and matched['windows']=={'motion':[4,12]}
    assert [row['images'] for row in matched['views']] == [board['images'], scene['images']]
    assert without_views(usage) == {'input_tokens':9}
    bad = deepcopy(usage)
    bad[KEY]['views'][0]['images'][0] = scene['images'][0]
    reject(bad)
    bad = deepcopy(usage)
    bad[KEY]['views'][1]['painted_frames'] = [4]
    reject(bad)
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


def test_formal_character_calls_normalized_module_and_proxy_transport(execution, session, tmp_path, monkeypatch):
    import json
    from agent_service.contracts import digest
    from agent_service.profiles.video_animation_film_module_mixed_contract import scene_draft
    from test_film_preview import write, event
    profile, preview, draft = session
    path='assets/art/canvas-author-'+'1'*32+'/character/character.mjs'
    preview.context['constraints']['online_characters'] = dict(sources={path:'export function draw(){}'}, required=True)
    preview.context['constraints']['observed_character_calls_required'] = True
    preview.context['assets'][path]=sha256(b'export function draw(){}').hexdigest()
    draft['module']['assets'].append(path)
    base=preview._render
    def fake(payload):
        value=json.loads(payload)
        return dict(base(payload), character_draws={path:value['frames']})
    monkeypatch.setattr(preview,'_render',fake)
    request=write(tmp_path,draft)
    response=preview.request(request)
    assert 'error' not in response,response
    preview.observe(event(request,response))
    preview.verify_final()
    raw=canonical_bytes(preview.context)
    task=dict(input_sha256=sha256(raw).hexdigest())
    run=execution(task_document=task)
    job=run.store.get_job('tenant','business',run.envelope.job_id)
    job['request']['inputs']=[run.store.put_input('tenant','business','formal.json',raw)]
    envelope=SimpleNamespace(profile_revision='2',job_id=run.envelope.job_id,
        attempt_id=run.envelope.attempt_id,fence=run.envelope.fence,
        request_sha256=run.envelope.request_sha256,task=task)
    usage=host_usage(SimpleNamespace(runtime=SimpleNamespace(profile=profile)),envelope,{})
    final=scene_draft(draft['module'],preview.context)
    assert usage[KEY]['module_sha256']==digest(final)
    assert 'files_sha256' in final and 'files_sha256' not in draft['module']
    files=[dict(name=RESULT_NAME,content=canonical_bytes(dict(module=final,**task)))]
    with pytest.raises(ServiceError,match='delivery_unverified'):
        verify_delivery(run.store,job,envelope,None,files)
    with pytest.raises(ServiceError,match='delivery_unverified'):
        verify_delivery(run.store,job,envelope,usage,files)
    send(run,[response['images']])
    verified=verify_delivery(run.store,job,envelope,usage,files)
    assert verified['schema']=='canvas-character-calls.v1'
    assert verified['calls'][0]['frames']==request['frames']
    run.store.finish(job['job_id'],job['attempt_id'],job['fence'],{'state':'completed'},
        stopped=True,character_views=verified)
    assert run.store.get_character_views('tenant','business',job['job_id'])==verified
    bad=deepcopy(usage)
    bad[KEY]['module_sha256']='a'*64
    with pytest.raises(ServiceError,match='delivery_unverified'):
        verify_delivery(run.store,job,envelope,bad,files)


def test_required_windows_must_be_painted_and_seen_on_final_output(session, tmp_path, monkeypatch):
    import json
    from test_film_preview import write,event
    _,preview,draft=session
    core=commission(preview,draft)
    core['art_direction']['character_windows']={'gait':[0,3,6,9,12], 'contact':[17,18,19]}
    base = preview._render
    def fake(payload):
        value=json.loads(payload)
        return dict(base(payload), art_draws={value['art']['paths'][0]:value['frames']})
    monkeypatch.setattr(preview,'_render',fake)
    def inspect(frames,**kwargs):
        request=dict(write(tmp_path,draft),frames=frames,**kwargs)
        result=preview.request(request)
        assert 'error' not in result,result
        preview.observe(event(request,result))
    inspect([0],components=['character'])
    inspect([0,3,6,9,12])
    with pytest.raises(ServiceError,match='contact_unseen'):
        preview.verify_final()
    inspect([17,18,19])
    preview.verify_final()
    draft['module']['files'][draft['module']['entry']]+='\n// revised shot'
    inspect([17,18,19])
    with pytest.raises(ServiceError,match='gait_unseen'):
        preview.verify_final()
    assert preview.character_receipt is None


def test_private_views_scoped_to_owner_and_output_retention(tmp_path):
    from fastapi.testclient import TestClient
    from test_api import create_app,settings,ProfileRegistry,PROFILE,Ready,headers,OTHER,COLLEAGUE,request_body
    from agent_service.store import Store
    store=Store('sqlite:///'+str(tmp_path/'private.db'),allow_sqlite=True)
    store.initialize()
    store.submit('tenant-a','ppt-service','one',request_body(),PROFILE.pins())
    job=store.claim(lease_seconds=300)
    doc=dict(job_id=job['job_id'], attempt_id=job['attempt_id'], payload='x'*100000)
    url='/v1/jobs/'+job['job_id']
    with TestClient(create_app(settings(),store,ProfileRegistry([PROFILE]),{'pi':Ready()})) as client:
        assert client.get(url+'/character-views',headers=headers()).status_code==404
        store.finish(job['job_id'],job['attempt_id'],job['fence'],dict(state='completed'),[],stopped=True,
                     character_views=doc)
        assert 'x'*100 not in client.get(url,headers=headers()).text
        views=client.get(url+'/character-views',headers=headers())
        assert views.json()==doc and 'no-store' in views.headers['cache-control']
        for token in [OTHER,COLLEAGUE]:
            assert client.get(url+'/character-views',headers=headers(token)).status_code==404
        store.release_job_resources('tenant-a','ppt-service',job['job_id'],inputs=False,artifacts=True)
        assert client.get(url+'/character-views',headers=headers()).status_code==404
    store.engine.dispose()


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
