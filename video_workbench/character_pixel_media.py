"""Authoring sheets use the exact frozen painter in the isolated layer renderer."""
from io import BytesIO
from math import ceil
import os
from PIL import Image
from agent_service.layer_program import validate_code
from . import character_rig as rig
from .character_acting import sample_acting
from .character_rehearsal import _png
from .production_layer_producers import browser_frames, remote_frames
from .production_layers import require

_SHEET = """
ctx.fillStyle='#fff3dd';ctx.fillRect(0,0,width,height);
const px=(x,y,w,h,c)=>{ctx.fillStyle=c;ctx.fillRect(x,y,w,h)};
const ratio=Math.min(4,410/(P.headHeight+P.torso+leg+20));
px(30,437,425,4,'#e8d1a6');
drawCharacter(ctx,{x:215,y:432,scale:ratio});
drawCharacter(ctx,{x:399,y:432,scale:1.35,silhouette:true});
const moods=['neutral','happy','focus','worried','wow','pant'];
moods.forEach((expression,i)=>{
 const x=480+i%3*250,y=Math.floor(i/3)*240;
 ctx.save();ctx.beginPath();ctx.rect(x,y,246,236);ctx.clip();
 px(x,y,246,236,i%2?'#eddabb':'#f7e9cc');
 const scale=Math.min(5,202/P.headWidth,194/P.headHeight);
 const z=y+116+scale*(.987*leg+4+P.torso+.45*P.headHeight);
 drawCharacter(ctx,{x:x+123,y:z,scale,expression,look:[0,.55,.75,-.4,1,.3][i],
 down:[0,0,1,0,-.5,.6][i]});
 ctx.restore();
});
"""


def art_sheet(design):
    code = rig.compile_module(design).replace('export function ', 'function ') + _SHEET
    validate_code(code)
    recipe = dict(width=1228, height=476, frame_count=1, engine='canvas', code=code)
    endpoint = os.environ.get('VIDEO_LAYER_RUNTIME_URL')
    require(endpoint or not os.environ.get('KUBERNETES_SERVICE_HOST'),
            'production_layer_renderer_unavailable', 503)
    frame, = remote_frames(endpoint,recipe,1) if endpoint else browser_frames(recipe,0,1)
    _png(frame,1228,476)
    return frame


PICKS = (0,10,29,39,44,50,54,62,70,79,85,95)


def sample_frames(design):
    if 'motion' in design.get('acting', {}):
        from .character_story import picks
        return picks(design['acting']['motion'])
    return PICKS


def _story_detail(design, poses):
    """Keep a single zoom through the take, following the actor's ground position."""
    from .character_story import skeleton
    p = design['proportions']
    xs, ys = [], []
    for frame, row in poses:
        near, leg, far, _ = skeleton(p, row)
        hip = leg[0][1]
        lean = row[1]/100
        phase = sample_acting(design['acting'], frame)
        # Head follows the trunk, independent of the projected shoulder positions.
        x = (.36*p['torso']+2)*lean + phase['headX']
        y = hip-p['torso'] + 3*lean - .45*p['headHeight'] + phase['headY']
        # The authored head may extend four cells past its nominal 32-cell grid.
        xs.extend((x-.625*p['headWidth'], x+.625*p['headWidth']))
        ys.extend((y-.625*p['headHeight'], hip+6))
        radius = p['sleeve']+2
        for arm in (near, far):
            for ax, ay in arm[:3]:
                xs.extend((ax-row[0]-radius, ax-row[0]+radius))
                ys.extend((ay-radius, ay+radius))
    # Convert design coordinates to the 2x rehearsal raster.
    size = 2*ceil(max(max(xs)-min(xs), max(ys)-min(ys))+4)
    return round(min(xs)+max(xs)), round(min(ys)+max(ys)), size


def _story_sheet(design, samples):
    """Show distant props and a matching upper-body detail below Pi's 2000px limit."""
    from .character_story import track
    rows = track(design)
    poses = [(f, rows[f]) for f in sample_frames(design)]
    dx, cy, size = _story_detail(design, poses)
    sheet = Image.new('RGB', (3*664, 4*292), '#352941')
    for n, (frame, row) in enumerate(poses):
        full = Image.open(BytesIO(samples[frame])).convert('RGB')
        u, v = n%3*664, n//3*292
        sheet.paste(full.resize((368,207), Image.Resampling.NEAREST), (u,v+42))
        left = min(full.width-size, max(0, 2*row[0]+dx-size//2))
        top = min(full.height-size, max(0, cy-size//2))
        detail = full.crop((left,top,left+size,top+size))
        sheet.paste(detail.resize((288,288), Image.Resampling.NEAREST), (u+372,v+2))
    out = BytesIO()
    sheet.save(out,'PNG')
    return out.getvalue()


def acting_sheet(design, samples):
    """Crop actual take frames so review cannot substitute a separate portrait."""
    if 'motion' in design['acting']:
        return _story_sheet(design, samples)
    sheet = Image.new('RGB',(4*458,3*266),'#352941')
    p = design['proportions']
    marks = rig._walkthrough(p, 1)
    for n,frame in enumerate(PICKS):
        full = Image.open(BytesIO(samples[frame])).convert('RGB')
        mark = marks[frame]
        phase = sample_acting(design['acting'], frame)
        l = rig._preflight_pose(p, mark)[0]
        x = round(2*(l[0][0]-rig.shoulder_offset(p,False)[0]+phase['headX']))
        y = round(2*(166+l[0][1]-3+phase['headY'])-.9*p['headHeight'])
        u,v = n%4*458,n//4*266
        left = min(340,max(0,x-120))
        sheet.paste(full.crop((left,0,left+300,360)).resize((220,264),Image.Resampling.NEAREST),(u,v))
        sheet.paste(full.crop((x-80,y-80,x+80,y+80)).resize((232,232),Image.Resampling.NEAREST),(u+223,v+16))
    out = BytesIO()
    sheet.save(out,'PNG')
    return out.getvalue()
