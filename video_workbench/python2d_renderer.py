"""Declarative RGBA renderer. The worker receives JSON on stdin, never author code.

Layer vertices use pixel coordinates. Keyframes are [frame, dx, dy, opacity],
with linear interpolation and hold outside the track. A clip is a stationary
polygon in composition space. All animation time is relative to the original
resource, never the start of a chunk.
"""

import argparse
from bisect import bisect_right
from io import BytesIO
import json
import math
import random
import struct
import sys


PRODUCER_REQUIREMENT = {'python2d': {'version': '1.0.0', 'libraries': {
    'pillow': '12.2.0', 'numpy': '2.1.2', 'skia': '144.1'}}}
SCHEMA = 'video.python2d-recipe.v1'
MAX_REQUEST = 64 * 1024
MAX_BATCH = 48


def _require(ok):
    if not ok:
        raise ValueError('python2d_recipe_invalid')


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _number(value, low, high):
    return type(value) in (int, float) and low <= value <= high


def _points(points, minimum):
    _require(type(points) is list and minimum <= len(points) <= 128)
    for point in points:
        _require(type(point) is list and len(point) == 2 and all(_number(n, -4096, 4096) for n in point))


def validate_recipe(recipe, *, layer=False):
    _require(type(recipe) is dict and set(recipe) == {
        'schema', 'backend', 'width', 'height', 'frame_count', 'fps', 'seed', 'layers'})
    _require(recipe['schema'] == SCHEMA and recipe['backend'] in ('pillow', 'skia'))
    _require(_integer(recipe['width'], 1, 1280) and _integer(recipe['height'], 1, 720))
    count = recipe['frame_count']
    _require(_integer(count, 1, 1440 if layer else 192) and _integer(recipe['fps'], 24, 24))
    _require(_integer(recipe['seed'], 0, 2**32 - 1))
    _require(type(recipe['layers']) is list and 1 <= len(recipe['layers']) <= 32)
    for layer in recipe['layers']:
        _require(type(layer) is dict and {'kind', 'points', 'color'} <= layer.keys())
        kind = layer['kind']
        _require(kind in ('polygon', 'stroke', 'particles'))
        extra = layer.keys() - {'kind', 'points', 'color', 'clip', 'keys'}
        expected = {'polygon': set(), 'stroke': {'width'}, 'particles': {'count', 'radius', 'period'}}
        _require(extra == expected[kind])
        color = layer['color']
        _require(type(color) is list and len(color) == 4 and all(_integer(n, 0, 255) for n in color))
        _points(layer['points'], 3 if kind == 'polygon' else 2)
        if kind == 'stroke':
            _require(_integer(layer['width'], 1, 256))
        if kind == 'particles':
            _require(_integer(layer['count'], 1, 128) and _integer(layer['period'], 1, 4096))
            _require(_number(layer['radius'], 0.5, 64))
            _require(any(math.dist(p, layer['points'][0]) >= .001 for p in layer['points']))
        if 'clip' in layer:
            _points(layer['clip'], 3)
        if 'keys' in layer:
            keys = layer['keys']
            _require(type(keys) is list and 1 <= len(keys) <= count)
            previous = -1
            for key in keys:
                _require(type(key) is list and len(key) == 4 and _integer(key[0], previous + 1, count - 1))
                _require(all(_number(n, -4096, 4096) for n in key[1:3]) and _number(key[3], 0, 1))
                previous = key[0]
    _require(len(json.dumps(recipe, separators=(',', ':'))) <= MAX_REQUEST)
    return recipe


def _transform(keys, frame):
    if not keys:
        return 0, 0, 1
    if frame <= keys[0][0]:
        return keys[0][1:]
    for a, b in zip(keys, keys[1:]):
        if frame <= b[0]:
            t = (frame - a[0]) / (b[0] - a[0])
            return [x + (y - x) * t for x, y in zip(a[1:], b[1:])]
    return keys[-1][1:]


def _particles(points, layer, seed, frame):
    # Travel by arc length rather than vertex number, including across chunks.
    lengths = [0.0]
    for a, b in zip(points, points[1:]):
        lengths.append(lengths[-1] + math.dist(a, b))
    rng = random.Random(seed)
    for _ in range(layer['count']):
        distance = (rng.random() + frame / layer['period']) % 1 * lengths[-1]
        index = bisect_right(lengths, min(distance, math.nextafter(lengths[-1], 0))) - 1
        span = lengths[index + 1] - lengths[index]
        t = (distance - lengths[index]) / span
        yield tuple(x + (y - x) * t for x, y in zip(points[index], points[index + 1]))


def _pillow_mask(size, points, kind, layer):
    from PIL import Image, ImageDraw
    mask = Image.new('L', size)
    draw = ImageDraw.Draw(mask)
    if kind == 'particles':
        for center in points:
            draw.circle(center, layer['radius'], fill=255)
    elif kind == 'stroke':
        draw.line(points, fill=255, width=layer['width'], joint='curve')
    else:
        draw.polygon([tuple(p) for p in points], fill=255)
    return mask


def _skia_mask(size, points, kind, layer):
    import numpy as np
    import skia
    from PIL import Image
    w, h = size
    pixels = np.zeros((h, w), dtype=np.uint8)
    surface = skia.Surface.MakeRasterDirect(skia.ImageInfo.MakeA8(w, h), pixels, w)
    canvas = surface.getCanvas()
    paint = skia.Paint(AntiAlias=True)
    if kind == 'particles':
        for x, y in points:
            canvas.drawCircle(x, y, layer['radius'], paint)
    else:
        path = skia.Path()
        path.moveTo(*points[0])
        for p in points[1:]:
            path.lineTo(*p)
        if kind == 'stroke':
            paint.setStyle(skia.Paint.kStroke_Style)
            paint.setStrokeWidth(layer['width'])
            paint.setStrokeJoin(skia.Paint.kRound_Join)
        else:
            path.close()
        canvas.drawPath(path, paint)
    return Image.fromarray(pixels)


def render_frame(recipe: dict, frame: int, *, layer=False) -> bytes:
    validate_recipe(recipe, layer=layer)
    _require(_integer(frame, 0, recipe['frame_count'] - 1))
    from PIL import Image, ImageChops
    versions = PRODUCER_REQUIREMENT['python2d']['libraries']
    if Image.__version__ != versions['pillow']:
        raise RuntimeError('python2d_pillow_version_mismatch')
    mask = _pillow_mask
    if recipe['backend'] == 'skia':
        import numpy
        import skia
        if numpy.__version__ != versions['numpy'] or skia.__version__ != versions['skia']:
            raise RuntimeError('python2d_skia_version_mismatch')
        mask = _skia_mask
    size = (recipe['width'], recipe['height'])
    output = Image.new('RGBA', size)
    for i, layer in enumerate(recipe['layers']):
        x, y, opacity = _transform(layer.get('keys'), frame)
        alpha = round(layer['color'][3] * opacity)
        if not alpha:
            continue
        points = [(u + x, v + y) for u, v in layer['points']]
        if layer['kind'] == 'particles':
            points = _particles(points, layer, recipe['seed'] * 32 + i, frame)
        coverage = mask(size, points, layer['kind'], layer)
        if 'clip' in layer:
            coverage = ImageChops.multiply(coverage, mask(size, layer['clip'], 'polygon', layer))
        bounds = coverage.getbbox()
        if bounds:
            coverage = coverage.crop(bounds)
            if alpha != 255:
                coverage = coverage.point(lambda p: p * alpha / 255)
            tile = Image.new('RGBA', coverage.size, tuple(layer['color']))
            tile.putalpha(coverage)
            output.alpha_composite(tile, dest=bounds[:2])
    data = BytesIO()
    output.save(data, format='PNG', compress_level=3)
    return data.getvalue()


def example_recipe(width=1280, height=720, frame_count=192, *, backend='pillow'):
    """An inset cutaway: the water front descends, then follows a porous layer."""
    w, h = width, height
    clip = [[.05*w, .18*h], [.42*w, .30*h], [.94*w, .21*h], [.94*w, .85*h], [.05*w, .85*h]]
    path = [[.18*w, .06*h], [.20*w, .48*h], [.43*w, .62*h], [.72*w, .55*h], [.98*w, .74*h]]
    keys = [[0, 0, 0, 1]]
    if frame_count > 1:
        keys.append([frame_count - 1, 0, .52*h, .25])
    return validate_recipe(dict(schema=SCHEMA, backend=backend, width=w, height=h, frame_count=frame_count,
        seed=2026, fps=24, layers=[
            dict(kind='polygon', points=clip, color=[210, 148, 91, 255]),
            dict(kind='polygon', points=[[0, -.3*h], [w, -.3*h], [w, .32*h], [0, .29*h]],
                 clip=clip, keys=keys, color=[59, 104, 120, 178]),
            dict(kind='stroke', points=path, clip=clip, width=max(2, round(.045*h)), color=[20, 95, 157, 255]),
            dict(kind='particles', points=path, clip=clip, count=16, radius=max(1, .012*h),
                 period=84, color=[140, 241, 255, 251]),
        ]))


def _unique(fields):
    result = dict(fields)
    _require(len(result) == len(fields))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--frame', type=int)
    mode.add_argument('--start', type=int)
    parser.add_argument('--end', type=int)
    args = parser.parse_args()
    try:
        data = sys.stdin.buffer.read(MAX_REQUEST + 1)
        _require(len(data) <= MAX_REQUEST)
        recipe = validate_recipe(json.loads(data.decode('utf-8'), object_pairs_hook=_unique))
        output = sys.stdout.buffer
        if args.frame is not None:
            _require(args.end is None)
            output.write(render_frame(recipe, args.frame))
        else:
            _require(args.end is not None and 0 <= args.start < args.end <= recipe['frame_count'])
            _require(args.end - args.start <= MAX_BATCH)
            for frame in range(args.start, args.end):
                png = render_frame(recipe, frame)
                output.write(struct.pack('>I', len(png)))
                output.write(png)
    except (ValueError, RecursionError):
        parser.exit(2, 'python2d_recipe_invalid\n')
    except (ImportError, RuntimeError):
        parser.exit(3, 'python2d_runtime_unavailable\n')


if __name__ == '__main__':
    main()
