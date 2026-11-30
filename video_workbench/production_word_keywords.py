"""Freeze explicit speech anchors and compile deterministic keyword highlights."""

from copy import deepcopy
import hashlib
import json
import math

from agent_service.contracts import ServiceError, digest
from .hyperframes_film_project import module_identity
from .word_alignment import resolve_word_anchor


ENTRY_NAME = 'word-keyword-cue.mjs'


def freeze_keywords(store, db, project, run, ranges):
    if type(ranges) is not list or not 1 <= len(ranges) <= 12:
        raise ServiceError('production_word_keywords_invalid', 422)
    items = {item['scene_id']: item for item in run['items']}
    aligned = {}
    cues = []
    for selection in ranges:
        if type(selection) is not dict or set(selection) != {'scene_id', 'spoken_start', 'spoken_end'}:
            raise ServiceError('production_word_keywords_invalid', 422)
        scene_id = selection['scene_id']
        if type(scene_id) is not str or scene_id not in items:
            raise ServiceError('production_word_keywords_invalid', 422)
        if scene_id not in aligned:
            item = items[scene_id]
            _, audio = store._owned_audio_version(db, run['owner'], item['audio_version_id'])
            scene = store._scene(project, scene_id)
            timing = store._recording_word_alignment(db, project, scene, audio)
            if timing is None or timing['alignment']['audio_sha256'] != item['audio_sha256']:
                raise ServiceError('production_word_alignment_required', 409)
            aligned[scene_id] = timing
        timing = aligned[scene_id]
        result = resolve_word_anchor(timing['alignment'], timing['beats'],
                                     selection['spoken_start'], selection['spoken_end'])
        if len(result['text']) > 40:
            raise ServiceError('production_word_keyword_too_long', 422)
        cues.append(dict(scene_id=scene_id, audio_sha256=timing['alignment']['audio_sha256'],
                         alignment_sha256=digest(timing['alignment']), **result))
    cues.sort(key=lambda cue: (cue['scene_id'], cue['start']))
    if any(left['scene_id'] == right['scene_id'] and left['end'] > right['start']
           for left, right in zip(cues, cues[1:])):
        raise ServiceError('production_word_keywords_overlap', 422)
    return cues


def keyword_entry(entry):
    return entry.rsplit('/', 1)[0] + '/' + ENTRY_NAME


def _wrapper(original, cues):
    name = '/project/' + original
    return f'''import * as scene from {json.dumps(name)};
const cues = {json.dumps(cues, ensure_ascii=True, separators=(',', ':'))};
let label;

export async function mount(root, context) {{
  await scene.mount(root, context);
  label = document.createElement('div');
  label.setAttribute('data-word-keyword', '');
  Object.assign(label.style, {{
    position: 'absolute', left: '50%', bottom: '8%', zIndex: '10',
    transform: 'translate(-50%, 0)', maxWidth: '80%',
    textAlign: 'center', boxSizing: 'border-box',
    background: '#102239', color: '#f8f9fa', padding: '0.27em 0.55em',
    borderRadius: '0.3em', border: '3px solid #69e2c1', fontWeight: '700',
    fontFamily: 'sans-serif', fontSize: 'clamp(22px, 4vw, 52px)', pointerEvents: 'none',
  }});
  label.hidden = true;
  root.appendChild(label);
}}

export async function renderAt(context) {{
  await scene.renderAt(context);
  const frame = context.local_frame;
  const cue = cues.find(item => item.start <= frame && frame < item.end);
  label.hidden = !cue;
  if (cue) {{
    label.textContent = cue.text;
    const progress = Math.min(1, (frame - cue.start) / 4);
    label.style.transform = 'translate(-50%, ' + (0.25 * (1 - progress)) + 'em)';
  }}
}}

export async function dispose() {{
  label?.remove();
  await scene.dispose();
}}
'''


def compile_keyword_modules(modules, boundaries, film, keywords):
    """Wrap the scene lifecycle without changing the authored files or film clock."""
    by_scene = {}
    for cue in keywords:
        by_scene.setdefault(cue['scene_id'], []).append(cue)
    shots = {row['scene_id']: row for row in film['scenes']}
    if not set(by_scene) <= set(shots):
        raise ServiceError('production_word_keywords_changed', 409)
    output, replacements = [], {}
    for module in modules:
        scene_id = module['scene_id']
        if module['role'] != 'scene' or scene_id not in by_scene:
            output.append(module)
            continue
        shot = shots[scene_id]
        leading = shot['leading_silence_seconds']
        cues = []
        for cue in by_scene[scene_id]:
            if cue['audio_sha256'] != shot['audio_sha256'] or not 0 <= cue['start'] < cue['end'] <= shot['audio_seconds']:
                raise ServiceError('production_word_keywords_changed', 409)
            start, end = (math.ceil((leading + cue[key]) * 24 - 1e-8) for key in ('start', 'end'))
            if start >= end:
                raise ServiceError('production_word_keyword_shorter_than_frame', 422)
            cues.append(dict(start=start, end=end, text=cue['text']))
        wrapper = keyword_entry(module['entry'])
        if wrapper in module['files']:
            raise ServiceError('production_word_keyword_entry_conflict', 409)
        changed = deepcopy(module)
        changed['entry'] = wrapper
        source = _wrapper(module['entry'], cues)
        changed['files'][wrapper] = source
        changed['files_sha256'][wrapper] = hashlib.sha256(source.encode()).hexdigest()
        replacements[module_identity(module)] = module_identity(changed)
        output.append(changed)
    joins = deepcopy(boundaries)
    for boundary in joins:
        for key in ('from_module_sha256', 'to_module_sha256'):
            boundary[key] = replacements.get(boundary[key], boundary[key])
    return output, joins
