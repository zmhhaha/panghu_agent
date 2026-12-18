"""Low-cost animatic rendering from key poses and the original recording."""
import io
import subprocess
import wave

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


def audio_with_holds(data, *, frame_window, offset_seconds, holds):
    try:
        source = wave.open(io.BytesIO(data), 'rb')
    except (wave.Error, EOFError):
        raise ServiceError('production_animatic_audio_invalid', 422) from None
    with source:
        channels = source.getnchannels()
        width = source.getsampwidth()
        rate = source.getframerate()
        frames = source.readframes(source.getnframes())
    frame_bytes = width * channels
    if frame_bytes <= 0 or rate <= 0 or len(frames) % frame_bytes:
        raise ServiceError('production_animatic_audio_invalid', 422)
    frame_count = len(frames) // frame_bytes
    silence_byte = b'\x80' if width == 1 else b'\x00'
    silence_frame = silence_byte * width * channels
    clip_duration = (frame_window['end_frame'] - frame_window['start_frame']) / 24
    target_samples = round(clip_duration * rate)
    output = bytearray()

    def append_audio(start_seconds, duration):
        start = round(start_seconds * rate)
        end = round((start_seconds + duration) * rate)
        if start < 0 or start >= frame_count or (end - frame_count) * 24 >= rate or end < start:
            raise ServiceError('production_animatic_audio_window_invalid', 409)
        output.extend(frames[start * frame_bytes:end * frame_bytes])
        # Only the final partial frame can extend past the source WAV.
        if end > frame_count:
            output.extend(silence_frame * (end - frame_count))

    film_cursor = frame_window['start_frame']
    audio_cursor = offset_seconds
    for hold in sorted(holds, key=lambda row: row['start_frame']):
        duration = (hold['start_frame'] - film_cursor) / 24
        if duration > 0:
            append_audio(audio_cursor, duration)
            audio_cursor += duration
        silence_samples = round((hold['end_frame'] - hold['start_frame']) / 24 * rate)
        output.extend(silence_frame * silence_samples)
        film_cursor = hold['end_frame']
    duration = (frame_window['end_frame'] - film_cursor) / 24
    if duration > 0:
        append_audio(audio_cursor, duration)
    if len(output) < target_samples * frame_bytes:
        output.extend(silence_frame * (target_samples - len(output) // frame_bytes))
    elif len(output) > target_samples * frame_bytes:
        del output[target_samples * frame_bytes:]
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as target:
        target.setnchannels(channels)
        target.setsampwidth(width)
        target.setframerate(rate)
        target.writeframes(bytes(output))
    return buffer.getvalue()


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
