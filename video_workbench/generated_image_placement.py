"""Bind each use of a static PNG to a shot on the frozen 24 fps film clock."""
from math import ceil

from agent_service.contracts import ServiceError, digest
from .hyperframes_film_limits import FPS, MAX_FRAMES, MAX_SECONDS
from .resource_plan import identifier, require


_IDS = {'placement_id', 'segment_id', 'scene_id', 'shot_id'}
_FIELDS = _IDS | {'start_frame', 'frame_count', 'fit'}
_INVALID = 'generated_image_placement_invalid'
_CLOCK = 'generated_image_clock_invalid'


def validate_placements(placement):
    """Return detached, unversioned uses. Timing belongs to the scene, not the PNG."""
    require(type(placement) is dict and set(placement) == {'placements'}, _INVALID)
    rows = placement['placements']
    require(type(rows) is list and rows, _INVALID)
    seen = set()
    for row in rows:
        require(type(row) is dict and (set(row) == _FIELDS or
                set(row) == _IDS | {'fit', 'timing'} and row['timing'] == 'whole-shot'), _INVALID)
        for key in _IDS:
            identifier(row[key])
        require(row['fit'] in ('cover', 'contain'), _INVALID)
        if 'timing' not in row:
            start, count = row['start_frame'], row['frame_count']
            require(type(start) is int and type(count) is int and 0 <= start < start + count <= MAX_FRAMES, _INVALID)
        require(row['placement_id'] not in seen, 'generated_image_placement_duplicate')
        seen.add(row['placement_id'])
    return [dict(row) for row in rows]


def _frame(seconds):
    require(type(seconds) in (int, float) and 0 <= seconds <= MAX_SECONDS, _CLOCK, 409)
    exact = seconds * FPS
    require(abs(exact - round(exact)) < 1e-9, _CLOCK, 409)
    return round(exact)


def _shot_windows(run, scene, beats):
    first, last = _frame(scene['start_seconds']), _frame(scene['end_seconds'])
    length = last - first
    require(length > 0 and type(beats) is list and beats, _CLOCK, 409)
    windows = {}
    for beat in beats:
        # Merged-shot event checks may straddle a cut. They never extend a shot.
        if beat.get('beat_id', '').startswith('required-'):
            continue
        shot, segment = identifier(beat['shot_id']), identifier(beat['segment_id'])
        low, high = beat['start_fraction'], beat['end_fraction']
        require(type(low) in (int, float) and type(high) in (int, float)
                and 0 <= low < high <= 1, _CLOCK, 409)
        # Use the same half-open sample boundaries as production_shot_sampling.
        start, end = ceil(low * length - 1e-9), ceil(high * length - 1e-9)
        if scene.get('clock_source') == 'silent':
            # Silent visual beats can have gaps. The handoff owns the full shot.
            clock = run['frozen']['joint_plan']['silent_handoff']['shot_clock'][shot]
            offset, count = clock['scene_start_frame'], clock['frame_count']
            require(type(offset) is int and type(count) is int and beat.get('cue_kind') == 'visual'
                    and 0 <= offset <= start < end <= offset + count <= length, _CLOCK, 409)
            start, end = offset, offset + count
            if windows.get(shot) == (segment, start, end):
                continue
        require(shot not in windows and start < end, _CLOCK, 409)
        windows[shot] = (segment, start, end)
    previous = 0
    for _, start, end in windows.values():
        require(start >= previous, _CLOCK, 409)
        previous = end
    return windows


def freeze_placements(run, placement, asset_version_id):
    """Freeze only placements supported by the adopted plan's preview evidence."""
    rows = validate_placements(placement)
    identifier(asset_version_id)
    try:
        film, staged = run['film'], run['staged_review']
        version = identifier(run['joint_plan_version_id'])
        film_hash = digest(film)
        require(film_hash == run['film_sha256'] and film.get('fps', FPS) == FPS
                and staged['candidate_version_id'] == film.get('joint_plan_version_id', version) == version,
                _CLOCK, 409)
        scenes = {scene['scene_id']: scene for scene in film['scenes']}
        require(len(scenes) == len(film['scenes']), _CLOCK, 409)
        clocks = {}
        for row in rows:
            scene_id = row['scene_id']
            if scene_id not in clocks:
                windows = _shot_windows(run, scenes[scene_id], staged['beats'][scene_id])
                checksum = digest(dict(fps=FPS, film_sha256=film_hash, scene_id=scene_id, shots=windows))
                clocks[scene_id] = windows, checksum
            windows, checksum = clocks[scene_id]
            segment, start, end = windows[row['shot_id']]
            if row.pop('timing', None) == 'whole-shot':
                row.update(start_frame=start, frame_count=end - start)
            require(row['segment_id'] == segment and start <= row['start_frame']
                    and row['start_frame'] + row['frame_count'] <= end,
                    'generated_image_outside_shot', 409)
            row.update(asset_version_id=asset_version_id, clock_sha256=checksum)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        raise ServiceError(_CLOCK, 409) from None
    return rows
