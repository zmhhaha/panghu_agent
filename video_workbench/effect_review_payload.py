"""Bound ordinary effect review's read_inputs tool event before freezing delivery."""
from hashlib import sha256
from io import BytesIO

from agent_service.contracts import ServiceError, canonical_bytes
from agent_service.profiles.video_animation_method import INPUT_MAX_BYTES, MAX_FRAMES
from .animation_observation import MAX_FRAME_TOTAL_BYTES, MAX_IMAGE_BYTES


MAX_EVENT_BYTES = 15 * 1024 * 1024 // 4


def _encoded_size(document):
    # read_inputs inserts canonical UTF-8 JSON as *text* in a JSON event.
    # Account for the second layer of quoting, labels and file metadata.
    raw = canonical_bytes(document)
    if len(raw) > INPUT_MAX_BYTES:
        raise ServiceError('animation_method_review_payload_too_large', 413)
    return len(canonical_bytes(raw.decode('utf-8'))) + 16 * 1024 + 512 * len(document['observation']['frames'])


def _fits(overhead, files):
    sizes = [len(raw) for raw in files.values()]
    return (all(0 < size <= MAX_IMAGE_BYTES for size in sizes)
            and sum(sizes) <= MAX_FRAME_TOTAL_BYTES
            and overhead + sum(4 * ((size + 2) // 3) for size in sizes) <= MAX_EVENT_BYTES)


def _jpeg(raw, quality, max_width):
    from PIL import Image
    try:
        with Image.open(BytesIO(raw), formats=['JPEG']) as image:
            if image.width * image.height > 3840 * 2160:
                raise ServiceError('animation_method_review_jpeg_invalid', 409)
            if max_width and image.width > max_width:
                image.thumbnail((max_width, image.height), Image.Resampling.LANCZOS)
            output = BytesIO()
            image.convert('RGB').save(output, 'JPEG', quality=quality, optimize=True)
            return output.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError):
        raise ServiceError('animation_method_review_jpeg_invalid', 409) from None


def fit_review_payload(document, files):
    """Keep the frame clock, identities and historical evidence unchanged.

    Operates on the ordinary method review's new JPEG inputs only. All hashes
    are fixed-width hex, so replacing the digests leaves JSON size unchanged.
    """
    frames = document['observation']['frames']
    if not frames or not all(row['file_name'].lower().endswith(('.jpg', '.jpeg')) for row in frames):
        return document, files
    if (len(frames) > MAX_FRAMES or len(frames) != len(files)
            or set(files) != {row['file_name'] for row in frames}
            or any(sha256(files[row['file_name']]).hexdigest() != row['sha256'] for row in frames)):
        raise ServiceError('animation_method_frame_changed', 409)
    overhead = _encoded_size(document)
    if _fits(overhead, files):
        return document, files
    if overhead < MAX_EVENT_BYTES:
        # Every pass starts from the originals, never from a prior lossy pass.
        for quality, width in ((82, None), (72, None), (60, None), (72, 960), (64, 720), (60, 480)):
            out, seen = {}, {}
            for name, raw in files.items():
                if raw not in seen:
                    seen[raw] = min(raw, _jpeg(raw, quality, width), key=len)
                out[name] = seen[raw]
            if _fits(overhead, out):
                updated = [dict(row, sha256=sha256(out[row['file_name']]).hexdigest()) for row in frames]
                return dict(document, observation=dict(document['observation'], frames=updated)), out
    raise ServiceError('animation_method_review_payload_too_large', 413)
