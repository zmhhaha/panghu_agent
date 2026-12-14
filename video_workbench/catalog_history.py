"""Read-only projection of the workbench's previously published Git snapshots."""
from collections import defaultdict
from contextlib import closing
from hashlib import sha256
import json
import logging
from pathlib import Path
import sqlite3

from agent_service.contracts import ServiceError
from .history_media import media_index, load_media


LABELS = dict(brief='需求确认', writing='文稿策划', recording='配音与对齐', visuals='画面策划',
              shots='镜头制作', preview='重点预演', draft='草稿渲染与审阅', delivery='成片交付')
PHASES = dict(plan='writing', audio='recording', assets='shots', resources='shots', module='shots',
              motion='shots', shot_preview='preview', review='draft', completed='draft')


def _location(run, selected):
    phase = run.get('workflow_checkpoint') or run['phase']
    key = PHASES.get(phase, phase)
    if key not in LABELS:
        key = 'shots'
    if run['status'] == 'completed':
        if selected:
            return 'delivery', '成片已采用'
        return 'draft', '草稿已完成'
    suffix = {'failed': '失败', 'cancelled': '已取消'}.get(run['status'])
    if not suffix:
        suffix = '待确认' if run.get('workflow_checkpoint') else '已暂停'
    detail = {'draft': '草稿', 'review': '审阅', 'assets': '素材', 'resources': '素材'}.get(phase, '')
    return key, LABELS[key] + ' · ' + detail + suffix


def _steps(run, plan, position, selected, url, versions, rounds):
    steps = {k: dict(label=label, state='pending', artifacts=[]) for k, label in LABELS.items()}
    def add(key, label, text='', **links):
        links = {k: v for k, v in links.items() if v}
        if text or links:
            steps[key]['artifacts'].append(dict(label=label, text=text, **links))

    # Older plans already contained the storyboard before recording. Use the
    # saved evidence per stage, not the position of the old checkpoint.
    add('brief', '项目需求', plan.get('script'))
    add('brief', '风格', plan.get('style'))
    adopted = plan.get('adopted_plan') or {}
    add('writing', '策划摘要', adopted.get('summary'))
    add('writing', '表达目标', adopted.get('understanding_goal'))
    add('visuals', '视觉风格', adopted.get('visual_style'))
    add('visuals', '画面连贯性', adopted.get('continuity'))
    silent = run.get('audio_mode') == 'silent'
    if silent:
        steps['recording']['state'] = 'skipped'
        add('recording', '配音与对齐', '无旁白')
    else:
        add('recording', '逐词对齐', '未记录')
    items = {item['scene_id']: item for item in run['items']}
    previews = []
    for number, scene in enumerate(plan.get('scenes', []), 1):
        item = items.get(scene['id'], {})
        label = f"{number}. {scene.get('title') or '镜头'}"
        narration = scene.get('audio_input') or {}
        expression = (scene.get('joint_plan') or {}).get('expression')
        add('visuals', label, expression or scene.get('visual_intent'))
        if not silent:
            add('writing', label, narration.get('narration') or narration.get('spoken_text'))
            length = item.get('audio_seconds')
            add('recording', label + (f' · {length:g} 秒' if length else ''),
                narration.get('spoken_text') or narration.get('narration'),
                audio_url=url('audio', item.get('audio_version_id')))
        add('shots', label, scene.get('visual_intent'))
        preview = item.get('shot_preview') or {}
        if preview:
            previews.append(preview.get('status'))
            state = {'completed': '预演完成', 'failed': '预演失败', 'cancelled': '预演已取消'}
            add('preview', label, state.get(preview.get('status'), '未完成'),
                video_url=url('preview', preview.get('preview_id')))
            if preview.get('revised_preview_id') != preview.get('preview_id'):
                add('preview', label + ' · 修订版', video_url=url('preview', preview.get('revised_preview_id')))
    progress = run.get('resource_progress') or {}
    for node in progress.get('nodes', []):
        details = [str(node[k]) for k in ('kind', 'producer') if node.get(k)]
        details.append(node.get('status') or '状态未记录')
        add('shots', '素材 · ' + node['id'], ' · '.join(details))
    for key in ('brief', 'writing', 'visuals'):
        steps[key]['state'] = 'completed' if steps[key]['artifacts'] else 'unknown'
    if not silent:
        recorded = any(a.get('audio_url') for a in steps['recording']['artifacts'])
        steps['recording']['state'] = 'partial' if recorded else 'unknown'
    if items and all(i.get('module_status') == 'completed' or i.get('status') == 'completed' for i in items.values()):
        steps['shots']['state'] = 'completed'
    elif position in ('preview', 'draft', 'delivery'):
        steps['shots']['state'] = 'partial' if items else 'unknown'
    if previews:
        steps['preview']['state'] = 'completed' if all(s == 'completed' for s in previews) else 'partial'
    elif position in ('draft', 'delivery'):
        steps['preview']['state'] = 'unknown'
        add('preview', '重点预演', '未记录')
    approved = run.get('workflow_approved') or []
    if position in ('draft', 'delivery'):
        for checkpoint, label in [('draft', '草稿确认'), ('review', '审阅确认')]:
            confirmation = '待确认' if run.get('workflow_checkpoint') == checkpoint else '未记录'
            add('draft', label, '已确认' if checkpoint in approved else confirmation)
    if selected:
        steps['draft']['state'] = 'completed' if 'review' in approved and 'draft' in approved else 'partial'
    for version in versions:
        add('draft', version['label'], video_url=version.get('video_url'))
        if version['id'] == selected:
            add('delivery', '已采用版本', version['label'], video_url=version.get('video_url'))
    for number, status in rounds:
        add('draft', f'第 {number} 轮审阅', {'completed': '已完成', 'failed': '执行失败'}.get(status, status))
    steps[position]['state'] = ('completed' if selected else
        run['status'] if run['status'] in ('failed', 'cancelled') else 'current')
    if run['status'] == 'failed':
        add(position, '失败原因', run.get('error') or run.get('blocked_reason'))
    if run['status'] == 'cancelled':
        add(position, '制作记录', '本次制作已取消')
    return list(steps.values())


def _snapshot(path):
    db = sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)
    db.row_factory = sqlite3.Row
    return db


class CatalogHistory:
    """The fixed scope binds this private archive to its approved catalog account.

    Never use a current Git title, ID or file path alone to authorize old assets.
    """
    def __init__(self, path, account, scope):
        self.path = Path(path).resolve()
        self.projects = {}
        self._media = {}
        self._owners = {}
        with closing(_snapshot(self.path)) as db:
            published = [tuple(row) for row in db.execute('''SELECT owner,project_id,kind,version_id,
                run_id,commit_sha FROM production_workspace_publications WHERE commit_sha IS NOT NULL
                ORDER BY project_id,kind,version_id''')]
            expected = sha256(json.dumps([account, published], separators=(',', ':')).encode()).hexdigest()
            if expected != scope:
                raise ValueError('catalog_history_scope_mismatch')
            with closing(sqlite3.connect(self.path.with_name('production-sequences.sqlite3').as_uri()
                                         + '?mode=ro', uri=True)) as sequences:
                for owner, pid in set((r[0], r[1]) for r in published):
                    self._read_project(db, sequences, owner, pid)

    @classmethod
    def configured(cls, path, account, scope):
        if path and scope:
            try:
                return cls(path, account, scope)
            except (sqlite3.Error, OSError, TypeError, ValueError, KeyError) as exc:
                logging.getLogger(__name__).error('Catalog history disabled: %s', type(exc).__name__)
        return None

    def _read_project(self, db, sequences, owner, pid):
        if pid in self.projects:
            raise ValueError('ambiguous_history_owner')
        runs = db.execute("""SELECT r.document, w.document FROM production_workspace_publications w
            JOIN production_runs r ON w.project_id=r.project_id AND w.run_id=r.id AND w.owner=r.owner
            WHERE w.kind='runs' AND w.owner=? AND w.project_id=? AND w.commit_sha IS NOT NULL
            ORDER BY r.rowid DESC""", (owner, pid)).fetchall()
        if not runs:
            return
        media = media_index(db, pid, owner)
        allowed = set()
        def url(kind, key):
            token = f'{kind}-{key}'
            if key and token in media:
                allowed.add(token)
                return f'/api/v1/projects/{pid}/catalog-history/media/{token}'

        choice = sequences.execute("""SELECT json_extract(e.document,'$.version_id')
            FROM production_sequence_events e JOIN production_sequences s ON e.sequence_id=s.id
            WHERE s.owner=? AND s.project_id=? AND json_extract(e.document,'$.event')='project_version_selected'
            ORDER BY e.position DESC LIMIT 1""", (owner, pid)).fetchone()
        reviews = defaultdict(list)
        for row in sequences.execute("""SELECT json_extract(document,'$.source.run_id'),round_index,status
                FROM production_sequence_rounds WHERE owner=? AND project_id=? ORDER BY rowid""", (owner, pid)):
            reviews[row[0]].append(row[1:])
        published = defaultdict(list)
        for row in db.execute("""SELECT run_id,version_id FROM production_workspace_publications
                WHERE owner=? AND project_id=? AND kind='versions' AND commit_sha IS NOT NULL ORDER BY rowid""",
                (owner, pid)):
            published[row['run_id']].append(row['version_id'])
        records = []
        for raw, frozen in runs:
            run, plan = json.loads(raw), json.loads(frozen)
            keys = published[run['id']]
            selected = choice[0] if choice and choice[0] in keys else None
            position, stage = _location(run, selected)
            versions = []
            for n, key in enumerate(keys, 1):
                metadata = media.get('video-' + key, {})
                label = '初稿' if key == run.get('draft_render_id') else f'版本 {n}'
                if key == selected:
                    label += ' · 已采用'
                versions.append(dict(id=key, label=label, created_at=metadata.get('created_at'),
                                     video_url=url('video', key)))
            steps = _steps(run, plan, position, selected, url, versions, reviews[run['id']])
            records.append(dict(id=run['id'], created_at=run['created_at'], stage=stage, status=run['status'],
                phase=position, steps=steps, versions=versions[::-1]))
        latest = json.loads(runs[0][1])
        self.projects[pid] = dict(runs=records, stage=records[0]['stage'], script=latest.get('script', ''),
                                  style=latest.get('style', ''))
        self._owners[pid] = owner
        self._media[pid] = allowed

    def media(self, pid, token, request):
        if token not in self._media.get(pid, ()):
            raise ServiceError('not_found', 404)
        with closing(_snapshot(self.path)) as db:
            return load_media(db, pid, self._owners[pid], token, request)
