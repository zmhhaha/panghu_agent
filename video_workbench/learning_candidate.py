"""A deterministic WikiSkill preview. This module has no write or publication path."""
from __future__ import annotations

from collections import defaultdict
import re
import unicodedata

from agent_service.contracts import ServiceError, canonical_bytes, digest
from .learning_candidate_records import read_examples


def _key(text):
    # Merge harmless spelling variants. Keep negation, quantities and runtime
    # constraints, and refuse to guess semantic equivalence from a short title.
    text = unicodedata.normalize('NFKC', text).casefold()
    for source, target in (('逐渐显现', '渐显'), ('淡入显示', '渐显'), ('逐渐消隐', '渐隐'),
                           ('错开时间入场', '错峰入场'), ('错时入场', '错峰入场')):
        text = text.replace(source, target)
    return re.sub(r'[\s，,。；;、：:]+', ' ', text).strip()


def _successful(item):
    return bool(item['total'] and item['total'] == item['passed'] and item['frames']
                and item['review_outcome'] == 'goal_met')


def _declarations(row):
    if row['methods']:
        return row['methods']
    strategy = row['strategy']
    if not isinstance(strategy, dict) or not strategy.get('description'):
        return []
    example = row['example']
    return [dict(id=None, title=example['title'], guidance=strategy['description'], applicability=row['goal'],
                 limitations=[strategy.get('tradeoffs') or '仅见作品说明，缺少独立方法验证。'],
                 runtime_requirements=dict(engine=example['engine']), accepted=[], transfers=[])]


def _techniques(rows):
    groups, per_sample = defaultdict(list), defaultdict(set)
    for row in rows:
        sample = row['example']
        for method in _declarations(row):
            identity = digest([_key(method['guidance']), method['runtime_requirements']])
            groups[identity].append((row, method))
            per_sample[sample['commission_id']].add(identity)
    results = []
    for identity, instances in sorted(groups.items()):
        representative = instances[0][1]
        runtime = representative['runtime_requirements']
        engine = runtime.get('engine')
        applicable, avoid, relations, evidence = set(), set(), set(), set()
        applicability_ids, limitation_ids = set(), set()
        unique_media, references, transfers, accepted, versions = set(), set(), set(), set(), set()
        for row, method in instances:
            sample = row['example']
            mid = method['id']
            if mid:
                versions.add(mid)
            evidence.add(sample['commission_id'])
            applicable.add(method['applicability'][:360])
            avoid.update(s[:300] for s in method['limitations'] if s)
            applicability_ids.add(digest(_key(method['applicability'])))
            limitation_ids.update(digest(_key(s)) for s in method['limitations'] if s)
            accepted.update(method['accepted'])
            if _successful(sample):
                unique_media.add(sample['media_sha256'])
                references.update((mid, demo, sample['media_sha256'], _key(row['goal'])) for demo in row['demos'])
                transfers.update((mid, demo, sample['media_sha256'], _key(row['goal'])) for demo in method['transfers'])
            for criterion in sample['criteria']:
                if criterion['status'] == 'failed':
                    avoid.add('已见问题：' + criterion['evidence'])
            for other in per_sample[sample['commission_id']] - {identity}:
                title = groups[other][0][1]['title'][:90]
                relations.add(f'与《{title}》在同一作品中出现，组合增益待验证。')
        if engine:
            relations.add('运行依赖为 ' + engine + '。')
            conflicts = {g[0][1]['runtime_requirements'].get('engine') for g in groups.values()}
            for other in sorted(conflicts - {engine, None}):
                relations.add(f'与 {other} 的单宿主要求互斥，跨宿主合成需另验。')
        moved = any(t[:2] == r[:2] and t[2] != r[2] and t[3] != r[3] for r in references for t in transfers)
        maturity = ('跨主题验证' if moved else '重复验证' if len(unique_media) > 1
                    else '初次实验' if unique_media else '证据不足')
        if accepted:
            maturity += ' · 已有人工认可样片'
        results.append(dict(id=identity, title=representative['title'][:120],
            guidance=representative['guidance'][:800], maturity=maturity, media_verified=len(unique_media),
            human_validations=sorted(accepted), method_versions=sorted(versions),
            application_keys=sorted(applicability_ids), limitation_keys=sorted(limitation_ids),
            cross_topic=moved,
            applicable=sorted(applicable), avoid=sorted(avoid) or ['暂无已验证的禁用条件。'],
            relations=sorted(relations), evidence=sorted(evidence)))
    return results


def _capabilities(rows):
    groups = defaultdict(list)
    for row in rows:
        sample = row['example']
        if sample['engine']:
            groups[sample['engine'], 'host'].append(sample)
        for tool in sample['tools']:
            groups[tool, 'tool'].append(sample)
    result = []
    for (name, kind), samples in sorted(groups.items()):
        media = {s['media_sha256'] for s in samples}
        positive = {s['media_sha256'] for s in samples if _successful(s)}
        durations = [s['seconds'] for s in samples]
        scope = '确认宿主渲染' if kind == 'host' else '确认加载或编排记录，画面贡献待验证'
        result.append(dict(title=name, kind=kind, evidence=[s['commission_id'] for s in samples],
            summary=f'{scope}。{len(media)} 部原片中 {len(positive)} 部有完整通过记录，'
                    f'实测时长 {min(durations):g} 至 {max(durations):g} 秒。仅表示已观察范围。'))
    return result


def _compare(before, after):
    a, b = before['controls'], after['controls']
    reasons = []
    if before['media_sha256'] == after['media_sha256']:
        reasons.append('同一原片的复审只用于补充证据')
    for field, label in [('task', '任务内容'), ('model', '实际模型'), ('runtime', '渲染环境'), ('criteria', '审阅标准')]:
        if not a[field] or not b[field]:
            reasons.append(label + '缺证')
        elif a[field] != b[field]:
            reasons.append(label + '不一致')
    if any(not x['release_sha256'] or not x['release_sequence'] for x in (a, b)):
        reasons.append('缺少知识版本绑定')
    elif a['release_sha256'] == b['release_sha256'] or a['release_sequence'] >= b['release_sequence']:
        reasons.append('需要从较早版本到不同的新版本')
    left, right = ({c['id']: c['status'] for c in item['criteria']} for item in (before, after))
    if not left or set(left) != set(right) or not (before['frames'] and after['frames']):
        reasons.append('判据或画面证据不完整')
    lost = []
    status = 'pending'
    if not reasons:
        lost = sorted(k for k, v in left.items() if v == 'passed' and right[k] == 'failed')
        if lost:
            status = 'regressed'
            reasons.append('原通过项退化为未通过：' + '、'.join(lost))
        elif any(status not in ('passed', 'failed') for status in [*left.values(), *right.values()]):
            reasons.append('仍有待补证的判据')
        elif not _successful(after):
            reasons.append('仍有未通过项')
        else:
            status = 'passed'
    model_note = '模型由人工核对。' if a.get('model_source') == b.get('model_source') == 'human' else ''
    return dict(baseline_id=before['commission_id'], commission_id=after['commission_id'],
                status=status, lost=lost, reasons=reasons,
                summary=f'《{after["title"]}》' + model_note + ('，'.join(reasons) if reasons else '全部判据通过，无退化。'))


def _knowledge_regression(before, after):
    """Compare retained knowledge independently of the quality of a new render.

    Match the whole technique key and test full condition digests, never the
    truncated captions shown by the gallery. An ordinary note cannot replace
    an exact media-bound verification.
    """
    current = {row['id']: row for row in after}
    cases = []
    for old in before:
        missing = []
        new = current.get(old['id'])
        if not new:
            missing.append('缺少同一原理和运行要求的技巧')
        else:
            for field, label in (('application_keys', '适用条件'), ('limitation_keys', '禁用条件'),
                                 ('human_validations', '人工验收依据')):
                count = len(set(old[field]) - set(new[field]))
                if count:
                    missing.append(f'少了 {count} 条{label}')
            if old['media_verified'] > new['media_verified']:
                missing.append('通过验证的独立原片数量下降')
            if old['cross_topic'] and not new['cross_topic']:
                missing.append('丢失跨主题验证')
        status = 'regressed' if missing else 'passed' if new['media_verified'] else 'pending'
        summary = ('，'.join(missing) if missing else '已有条件与验证依据均保留。'
                   if status == 'passed' else '声明仍在，缺少通过验证的原片。')
        cases.append(dict(id=old['id'], title=old['title'], status=status, summary=summary))
    failures = sum(row['status'] == 'regressed' for row in cases)
    passed = sum(row['status'] == 'passed' for row in cases)
    status = 'regressed' if failures else 'passed' if passed and passed == len(cases) else 'pending'
    summary = (f'知识保留检查共 {len(cases)} 条，保留 {passed} 条，缺失或退化 {failures} 条，'
               f'待补证 {len(cases)-passed-failures} 条。' if cases else '请选择含有技巧记录的对照集。')
    return dict(status=status, summary=summary, cases=cases)


def _regression(before, after, expected, baseline_techniques=()):
    case_hash = digest(dict(examples=before, techniques=baseline_techniques)) if before else None
    if expected is not None and (not case_hash or expected != case_hash):
        raise ServiceError('learning_candidate_baseline_changed', 409)
    cases = [_compare(a, b) for a, b in zip(before, after)]
    reasons = []
    if not cases:
        reasons.append('请按相同顺序选择固定基线与候选作品。')
    elif any(len({s['media_sha256'] for s in group}) != len(group) for group in (before, after)):
        reasons.append('样本集含重复原片。')
    elif any(len({s['controls']['release_sha256'] for s in group}) > 1 for group in (before, after)):
        reasons.append('同组作品使用了多个知识版本。')
    status = ('regressed' if any(c['status'] == 'regressed' for c in cases) else
              'pending' if reasons or any(c['status'] == 'pending' for c in cases) else 'passed')
    passed = sum(c['status'] == 'passed' for c in cases)
    summary = ''.join(reasons) or f'回归通过 {passed}/{len(cases)} 组。'
    return dict(status=status, baseline_sha256=case_hash, cases=cases, reasons=reasons,
                summary=summary + '对照只覆盖所选历史作品，不会触发发布。')


def candidate_preview(service, owner, body):
    """Read sealed evidence. The caller supplies IDs only, never verdicts or source."""
    invalid = 'learning_candidate_invalid'
    if (type(body) is not dict or 'commission_ids' not in body
            or set(body) - {'commission_ids', 'baseline_ids', 'baseline_sha256'}):
        raise ServiceError(invalid, 422)
    ids, baseline = body['commission_ids'], body.get('baseline_ids', [])
    for group in (ids, baseline):
        if (type(group) is not list or len(group) > 12
                or not all(type(x) is str and re.fullmatch('[A-Za-z0-9_.:-]{1,200}', x) for x in group)
                or len(set(group)) != len(group)):
            raise ServiceError(invalid, 422)
    if not ids or (baseline and len(baseline) != len(ids)) or set(ids).intersection(baseline):
        raise ServiceError(invalid, 422)
    records = read_examples(service, owner, ids + baseline)
    rows = [records[k] for k in ids]
    examples = [row['example'] for row in rows]
    techniques = _techniques(rows)
    previous = _techniques([records[k] for k in baseline])
    original_count = len({s['media_sha256'] for s in examples})
    preview = dict(schema='video.learning-candidate.v1', publication='preview_only',
        summary=f'{len(examples)} 条记录来自 {original_count} 部原片，归纳 {len(techniques)} 条候选技巧。'
                '费用以请求和耗时为线索，未估算账单。候选仅供本次查看。',
        techniques=techniques, examples=examples, capabilities=_capabilities(rows),
        costs=[row['costs'] for row in rows],
        knowledge_regression=_knowledge_regression(previous, techniques),
        regression=_regression([records[k]['example'] for k in baseline], examples, body.get('baseline_sha256'), previous))
    if len(canonical_bytes(preview)) > 1024 * 1024:
        raise ServiceError('learning_candidate_too_large', 413)
    return dict(preview, candidate_sha256=digest(preview))
