"""Low-cost animatic rendering from key poses and the original recording."""
import subprocess

from agent_service.contracts import ServiceError


def pose_durations(variant, frame_window):
    count = len(variant['key_poses'])
    duration = (frame_window['end_frame'] - frame_window['start_frame']) / 24
    if count == 0 or duration <= 0:
        raise ServiceError('production_animatic_render_duration_invalid', 422)
    beats = sorted(variant.get('beats') or (), key=lambda row: row['start_frame'])
    switches = None
    if count > 1 and len(beats) >= count:
        boundaries = []
        for index in range(1, count):
            beat_index = round(index * len(beats) / count)
            beat_index = max(0, min(beat_index, len(beats) - 1))
            boundary = (beats[beat_index]['start_frame'] - frame_window['start_frame']) / 24
            if boundary <= 0 or boundary >= duration:
                boundaries = []
                break
            if boundaries and boundary <= boundaries[-1]:
                boundaries = []
                break
            boundaries.append(boundary)
        if boundaries:
            switches = [0.0, *boundaries, duration]
    if switches is None:
        switches = [duration * index / count for index in range(count + 1)]
    return [switches[index + 1] - switches[index] for index in range(count)]


def pose_sequence(variant, frame_window):
    beats = sorted(variant.get('beats') or (), key=lambda row: row['start_frame'])
    if not beats or not all('pose_id' in beat for beat in beats):
        raise ServiceError('production_animatic_pose_association_required', 422)
    segments = []
    for index, beat in enumerate(beats):
        start = frame_window['start_frame'] if index == 0 else beat['start_frame']
        end = (beats[index + 1]['start_frame'] if index + 1 < len(beats)
            else frame_window['end_frame'])
        if end <= start:
            continue
        pose_id = beat['pose_id']
        duration = (end - start) / 24
        if segments and segments[-1][0] == pose_id:
            segments[-1] = (pose_id, segments[-1][1] + duration)
        else:
            segments.append((pose_id, duration))
    if not segments:
        raise ServiceError('production_animatic_pose_sequence_empty', 422)
    return segments


def render_variant(image_paths, durations, audio_path, offset_seconds, duration_seconds,
                   output_path, *, ffmpeg='ffmpeg', width=1280, height=720,
                   background_path=None):
    if not image_paths or len(image_paths) != len(durations):
        raise ServiceError('production_animatic_render_inputs_invalid', 422)
    command = [ffmpeg, '-nostdin', '-y', '-loglevel', 'error']
    for path, duration in zip(image_paths, durations):
        command += ['-loop', '1', '-t', f'{duration:.9f}', '-i', str(path)]
    if background_path is not None:
        for duration in durations:
            command += ['-loop', '1', '-t', f'{duration:.9f}', '-i',
                str(background_path)]
    command += ['-ss', f'{offset_seconds:.9f}', '-t', f'{duration_seconds:.9f}',
        '-i', str(audio_path)]
    audio_index = len(image_paths) * (2 if background_path is not None else 1)
    filters = []
    for index, duration in enumerate(durations):
        filters.append(f'[{index}:v]scale={width}:{height}:force_original_aspect_ratio=decrease,'
            f'format=rgba[p{index}]')
        if background_path is None:
            filters.append(f'color=c=white:s={width}x{height}:r=24:d={duration:.9f}[bg{index}]')
        else:
            filters.append(f'[{len(image_paths) + index}:v]scale={width}:{height},'
                f'format=rgba[bg{index}]')
        filters.append(f'[bg{index}][p{index}]overlay=x=(W-w)/2:y=(H-h)/2:shortest=1[v{index}]')
    filters.append(''.join(f'[v{index}]' for index in range(len(image_paths)))
        + f'concat=n={len(image_paths)}:v=1:a=0[v]')
    command += ['-filter_complex', ';'.join(filters), '-map', '[v]',
        '-map', f'{audio_index}:a', '-t', f'{duration_seconds:.9f}',
        '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23', '-pix_fmt', 'yuv420p',
        '-c:a', 'aac', '-b:a', '128k', '-movflags', '+faststart', str(output_path)]
    try:
        completed = subprocess.run(command, capture_output=True, timeout=300, check=False)
    except FileNotFoundError:
        raise ServiceError('production_animatic_renderer_unavailable', 503) from None
    except subprocess.TimeoutExpired:
        raise ServiceError('production_animatic_render_timeout', 504) from None
    if completed.returncode != 0:
        error = ServiceError('production_animatic_render_failed', 503)
        message = completed.stderr.decode('utf-8', 'replace').strip()
        error.details = dict(stderr=message[-2000:])
        raise error
