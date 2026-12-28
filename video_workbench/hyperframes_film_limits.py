"""Trusted whole-film limits; per-scene clocks remain independently bounded."""

from agent_service.contracts import ServiceError


FPS = 24
LEGACY_MAX_FRAMES = 60 * FPS
SILENT_MAX_SECONDS = 300
MAX_SECONDS = 600
MAX_FRAMES = MAX_SECONDS * FPS
MAX_TIMEOUT_SECONDS = 10800
MAX_FRAME_BYTES = 12 * 1024 * 1024
MAX_STREAM_FRAME_BYTES = 16 * 1024 * 1024 * 1024
STREAM_MODE = 'streaming-png-v2'
FRAME_FILES_MODE = 'frame-files-png-v1'
PERSISTENT_LIFECYCLE = 'persistent-active-modules-v1'
EXPLICIT_SHORT_STREAM_MAX_TIMEOUT_SECONDS = 3600


def film_frame_limit(project):
    # Only a verified project with real narration can exceed the silent budget.
    return MAX_FRAMES if project['narration_tracks'] else SILENT_MAX_SECONDS * FPS


def film_frame_range(frame_count, frame_window=None):
    if type(frame_count) is not int or not 0 < frame_count <= MAX_FRAMES:
        raise ServiceError('hyperframes_film_frame_window_invalid', 422)
    if frame_window is None:
        return range(frame_count)
    if type(frame_window) is dict and set(frame_window) == {'start_frame', 'end_frame'}:
        start, end = frame_window['start_frame'], frame_window['end_frame']
        if type(start) is int and type(end) is int and 0 <= start < end <= frame_count:
            return range(start, end)
    raise ServiceError('hyperframes_film_frame_window_invalid', 422)


def film_capture_order(frames):
    return [*frames, frames[-1], frames[0], frames[len(frames) // 2]]


def frozen_capture_mode(config, frame_count):
    """Read one validated bundle's mode; this is not execution admission.

    Historical bundles have no capture_mode field and retain their exact
    compiled lifecycle. New short streaming bundles must declare their mode;
    a length change, a stray lifecycle or an unknown mode cannot select it.
    """
    if type(config) is not dict or type(frame_count) is not int or frame_count <= 0:
        return None
    if 'capture_mode' in config:
        mode = config['capture_mode']
        if mode == STREAM_MODE and config.get('capture_lifecycle') == PERSISTENT_LIFECYCLE:
            return mode
        if mode == FRAME_FILES_MODE and frame_count <= LEGACY_MAX_FRAMES and 'capture_lifecycle' not in config:
            return mode
        return None
    if frame_count > LEGACY_MAX_FRAMES:
        return STREAM_MODE if config.get('capture_lifecycle') == PERSISTENT_LIFECYCLE else None
    return FRAME_FILES_MODE if 'capture_lifecycle' not in config else None


def capture_timeout_cap(config, frame_count):
    """Bound an execution grant from its verified frozen mode and real clock."""
    mode = frozen_capture_mode(config, frame_count)
    if mode is None or frame_count > MAX_FRAMES:
        return None
    if frame_count > LEGACY_MAX_FRAMES:
        return MAX_TIMEOUT_SECONDS
    if config.get('capture_mode') == STREAM_MODE and mode == STREAM_MODE:
        return EXPLICIT_SHORT_STREAM_MAX_TIMEOUT_SECONDS
    return 1200


def render_timeout(frame_count):
    """Old frozen short runs retain their original execution budget."""
    return 600 if frame_count <= LEGACY_MAX_FRAMES else MAX_TIMEOUT_SECONDS


def validate_ordinary_capture_policy(value):
    """Validate operator-owned defaults, separately from recorded recovery."""
    expected = dict(schema='video.film-capture-policy.v1', capture_mode=STREAM_MODE,
        capture_lifecycle=PERSISTENT_LIFECYCLE,
        short_timeout_seconds=EXPLICIT_SHORT_STREAM_MAX_TIMEOUT_SECONDS,
        long_timeout_seconds=MAX_TIMEOUT_SECONDS)
    if (type(value) is not dict or value != expected
            or type(value.get('short_timeout_seconds')) is not int
            or type(value.get('long_timeout_seconds')) is not int):
        raise ServiceError('film_capture_policy_invalid', 503)
    return dict(expected)


def ordinary_render_timeout(frame_count, capture_policy=None):
    """Only a run freezing the new policy receives its explicit stream budget."""
    if capture_policy is None:
        return render_timeout(frame_count)
    policy = validate_ordinary_capture_policy(capture_policy)
    if type(frame_count) is not int or not 0 < frame_count <= MAX_FRAMES:
        raise ServiceError('film_capture_policy_invalid', 503)
    return policy['short_timeout_seconds' if frame_count <= LEGACY_MAX_FRAMES else 'long_timeout_seconds']
