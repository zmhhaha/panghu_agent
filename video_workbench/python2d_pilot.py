"""Local admission exercise. This module cannot submit agents or publish a release."""
import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import platform
import sys
from time import time
from uuid import uuid4

from agent_service.contracts import digest
from . import python2d_renderer as renderer
from .production_resource_stage import ProductionResourceStage, production_plan
from .python2d_resource import Python2DProducer, plan_node
from .resource_plan import packed, require
from .resource_plan_store import ResourcePlanStore


def _consult(skills, binding, owner, task, callback, *, requirement=None):
    """Expose only this role's frozen catalogue. A read is not a visual verdict."""
    from agent_service.animation_skills_contract import SkillCatalogTools
    consumer = digest([binding['batch_id'], task['project'], task['role']])
    delivery = skills.freeze(owner, consumer, task, ['canvas'], library_binding=binding,
                             discovery_only=requirement is None, resource_authoring=requirement)
    tools = SkillCatalogTools(delivery['catalog'], delivery['packages'])
    searches, reads = [], []

    def search(*args, **kwargs):
        result = tools.search(*args, **kwargs)
        searches.append(result['sha256'])
        return result

    def read(*args, **kwargs):
        result = tools.read(*args, **kwargs)
        reads.append(deepcopy(result['receipt']))
        return result

    value, adopted = callback(deepcopy(task), search, read)
    available = {r['package_sha256'] for r in reads if r['path'] == 'SKILL.md'}
    require(type(adopted) is list and all(type(item) is str and item in available for item in adopted)
            and len(set(adopted)) == len(adopted), 'python2d_unread_method', 409)
    return deepcopy(value), dict(role=task['role'], delivery_sha256=delivery['sha256'],
        catalog_status=delivery['retrieval_receipts'][0]['catalog_status'], search_sha256=searches,
        read_receipts=reads, declared_adopted=list(adopted))


def author_exercise(root, *, skills, batch_id, owner, project, objective, use_wikiskill,
                    planner, author, executor=None, start=240):
    """A trusted lab driver supplies the two callbacks, never a recipe or a web request."""
    binding = skills.pin(owner, batch_id, use_wikiskill=use_wikiskill)
    task = dict(project=project, objective=objective, host='canvas', role='technical_plan')
    decision, planning = _consult(skills, binding, owner, task, planner)
    require(type(decision) is dict and set(decision) == {'backend', 'reason'}
            and decision['backend'] in ('pillow', 'skia') and type(decision['reason']) is str
            and decision['reason'].strip(), 'python2d_decision_invalid')
    requirement = deepcopy(renderer.PRODUCER_REQUIREMENT)
    if decision['backend'] == 'pillow':
        libraries = requirement['python2d']['libraries']
        requirement['python2d']['libraries'] = {'pillow': libraries['pillow']}
    recipe, writing = _consult(skills, binding, owner, dict(task, role='recipe', decision=decision),
                               author, requirement=requirement)
    require(type(recipe) is dict and recipe.get('backend') == decision['backend'],
            'python2d_backend_changed', 409)
    result = exercise(root, recipe, start=start, owner=owner, project=project, executor=executor,
                      objective=objective, library_binding=binding)
    record = dict(schema='video.python2d-pilot-authoring.v1', release_sha256=binding['release_sha256'],
        batch_sha256=digest(binding), recipe_sha256=digest(recipe), resource_version_id=result['resource_version_id'],
        decision=decision, planning=planning, writing=writing,
        evidence_scope='lab_callbacks_not_agent_observation_or_visual_approval')
    path = root / result['resource_version_id'] / 'authoring.json'
    path.write_text(packed(record), encoding='utf8')
    return dict(result, authoring=record)


class LocalRenderer:
    """For trusted offline fixtures only. Never registered in the HTTP application."""
    identity = dict(mode='offline-fixture', machine=platform.machine(), python=sys.version,
                    source=sha256(Path(renderer.__file__).read_bytes()).hexdigest(),
                    dependencies=renderer.PRODUCER_REQUIREMENT)

    @staticmethod
    def frames(recipe, start, end, deadline):
        for i in range(start, end):
            require(time() < deadline, 'python2d_stopped', 409)
            yield renderer.render_frame(recipe, i)


class PreviewHost:
    configuration = {'runtime_capabilities': {'assets': []}}

    def __init__(self):
        self.resources = {}

    def register_python2d_resource(self, producer, task, output, placement, version, *, definition):
        self.resources[version] = producer, task, output, placement

    def export(self, root, version):
        producer, task, output, placement = self.resources[version]
        descriptor = output['content']['descriptor']
        path = root / version
        path.mkdir(exist_ok=True)
        for index in range(descriptor['frame_count']):
            (path / f'{index}.png').write_bytes(producer.frame(task, output, index))
        record = dict(descriptor=descriptor, placement=placement, resource_version_id=version,
                      scope='local_pilot_not_production_or_visual_approval')
        (path / 'manifest.json').write_text(packed(record), encoding='utf8')
        return record


def exercise(root, recipe, *, start=240, owner='local-pilot', project='python2d', executor=None,
             objective='Follow the moving water front', library_binding=None):
    require(type(start) is int and 0 <= start <= 24 * 3600, 'production_resource_placement_invalid')
    root.mkdir(parents=True, exist_ok=True)
    ledger = ResourcePlanStore(root / 'ledger.sqlite3')
    producer = Python2DProducer(root / 'frames.sqlite3', executor or LocalRenderer())
    host = PreviewHost()
    stage = ProductionResourceStage(None, host, ledger=ledger, producers={'python2d': producer})
    node = plan_node('cutaway', 'scene', recipe, objective)
    plan = production_plan(dict(nodes=[node]), dict(scenes=[dict(id='scene')]),
                           deadline_at=time()+300, audio_mode='silent', library_binding=library_binding)
    operation = str(uuid4())
    end = (start+recipe['frame_count'])/24
    run = dict(owner=owner, project_id=project, id=operation, resource_plan=plan, audio_mode='silent',
               frozen=dict(scenes=[dict(id='scene')]), items=[dict(scene_id='scene', audio_status='not_requested',
               audio_seconds=0)], film=dict(scenes=[dict(scene_id='scene', start_seconds=start/24, end_seconds=end)],
               total_seconds=end), resource_plan_registration=dict(operation_id=operation,
               request_sha256=digest(plan), status='pending'))
    stage.preflight(owner, plan)
    stage.validate_timing(run)
    stage.ensure(run)
    for _ in range(8):
        view = stage.advance(run)
        if view['status'] in ('completed', 'failed', 'cancelled'):
            break
    if view['status'] != 'completed':
        raise RuntimeError(view['nodes']['cutaway'].get('error') or view['status'])
    ref, = stage.module_references(run, view)['scene']
    result = host.export(root, ref['resource_version_id'])
    (root / ref['resource_version_id'] / 'recipe.json').write_text(packed(recipe), encoding='utf8')
    receipt = view['nodes']['cutaway']['attempts'][-1]['receipt']
    return dict(result, rendered=receipt['rendered'], reused=receipt['reused'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--backend', choices=['pillow', 'skia'], default='pillow')
    source.add_argument('--recipe', type=Path, help='Validated declarative JSON; never executes user code')
    parser.add_argument('--image', help='Run in an isolated Docker worker pinned by digest')
    parser.add_argument('--start-frame', type=int, default=240)
    parser.add_argument('--preview', action='store_true', help='Write an offline player in the version directory')
    args = parser.parse_args()
    if args.recipe:
        with args.recipe.open('rb') as source_file:
            raw = source_file.read(renderer.MAX_REQUEST + 1)
        if len(raw) > renderer.MAX_REQUEST:
            parser.error('Recipe exceeds the 64 KiB limit')
        recipe = renderer.validate_recipe(json.loads(raw.decode('utf8'), object_pairs_hook=renderer._unique))
    else:
        recipe = renderer.example_recipe(backend=args.backend)
    executor = None
    if args.image:
        from .python2d_docker import DockerRenderer
        executor = DockerRenderer(args.image)
    result = exercise(args.directory, recipe, start=args.start_frame, executor=executor,
                      objective='Render the supplied animation recipe' if args.recipe else 'Follow the moving water front')
    if args.preview:
        from .python2d_preview import export_preview
        result['preview'] = str(export_preview(args.directory / result['resource_version_id']))
    print(json.dumps({k: v for k, v in result.items() if k != 'descriptor'}))


if __name__ == '__main__':
    main()
