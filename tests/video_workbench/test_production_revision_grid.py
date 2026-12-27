"""A paired grid must carry the entire initial gap and the actual earlier view."""
from copy import deepcopy
from hashlib import sha256
import shutil
import subprocess

import pytest

from agent_service.contracts import ServiceError
from video_workbench import production_revision_grid as rg
from video_workbench.production_review_retry import verified_context
from test_production_reference_review import _example
from test_production_spatial_followup import _report


@pytest.fixture(scope='module')
def fixture(tmp_path_factory):
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        pytest.skip('FFmpeg')
    path = tmp_path_factory.mktemp('paired') / 'sample.mp4'
    subprocess.run(['ffmpeg','-v','error','-nostdin','-f','lavfi','-i','testsrc2=size=1280x720:rate=24',
                    '-c:v','libx264','-threads','1','-frames:v','48',str(path)],check=True,timeout=18)
    row = _example(1)
    row.update(baseline_id='base',visual_relation='The roof is fixed.')
    row['review_sampling']['action_cuts'] = [16,36]
    ref = dict(shot_id='first_view',clip=_example(0)['clip'],start=30,frames=[dict(n=31)])
    media,grid = rg._render(path.read_bytes(),path.read_bytes(),48,48,30,63)
    return row, ref, media, grid


def test_four_columns_are_explicit_and_keep_each_position(fixture):
    row,ref,media,grid=fixture
    assert grid['columns']==4 and grid['rows']==4 and grid['media_sha256']==sha256(media).hexdigest()
    assert [t['frame'] for p in grid['pages'] for t in p['tiles']]==list(range(30,64))
    with pytest.raises(ServiceError):
        rg.validate(grid,grid['source_sha256'],96,0,grid['coverage'])


@pytest.mark.parametrize('fault',[None,'page','check','issue','frame','tile','digest','scope','clock','receipt','missing'])
def test_grid_rejects_gaps_in_either_camera_and_maps_only_evidence(fixture,fault):
    row,ref,_,grid=deepcopy(fixture)
    plan=rg._plan(row,ref,grid)
    extra=rg.freeze(row,plan,500)
    report=_report(extra['intent'],dict(space=[0,1,2]))
    for i,f in enumerate(report['frames']):
        f['sha256']=sha256(str(i).encode()).hexdigest()
    extra['result']=dict(state='completed',clip=report,comparison=None)
    row['context_review']=extra
    if fault=='page':
        report['visual_checks'][0]['frame_ids'].pop(0)
    if fault=='check':
        report['visual_checks'][0]['status']='insufficient_evidence'
    if fault=='issue':
        report['issues'].append(dict(severity='minor'))
    if fault=='frame':
        report['frames'][-1]['time_seconds'] += 1/24
    if fault=='tile':
        grid['pages'][0]['tiles'].pop()
    if fault=='digest':
        grid['media_sha256']='0'*64
    if fault=='scope':
        row['review_sampling']['action_cuts']=[22]
    if fault=='clock':
        extra['intent']['deadline_at']+=1
    if fault=='receipt':
        report['model_frame_receipt_sha256']=None
    if fault=='missing':
        row['review_progress']['clip']['visual_checks'][0]['status']='needs_revision'
    out=verified_context(row)
    if fault:
        assert not out
    else:
        assert out['frames'][0]['absolute_seconds']==pytest.approx(4+45/24)
        assert out['frames'][-1]['absolute_seconds']==pytest.approx(15+15/24)
