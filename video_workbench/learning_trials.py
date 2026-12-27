"""Read-only projections of completed effect experiments, plus opt-in blind votes.

No producer, evaluator or WikiSkill publication is called here. All comparisons
are relative to the same owner's current, visible gallery.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import json
import re
import sqlite3

from agent_service.contracts import ServiceError, digest


RUN_LIMIT = 96
HISTORY_BYTES = 24 * 1024 * 1024
PAIR_LIMIT = 48
DISPLAY_LIMIT = 8
_PREFERENCES = {'left': '倾向左侧', 'right': '倾向右侧', 'equal': '两者相当', 'neither': '两者均不理想'}


def _require(value, code='learning_trial_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def _norm(text):
    return ' '.join(text.split())


def _sha(value):
    return value if isinstance(value, str) and re.fullmatch('[a-f0-9]{64}', value) else None


def _author_key(run, candidate):
    """Pin the exact visible creator job for an explicit owner attestation."""
    identity = candidate.get('provenance', {}).get('author_operation_id')
    op = next((entry for entry in run.get('operations', []) if entry['id'] == identity), {})
    if not (op.get('stage') == 'creator' and op.get('status') == 'completed'
            and op.get('commission_id') == run['id'] and op.get('job_id')
            and _sha(op.get('input_sha256')) and _sha(op.get('result_sha256'))
            and candidate['provenance'].get('input_sha256') == op['input_sha256']):
        return None
    return dict(job=op['job_id'], key=digest([
        run['id'], run['frozen_sha256'], run['frozen'].get('library_binding'),
        candidate['id'], candidate['media']['sha256'], identity, op['job_id'],
        op['input_sha256'], op['result_sha256']]))


def _model_records(db, owner, keys):
    if not keys or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                   "AND name='learning_trial_model_checks'").fetchone():
        return {}
    return {key: _sha(model) for key, model in db.execute(
        'SELECT binding, model FROM learning_trial_model_checks WHERE owner=? '
        'AND binding IN (SELECT value FROM json_each(?))', (owner, json.dumps(sorted(keys))))}


def controls(run, candidate, *, db=None, owner=None, records=None):
    """An absent control is unknown, even if *both* samples lack it.

    Only explicit owner checks against creator receipts are available here.
    A route name or the current model cannot identify the responding model.
    """
    frozen = run['frozen']
    binding = frozen.get('library_binding') or {}
    ops = {op['id']: op for op in run.get('operations', [])
           if op.get('status') == 'completed' and op.get('commission_id') == run['id']}
    render = ops.get(candidate.get('operation_id'), {})
    author = _author_key(run, candidate)
    if author and db is not None and owner and owner == run['owner']:
        records = _model_records(db, owner, [author['key']])
    model = (records or {}).get(author['key']) if author else None
    rendered = render.get('result') or {}
    runtime = rendered.get('runtime') or {}
    admission = runtime.get('admission') or {}
    runtime_hash = None
    if (render.get('stage') == 'render' and rendered.get('media') == candidate['media']
            and admission.get('status') == 'admitted' and admission.get('id') and runtime.get('engine')
            and _sha(admission.get('evidence_sha256'))):
        # admission.evidence_sha256 covers the *output* and is unique for
        # every render. Pin the environment and dependencies, not that output.
        runtime_hash = digest([admission['id'], {k: runtime.get(k) for k in (
            'engine', 'image', 'actual_image_id', 'project_runtime', 'hyperframes_core_sha256',
            'project_runtime_sha256', 'authoring_libraries', 'drawing_libraries')}])
    # Only the knowledge release itself may vary. Freeze the entire remaining
    # brief, including references, resource bindings, duration and limits.
    task = {k: v for k, v in frozen.items()
            if k not in ('library_binding', 'knowledge_snapshot_id', 'title')}
    release = _sha(binding.get('release_sha256')) if binding.get('use_wikiskill') else None
    sequence = binding.get('release_sequence')
    return dict(task=digest([task, run.get('budget'), candidate['media']['duration_seconds']]),
                runtime=runtime_hash, model=model, model_source='human' if model else None,
                criteria=_sha(candidate.get('criteria_version')),
                release_sha256=release,
                release_sequence=sequence if release and type(sequence) is int and sequence > 0 else None)


def _history(db, owner):
    """One bounded scan, independent of gallery size and model-input blob size."""
    from .animation_method_service import _deleted_commission_ids
    rows = db.execute("""
        SELECT c.id,c.state,c.document FROM commissions.animation_method_commissions c
        WHERE c.owner=? AND c.state IN ('completed','failed')
        AND NOT EXISTS (
            SELECT 1 FROM animation_trash_entries t, json_each(t.document,'$.members') m
            WHERE t.owner=c.owner AND json_extract(m.value,'$.id')=c.id
              AND NOT EXISTS (SELECT 1 FROM animation_trash_restorations a
                              WHERE a.owner=t.owner AND a.entry_id=t.id))
        ORDER BY c.rowid DESC LIMIT ?""", (owner, RUN_LIMIT))
    runs, size = [], 0
    for identity, state, raw in rows:
        size += len(raw.encode('utf-8')) if isinstance(raw, str) else len(raw)
        if size > HISTORY_BYTES:
            break
        run = json.loads(raw)
        _require(run.get('id') == identity and run.get('owner') == owner and run.get('state') == state
                 and digest(run['frozen']) == run.get('frozen_sha256'), 'learning_trial_history_changed', 409)
        runs.append(run)
    if not runs:
        return []
    deleted = [json.loads(row[0]) for row in db.execute(
        "SELECT document FROM commission_deletions WHERE owner=? AND commission_id IN "
        "(SELECT value FROM json_each(?))", (owner, json.dumps([r['id'] for r in runs])))]
    hidden = _deleted_commission_ids(runs, deleted)
    return [r for r in runs if r['id'] not in hidden and not r['frozen'].get('picture_origin')]


def _transfers(db, owner, runs):
    """Use validations for the *exact* method, media, baseline and visible target."""
    from .animation_method_store import _SUBSTANTIVE_CHANGE_FIELDS
    by_id = {r['id']: r for r in runs}
    targets = [r for r in runs if r['frozen'].get('role') == 'transfer'][:DISPLAY_LIMIT]
    if not targets:
        return []
    validations = defaultdict(list)
    # reference_removal may contain a full historical author input. Project the
    # evidence flags in SQLite, never pass that payload to the web client.
    for row in db.execute("""
        SELECT json_extract(d.document,'$.provenance.commission_id'),
               json_extract(d.document,'$.provenance.candidate_id'),
               json_extract(b.document,'$.provenance.commission_id'),
               json_extract(b.document,'$.provenance.candidate_id'), b.id, v.method_version_id,
               json_extract(v.document,'$.outcome'), json_extract(v.document,'$.evidence.media_sha256'),
               json_type(v.document,'$.reference_removal')='object',
               json_extract(a.document,'$.human_verification.content_and_structure_changed'),
               json_extract(a.document,'$.human_verification.reference_free_reuse')
        FROM methods.animation_method_validations v
        JOIN methods.animation_demonstrations d ON d.owner=v.owner AND d.id=v.demonstration_version_id
        JOIN methods.animation_demonstrations b ON b.owner=v.owner
           AND b.id=json_extract(v.document,'$.baseline_demonstration_version_id')
        LEFT JOIN methods.animation_method_acceptances a ON a.owner=v.owner AND a.validation_id=v.id
        WHERE v.owner=? AND v.role='transfer' AND json_extract(d.document,'$.provenance.commission_id')
          IN (SELECT value FROM json_each(?)) ORDER BY v.rowid DESC LIMIT 128""",
        (owner, json.dumps([r['id'] for r in targets]))):
        target_id, cid, source_id, sid, baseline, method, outcome, sha, removed, changed, verified = row
        target, source = by_id[target_id], by_id.get(source_id)
        if not source or target['frozen'].get('baseline_demonstration_id') != baseline:
            continue
        before = next((c for c in source['candidates'] if c['id'] == sid), None)
        after = next((c for c in target['candidates'] if c['id'] == cid), None)
        if not before or not after or method not in before['method_versions'] or method not in after['method_versions']:
            continue
        if sha != after['media']['sha256'] or sha == before['media']['sha256']:
            continue
        validations[target_id, cid].append((source, method, outcome, removed and changed and verified))

    result = []
    for run in targets:
        frozen = run['frozen']
        current = next((c for c in run['candidates'] if c['id'] == run.get('best_candidate_id')), None)
        current = current or next(iter(reversed(run['candidates'])), {})
        evidence = validations[run['id'], current.get('id')]
        status, reason = '待补证', '缺少同一技巧、不同原片和可见源作品的完整迁移记录。'
        if evidence and {v[1] for v in evidence} == set(current['method_versions']):
            source = evidence[0][0]
            if any(v[2] == 'failed' for v in evidence):
                status, reason = '未通过', '迁移样片存在明确未通过的技巧判据。'
            elif (_norm(source['frozen']['goal']) == _norm(frozen['goal'])
                  or not frozen.get('content_changes')
                  or not _SUBSTANTIVE_CHANGE_FIELDS.intersection(frozen.get('structural_changes', {}))):
                reason = '需同时改变主题内容和叙事结构。单改时长、标题或颜色不足以说明迁移。'
            elif all(v[2] == 'passed' for v in evidence):
                if all(v[3] for v in evidence):
                    status, reason = '人工已验证', '目标内容与结构变化、脱离原片复用均有验证记录。'
                else:
                    status, reason = '待人工核实', '技巧判据通过。仍需确认主题确已变化且未照搬原片。'
            reason = f'来源《{source["title"][:90]}》。' + reason
        result.append(dict(title=run['title'][:120], status=status, reason=reason))
    return result

def _advice(text):
    for pattern, suggestion in (
            (r'重叠|遮挡|遮住|穿模|overlap|occlu|clip', '同步检查前后层的边界，错开进入时间，回看遮挡前后各一帧。'),
            (r'节奏|停留|过快|突变|速度|timing|jump|speed', '对照节奏曲线，分别检查进入、停留与离开的时长。'),
            (r'文字|笔画|可读|字距|text|glyph', '保留完整字形的停留时间，在最小展示尺寸复查笔画间距。'),
            (r'材质|光照|反射|水墨|texture|light', '锁定光源与介质，核对运动前后高光、阴影和边缘。')):
        if re.search(pattern, text, re.I):
            return suggestion
    return '按该判据复现问题，单独改变一个条件，保留相同时点作复测。'


def _samples(runs):
    samples, reviews = {}, {}
    for run in runs:
        for candidate in reversed(run['candidates']):
            if (candidate.get('technical', {}).get('status') == 'passed'
                    and _sha(candidate.get('media', {}).get('sha256'))
                    and type(candidate['media'].get('duration_seconds')) in (int, float)
                    and candidate.get('commission_id') == run['id']):
                samples[candidate['id']] = (run, candidate)
        for review in reversed(run['reviews']):
            # Same-media supplements only add evidence, never another trial.
            reviews.setdefault(review['candidate_id'], review)
    return samples, reviews


def _failures(runs, samples, reviews):
    failures = []
    for cid, (run, _) in samples.items():
        review = reviews.get(cid, {})
        for row in review.get('criteria_results', []):
            if row['status'] == 'failed':
                issue = f'{row["criterion_id"]} · {row["evidence"]}'[:320]
                failures.append(dict(title=run['title'][:120], issue=issue, advice=_advice(issue),
                                     type='criterion'))
                break
    for run in runs:
        if run['state'] == 'failed':
            failures.append(dict(title=run['title'][:120], type='execution',
                                 issue='执行中断，未作画面质量判定。',
                                 advice='先检查创作、渲染或审阅步骤的失败记录，再决定是否从断点恢复。'))
    return failures[:DISPLAY_LIMIT]


def _pairs(owner, samples):
    by_goal, pairs = defaultdict(list), {}
    for run, c in samples.values():
        goal = _norm(run['frozen']['goal'])
        duration = c['media']['duration_seconds']
        group = by_goal[goal, duration]
        if not goal or any(prev['media']['sha256'] == c['media']['sha256'] for _, prev in group):
            continue
        # Compare adjacent unique media. A large family cannot create O(n²)
        # comparisons or crowd every other topic out of the blind review list.
        if group:
            pair = sorted([group[-1], (run, c)], key=lambda side: side[1]['id'])
            pin = digest([owner, [[r['frozen_sha256'], item['id'], item['media']['sha256']]
                                 for r, item in pair]])
            if int(pin[0], 16) % 2:
                pair.reverse()
            pairs[pin] = pair
        group.append((run, c))
        if len(pairs) == PAIR_LIMIT:
            break
    return pairs


def _attach_controls(db, owner, pairs):
    # Project receipts only, without reading prompts, code or response bytes.
    runs, ids = {}, set()
    for pair in pairs.values():
        for run, candidate in pair:
            runs[run['id']] = run
            ids.add(candidate['operation_id'])
            author_id = candidate.get('provenance', {}).get('author_operation_id')
            if author_id:
                ids.add(author_id)
    if not runs:
        return {}
    for run in runs.values():
        run['operations'] = []
    for op_id, rid, stage, job, request, result, runtime, media in db.execute("""
        SELECT id, commission_id, stage, json_extract(document,'$.job_id'),
               json_extract(document,'$.input_sha256'), json_extract(document,'$.result_sha256'),
               json_extract(document,'$.result.runtime'), json_extract(document,'$.result.media')
        FROM commissions.animation_method_commission_operations
        WHERE owner=? AND status='completed' AND id IN (SELECT value FROM json_each(?))""",
        (owner, json.dumps(sorted(ids)))):
        if rid in runs:
            runs[rid]['operations'].append(dict(id=op_id, commission_id=rid, stage=stage, status='completed',
                job_id=job, input_sha256=request, result_sha256=result,
                result=dict(runtime=json.loads(runtime) if runtime else None, media=json.loads(media) if media else None)))
    bindings = [_author_key(run, c) for pair in pairs.values() for run, c in pair]
    return _model_records(db, owner, {binding['key'] for binding in bindings if binding})


def _criteria(review):
    policy = review.get('evidence', {}).get('selection_policy', {})
    if policy.get('unobserved_criterion_ids') or policy.get('insufficient_criterion_ids'):
        return {}
    rows = review.get('criteria_results', [])
    if any(row['status'] not in ('passed', 'failed') for row in rows):
        return {}
    return {row['criterion_id']: row['status'] for row in rows}


def _comparison(pair, reviews, records=None):
    measured = sorted(((controls(run, c, records=records), reviews.get(c['id'], {})) for run, c in pair),
                      key=lambda x: x[0]['release_sequence'] or 0)
    (a, old), (b, new) = measured
    missing = [label for k, label in (('task', '任务条件'), ('model', '实际模型回执'),
                                      ('runtime', '渲染环境'), ('criteria', '判据版本'))
               if not a[k] or a[k] != b[k]]
    if (not a['release_sequence'] or not b['release_sequence']
            or a['release_sequence'] == b['release_sequence'] or a['release_sha256'] == b['release_sha256']):
        missing.append('两个不同的 WikiSkill 发布版本')
    x, y = _criteria(old), _criteria(new)
    if (not x or x.keys() != y.keys() or old.get('criteria_version') != a['criteria']
            or new.get('criteria_version') != b['criteria']):
        missing.append('完整同版审阅')
    title = pair[0][0]['frozen']['goal'][:90]
    source = '创作模型由人工核验。' if a['model'] and b['model'] else ''
    if missing:
        return dict(title=title, status='未受控', reason=source + '缺少或不一致的条件包括' + '、'.join(missing) + '。')
    gained = [k for k in x if x[k] == 'failed' and y[k] == 'passed']
    lost = [k for k in x if x[k] == 'passed' and y[k] == 'failed']
    return dict(title=title, status='同条件对照', gained=gained, lost=lost,
                reason=source + (f'v{a["release_sequence"]} → v{b["release_sequence"]}，'
                        f'{len(x)} 项中改善 {len(gained)} 项，退步 {len(lost)} 项。单组结果不能推断整体收益。'))


def _reveal(pair, preference, reviews):
    titles, notes = [], []
    for side, (run, c) in zip(('左', '右'), pair):
        titles.append(run['title'][:120])
        reviewed = reviews.get(c['id'], {})
        rows = _criteria(reviewed)
        if rows:
            flaws = [k for k in rows if rows[k] == 'failed']
            result = f'通过 {len(rows) - len(flaws)}/{len(rows)} 项'
            if flaws:
                result += '，未通过 ' + '、'.join(flaws[:3])
        else:
            result = '判据证据不足'
        evidence = reviewed.get('summary', '')[:120]
        notes.append(f'{side}侧{result}。{evidence}')
    return dict(left_title=titles[0], right_title=titles[1],
                summary=_PREFERENCES[preference] + '。' + ' '.join(notes))


def _votes(db, owner, pairs):
    if not pairs or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                   "AND name='learning_trial_votes'").fetchone():
        return {}
    return {key: dict(preference=pref, comment=comment) for key, pref, comment in db.execute(
        'SELECT id, preference, comment FROM learning_trial_votes WHERE owner=? '
        'AND id IN (SELECT value FROM json_each(?)) ORDER BY rowid DESC', (owner, json.dumps(list(pairs))))}


def _calibration(db, owner, samples, reviews, pairs, votes):
    """Count independent pair decisions, excluding feedback-fed model reviews."""
    examples, human = [], {}

    def add(left, right, preference, comment):
        if left not in samples or right not in samples:
            return
        key = tuple(sorted((left, right)))
        if key in human:
            return
        human[key] = {'left': left, 'right': right}.get(preference)
        if comment:
            examples.append(dict(title=samples[left][0]['frozen']['goal'][:90], comment=comment[:240]))

    for pin, v in votes.items():
        ((_, left), (_, right)) = pairs[pin]
        add(left['id'], right['id'], v['preference'], v['comment'])
    visible = {run['id'] for run, _ in samples.values()}
    for (raw,) in db.execute("""
        SELECT f.document FROM feedback f WHERE f.owner=?
        AND f.commission_id IN (SELECT value FROM json_each(?)) AND NOT EXISTS (
          SELECT 1 FROM feedback_withdrawals w WHERE w.owner=f.owner AND w.commission_id=f.commission_id
          AND w.feedback_id=json_extract(f.document,'$.id')) ORDER BY f.rowid DESC LIMIT 128""",
        (owner, json.dumps(sorted(visible)))):
        f = json.loads(raw)
        if f.get('source') != 'explicit_developer_feedback':
            continue
        if f.get('kind') == 'preference':
            add(f['left_candidate_id'], f['right_candidate_id'], f['preference'], f.get('comment'))
        elif f.get('candidate_id') in samples and f.get('comment'):
            run, _ = samples[f['candidate_id']]
            examples.append(dict(title=run['title'][:100], comment=f['comment'][:240]))
    agreed = compared = 0
    for key, choice in human.items():
        if choice is None:
            continue
        for cid in key:
            review = reviews.get(cid, {})
            policy = review.get('evidence', {}).get('selection_policy', {})
            auto = policy.get('model_preferred_candidate_id')
            if (auto in key and {review.get('compared_candidate_id'), cid} == set(key)
                    and not policy.get('developer_feedback_ids') and _criteria(review)):
                compared += 1
                agreed += int(choice == auto)
                if choice != auto:
                    examples.insert(0, dict(title=samples[choice][0]['title'][:100],
                        comment=f'人工选择此方案，自动审阅倾向《{samples[auto][0]["title"][:100]}》。' +
                                '复核两版差异后再决定是否调整审美标准。'))
                break
    ratio = (f'独立可比 {compared} 组，偏好一致 {agreed} 组（{agreed / compared:.0%}）。'
             if compared else '缺少独立的同组模型偏好，尚不能计算一致率。')
    return dict(summary=f'有效人工偏好 {len(human)} 组。' + ratio, pairs=len(human), compared=compared,
                agreed=agreed, examples=examples[:DISPLAY_LIMIT])


def dashboard(service, owner):
    """Return an on-demand bounded dashboard without expanding the normal gallery."""
    from .animation_method_service import _public_url
    _require(type(owner) is str and 1 <= len(owner) <= 200)
    with service.trash.database() as db:
        runs = _history(db, owner)
        samples, reviews = _samples(runs)
        pairs = _pairs(owner, samples)
        votes = _votes(db, owner, pairs)
        models = _attach_controls(db, owner, pairs)
        transfers = _transfers(db, owner, runs)
        calibration = _calibration(db, owner, samples, reviews, pairs, votes)
    blind, comparisons = [], []
    for pin, pair in pairs.items():
        if pin in votes:
            revealed = _reveal(pair, votes[pin]['preference'], reviews)
            comparisons.append(dict(title=f'左《{revealed["left_title"]}》和右《{revealed["right_title"]}》',
                                    status='已盲评', reason=revealed['summary']))
        elif len(blind) < DISPLAY_LIMIT:
            urls = [_public_url(run['id'], candidate['id'], 'media') for run, candidate in pair]
            blind.append(dict(id=pin, goal=pair[0][0]['frozen']['goal'][:180],
                              left_url=urls[0], right_url=urls[1]))
    changes = [_comparison(pair, reviews, models) for pair in pairs.values()]
    checks = [row['display'] for row in _model_forms(pairs, votes)
              if not all(w['key'] in models for w in row['bindings'])]
    changes.sort(key=lambda row: row['status'] != '同条件对照')
    return dict(schema='video.learning-trials.v1',
                summary=f'最近 {len(runs)} 条可见历史，{len(samples)} 个成片，{len(pairs)} 组同题对照。'
                        '盲评只用于学习分析，不会采用作品或发布技巧。',
                transfers=transfers, failures=_failures(runs, samples, reviews), calibration=calibration,
                comparisons=comparisons[:DISPLAY_LIMIT] + changes[:DISPLAY_LIMIT], blind=blind,
                model_checks=checks[:DISPLAY_LIMIT])


def vote(service, owner, body):
    """Persist one explicit opinion per immutable pair, separate from publishing evidence."""
    _require(type(body) is dict and set(body) <= {'id', 'preference', 'comment'} and _sha(body.get('id'))
             and type(body.get('preference')) is str and body['preference'] in _PREFERENCES
             and type(body.get('comment', '')) is str and len(body.get('comment', '')) <= 500)
    pin, choice, comment = body['id'], body['preference'], body.get('comment', '').strip()
    with service.trash.mutation(owner, wait_seconds=5):
        with service.trash.database() as db:
            samples, reviews = _samples(_history(db, owner))
            pair = _pairs(owner, samples).get(pin)
            _require(pair, 'learning_trial_missing', 404)
        with closing(sqlite3.connect(service.metadata_path, timeout=5)) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("""CREATE TABLE IF NOT EXISTS learning_trial_votes(
                owner TEXT NOT NULL, id TEXT NOT NULL, preference TEXT NOT NULL,
                comment TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(owner,id))""")
            prior = db.execute('SELECT preference,comment FROM learning_trial_votes WHERE owner=? AND id=?',
                               (owner, pin)).fetchone()
            if prior is not None:
                _require(prior == (choice, comment), 'learning_trial_already_voted', 409)
            else:
                db.execute('INSERT INTO learning_trial_votes VALUES (?,?,?,?,?)',
                           (owner, pin, choice, comment, service.clock()))
            db.commit()
    return _reveal(pair, choice, reviews)


def _model_forms(pairs, votes):
    for pin in votes:
        pair = pairs[pin]
        left, right = [_author_key(run, c) for run, c in pair]
        if left and right and left['job'] != right['job']:
            yield dict(bindings=[left, right],
                       display=dict(id=digest([pin, left, right]), left_title=pair[0][0]['title'][:120],
                                    right_title=pair[1][0]['title'][:120],
                                    left_job_id=left['job'], right_job_id=right['job']))


def _evidence(body, side):
    """Accept only non-secret receipt IDs or digests. Store no original text."""
    model = body[side + '_model']
    receipt = body[side + '_evidence']
    _require(type(model) is str and re.fullmatch('[a-zA-Z][a-zA-Z0-9_.-]{1,95}', model)
             and re.search('[0-9]', model) and not re.search(
                 '(^|[_.-])(custom|auto|default|latest|route|sk|token)([_.-]|$)', model, re.I))
    _require(type(receipt) is str and re.fullmatch(
        '[a-f0-9]{64}|[0-9]{6,20}|[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}', receipt, re.I))
    return digest(model.lower()), digest(receipt.lower())


def verify_models(service, owner, body):
    """Append a human check, never a machine assertion or a route override."""
    _require(type(body) is dict and set(body) == {'id', 'confirmed', 'left_model', 'right_model',
                                                  'left_evidence', 'right_evidence'}
             and body.get('confirmed') is True and _sha(body.get('id')))
    receipts = [_evidence(body, side) for side in ('left', 'right')]
    _require(receipts[0][1] != receipts[1][1])
    with service.trash.mutation(owner, wait_seconds=5):
        with service.trash.database() as db:
            pairs = _pairs(owner, _samples(_history(db, owner))[0])
            votes = _votes(db, owner, pairs)
            _attach_controls(db, owner, pairs)
            form = next((f for f in _model_forms(pairs, votes) if f['display']['id'] == body['id']), None)
            _require(form, 'learning_trial_missing', 404)
        with closing(sqlite3.connect(service.metadata_path, timeout=5)) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("""CREATE TABLE IF NOT EXISTS learning_trial_model_checks(
                owner TEXT NOT NULL, binding TEXT NOT NULL, model TEXT NOT NULL, receipt TEXT NOT NULL,
                created REAL NOT NULL, PRIMARY KEY(owner,binding), UNIQUE(owner,receipt))""")
            for binding, (model, receipt) in zip(form['bindings'], receipts):
                key = binding['key']
                old = db.execute('SELECT binding,model,receipt FROM learning_trial_model_checks '
                                 'WHERE owner=? AND (binding=? OR receipt=?)', (owner, key, receipt)).fetchall()
                _require(not old or old == [(key, model, receipt)], 'learning_trial_model_conflict', 409)
                if not old:
                    db.execute('INSERT INTO learning_trial_model_checks VALUES (?,?,?,?,?)',
                               (owner, key, model, receipt, service.clock()))
            db.commit()
    result = '两次创作使用同一型号，仍需核对其余条件。' if receipts[0][0] == receipts[1][0] else '两次创作型号不同，不作受控比较。'
    return dict(summary='已记录人工核验。' + result)
