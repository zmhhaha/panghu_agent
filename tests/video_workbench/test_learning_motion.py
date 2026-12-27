from math import isclose
from array import array
import shutil
import subprocess

from PIL import Image, ImageDraw
import pytest

from video_workbench.learning_motion import frame_delta, analyze_video, _sync, motion_summary


def test_connected_motion_fields_and_quiet_background():
    a=Image.new('RGB',(96,54))
    b=a.copy()
    draw=ImageDraw.Draw(b)
    for x in (6,78):
        draw.rectangle((x,12,x+11,23),fill='red')
    assert frame_delta(a,a)==dict(x=None,y=None,energy=0,regions=[])
    event=frame_delta(a,b)
    assert len(event['regions'])==2 and event['x']==.5
    assert isclose(event['y'],1/3,abs_tol=.001)
    assert frame_delta(a,Image.new('RGB',a.size,(3,3,3)))['energy']==0


def test_audio_onsets_lag_and_silence():
    samples=[dict(t=i/24,energy=float(i==12)) for i in range(24)]
    buf=array('h',[0])*8000
    assert _sync(buf.tobytes(),samples)['status']=='silent'
    buf[4800:4880]=array('h',[26000])*80
    assert _sync(buf.tobytes(),samples)['matches']==[dict(audio=.6,visual=.5,audio_minus_visual_ms=100)]
    assert 'visual' not in _sync(buf.tobytes(),[dict(t=0,energy=0)])['matches'][0]


@pytest.mark.skipif(not shutil.which('ffmpeg'),reason='ffmpeg unavailable')
def test_motion_and_sound_measurement_uses_verified_local_clip(tmp_path):
    clip=tmp_path/'example.mkv'
    subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','color=black:size=96x54:r=24:d=2',
        '-f','lavfi','-i','aevalsrc=if(between(t\\,1.1\\,1.14)\\,0.5\\,0):s=8000:d=2',
        '-vf',"drawbox=x=10:y=10:w=30:h=20:color=white:t=fill:enable='gte(t,1)'",
        '-c:v','ffv1','-c:a','pcm_s16le',str(clip)],check=True)
    v=analyze_video(clip,start=.5,duration=1,audio=True)
    assert len(v['samples'])==23 and len(v['curve'])==4
    assert any(e['kind']=='onset' and e['t']==.5 for e in v['events'])
    assert abs(v['audio_sync']['matches'][0]['audio_minus_visual_ms']-100)<=10
    assert motion_summary(clip,duration=2)['audio_sync']==dict(status='not_requested')
    assert motion_summary(tmp_path/'missing')==dict(status='unavailable')
