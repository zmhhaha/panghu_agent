import json
from threading import Barrier

import pytest

from agent_service.contracts import ServiceError
from video_workbench.production_layer_team import author, redraw, ask, cast
from video_workbench.production_layer_revision import prepare, target
from video_workbench.store import Store
from test_art_library import consistent, module, repository, SERIES


class Model:
    def __init__(self):
        self.barrier = Barrier(2)
        self.calls = 0

    def review(self, messages):
        self.calls += 1
        obj = json.loads(messages[1]['content'])
        if 'patch' in obj:
            reply = dict(code='ctx.fillRect(20,20,60,60)')
        elif 'slot' in obj:
            self.barrier.wait(5)
            reply = dict(code=f"ctx.fillRect({obj['slot']*100},0,30,30)")
        elif 'actors' in obj:
            reply = dict(order=[1,0],notes='keep hands clear')
        else:
            reply = dict(base='desk',contacts='hand at x=40',exit='hand up',
                layers=[dict(role='character',engine='canvas',brief='arm',asset=''),
                        dict(role='prop',engine='canvas',brief='book',asset='')])
        return json.dumps(reply),dict(usage={})


def test_parallel_team_and_repair(tmp_path,monkeypatch):
    store = Store(tmp_path/'team.db')
    owner = 'local-developer'
    project = store.create_project(owner,dict(title='desk',script='write'))
    item = dict(scene_id='test',module_sha256='a'*64)
    run = dict(owner=owner,id='team',items=[item],film=dict(scenes=[{}]),
               project_id=project['id'],layer_team_budget=5)
    model = Model()
    team = item['team_result'] = author(store,run,0,model=model)
    assert author(store,run,0,model=model)==team
    assert model.calls==4
    assert [a['role'] for a in team['program']]==['prop','character']
    row = dict(owner=owner,project_id=project['id'],index=0,version_id='v1')
    evidence = dict(shot_start_frame=0,shot_end_frame=3)
    original = item['overlay'] = prepare(store,run,row,evidence)
    name = 'character-canvas-1'
    issue = dict(change_target=json.dumps(dict(layer_id=name,redraw=True)),frame_ids=['a'],
                 frames=[dict(frame_id='a',absolute_seconds=0)],problem='wrist off')
    row['overlay_sha256']=original['sha256']
    assert not target(original,row,[issue])
    patch = target(original,row,[issue],team)
    assert patch['slot']==1
    monkeypatch.setattr('video_workbench.production_layer_team.redraw',
                        lambda *args: redraw(*args,model=model))
    row['layer_repair']=patch
    updated = prepare(store,run,row,evidence)
    assert updated['sha256']!=original['sha256']
    assert updated['reusable'][name]!=original['reusable'][name]
    assert updated['reusable']['prop-canvas-0']==original['reusable']['prop-canvas-0']
    assert item['overlay']==original and model.calls==5
    with pytest.raises(ServiceError):
        ask(store,run,item,'other','x',{},model)


def test_locked_rig(tmp_path):
    repo = repository(tmp_path)
    obj = module('boy',b'export function draw() {}')
    obj['interface']['rig']=dict(appearance=dict(coat='gold'),anchors=dict(wrist=[.6,.45]),
                                 actions=dict(write='grip'),expressions=dict(surprise='round eyes'))
    manifest,files=consistent([obj])
    commit=repo.publish(manifest,files)['commit']
    lock=repo.lock(SERIES,commit)
    assert cast(lock,repo,'p')['boy']['interface']['rig']['actions']['write']=='grip'
