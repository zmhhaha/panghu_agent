"""Fixed, read-only platform preflight; never execute a source record or publish.

The native checker invokes this module with only a frozen input SHA. Workspace
paths are fixed and bounded. The same validators run again after writers stop.
"""
from collections.abc import Mapping
import hashlib
import json
from pathlib import Path
import re
import sys

from . import animation_wikiskill_contract as C
from .animation_wikiskill_compact import expand_compact_result
from .animation_wikiskill_incremental import (
    CONTEXT_KIND, expand_incremental_patch, preflight_incremental_patch, reconstruct_incremental_context,
)
from .contracts import ServiceError, canonical_bytes, digest
from .profiles.video import _read, decode_video_json


class CompilationInputFiles(Mapping):
    """Retain only the manifest; each requested original is read independently."""
    def __init__(self, root, document, manifest):
        self.root, self.manifest = Path(root), manifest
        self.names = {C.INPUT_NAME: C.compilation_manifest_limit('4')}
        self.names.update({row['file_name']: C.RECORD_MAX_BYTES for row in document['records']})

    def __iter__(self):
        return iter(self.names)

    def __len__(self):
        return len(self.names)

    def __getitem__(self, name):
        if name not in self.names:
            raise KeyError(name)
        return self.manifest if name == C.INPUT_NAME else _read(self.root, name, self.names[name])


def load_compilation_input(workspace, task, *, input_root=None):
    C.require(type(task) is dict and set(task) == {'input_sha256'}, 'animation_wikiskill_invalid')
    C.checksum(task['input_sha256'])
    root = Path(workspace) / 'inputs' if input_root is None else Path(input_root)
    raw = _read(root, C.INPUT_NAME, C.compilation_manifest_limit('4'))
    document = C.validate_input(decode_video_json(raw), compilation_revision='4')
    C.require(raw == canonical_bytes(document) and hashlib.sha256(raw).hexdigest() == task['input_sha256'],
              'animation_wikiskill_input_binding_mismatch', 409)
    files = CompilationInputFiles(root, document, raw)
    found = set()
    for path in root.rglob('*'):
        C.require(not path.is_symlink() and not getattr(path, 'is_junction', lambda: False)(),
                  'animation_wikiskill_unexpected_input')
        if path.is_file():
            found.add(path.relative_to(root).as_posix())
    C.require(found == set(files), 'animation_wikiskill_unexpected_input')
    C.validate_input_files(document, files, compilation_revision='4')
    return document, files


def validate_compilation_output(output, document, files):
    incremental = any(row['kind'] == CONTEXT_KIND for row in document['records'])
    if incremental:
        context = reconstruct_incremental_context(
            decode_video_json(files[row['file_name']]) for row in document['records'] if row['kind'] == CONTEXT_KIND)
        output = expand_incremental_patch(output, document)
        # Return the authored patch. Only the final host can prove the complete
        # current archive and publish its merged, complete release.
        preflight_incremental_patch(output, **context)
        return output
    expanded = expand_compact_result(output, document, compilation_revision='4')
    return C.validate_result(C.normalize_agent_result(expanded), digest(document), document, compilation_revision='4')


def check(workspace, input_sha256):
    C.checksum(input_sha256)
    raw = None
    truncated = False
    try:
        document, files = load_compilation_input(workspace, dict(input_sha256=input_sha256))
        target = Path(workspace) / 'output.json'
        if not target.exists():
            raise ServiceError('output_json_missing', 422)
        raw = _read(Path(workspace), 'output.json', C.OUTPUT_MAX_BYTES)
        output = decode_video_json(raw)
        validate_compilation_output(output, document, files)
        errors = []
    except ServiceError as error:
        errors = [dict(path='$', code=error.code)]
        if error.code == C.REQUIRED_VIDEO_EVIDENCE_ERROR:
            errors[0].update(path='$.index', required_record_ids=error.missing_video_evidence,
                guidance='Cite every admitted video work and technique in the source ranges of a published Skill.')
            truncated = error.evidence_list_truncated
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
        errors = [dict(path='$', code='compilation_output_or_context_invalid')]
    return dict(valid=not errors, errors=errors, errors_truncated=truncated, input_sha256=input_sha256,
        checked_output_sha256=hashlib.sha256(raw).hexdigest() if raw is not None else None,
        read_only=True, scope='Structural feedback only; complete archive custody and stopped host validation remain required. No visual, factual, audio or publication approval.')


def main():
    if len(sys.argv) != 2 or not re.fullmatch('[0-9a-f]{64}', sys.argv[1]):
        raise SystemExit(2)
    print(json.dumps(check(Path.cwd(), sys.argv[1]), ensure_ascii=False, separators=(',', ':')))


if __name__ == '__main__':
    main()
