"""Immutable project direction and per-scene, content-addressed Canvas components."""
from copy import deepcopy
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from agent_service.contracts import ServiceError, digest
from .production_layers import require


ACTOR_STAGING_REVIEW = (
    '仅对有表演的镜头，核对用户明示要求、剧情事实、词点时序、动作因果和前镜已建立的持物状态。'
    '未指定时允许自主决定用哪只手、如何站位和朝向、怎样摆放可移动道具，不因偏离建议或后续草案判错。'
    '区分人物自身左右、画面左右和镜头远近侧。按可见证据检查肩肘腕连接、躯干遮挡、握点和交接，'
    '指出穿胸、断臂或无故换手的具体帧。缺少交接画面时记为证据不足。'
)


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', str_strip_whitespace=True, allow_inf_nan=False)


class Cut(Strict):
    at: float = Field(ge=0, lt=1)
    camera: str = Field(min_length=1, max_length=400)


class Asset(Strict):
    id: str = Field(pattern=r'^[a-z][a-z0-9_-]{0,47}$')
    kind: Literal['scene', 'prop']
    brief: str = Field(min_length=1, max_length=800)


class Guide(Strict):
    style: str = Field(min_length=1, max_length=1600)
    continuity: str = Field(min_length=1, max_length=1600)
    assets: list[Asset] = Field(max_length=32)


class Scene(Strict):
    action: str = Field(min_length=1, max_length=700)
    blocking: str = Field(min_length=1, max_length=700)
    shots: list[Cut] = Field(min_length=1, max_length=12)
    actor: bool
    uses: list[str] = Field(max_length=8)
    handoff: str = Field(min_length=1, max_length=400)


def require_character_work(project):
    """Reject fresh character work for explicit or adopted no-performance scope."""
    direction = (project.get('joint_plan') or {}).get('direction')
    require(project.get('workflow_brief_visual_cast') != 'none'
            and (direction is None or bool(direction.get('lead'))),
            'character_not_in_visual_plan', 409)


def inputs(project):
    plan = project.get('joint_plan') or {}
    recordings = {r['scene_id']: r for r in (plan.get('recording_adoption') or {}).get('recordings', [])}
    windows = (plan.get('scene_adaptation') or {}).get('storyboard_shots', [])
    scenes = []
    for s in project['scenes']:
        recording = recordings.get(s['id'], {})
        lead = recording.get('leading_seconds', 0)
        tail = recording.get('trailing_seconds', 0)
        beats = []
        for shot in windows if recording else []:
            if shot['segment_id'] != recording['segment_id']:
                continue
            cue = shot['cue']
            beats.append(dict(shot=shot['shot_id'], excerpt=cue.get('excerpt',''),
                              onset=lead+cue['at_seconds'], start=lead+shot['start_seconds'],
                              end=lead+shot['end_seconds']))
        seconds = recording.get('audio_seconds')
        scenes.append(dict(id=s['id'], title=s['title'], narration=s.get('narration', ''),
            visual=s.get('visual_description', ''), duration=lead+seconds+tail if recording else s.get('duration_seconds'),
            confirmed_cues=beats, leading_seconds=lead, trailing_seconds=tail,
            recording=digest(recording), plan_sha256=digest(s.get('joint_plan') or {})))
    result = dict(version=plan.get('version_id'), style=project.get('style'), scenes=scenes,
                direction_sha256=digest(plan.get('direction')),
                library_binding=plan.get('library_binding'))
    if 'workflow_brief_visual_cast' in project:
        result['visual_cast'] = project['workflow_brief_visual_cast']
    return result


def validate(plan, source, cast):
    try:
        guide = Guide.model_validate(plan['guide']).model_dump()
        rows = [Scene.model_validate(row).model_dump() for row in plan['scenes']]
    except (ValidationError, KeyError, TypeError) as exc:
        raise ServiceError('direction_plan_invalid', 422) from exc
    ids = {r['id'] for r in guide['assets']}
    require(len(rows) == len(source['scenes']) > 0 and len(ids) == len(guide['assets'])
            and any(r['actor'] for r in rows) == bool(cast), 'direction_plan_invalid')
    require(source.get('visual_cast') != 'none' or not cast, 'direction_visual_cast_forbidden', 409)
    for row in rows:
        times = [s['at'] for s in row['shots']]
        require(times[0] == 0 and times == sorted(set(times))
                and len(set(row['uses'])) == len(row['uses']) and set(row['uses']) <= ids,
                'direction_plan_invalid')
    return dict(guide=guide, scenes=rows)


def direction_for(run, index):
    frozen = run['direction']
    require(digest(frozen) == run['direction_sha256'], 'direction_changed', 409)
    guide, rows = frozen['guide'], frozen['scenes']
    row = rows[index]
    history = []
    if index:
        history.append('Previous exit: ' + rows[index-1]['handoff'])
    history.append('This exit: ' + row['handoff'])
    components = {}
    for key in row['uses']:
        for previous in range(index-1, -1, -1):
            if key not in rows[previous]['uses']:
                continue
            item = run['items'][previous]
            record = (item.get('art_components') or {}).get(key)
            require(record and item.get('module_version_id') == record['version_id'],
                    'direction_component_missing', 409)
            components[key] = deepcopy(record)
            history.append(key + ' last seen: ' + rows[previous]['handoff'])
            break
    return dict(style=guide['style'], continuity='\n'.join([guide['continuity'], *history]),
        scene_plan={k: deepcopy(row[k]) for k in ('action','blocking','shots')},
        assets=[deepcopy(a) for a in guide['assets'] if a['id'] in row['uses']], components=components)


def review_context(run,index,relation):
    """Review what the frames show against the locked design. Camera changes remain suggestions."""
    plan = run['direction']
    require(digest(plan)==run['direction_sha256'], 'direction_changed',409)
    scene, guide = plan['scenes'][index], plan['guide']
    assets = '、'.join(a['brief'][:70] for a in guide['assets'] if a['id'] in scene['uses'])
    last = plan['scenes'][index-1]['handoff'] if index else ''
    text = '\n'.join([relation[:950],
        '按实际可见证据检查造型、色彩、动作动机、关节与道具接触。场内机位允许调整，构图改变本身不计为缺陷。',
        (ACTOR_STAGING_REVIEW + '同景别比较双侧肩肘腕长度、袖宽和手掌大小。区分躯干遮挡与肢体缩短。检查切镜前后视线、握点和动作方向。'
         if scene['actor'] else ''),
        '美术要求 ' + guide['style'][:240], '连续性 ' + guide['continuity'][:180],
        '动作 ' + scene['action'][:220], '走位 ' + scene['blocking'][:180],
        '上段预期结束状态 ' + last[:120], '本段预期结束状态 ' + scene['handoff'][:120],
        '场景道具 ' + assets[:260]])
    if run.get('visual_cast') == 'none':
        text += '\nNo-cast requirement: flag added hosts, narrator avatars or performing characters. Audio narration does not authorize visible performers.'
    return dict(visual_relation=text,directed_cuts=[s['at'] for s in scene['shots'][1:]])


def resolve(creation, db, owner, pid, request):
    """Hydrate server-owned module references only. Never accept source via the request."""
    direction = deepcopy(request['art_direction'])
    require(isinstance(direction, dict) and isinstance(direction.get('components'), dict)
            and len(direction['components']) <= 8, 'direction_plan_invalid')
    cache = {}
    for key, ref in direction['components'].items():
        require(isinstance(ref, dict) and set(ref) == {'version_id','sha256'}
                and type(ref['version_id']) is str, 'direction_component_invalid')
        version_id = ref['version_id']
        if version_id not in cache:
            cache[version_id] = creation._version(db, owner, version_id)
        version, package = cache[version_id]
        require(version['project_id'] == pid and version['film_sha256'] == request['film_sha256']
                and version['scene_id'] in {s['scene_id'] for s in request['film']['scenes'][:request['current_scene_index']]},
                'direction_component_invalid', 409)
        doc = package['input_document']
        require(any(a['id'] == key and a in direction['assets']
                    for a in doc.get('art_direction', {}).get('assets', [])), 'direction_component_invalid', 409)
        src = package['result']['module']['files'].get(f"modules/{doc['target']['namespace']}/art/{key}.mjs")
        require(isinstance(src, str) and sha256(src.encode()).hexdigest() == ref['sha256'],
                'direction_component_changed', 409)
        direction['components'][key] = dict(source=src, sha256=ref['sha256'])
    return direction


def bindings(run, index, package, version_id):
    expected = direction_for(run, index)
    doc = package['input_document']
    actual = doc.get('art_direction', {})
    refs = {k: v['sha256'] for k, v in expected.pop('components').items()}
    require({k:v for k,v in actual.items() if k != 'components'} == expected
            and {k:v['sha256'] for k,v in actual['components'].items()} == refs, 'direction_changed', 409)
    result = {}
    for asset in expected['assets']:
        key = asset['id']
        path = f"modules/{doc['target']['namespace']}/art/{key}.mjs"
        source = package['result']['module']['files'].get(path)
        require(isinstance(source, str) and source.strip(), 'direction_component_missing', 409)
        checksum = sha256(source.encode()).hexdigest()
        require(refs.get(key, checksum) == checksum, 'direction_component_changed', 409)
        result[key] = dict(version_id=version_id, sha256=checksum)
    return result
