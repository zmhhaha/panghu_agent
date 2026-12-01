"""Check two retained frame schemas and local image bytes without service calls.

This is a frame-binding check only. Source, native transport and e07 checks
remain the responsibility of the original independent saved-review audit.
"""
import argparse
import json
from pathlib import Path

from formal_frame_binding_r2 import NAME, validate_formal_frames


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--review-input', type=Path, required=True)
    parser.add_argument('--sampler-manifest', type=Path, required=True)
    parser.add_argument('--images', type=Path, required=True)
    args = parser.parse_args()
    document = json.loads(args.review_input.read_bytes())
    manifest = json.loads(args.sampler_manifest.read_bytes())
    frames = document['observation']['frames']
    images = args.images.resolve(strict=True)
    files = {}
    for frame in frames:
        name = frame['file_name']
        if type(name) is not str or not NAME.fullmatch(name):
            raise ValueError('bounded_retained_frame_name_required')
        path = images / name
        if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= 8 * 1024 * 1024:
            raise ValueError('bounded_retained_image_file_required')
        files[name] = path.read_bytes()
    result = validate_formal_frames(frames, manifest['frames'], files)
    print(json.dumps(dict(frame_count=result['frame_count'], original_metadata_preserved=True,
        scope='retained_frame_binding_only', service_requests=0, source_e07_native_audit_replaced=False)))


if __name__ == '__main__':
    main()
