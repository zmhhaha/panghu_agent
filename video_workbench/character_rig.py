"""Compile bounded model-authored drawing data into a local, deterministic Canvas actor."""
import json
from hashlib import sha256
import math
import re
from pathlib import Path

from agent_service.contracts import ServiceError, digest
from agent_service.layer_program import validate_code


_SIZE = {
    'headWidth': (28, 52), 'headHeight': (32, 49), 'shoulders': (19, 38),
    'torso': (29, 44), 'upperArm': (15, 22), 'forearm': (15, 22),
    'thigh': (18, 26), 'shin': (18, 26), 'sleeve': (7, 13),
}
_COLORS = ('ink', 'hair', 'skin', 'top', 'bottom', 'accent', 'shoe', 'eye')
_FEATURES = {
    'face': ('round', 'square', 'oval'),
    'hair': ('crop', 'curl', 'bun', 'bob', 'spike', 'ponytail', 'bald'),
    'eyes': ('wide', 'almond', 'dot'),
    'brows': ('soft', 'bold', 'arched'),
    'outfit': ('tunic', 'jacket', 'hoodie', 'overalls', 'vest'),
    'accessory': ('none', 'glasses', 'cap', 'scarf', 'ribbon'),
}
_EXPRESSIONS = ('neutral', 'happy', 'focus', 'wow', 'worried')
_ACTIONS = ('stand', 'run', 'press', 'reach', 'lift')
_RUNTIME = Path(__file__).parent / 'motion_renderer' / 'character_rig.mjs'
_STEPS = 96
DESIGN_PROMPT = (
    'Return a single JSON character design object only, exactly these four properties. '
    'proportions: object, each key required, integer design pixels in inclusive [min,max]: '
    + json.dumps(_SIZE) + '. palette: object with all of ' + ', '.join(_COLORS) +
    ' as #RRGGBB strings. Use contrasting outlines and eyes against skin. '
    'features: object, use one exact string per key from ' + json.dumps(_FEATURES) +
    '. details: list of 0..12 individual custom flat polygons defining this character’s '
    'silhouette, trim, insignia, hair or clothing. Each has exactly {part,color,points}. '
    'part is head, chest or back. color is a palette key or #RRGGBB. points is a list of '
    '3..10 [x,y] integer pairs, in local percentages of the part. Top left [0,0], '
    'bottom right [100,100], x/y allowed -40..140. Back is behind the torso. Head detail '
    'is below eyes and mouth. Example detail {"part":"chest","color":"accent",'
    '"points":[[40,42],[50,31],[60,42],[50,55]]}. Prefer unique details and intentional '
    'proportions. Do not return script, external resources or any extra keys.'
)
RUNTIME_GUIDE = (
    'ES module exports drawCharacter(ctx, pose), synchronous, no dependencies. Coordinates are '
    'in current Canvas user space. Set pose.x,y to ground center; scale=1 gives a ~120px actor, '
    'facing=1 right or -1 left. Set action=stand/run/press/reach/lift and progress=0..1 '
    '(one running cycle; press bends over, reach starts at pressed pose, lift from grasp). '
    'Default foot positions are relative to x,y. Optional lean (0..1 forward), '
    'drop (0..1 crouch), look (-1..1 local), down (-1..1), blink,talk (0..1), '
    'expression=neutral/happy/focus/wow/worried. Optional hands and feet each take '
    '[trailing,leading] absolute [x,y] pairs, null uses default. Move hips closer if '
    'targets are out of reach. The preview checks explicit hand targets and contact=true '
    'with prop=[x,y] within one design pixel. On a reach error, move the actor or adjust the '
    'target at the reported frames. farArm defaults to automatic depth. Use farArm="behind" '
    'for a back swing or "across" for deliberate foreground crossing. '
    'The elbows are planar hinges. Choose farElbow="out" (default, hands lowered) or '
    '"down" (arm raised forward) for a shot. Hold the choice across frames. Change at a cut '
    'or full extension. Keep a single scale for the whole actor. Design separate key poses '
    'for locomotion, work surfaces and close-up acting. Returns {arms,legs,head}, each limb '
    'has root, joint, tip ([x,y] in user space) and miss distance. The leading '
    'arm is on the far side. Mirror with facing, keep hand order. Use arms[1].tip to drive held props; before '
    'grasp require miss near zero. To place a desk between torso and arms, call twice with '
    'part="body" and then part="arms" around the desk. For a held object, deferGrip=true '
    'draws the palm only. Paint the item across the palm, then part="grip" for folded fingers.'
)


def example_design():
    """Synthetic test input, never an implicit fallback or a production character."""
    return dict(
        proportions=dict(headWidth=40, headHeight=41, shoulders=28, torso=36,
                         upperArm=19, forearm=18, thigh=23, shin=21, sleeve=10),
        palette=dict(ink='#23203B', hair='#522943', skin='#EBA06F', top='#126978',
                     bottom='#383C72', accent='#FFBE4A', shoe='#EC5945', eye='#251F3A'),
        features=dict(face='round', hair='bun', eyes='wide', brows='arched',
                      outfit='jacket', accessory='ribbon'),
        details=[dict(part='chest', color='accent', points=[[65, 24], [85, 24], [75, 43]])],
    )


def _require(valid):
    if not valid:
        raise ServiceError('character_design_invalid', 422)


def _color(value):
    return type(value) is str and re.fullmatch('#[0-9A-Fa-f]{6}', value)


def _shape(obj, keys):
    _require(type(obj) is dict and obj.keys() == set(keys))


def validate_design(value):
    """Allow only typed values, a fixed vocabulary and bounded vector data."""
    if type(value) is dict and 'art' in value:
        from .character_art import validate_artwork
        from .character_acting import validate_acting
        result = validate_artwork({k: v for k, v in value.items() if k != 'acting'})
        if 'acting' in value:
            result['acting'] = validate_acting(value['acting'])
        return result
    _shape(value, ('proportions', 'palette', 'features', 'details'))
    size, colors, choices = value['proportions'], value['palette'], value['features']
    _shape(size, _SIZE)
    for key, (lo, hi) in _SIZE.items():
        _require(type(size[key]) is int and lo <= size[key] <= hi)
    _shape(colors, _COLORS)
    _require(all(_color(c) for c in colors.values()))
    _require(colors['skin'].upper() not in (colors['ink'].upper(), colors['eye'].upper()))
    _shape(choices, _FEATURES)
    _require(all(choices[k] in options for k, options in _FEATURES.items()))
    shapes = value['details']
    _require(type(shapes) is list and len(shapes) <= 12)
    for polygon in shapes:
        _shape(polygon, ('part', 'color', 'points'))
        _require(polygon['part'] in ('head', 'chest', 'back'))
        _require(polygon['color'] in _COLORS or _color(polygon['color']))
        points = polygon['points']
        _require(type(points) is list and 3 <= len(points) <= 10)
        for pt in points:
            _require(type(pt) is list and len(pt) == 2
                     and all(type(n) is int and -40 <= n <= 140 for n in pt))
        _require(len(set(map(tuple, points))) >= 3)
    return json.loads(_encode(value))


def _encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False)


def shoulder_offset(p, far):
    """Three-quarter projection relative to the chest, before mirroring."""
    w = p['shoulders']
    return (.39*w, 3-.04*w) if far else (-.44*w, 3)


def rig_interface(design):
    validated = validate_design(design)
    p = validated['proportions']
    chest_y = p['torso'] + .987 * (p['thigh'] + p['shin']) + 4
    h = chest_y + p['headHeight']
    w = p['shoulders'] + 2 * (p['upperArm'] + p['forearm'])

    def anchor(far):
        x, y = shoulder_offset(p, far)
        return [.5+x/w, (p['headHeight']+y)/h]

    return dict(
        anchors=dict(ground=[.5, 1], head=[.5, .55 * p['headHeight'] / h],
                     shoulderL=anchor(False), shoulderR=anchor(True)),
        appearance=dict(design_sha256=digest(validated), **validated),
        actions={k: {'progress': [0, 1]} for k in _ACTIONS},
        expressions={k: True for k in _EXPRESSIONS + (('pant',) if 'art' in validated else ())},
    )


def compile_module(design):
    """Only data is interpolated. The model cannot supply JS identifiers or code."""
    checked = validate_design(design)
    # Keep the byte boundary before appended stage code stable for recorded module digests.
    module = _RUNTIME.read_text(encoding='utf8').rstrip('\n') + '\n\n'
    if 'art' in checked:
        # Both painters share the skeleton, the world transform and preview evidence.
        painter = _RUNTIME.with_name('character_pixel.mjs').read_text(encoding='utf8')
        # Link only the selected limb painter. Preserve the previous soft painter
        # byte-for-byte so previously accepted drawings can still be rehearsed.
        common, choices = painter.split('// begin soft limbs\n')
        soft, choices = choices.split('// begin block limbs\n')
        block, rest = choices.split('// end limbs\n')
        if 'limbStyle' in checked['art']:
            painter = common + block + 'const limb=blockLimb, sleeve=blockSleeve;\n' + rest
        else:
            painter = common + soft + rest
        before, rest = module.split('  // begin character painter\n')
        _, after = rest.split('  // end character painter\n')
        module = before + painter + '\n' + after
        if 'motion' in checked.get('acting', {}):
            from .character_story import module as story_module
            module += story_module(checked) + '\n'
    else:
        module = module.replace('  // begin character painter\n', '').replace('  // end character painter\n', '')
    return module.replace('/*design*/null', _encode(checked), 1)


def _ease(x):
    u = max(0, min(1, x))
    return u * u * (3 - 2 * u)


def _walkthrough(p, side):
    _require(type(side) is int and side in (-1, 1))
    # A farther mark requires a longer approach. The stationary desk is moved
    # along with the actor's final goal, never with its arm while reaching.
    leg = p['thigh'] + p['shin']
    start, stop = 62, 163 if side < 0 else 141
    distance = stop - start
    marks = []
    for frame in range(_STEPS):
        if frame < 3:
            action, u, x, stride = 0, 0, start, 0
        elif frame <= 29:
            # A planted foot sweeps from +stride to -stride in body coordinates.
            # Offset root motion by the same amount between stance exchanges.
            cycle = (frame - 3) / 13
            amplitude = distance / 8
            phase = cycle * math.tau
            exchange = math.floor(2 * cycle + .5)
            ahead = (-1)**exchange * math.sin(phase)
            x = start + amplitude * (exchange*2 + ahead)
            action, u = 1, cycle % 1
            stride = min(1, amplitude / (.24 * leg)) * _ease((frame-3)/3) * _ease((29-frame)/3)
        else:
            x, stride = stop, 0
            if frame < 52:
                action, u = 2, _ease((frame-31)/13)
            elif frame < 73:
                action, u = 3, _ease((frame-54)/15)
            else:
                action, u = 4, _ease((frame-73)/14)
        marks.append([action, round(u, 5), round(x, 4), round(stride, 5)])
    return marks


# The layer program shares exactly the module's drawing code and the same
# pose schedule used for preflight. No player clock, network, or DOM access.
_STAGE = """
const [actionIndex,progress,center,stride]=TRACK[frame];
const last=TRACKSTOP,facing=SIDE;
const pose={x:center,y:166,action:ACTIONS[actionIndex],progress,stride,
            ...(design.acting?{actingFrame:frame}:{blink:frame===31||frame===78?1:0})};
ctx.save();ctx.scale(width/320,height/180);
ctx.fillStyle='#fbf4e6';ctx.fillRect(0,0,320,180);
ctx.fillStyle='#e1d9c6';ctx.fillRect(0,166,320,14);
if(facing===-1){ctx.translate(320,0);ctx.scale(-1,1)}
ctx.fillStyle='#35365233'; ctx.beginPath();ctx.ellipse(center,167,26,2,0,0,Math.PI*2);ctx.fill();
const actor=drawCharacter(ctx,{...pose,part:'body'});
const base=166-.987*leg-4-P.torso;
const desk=base+7.6+.62*arm+P.sleeve*.29+3;
const pageX=last+.216*P.torso+.525*arm;
const mark=[last+.36*P.torso+half+.90*arm,base+8.8+.14*arm];
const left=pageX-half-4;
ctx.fillStyle='#544036';ctx.fillRect(left-2,desk,95,5);
ctx.fillRect(left+56,desk+4,7,166-desk);ctx.fillRect(left+40,162,39,4);
ctx.fillStyle='#a87755';ctx.fillRect(left-1,desk+.8,93,2);
ctx.fillStyle='#834548';ctx.fillRect(left,desk-5,2*(pageX-left)+6,6);
ctx.fillStyle='#fff';ctx.fillRect(left+1,desk-6,2*(pageX-left)+4,5.5);
ctx.fillStyle='#d1ac85';ctx.fillRect(pageX,desk-6,1,5);
drawCharacter(ctx,{...pose,part:'arms',deferGrip:true});
const [tx,ty]=frame<73?mark:actor.arms[1].tip;
ctx.fillStyle='#0a4655';ctx.fillRect(tx-3,ty-11,6,desk-mark[1]+11);
ctx.fillStyle='#158a88';ctx.fillRect(tx-2,ty-11,4,desk-mark[1]+10);
ctx.beginPath();ctx.arc(tx,ty-13,5,0,Math.PI*2);ctx.fill();
ctx.fillStyle='#93decd';ctx.fillRect(tx-2,ty-15,2,6);
if(frame>=68)drawCharacter(ctx,{...pose,part:'grip'});
if(design.acting && frame>=76){
  for(let j=0;j<4;j++){
    const k=frame-76-j*2;
    if(k<0||k>12)continue;
    const x=Math.round(tx+[12,-11,9,-8][j]),y=Math.round(ty-13-k-j*2),s=Math.min(k,12-k);
    ctx.fillStyle='#ffbd24';ctx.fillRect(x-s,y-1,2*s+1,2);ctx.fillRect(x-1,y-s,2,2*s+1);
  }
}
ctx.restore();
"""


def rehearsal_code(design, side=1):
    checked = validate_design(design)
    if 'motion' in checked.get('acting', {}):
        from .character_story import STAGE
        _require(type(side) is int and side in (-1, 1))
        stage = STAGE.replace('SIDE', str(side))
    else:
        marks = _walkthrough(checked['proportions'], side)
        stage = (_STAGE.replace('TRACKSTOP', str(marks[-1][2])).replace('SIDE', str(side))
                 .replace('TRACK', _encode(marks)).replace('ACTIONS', _encode(_ACTIONS)))
    result = compile_module(checked).replace('export function ', 'function ') + stage
    # The bounded rehearsal includes both the actor and a baked 96-frame track.
    # Omit whole-line comments and indentation in this transport only.
    result = '\n'.join(line.strip() for line in result.splitlines()
                       if line.strip() and not line.lstrip().startswith('//'))
    validate_code(result)
    return result


def _ik(root, target, a, b, side):
    dx, dy = target[0]-root[0], target[1]-root[1]
    dist = math.hypot(dx, dy)
    u, v = (dx/dist, dy/dist) if dist else (0, 1)
    d = min(a+b, max(abs(a-b)+1e-6, dist))
    along = (a*a-b*b+d*d)/(2*d)
    normal = side*math.sqrt(max(0, a*a-along*along))
    joint = (root[0]+u*along-v*normal, root[1]+v*along+u*normal)
    tip = (root[0]+u*d, root[1]+v*d)
    return root, joint, tip, abs(d-dist)


def _length_error(limb, lengths):
    root, joint, tip, _ = limb
    return max(abs(math.dist(point, joint)-length)
               for point, length in zip((root, tip), lengths))


def _preflight_pose(p, mark):
    """Mirror the renderer in design units for a node-free server preflight."""
    action, t, center, run = mark
    angle = t*math.tau
    press = t if action == 2 else float(action >= 3)
    reach = t if action == 3 else float(action == 4)
    lift = t if action == 4 else 0
    lean, drop = .6*press+.4*reach-.55*lift+.43*run, .7*press-.55*lift
    arm, leg = p['upperArm']+p['forearm'], p['thigh']+p['shin']
    half, torso = .44*p['shoulders'], p['torso']
    level = -.987*leg-4
    hip = level+4*drop+run*(.08*leg+1-2*abs(math.cos(angle)))
    cx, cy = center+lean*.36*torso, hip-torso+lean*3

    def blend(a, b, u):
        return (a[0]+(b[0]-a[0])*u, a[1]+(b[1]-a[1])*u)

    limbs = []
    for s in (-1, 1):
        dx, dy = shoulder_offset(p, s > 0)
        shoulder = cx+dx, cy+dy
        rest = shoulder[0]+(.34 if s>0 else -.13)*arm, shoulder[1]+(.83 if s>0 else .93)*arm
        u, v = .02-1.04*s*math.sin(angle), 1.36-.98*s*math.sin(angle)
        swing = (shoulder[0]+p['upperArm']*math.sin(u)+p['forearm']*math.sin(v),
                 shoulder[1]+p['upperArm']*math.cos(u)+p['forearm']*math.cos(v))
        table = center+.216*torso+s*half+arm*(.61 if s>0 else .44), level-torso+7.6+.62*arm-1.6*s
        target = blend(blend(rest, swing, run), table, press)
        if s > 0:
            grasp = center+.36*torso+half+.90*arm, level-torso+8.8+.14*arm
            x, y = blend(target, grasp, reach)
            target = blend((x, y-math.sin(reach*math.pi)*.12*arm),
                           (shoulder[0]+.74*arm, shoulder[1]-.46*arm), lift)
        arm_joint = _ik(shoulder, target, p['upperArm'], p['forearm'], -s)
        pelvis = center+s*half*.5, hip
        kick = run*max(0, s*math.cos(angle))
        heel = (pelvis[0]+(s*.09+.24*s*math.sin(angle)*run-.36*kick)*leg,
                -4-.235*leg*kick)
        leg_joint = _ik(pelvis, heel, p['thigh'], p['shin'], -1)
        limbs.extend((arm_joint, leg_joint))
    return limbs


def geometry_report(design):
    checked = validate_design(design)
    if 'motion' in checked.get('acting', {}):
        from .character_story import geometry
        return dict(geometry(checked), module_sha256=sha256(compile_module(checked).encode('utf8')).hexdigest())
    p = checked['proportions']
    max_error = miss = 0
    targets = [(p['upperArm'], p['forearm']), (p['thigh'], p['shin'])]*2
    trials = []
    for side in (1, -1):
        marks = _walkthrough(p, side)
        for mark in marks:
            for limb, lengths in zip(_preflight_pose(p, mark), targets):
                max_error = max(max_error, _length_error(limb, lengths))
                miss = max(miss, limb[3])
        trials.append(dict(side=side, frames=len(marks), approach=marks[-1][2]-marks[0][2],
                           grasp_frame=69, lift_start=73))
    return dict(passed=max_error < 1e-5 and miss < 1e-5,
                scope='kinematic_preflight', unit='design_pixels', trials=trials,
                max_length_error=round(max_error, 7), max_target_miss=round(miss, 7),
                module_sha256=sha256(compile_module(checked).encode('utf8')).hexdigest())
