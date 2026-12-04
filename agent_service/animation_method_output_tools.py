"""Pinned handoff checker for the animation effects author."""
import hashlib
from pathlib import Path

from .contracts import digest
from .input_tools import read_inputs_environment_revision
from .pi_cage import _read


CHECKED_AUTHOR_ENVIRONMENT_NAME = 'tools-pi-animation-method-checked-output-v4'
CHECKED_AUTHOR_ENVIRONMENTS = frozenset({
    'tools-pi-animation-method-checked-output',
    'tools-pi-animation-method-checked-output-v2',
    'tools-pi-animation-method-checked-output-v3', CHECKED_AUTHOR_ENVIRONMENT_NAME,
})
CHECKED_AUTHOR_PROFILE = 'video.animation-method-author.v2'
AUTHOR_OUTPUT_SCHEMA = 'video-animation-method-author-output.v2'
_EXTENSION = 'animation_method_output_write_extension.mjs'
AUTHOR_OUTPUT_CHECK_HASHES = {
    _EXTENSION: '99f2e024bc5de9fa8160addc9a35df9adf72a88634b74a3a1123b9fa78a493a1',
}


def checked_author_environment_revision(environment):
    if environment['name'] not in CHECKED_AUTHOR_ENVIRONMENTS:
        raise ValueError('animation_method_checked_output_environment_unknown')
    return 'checked-output-' + digest(dict(base=read_inputs_environment_revision(environment),
        checker=AUTHOR_OUTPUT_CHECK_HASHES))


def verified_author_output_check_extension():
    root = Path(__file__).parent
    for name, sha256 in AUTHOR_OUTPUT_CHECK_HASHES.items():
        if hashlib.sha256(_read(root / name, 128 * 1024)).hexdigest() != sha256:
            raise ValueError('animation_method_output_checker_integrity')
    return root / _EXTENSION
