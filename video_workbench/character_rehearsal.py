"""Render the locked Canvas actor in both approach directions and keep review media."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from agent_service.contracts import ServiceError
from .character_rig import rehearsal_code, validate_design
from .production_layer_producers import browser_frames, remote_frames
from .production_layers import require

_WIDTH, _HEIGHT, _COUNT = 640, 360, 96
_PICKS = (0, 10, 44, 61, 70, 90)
_PNG = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR'
_MAX_INPUT = 48 * 1024 * 1024


def _png(data, width, height):
    require(type(data) is bytes and data.startswith(_PNG) and len(data) <= 2*1024*1024
            and int.from_bytes(data[16:20], 'big') == width
            and int.from_bytes(data[20:24], 'big') == height,
            'character_rehearsal_png_invalid', 502)


def _media(args, input_bytes=None):
    try:
        result = subprocess.run(args, input=input_bytes, capture_output=True,
                                check=False, timeout=60)
    except OSError:
        raise ServiceError('character_rehearsal_media_unavailable', 503) from None
    except subprocess.TimeoutExpired:
        raise ServiceError('character_rehearsal_timeout', 504) from None
    require(result.returncode == 0, 'character_rehearsal_encode_failed', 502)
    return result.stdout


def _verify(path):
    require(path.is_file() and 0 < path.stat().st_size <= 8*1024*1024,
            'character_rehearsal_video_invalid', 502)
    data = _media(['ffprobe', '-v', 'error', '-count_frames', '-show_entries',
                   'stream=codec_type,codec_name,width,height,nb_read_frames,avg_frame_rate,duration',
                   '-of', 'json', str(path)])
    try:
        stream, = json.loads(data)['streams']
        valid = (stream['codec_type'] == 'video' and stream['codec_name'] == 'h264'
                 and stream['width'] == _WIDTH and stream['height'] == _HEIGHT
                 and stream['avg_frame_rate'] == '24/1'
                 and int(stream['nb_read_frames']) == _COUNT*2
                 and abs(float(stream['duration']) - 8) < .001)
    except (ValueError, KeyError, TypeError, OverflowError):
        valid = False
    require(valid, 'character_rehearsal_video_invalid', 502)


def _encode(movie, poster):
    ffmpeg = ['ffmpeg', '-loglevel', 'error', '-nostdin', '-xerror', '-threads', '2',
              '-f', 'image2pipe', '-framerate', '24', '-vcodec', 'png', '-i', 'pipe:0']
    with tempfile.TemporaryDirectory(prefix='character-rehearsal-') as tmp:
        path = Path(tmp) / 'rehearsal.mp4'
        # The studio backdrop is opaque. A lost canvas transfer must not count as
        # successful artwork even when FFmpeg can decode the empty frame.
        alpha = _media(ffmpeg + [
            '-map', '0:v', '-an', '-c:v', 'libx264', '-threads', '2', '-preset', 'veryfast',
            '-pix_fmt', 'yuv420p', '-crf', '16', '-movflags', '+faststart', str(path),
            '-map', '0:v', '-vf', 'format=rgba,alphaextract,scale=1:1:flags=area',
            '-pix_fmt', 'gray', '-f', 'rawvideo', 'pipe:1'], movie)
        require(len(alpha) == _COUNT*2 and min(alpha) >= 250,
                'character_rehearsal_frame_missing', 502)
        _verify(path)
        video = path.read_bytes()
    # Crop around the performer for the model. Each row is chronological.
    sheet = _media(ffmpeg + [
        '-vf', "crop=336:360:x='if(lt(n,6),if(lt(n,2),0,164),if(lt(n,8),304,96))':y=0,"
               'scale=280:300:flags=lanczos,tile=6x2:padding=2:color=0x63594e',
        '-frames:v', '1', '-f', 'image2pipe', '-vcodec', 'png', 'pipe:1'], poster)
    _png(sheet, 1690, 602)
    return sheet, video


def render_rehearsal(design) -> tuple[bytes, bytes]:
    checked = validate_design(design)
    endpoint = os.environ.get('VIDEO_LAYER_RUNTIME_URL')
    require(endpoint or not os.environ.get('KUBERNETES_SERVICE_HOST'),
            'production_layer_renderer_unavailable', 503)
    movie, poster = bytearray(), bytearray()
    samples = {}
    if 'acting' in checked:
        from .character_pixel_media import sample_frames, acting_sheet
        picks = sample_frames(checked)
    deadline = time.monotonic()+240
    for side in (1, -1):
        recipe = dict(engine='canvas', width=_WIDTH, height=_HEIGHT, frame_count=_COUNT,
                      code=rehearsal_code(checked, side))
        frames = (remote_frames(endpoint, recipe, _COUNT) if endpoint else
                  browser_frames(recipe, 0, _COUNT))
        count = 0
        try:
            for i, png in enumerate(frames):
                require(time.monotonic() < deadline, 'character_rehearsal_timeout', 504)
                _png(png, _WIDTH, _HEIGHT)
                require(i < _COUNT and len(movie)+len(png) <= _MAX_INPUT,
                        'character_rehearsal_frame_limit', 502)
                movie.extend(png)
                if i in _PICKS:
                    poster.extend(png)
                if 'acting' in checked and side == 1 and i in picks:
                    samples[i] = png
                count += 1
        except (ImportError, RuntimeError, OSError) as exc:
            if isinstance(exc, ServiceError):
                raise
            raise ServiceError('production_layer_renderer_unavailable', 503) from exc
        require(count == _COUNT, 'character_rehearsal_frame_missing', 502)
    sheet, video = _encode(movie, poster)
    return (acting_sheet(checked, samples) if samples else sheet), video
