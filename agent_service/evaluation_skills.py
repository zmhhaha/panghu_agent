"""Trusted evaluation content and immutable per-operation snapshots.

Only the host chooses a repository. A binding travels inside its authenticated
task, not model-authored input. Validation checks integrity and fixed framework
slots; it is not permission to admit an untrusted caller's content release.
Workers render from the binding and never consult a mutable latest release.
"""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

from .contracts import ServiceError, canonical_bytes, digest


CATALOG_SCHEMA = 'video.evaluation-skill-catalog.v1'
BINDING_SCHEMA = 'video.evaluation-skill-binding.v1'
MAX_BINDING_BYTES = 64 * 1024
DEFAULT_ROOT = Path(__file__).parent / 'resources/evaluation-skills-v1'
DEFAULT_CATALOG_SHA256 = '2a0ce8a6959dd1ce8d96e3956c29e351e875f4a1bc57a0751ec58132d2be4b85'
RECIPES_PATH = Path(__file__).parent / 'resources/evaluation-skill-recipes-v1.json'
RECIPES_SHA256 = 'fa76c92c52d84db409413facb45058418147bf8f7a1c865436ddaf8a6edad3ab'
SOURCE_REPOSITORY = 'https://github.com/zmhhaha/panghu_skills'
EDITORIAL_SKILL_ID = 'joint-plan-editorial-review'
SCRIPT_SKILL_ID = 'script-editorial-review'
STORYBOARD_SKILL_ID = 'storyboard-editorial-review'
NARRATION_SKILL_ID = 'narration-blind-review'
AESTHETICS_SKILL_ID = 'visual-aesthetics-review'
ART_DESIGN_SKILL_ID = 'art-design-review'
PERFORMANCE_SKILL_ID = 'character-performance-review'
STUDIO_SKILLS = frozenset({ART_DESIGN_SKILL_ID, PERFORMANCE_SKILL_ID})
EDITORIAL_SKILLS = frozenset({EDITORIAL_SKILL_ID, SCRIPT_SKILL_ID, STORYBOARD_SKILL_ID})
PICTURE_PROMPT_SURFACE = 'picture-profile-prompt'
VIDEO_PROMPT_SURFACE = 'video-profile-prompt'
EFFECT_PROMPT_SURFACE = 'effect-profile-prompt'
PRODUCTION_PROMPT_SURFACE = 'production-profile-prompt'
CAPABILITY_SYSTEM_SURFACE = 'capability-system-prompt'
EFFECT_INPUT_POLICY_SURFACE = 'effect-input-quality-policy'
SURFACES = {
    'picture-learning-review': {PICTURE_PROMPT_SURFACE},
    'video-learning-review': {VIDEO_PROMPT_SURFACE},
    'effect-review': {EFFECT_PROMPT_SURFACE, EFFECT_INPUT_POLICY_SURFACE},
    'production-review': {PRODUCTION_PROMPT_SURFACE},
    'capability-review': {CAPABILITY_SYSTEM_SURFACE},
}
NINE_SKILLS = frozenset(SURFACES) | {SCRIPT_SKILL_ID, STORYBOARD_SKILL_ID,
    NARRATION_SKILL_ID, AESTHETICS_SKILL_ID}
CURRENT_SKILLS = NINE_SKILLS | STUDIO_SKILLS
COMBINED_RELEASES = (NINE_SKILLS, CURRENT_SKILLS)
RELEASE_SKILLS = CURRENT_SKILLS | {EDITORIAL_SKILL_ID}
_FILES = {'SKILL.md', 'references/guidance.md'}
EXAMPLE_FILES = ('references/positive-cases.md', 'references/negative-cases.md', 'references/calibration.md')
VISUAL_FILES = _FILES | set(EXAMPLE_FILES)
NARRATION_FILES = {'SKILL.md', 'references/protocol.md', 'references/model-qualification.md',
    'references/calibration.md', 'references/result.schema.json'}
_SHA = re.compile(r'[0-9a-f]{64}\Z')
_VERSION = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:@+-]{0,127}\Z')


def require(ok, code='evaluation_skill_invalid', status=409):
    if not ok:
        raise ServiceError(code, status)


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _hash(value):
    return type(value) is str and _SHA.fullmatch(value) is not None


def _identity(value):
    require(type(value) is str and 0 < len(value) <= 512
        and all(ord(c) >= 32 and ord(c) != 127 and not 0xD800 <= ord(c) <= 0xDFFF for c in value),
        'evaluation_skill_identity_invalid')
    return value


def _unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, 'evaluation_skill_json_invalid')
        result[key] = value
    return result


def _json(raw):
    try:
        return json.loads(raw, object_pairs_hook=_unique,
            parse_constant=lambda value: require(False, 'evaluation_skill_json_invalid'))
    except (ValueError, UnicodeError, TypeError, RecursionError):
        raise ServiceError('evaluation_skill_json_invalid', 409) from None


def _read(root, relative, limit=128 * 1024):
    """Allow contained ConfigMap projections, reject escape and changed files."""
    try:
        root = Path(root).resolve(strict=True)
        target = (root / relative).resolve(strict=True)
        require(target.is_relative_to(root), 'evaluation_skill_path_invalid')
        before = target.stat()
        require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1
            and 0 < before.st_size <= limit, 'evaluation_skill_file_invalid')
        raw = target.read_bytes()
        after = target.stat()
        require((before.st_ino, before.st_size, before.st_mtime_ns) ==
            (after.st_ino, after.st_size, after.st_mtime_ns) and len(raw) == before.st_size,
            'evaluation_skill_file_changed')
        return raw
    except (OSError, RuntimeError):
        raise ServiceError('evaluation_skill_file_unavailable', 503) from None


def _recipes():
    raw = _read(RECIPES_PATH.parent, RECIPES_PATH.name)
    require(_sha(raw) == RECIPES_SHA256, 'evaluation_skill_framework_recipe_changed', 503)
    value = _json(raw)
    require(value.get('schema') == 'video.evaluation-skill-recipes.v1'
        and set(value.get('skills', {})) == set(SURFACES), 'evaluation_skill_framework_recipe_changed')
    return value['skills']


def _framework_recipe_sha256(skill_id):
    if skill_id in EDITORIAL_SKILLS:
        from .profiles.video_joint_plan_editorial import BUNDLE_MANIFEST_SHA256
        return BUNDLE_MANIFEST_SHA256
    return RECIPES_SHA256


def _entries(value, expected):
    require(type(value) is list and len(value) == len(expected), 'evaluation_skill_manifest_invalid')
    require(all(type(row) is dict and type(row.get('path')) is str for row in value)
        and {row['path'] for row in value} == expected,
        'evaluation_skill_manifest_invalid')
    for row in value:
        require(type(row) is dict and set(row) == {'path', 'sha256', 'bytes'}
            and _hash(row['sha256']) and type(row['bytes']) is int
            and 0 < row['bytes'] <= MAX_BINDING_BYTES, 'evaluation_skill_manifest_invalid')
    require(value == sorted(value, key=lambda row: row['path']), 'evaluation_skill_manifest_invalid')
    return value


class EvaluationSkillRepository:
    """A host-configured immutable release; never accepts an arbitrary task path."""
    def __init__(self, trusted_root, expected_catalog_sha256):
        require(_hash(expected_catalog_sha256), 'evaluation_skill_catalog_hash_required', 503)
        try:
            self.root = Path(trusted_root).resolve(strict=True)
        except (OSError, RuntimeError):
            raise ServiceError('evaluation_skill_repository_unavailable', 503) from None
        self.expected_catalog_sha256 = expected_catalog_sha256

    def freeze(self, skill_id):
        require(type(skill_id) is str and skill_id in RELEASE_SKILLS, 'evaluation_skill_unknown')
        try:
            return self._freeze(skill_id)
        except ServiceError as error:
            # A bad host-selected publication is unavailable infrastructure,
            # not a user input defect or permission to use the old evaluator.
            raise ServiceError(error.code, 503) from None

    def supports(self, skill_id):
        return skill_id in self._catalog()[1]

    def _catalog(self):
        raw = _read(self.root, 'catalog.json')
        require(_sha(raw) == self.expected_catalog_sha256, 'evaluation_skill_catalog_changed')
        catalog = _json(raw)
        require(type(catalog) is dict and set(catalog) == {'schema', 'source_repository',
            'source_commit', 'content_version', 'skills'} and catalog['schema'] == CATALOG_SCHEMA
            and catalog['source_repository'] == SOURCE_REPOSITORY
            and type(catalog['source_commit']) is str
            and re.fullmatch('[0-9a-f]{40}', catalog['source_commit']) is not None
            and type(catalog['content_version']) is str and _VERSION.fullmatch(catalog['content_version'])
            and type(catalog['skills']) is list,
            'evaluation_skill_catalog_invalid')
        rows = catalog['skills']
        require(all(type(row) is dict and type(row.get('id')) is str for row in rows),
            'evaluation_skill_catalog_invalid')
        ids = {row['id'] for row in rows}
        require(len(rows) == len(ids) and ids in (set(SURFACES), set(SURFACES) | {EDITORIAL_SKILL_ID}, *COMBINED_RELEASES),
            'evaluation_skill_catalog_invalid')
        return catalog, ids

    def _freeze(self, skill_id):
        catalog, ids = self._catalog()
        rows = catalog['skills']
        require(skill_id in ids, 'evaluation_skill_release_missing')
        row = next(row for row in rows if row['id'] == skill_id)
        require(set(row) == {'id', 'files', 'package_sha256', 'provenance_sha256'}
            and _hash(row['provenance_sha256']), 'evaluation_skill_manifest_invalid')
        expected = NARRATION_FILES if skill_id == NARRATION_SKILL_ID else (
            VISUAL_FILES if ids in COMBINED_RELEASES else _FILES)
        entries = _entries(row['files'], expected)
        require(row['package_sha256'] == digest(dict(skill_id=skill_id, files=entries)),
            'evaluation_skill_package_changed')
        files = {}
        for item in entries:
            content = _read(self.root, skill_id + '/' + item['path'], MAX_BINDING_BYTES)
            require(len(content) == item['bytes'] and _sha(content) == item['sha256'],
                'evaluation_skill_content_changed')
            try:
                files[item['path']] = content.decode('utf-8')
            except UnicodeError:
                raise ServiceError('evaluation_skill_encoding_invalid', 409) from None
        value = dict(schema=BINDING_SCHEMA, skill_id=skill_id,
            content_version=catalog['content_version'], source_repository=catalog['source_repository'],
            source_commit=catalog['source_commit'], catalog_sha256=self.expected_catalog_sha256,
            package_sha256=row['package_sha256'], provenance_sha256=row['provenance_sha256'],
            framework_recipe_sha256=_framework_recipe_sha256(skill_id),
            file_manifest=deepcopy(entries), files=files)
        if ids in COMBINED_RELEASES and (skill_id in SURFACES or skill_id in STUDIO_SKILLS):
            value['aesthetics'] = self._freeze(AESTHETICS_SKILL_ID)
        value['sha256'] = digest(value)
        return validate_binding(value, expected_skill_id=skill_id)


def configured_repository():
    root = os.environ.get('EVALUATION_SKILLS_ROOT')
    checksum = os.environ.get('EVALUATION_SKILLS_CATALOG_SHA256')
    if root is None and checksum is None:
        return EvaluationSkillRepository(DEFAULT_ROOT, DEFAULT_CATALOG_SHA256)
    require(bool(root) and bool(checksum), 'evaluation_skill_repository_configuration_invalid', 503)
    return EvaluationSkillRepository(root, checksum)


def freeze(skill_id):
    return configured_repository().freeze(skill_id)


def validate_binding(binding, expected_skill_id=None):
    require(type(binding) is dict and set(binding) - {'aesthetics'} == {'schema', 'skill_id', 'content_version',
        'source_repository', 'source_commit', 'catalog_sha256', 'package_sha256',
        'provenance_sha256', 'framework_recipe_sha256', 'file_manifest', 'files', 'sha256'},
        'evaluation_skill_binding_invalid')
    try:
        # Audio evidence stays local. Agent tasks have 32 KiB including the envelope fields.
        limit = MAX_BINDING_BYTES if binding['skill_id'] == NARRATION_SKILL_ID else 30 * 1024
        require(len(canonical_bytes(binding)) <= limit,
            'evaluation_skill_binding_too_large', 413)
        require(binding['sha256'] == digest({key: value for key, value in binding.items() if key != 'sha256'}),
            'evaluation_skill_binding_changed')
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise ServiceError('evaluation_skill_binding_invalid', 409) from None
    skill_id = binding['skill_id']
    require(binding['schema'] == BINDING_SCHEMA and type(skill_id) is str and skill_id in RELEASE_SKILLS
        and (expected_skill_id is None or skill_id == expected_skill_id)
        and binding['source_repository'] == SOURCE_REPOSITORY
        and type(binding['source_commit']) is str and re.fullmatch('[0-9a-f]{40}', binding['source_commit'])
        and type(binding['content_version']) is str and _VERSION.fullmatch(binding['content_version'])
        and all(_hash(binding[key]) for key in ('catalog_sha256', 'package_sha256', 'provenance_sha256'))
        and binding['framework_recipe_sha256'] == _framework_recipe_sha256(skill_id),
        'evaluation_skill_binding_invalid')
    combined = 'aesthetics' in binding
    require(combined if skill_id in STUDIO_SKILLS else (not combined or skill_id in SURFACES),
            'evaluation_skill_binding_invalid')
    if combined:
        companion = validate_binding(binding['aesthetics'], AESTHETICS_SKILL_ID)
        require(all(binding[k] == companion[k] for k in ('catalog_sha256', 'source_commit', 'content_version')),
            'evaluation_skill_release_mismatch')
    expected = (NARRATION_FILES if skill_id == NARRATION_SKILL_ID else
        VISUAL_FILES if combined or skill_id in {AESTHETICS_SKILL_ID, SCRIPT_SKILL_ID, STORYBOARD_SKILL_ID}
        else _FILES)
    entries = _entries(binding['file_manifest'], expected)
    require(binding['package_sha256'] == digest(dict(skill_id=skill_id, files=entries))
        and type(binding['files']) is dict and set(binding['files']) == expected,
        'evaluation_skill_package_changed')
    for row in entries:
        value = binding['files'][row['path']]
        require(type(value) is str, 'evaluation_skill_encoding_invalid')
        try:
            raw = value.encode('utf-8')
        except UnicodeError:
            raise ServiceError('evaluation_skill_encoding_invalid', 409) from None
        require(len(raw) == row['bytes'] and _sha(raw) == row['sha256'],
            'evaluation_skill_content_changed')
    require(all(text.strip() for text in binding['files'].values()), 'evaluation_skill_guidance_empty')
    if skill_id not in SURFACES:
        return deepcopy(binding)
    guidance = binding['files']['references/guidance.md'].encode('utf-8')
    recipe = _recipes()[skill_id]
    if _sha(guidance) == recipe['original_guidance_sha256']:
        for anchor in recipe['anchors']:
            piece = guidance[anchor['start_byte']:anchor['end_byte']]
            require(piece.decode('utf-8') == anchor['text'] and _sha(piece) == anchor['sha256'],
                'evaluation_skill_framework_recipe_changed')
    return deepcopy(binding)


def receipt(binding):
    """Freeze receipt only; a caller must not label this actual prompt delivery."""
    value = validate_binding(binding)
    result = {key: deepcopy(value[key]) for key in ('skill_id', 'content_version', 'source_repository',
        'source_commit', 'catalog_sha256', 'package_sha256', 'provenance_sha256',
        'framework_recipe_sha256', 'file_manifest', 'sha256')} | {'prompt_delivery_verified': False}
    if 'aesthetics' in value:
        result['aesthetics'] = receipt(value['aesthetics'])
    return result


def render_text(text, binding, *, surface):
    """Use frozen text inside fixed framework slots; return exact delivery data."""
    value = validate_binding(binding)
    skill_id = value['skill_id']
    require(type(text) is str and surface in SURFACES.get(skill_id, ()), 'evaluation_skill_surface_invalid')
    recipe = _recipes()[skill_id]
    guidance = value['files']['references/guidance.md'].encode('utf-8')
    original = _sha(guidance) == recipe['original_guidance_sha256']
    source = text.encode('utf-8')
    spans = []
    for anchor in recipe['anchors']:
        if anchor['surface'] != surface:
            continue
        old = anchor['text'].encode('utf-8')
        count = source.count(old)
        require(count <= 1, 'evaluation_skill_prompt_anchor_ambiguous')
        # The explicit legacy effect profile has a different mixed procedure.
        # Reuse only anchors actually present, never invent missing v5 prose.
        if count == 0 and surface == EFFECT_PROMPT_SURFACE:
            continue
        require(count == 1, 'evaluation_skill_prompt_anchor_missing')
        start = source.index(old)
        spans.append((start, start + len(old), anchor))
    spans.sort(key=lambda item: item[0])
    require(all(first[1] <= second[0] for first, second in zip(spans, spans[1:])),
        'evaluation_skill_prompt_anchor_overlap')
    if surface != EFFECT_PROMPT_SURFACE:
        require(bool(spans), 'evaluation_skill_prompt_anchor_missing')
    pieces = []; cursor = 0; consumed = 0
    for index, (start, end, anchor) in enumerate(spans):
        pieces.append(source[cursor:start])
        if original:
            selected = guidance[anchor['start_byte']:anchor['end_byte']]
        elif surface == recipe['primary_surface'] and index == 0:
            selected = guidance
        else:
            selected = b''
        pieces.append(selected); consumed += len(selected); cursor = end
    pieces.append(source[cursor:])
    output = b''.join(pieces).decode('utf-8')
    # In particular, package text cannot erase the task's immutable design-rule
    # authority. DESIGN_RULES themselves are never a replaceable surface.
    if surface == CAPABILITY_SYSTEM_SURFACE:
        authority = 'Apply the immutable supplied design_rules as the review rubric.'
        require(authority in text and output.count(authority) == text.count(authority),
            'evaluation_skill_framework_authority_changed')
    delivery = receipt(value)
    combined = 'aesthetics' in value and surface != EFFECT_INPUT_POLICY_SURFACE
    if combined:
        output += composite_guidance(value)
        delivery['aesthetics'].update(prompt_delivery_verified=True, surface=surface,
            consumed_file_paths=['references/guidance.md', *EXAMPLE_FILES], archived_file_paths=['SKILL.md'])
    delivery.update(prompt_delivery_verified=True, surface=surface,
        mode='original_slots' if original else 'guidance_replacement',
        original_text_sha256=_sha(source), rendered_text_sha256=_sha(output.encode('utf-8')),
        guidance_sha256=_sha(guidance), guidance_bytes_consumed=consumed,
        consumed_file_paths=(['references/guidance.md'] if consumed else []) + (list(EXAMPLE_FILES) if combined else []),
        archived_file_paths=['SKILL.md'],
        original_anchor_ids=[anchor['id'] for _, _, anchor in spans],
        evidence_scope='frozen_review_text_composition_not_model_understanding')
    return output, delivery


def apply_text(text, binding, *, surface):
    return render_text(text, binding, surface=surface)[0]


def render_studio_review(text, binding, *, expected_skill_id):
    """Append pinned criteria without changing the Pi host's procedure or result contract."""
    require(type(text) is str and text.strip() and expected_skill_id in STUDIO_SKILLS,
            'evaluation_skill_surface_invalid')
    value = validate_binding(binding, expected_skill_id=expected_skill_id)
    guidance = value['files']['references/guidance.md']
    output = text + '\n\n' + guidance + composite_guidance(value)
    delivery = receipt(value)
    for part in (delivery, delivery['aesthetics']):
        part.update(prompt_delivery_verified=True, surface='studio-profile-prompt',
                    consumed_file_paths=['references/guidance.md', *EXAMPLE_FILES],
                    archived_file_paths=['SKILL.md'])
    delivery.update(mode='studio_guidance', original_text_sha256=_sha(text.encode()),
        rendered_text_sha256=_sha(output.encode()), guidance_sha256=_sha(guidance.encode()),
        guidance_bytes_consumed=len(guidance.encode()),
        evidence_scope='frozen_review_text_composition_not_model_understanding')
    return output, delivery


AESTHETIC_DIMENSIONS = ('composition', 'color_light', 'depth', 'material_detail', 'style')
AESTHETIC_STATUSES = ('positive', 'advisory', 'visible_harm', 'insufficient_evidence')


def composite_guidance(binding):
    """Only the framework supplies the output contract. Examples are never evidence."""
    primary = binding['skill_id']
    location = {
        'effect-review': 'review.aesthetics',
        'picture-learning-review': 'review.aesthetics',
        'video-learning-review': 'review.aesthetics (analysis.aesthetics in analyze mode)',
        'production-review': 'the top-level aesthetics field',
        'capability-review': 'the top-level aesthetics field',
        ART_DESIGN_SKILL_ID: 'the top-level aesthetics field',
        PERFORMANCE_SKILL_ID: 'the top-level aesthetics field',
    }[primary]
    parts = ['Business calibration examples. These describe possible cases outside this task.']
    for package in (binding, binding['aesthetics']):
        if package is not binding:
            parts.extend(['Visual aesthetics', package['files']['references/guidance.md']])
        parts.extend(package['files'][path] for path in EXAMPLE_FILES)
    parts.append(
        'Additional mandatory review field for this release. Extend the original output contract only at '
        + location + '. Omit it on a supplemental observation_request. Use the same supplied images once. '
        'Return a JSON object keyed by exactly ' + ', '.join(AESTHETIC_DIMENSIONS) + '. Each value has exactly '
        '{"status":"advisory","frame_ids":["actual supplied frame ID"],"evidence":"specific visible fact",'
        '"suggestion":"targeted revision"}. Status must be one of ' + ', '.join(AESTHETIC_STATUSES) + '. '
        'Use up to 12 distinct frame IDs per dimension. For each image use frame_id, or id for blind variants, '
        'or file_name if no frame_id exists. For source analysis cite the supplied reference images. '
        'When evaluating an output or current candidate cite that output in every supported judgment. '
        'Evidence must be nonempty. Only insufficient_evidence allows no citations. Each text is at most '
        '600 characters. Provide a suggestion for advisory or visible_harm, otherwise an empty string is valid. '
        'Keep taste preferences advisory. An aesthetic finding is never a veto on its own. '
        'When a visible defect breaks a business criterion, report its observable consequence and remedy '
        'under that criterion using the original issue format too. Keep prior evidence and scoring rules.')
    return '\n\n' + '\n\n'.join(parts)


def validate_aesthetics(opinion, frames, *, candidate_id=None):
    """Validate a saved result against the exact images for this operation."""
    if 'aesthetics' not in opinion:
        return
    rows = opinion['aesthetics']
    require(type(rows) is dict and set(rows) == set(AESTHETIC_DIMENSIONS),
        'evaluation_aesthetics_dimensions_invalid')
    frame_ids, outputs = set(), set()
    for frame in frames:
        if isinstance(frame, str):
            frame_ids.add(frame)
            continue
        identity = frame.get('frame_id') or frame.get('id') or frame.get('file_name')
        frame_ids.add(identity)
        if frame.get('purpose') == 'output' or (candidate_id and frame.get('candidate_id') == candidate_id):
            outputs.add(identity)
    for item in rows.values():
        require(type(item) is dict and set(item) == {'status', 'frame_ids', 'evidence', 'suggestion'}
            and item['status'] in AESTHETIC_STATUSES, 'evaluation_aesthetics_row_invalid')
        cited = item['frame_ids']
        require(type(cited) is list and len(cited) <= 12
            and all(type(key) is str and key in frame_ids for key in cited)
            and len(set(cited)) == len(cited)
            and (item['status'] == 'insufficient_evidence' or
                 (bool(cited) and (not outputs or bool(outputs.intersection(cited))))),
            'evaluation_aesthetics_evidence_invalid')
        for key in ('evidence', 'suggestion'):
            text = item[key]
            optional = key == 'suggestion' and item['status'] in ('positive', 'insufficient_evidence')
            require(type(text) is str and len(text) <= 600 and (optional or text.strip())
                and all((ord(c) >= 32 or c in '\n\r\t') and not 0xD800 <= ord(c) <= 0xDFFF for c in text),
                'evaluation_aesthetics_text_invalid')


def check_review_contract(result, binding):
    """Only a combined review can emit an assessment, and it must emit one."""
    if result.get('observation_request') is not None:
        return
    opinion = result.get('analysis') or result.get('review') or result
    require(('aesthetics' in opinion) == ('aesthetics' in (binding or {})),
        'evaluation_aesthetics_binding_mismatch')


class EvaluationSkillSnapshots:
    """An immutable snapshot cache, not a publisher or a second knowledge store."""
    def __init__(self, root):
        self.root = Path(root).absolute()
        require(not any(p.is_symlink() or getattr(p, 'is_junction', lambda: False)()
            for p in (self.root, *self.root.parents)), 'evaluation_skill_snapshot_path_invalid')
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / 'evaluation-skill-snapshots.sqlite3'
        require(not self.path.is_symlink(), 'evaluation_skill_snapshot_path_invalid')
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS snapshots(owner TEXT NOT NULL,operation_id TEXT NOT NULL,'
                'skill_id TEXT NOT NULL,document BLOB NOT NULL,sha256 TEXT NOT NULL,PRIMARY KEY(owner,operation_id))')
            db.commit()

    def get(self, owner, operation):
        _identity(owner); _identity(operation)
        require(not self.path.is_symlink(), 'evaluation_skill_snapshot_path_invalid')
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)) as db:
            row = db.execute('SELECT document,sha256 FROM snapshots WHERE owner=? AND operation_id=?',
                (owner, operation)).fetchone()
        require(row is not None, 'evaluation_skill_snapshot_not_found', 404)
        raw = bytes(row[0])
        require(_sha(raw) == row[1], 'evaluation_skill_snapshot_changed')
        return validate_binding(_json(raw))

    def freeze(self, owner, operation, repository, skill_id):
        _identity(owner); _identity(operation)
        require(type(skill_id) is str and skill_id in CURRENT_SKILLS and not self.path.is_symlink(),
            'evaluation_skill_snapshot_invalid')
        with closing(sqlite3.connect(self.path, timeout=15)) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT document,sha256 FROM snapshots WHERE owner=? AND operation_id=?',
                (owner, operation)).fetchone()
            if row is not None:
                raw = bytes(row[0])
                require(_sha(raw) == row[1], 'evaluation_skill_snapshot_changed')
                return validate_binding(_json(raw), expected_skill_id=skill_id)
            value = validate_binding(repository.freeze(skill_id), expected_skill_id=skill_id)
            raw = canonical_bytes(value)
            db.execute('INSERT INTO snapshots VALUES(?,?,?,?,?)',
                (owner, operation, skill_id, raw, _sha(raw)))
            db.commit()
        return value
