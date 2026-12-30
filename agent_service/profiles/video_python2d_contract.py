"""Source-only Python2D planner contract for agents that have no rendering libraries.

The standalone renderer also checks the recipe before consuming it. Keep these
checks aligned via test_resource_plan_python2d, with smaller film-specific limits.
"""
import json
import math

from ..contracts import ServiceError


PRODUCER = 'python2d'
SCHEMA = 'video.python2d-recipe.v1'
CAPABILITIES = ('python2d', 'transparent-png-sequence', 'local-frame-clock')
MAX_WIDTH, MAX_HEIGHT, MAX_FRAMES = 640, 360, 96
BACKENDS = ('pillow', 'skia')
FRAME_CHUNK = 8


def default_limits():
    return dict(max_width=MAX_WIDTH, max_height=MAX_HEIGHT, max_frames=MAX_FRAMES,
                backends=list(BACKENDS))


def _check(value, code='resource_planning_python2d_recipe_invalid'):
    if not value:
        raise ServiceError(code, 422)


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _number(value, low, high):
    return type(value) in (int, float) and low <= value <= high


def _limits(limits):
    backends = limits.get('backends')
    _check(set(limits) == set(default_limits())
           and _integer(limits['max_width'], 1, MAX_WIDTH)
           and _integer(limits['max_height'], 1, MAX_HEIGHT)
           and _integer(limits['max_frames'], 1, MAX_FRAMES)
           and type(backends) is list and 1 <= len(backends) <= len(BACKENDS)
           and all(item in BACKENDS for item in backends)
           and len(set(backends)) == len(backends), 'resource_planning_python2d_offer_invalid')


def validate_offer(row):
    _check(row['kind'] == 'animation' and set(CAPABILITIES) <= set(row['capabilities']),
           'resource_planning_python2d_offer_invalid')
    _limits(row['limits'])


def description(limits, *, silent=False):
    """Bind instructions and a runnable example to the actual frozen offer."""
    _limits(limits)
    w, h, n = min(320, limits['max_width']), min(180, limits['max_height']), min(36, limits['max_frames'])
    points = [[int(x*w), int(y*h)] for x, y in ((.35, .82), (.46, .47), (.62, .18))]
    # A narrow offer can still describe a static, transparent single frame.
    layer = dict(kind='stroke', points=points, color=[141, 192, 225, 188], width=4)
    if n > 1:
        layer['keys'] = [[0, 0, 0, .3], [n-1, 0, -int(h*.1), 1]]
    recipe = dict(schema=SCHEMA, backend=limits['backends'][0], width=w, height=h,
                  frame_count=n, fps=24, seed=7, layers=[layer])
    if silent:
        sample = dict(producer=PRODUCER, objective='A rising wisp of steam', recipe=recipe)
        example = 'Here is one resource_goals value for a silent shot.'
        timing = '24 fps, matching the placement frame_count. The host binds the shot clock. '
    else:
        sample = dict(id='mist', kind='animation', producer=PRODUCER, inputs=dict(recipe=recipe),
                      dependencies=[], objective='A rising wisp of steam',
                      required_capabilities=list(CAPABILITIES), key_effects=[],
                      local_timing=dict(fps=24, frame_count=n), placement=dict(segment_id='s1', start_frame=0))
        example = 'Replace the example segment_id with the actual joint_result segment. A complete example follows.'
        timing = ('24 fps, matching local_timing and segment-relative start_frame. Include the three example '
                  'capabilities and keep key_effects empty. ')
    return (
        'This catalogue also admits Python2D for short transparent RGBA animations. Choose it for '
        'layered shapes, glints, masks or moving trails of particles. For a state change such as a '
        'dumpling closing, animate overlapping layers with distinct silhouettes, offsets and opacity. '
        'Choose a backend from limits.backends. Pillow suits graphic shapes, Skia smooth antialiased edges. '
        'Use a complete declarative recipe. Never supply code, paths, URLs or library bindings. '
        + example + '\n' + json.dumps(sample, separators=(',', ':')) + '\n'
        'Use integer width, height and frame_count from 1 through the limits, integer seed 0..4294967295, '
        + timing + 'Use 1..32 layers in drawing order, up to 64 KiB per recipe. '
        'Every layer has kind, points and color (four integer RGBA channels 0..255). Points are lists '
        'of [x,y] pixels in -4096..4096, up to 128 points. polygon needs at least three points. '
        'stroke needs two or more and integer width 1..256. particles needs a nonzero path with at least '
        'two points, integer count 1..128, radius 0.5..64 and integer period 1..4096 frames. '
        'Optional clip is a stationary polygon. Optional keys are [frame,dx,dy,opacity] lists with '
        'strictly increasing integer local frames 0..frame_count-1, pixel offsets -4096..4096 and '
        'opacity 0..1. Keys interpolate linearly and hold at ends. '
        'Manim and Python2D share 96 frames across the film. '
        + ('Per production scene' if silent else 'Per segment') + ', allow up to 60 animation '
        'asset slots. Count each Manim as frame_count+1 plus 2 shared helpers if used, '
        'each Python2D as ceil(frame_count/8)+1 plus 1 shared helper if used.')


def _points(points, minimum):
    _check(type(points) is list and minimum <= len(points) <= 128)
    for pair in points:
        _check(type(pair) is list and len(pair) == 2 and all(_number(v, -4096, 4096) for v in pair))


def _layer(row, frames):
    _check(type(row) is dict and {'kind', 'points', 'color'} <= row.keys())
    kind = row['kind']
    extra = {'polygon': set(), 'stroke': {'width'}, 'particles': {'count', 'radius', 'period'}}
    _check(type(kind) is str and kind in extra
           and row.keys() - {'kind', 'points', 'color', 'clip', 'keys'} == extra[kind])
    color = row['color']
    _check(type(color) is list and len(color) == 4 and all(_integer(v, 0, 255) for v in color))
    points = row['points']
    _points(points, 3 if kind == 'polygon' else 2)
    if kind == 'stroke':
        _check(_integer(row['width'], 1, 256))
    elif kind == 'particles':
        _check(_integer(row['count'], 1, 128) and _integer(row['period'], 1, 4096)
               and _number(row['radius'], .5, 64)
               and any(math.dist(point, points[0]) >= .001 for point in points))
    if 'clip' in row:
        _points(row['clip'], 3)
    if 'keys' in row:
        keys = row['keys']
        _check(type(keys) is list and 1 <= len(keys) <= frames)
        previous = -1
        for key in keys:
            _check(type(key) is list and len(key) == 4 and _integer(key[0], previous + 1, frames - 1)
                   and all(_number(v, -4096, 4096) for v in key[1:3]) and _number(key[3], 0, 1))
            previous = key[0]


def validate_node(node, producer):
    _check(set(node['inputs']) == {'recipe'} and node['key_effects'] == []
           and set(CAPABILITIES) == set(node['required_capabilities']),
           'resource_planning_python2d_options_invalid')
    recipe = node['inputs']['recipe']
    limits = producer['limits']
    _check(type(recipe) is dict and set(recipe) == {
        'schema', 'backend', 'width', 'height', 'frame_count', 'fps', 'seed', 'layers'})
    frames = recipe['frame_count']
    _check(recipe['schema'] == SCHEMA and recipe['backend'] in limits['backends']
           and _integer(recipe['width'], 1, limits['max_width'])
           and _integer(recipe['height'], 1, limits['max_height'])
           and _integer(frames, 1, limits['max_frames'])
           and _integer(recipe['seed'], 0, 2**32-1) and _integer(recipe['fps'], 24, 24))
    timing = node['local_timing']
    _check(timing == dict(fps=24, frame_count=frames) and all(type(v) is int for v in timing.values()),
           'resource_planning_local_timing_invalid')
    _check(type(recipe['layers']) is list and 1 <= len(recipe['layers']) <= 32)
    for row in recipe['layers']:
        _layer(row, frames)
    _check(len(json.dumps(recipe, separators=(',', ':'))) <= 64 * 1024)
