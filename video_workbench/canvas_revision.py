"""Custody and same-condition evidence for private Canvas child versions."""
import base64
from copy import deepcopy
from hashlib import sha256
from io import BytesIO

from PIL import Image
from agent_service.contracts import digest
from agent_service.canvas_revision import SCHEMA, require, validate_control, validate_change


def _evidence(package, evidence, job_id):
    doc, module = package['input_document'], package['result']['module']
    require(type(module.get('files')) is dict and type(module.get('files_sha256')) is dict
            and set(module['files']) == set(module['files_sha256'])
            and all(type(source) is str and sha256(source.encode('utf8')).hexdigest() == module['files_sha256'][name]
                    for name, source in module['files'].items()), 'canvas_revision_source_changed')
    if 'result_sha256' in package:
        require(package['result_sha256'] == digest(package['result']), 'canvas_revision_source_changed')
    path = 'modules/' + module['namespace'] + '/art/character.mjs'
    windows = doc.get('art_direction', {}).get('character_windows')
    require(type(evidence) is dict and evidence.get('schema') == 'canvas-character-views.v1'
            and evidence.get('job_id') == job_id and bool(job_id) and bool(evidence.get('attempt_id'))
            and evidence.get('input_sha256') == package['input_sha256'] == digest(doc)
            and evidence.get('source_sha256') == module['files_sha256'].get(path)
            and windows and evidence.get('windows') == windows, 'canvas_revision_evidence_mismatch')
    seen, study, conditions = set(), False, {}
    required_frames = set(n for samples in windows.values() for n in samples)
    views = evidence.get('views')
    require(type(views) is list and 2 <= len(views) <= 4, 'canvas_revision_evidence_mismatch')
    for view in views:
        require(type(view) is dict and view.get('view') in ('study', 'scene')
                and view.get('source_sha256') == evidence['source_sha256'], 'canvas_revision_evidence_mismatch')
        frames, pixels, hashes, painted = (view.get(k) for k in ('frames', 'images', 'image_sha256s', 'painted_frames'))
        require(all(type(v) is list for v in (frames, pixels, hashes, painted))
                and 1 <= len(frames) == len(pixels) == len(hashes) <= 6
                and all(type(n) is int for n in frames) and frames == sorted(set(frames))
                and set(painted) <= set(frames), 'canvas_revision_evidence_mismatch')
        sizes = []
        for pixels64, checksum in zip(pixels, hashes):
            require(type(pixels64) is str and len(pixels64) <= 174764, 'canvas_revision_evidence_mismatch')
            try:
                raw = base64.b64decode(pixels64, validate=True)
                require(sha256(raw).hexdigest() == checksum, 'canvas_revision_evidence_mismatch')
                with Image.open(BytesIO(raw)) as image:
                    require(image.format == 'JPEG' and 160 <= image.width <= 1280
                            and 90 <= image.height <= 720, 'canvas_revision_evidence_mismatch')
                    image.load()
                    sizes.append(image.size)
            except (ValueError, OSError):
                require(False, 'canvas_revision_evidence_mismatch')
        if view['view'] == 'scene':
            require(view.get('output_sha256') == evidence.get('output_sha256'), 'canvas_revision_evidence_mismatch')
            seen.update(painted)
            for number, size in zip(frames, sizes):
                if number in required_frames and number in painted:
                    key = ('scene', number)
                    require(key not in conditions or conditions[key] == size, 'canvas_revision_conditions_changed')
                    conditions[key] = size
        else:
            require(frames == [0] and painted == [0], 'canvas_revision_evidence_mismatch')
            study = True
            key = ('study', 0)
            require(key not in conditions or conditions[key] == sizes[0], 'canvas_revision_conditions_changed')
            conditions[key] = sizes[0]
    require(study and all(set(frames) <= seen for frames in windows.values()),
            'canvas_revision_missing_observations')
    return [dict(view=view, frame=frame, size=size) for (view, frame), size in sorted(conditions.items())]


def verify_rollback(package, evidence, *, job_id):
    """An old version is selectable only with its own still-valid actual observations."""
    conditions = _evidence(package, evidence, job_id)
    return dict(schema='canvas-character-observations-verified.v1', package_sha256=digest(package),
                observations_sha256=digest(evidence), job_id=job_id, conditions=conditions)


def freeze(parent_version_id, parent_package, *, parent_evidence, parent_job_id, actor,
           motivation, scope, expected_files_sha256, kind='redraw', source_ranges=None, source_snippets=None):
    verify_rollback(parent_package, parent_evidence, job_id=parent_job_id)
    base = parent_package['result']['module']
    if source_snippets is not None:
        require(source_ranges is None and type(source_snippets) is dict
                and set(source_snippets) == set(expected_files_sha256), 'canvas_revision_ranges_required')
        source_ranges = {}
        for path, snippets in source_snippets.items():
            require(path in base['files'] and type(snippets) is list and bool(snippets),
                    'canvas_revision_ranges_required')
            source = base['files'][path]
            spans = []
            for snippet in snippets:
                require(type(snippet) is str and bool(snippet) and source.count(snippet) == 1,
                        'canvas_revision_snippet_ambiguous')
                start = source.index(snippet)
                spans.append(dict(start=start, end=start + len(snippet)))
            source_ranges[path] = sorted(spans, key=lambda s:s['start'])
    if source_ranges is None:
        require(scope == ['whole'], 'canvas_revision_ranges_required')
        source_ranges = {path: [dict(start=0, end=len(base['files'][path]))]
                         for path in expected_files_sha256 if path in base['files']}
    control = dict(schema=SCHEMA, parent_version_id=parent_version_id,
                   parent_package_sha256=digest(parent_package), expected_files_sha256=expected_files_sha256,
                   actor=actor, motivation=motivation, scope=scope, kind=kind, source_ranges=source_ranges,
                   parent_observations_sha256=digest(parent_evidence))
    return validate_control(control, base)


def verify_observations(parent_package, child_package, parent_evidence, child_evidence, *,
                        parent_job_id, child_job_id):
    parent = verify_rollback(parent_package, parent_evidence, job_id=parent_job_id)
    child = verify_rollback(child_package, child_evidence, job_id=child_job_id)
    old, new = parent_package['input_document'], child_package['input_document']
    control = new['constraints'].get('canvas_revision')
    require(control and control['parent_package_sha256'] == digest(parent_package)
            and control['parent_observations_sha256'] == digest(parent_evidence)
            and parent_job_id != child_job_id, 'canvas_revision_evidence_mismatch')
    for key in ('target', 'film_context', 'art_direction', 'assets'):
        require(old[key] == new[key], 'canvas_revision_conditions_changed')
    require({k:v for k,v in old.get('scene', {}).items() if k != 'instruction'}
            == {k:v for k,v in new.get('scene', {}).items() if k != 'instruction'},
            'canvas_revision_conditions_changed')
    if 'base_module' in new:
        require(new['base_module'] == parent_package['result']['module'], 'canvas_revision_parent_changed')
    require({k:v for k,v in old['constraints'].items() if k != 'canvas_revision'}
            == {k:v for k,v in new['constraints'].items() if k != 'canvas_revision'}
            and parent['conditions'] == child['conditions'], 'canvas_revision_conditions_changed')
    diff = validate_change(control, parent_package['result']['module'], child_package['result']['module'])
    return dict(schema='canvas-character-revision-observations.v1', parent=parent, child=child, diff=deepcopy(diff))
