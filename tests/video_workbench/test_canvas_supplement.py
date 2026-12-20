"""A recheck consumes only verified, requested preview frames."""
from hashlib import sha256
from io import BytesIO
from threading import Event
from types import SimpleNamespace
import pytest
from PIL import Image
from agent_service.contracts import ServiceError
from video_workbench import canvas_supplement as extra

WINDOWS={'gait':[54,59,64,69,74],'contact':[125,128,131]}


def test_lantern_adds_opening_foot_switches_approach_and_release():
    chosen=extra.select_frames(WINDOWS,192,['【补看】开场、吃惊和起步',
        '【补看】第59与64帧、第69与74帧之间的换脚',
        '【补看】第74与125帧之间灯降到视线附近',
        '【补看】第131帧之后收尾微笑'])
    assert chosen==sorted(set(chosen)) and len(chosen)<=24
    assert {0,191,60,61,62,63,70,71,72,73}<=set(chosen)
    assert any(80<n<122 for n in chosen) and any(150<n<191 for n in chosen)


def test_verified_stance_intervals_do_not_displace_requested_landings_and_reach():
    chosen=extra.select_frames(WINDOWS,192,[
        '【补看】第54帧已在跑。请补开场和察觉。',
        '【补看】第54与59帧、第64与69帧两组中支撑鞋落点接近。请补第59与64帧、第69与74帧之间的换脚。',
        '【补看】F74灯还高，F125已迎在灯下，F128、F131已接住。请补F74与F125之间俯身伸手。',
        '【补看】F131仍低身。请补此后到收尾微笑。'])
    assert len(chosen)<=24
    assert {60,61,62,63,64,70,71,72,73,74,124,125}<=set(chosen)
    assert any(115<n<124 for n in chosen)
    assert any(0<n<54 for n in chosen) and any(161<n<191 for n in chosen)


def test_implicit_request_keeps_referenced_interval():
    chosen=extra.select_frames(WINDOWS,192,['【补看】第35至37帧看不清。请补相邻画面。'])
    assert {35,36,37}<=set(chosen)


@pytest.mark.parametrize('phrase',['第30到31帧','第30帧至第31帧','F30–F31','请补看F30和F31'])
def test_requested_short_interval_and_non_actionable_prose(phrase):
    frames=extra.select_frames(WINDOWS,192,['【补看】'+phrase+'，还有F9000'])
    assert {30,31}<=set(frames) and max(frames)==191
    with pytest.raises(ServiceError):
        extra.select_frames(WINDOWS,192,['【修订】不应该触发'])
    with pytest.raises(ServiceError):
        extra.select_frames({'motion':[0,1]},2,['【补看】动作'])


@pytest.mark.parametrize('bad',[None,'timestamp','digest','source','stop','manifest','document','image_list'])
def test_sampling_bound_to_24fps_and_frozen_video(bad):
    stream=BytesIO()
    Image.new('RGB',(320,180),'green').save(stream,format='JPEG')
    raw=stream.getvalue()
    row=dict(file_name='1.jpg',sha256=sha256(raw).hexdigest(),time_seconds=1/24)
    doc=dict(media=dict(sha256='media'),source_sha256='snapshot',prompt_revision='visual-temporal-r1',
             goal='review',observation=dict(frames=[row]))
    if bad=='timestamp': row['time_seconds']=2/24
    if bad=='digest': row['sha256']='wrong'
    if bad=='source': doc['source_sha256']='old'
    sampler=SimpleNamespace(
        prepare_media=lambda *a,**k:dict(state='completed',stop_proven=bad!='stop',sampling_manifest_sha256='m'),
        export_bundle=lambda *a:(extra.REVIEW_PACKED_PROFILE,doc,{'inputs/1.jpg':raw,
            'inputs/'+extra.REVIEW_INPUT_NAME:b'bad' if bad=='document' else extra.canonical_bytes(doc)},
                                   dict(manifest_sha256='changed' if bad=='manifest' else 'm',
                                        frames=[] if bad=='image_list' else [row])))
    args=(sampler,'owner','key',dict(film_sha256='snapshot',media_sha256='media'),
          dict(goal='review',frame_indices=[1]),b'video',Event())
    if bad:
        with pytest.raises(ServiceError):
            extra._frames(*args)
    else:
        images,proof=extra._frames(*args)
        assert proof['image_sha256s']==[row['sha256']]
        assert extra.sheet([1],images).startswith(b'\x89PNG')
