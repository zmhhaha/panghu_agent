"""Check higher-priority risks before comparing same-clock review penalties."""
from collections import Counter

from .production_creative_revision import (
    POLICY_REVISION, action_risk, incidental_occlusion, lost_strengths, partition_findings,
)


def compare(second, first=None, *, mandatory=False):
    progress = second.get('review_progress', {})
    pair = progress.get('comparison') or {}
    original = (first or {}).get('review_progress', {}).get('clip') or {}
    old, new = pair.get('baseline') or {}, progress.get('clip') or {}

    def keep(reason):
        return dict(improved=False, reason=reason)

    if second.get('status', 'completed') != 'completed':
        return keep('修订预演未完成')
    context = {}
    if second.get('paired_recheck') and not second.get('context_review'):
        return keep('等待复核跨段补查发现的新问题')
    if second.get('context_review'):
        from .production_review_retry import verified_context
        context = verified_context(second)
        if not context:
            return keep('同镜补查证据未通过')
    sampling = second.get('review_sampling')
    if not pair.get('aligned_frames') or not old or not new:
        return keep('缺少同时间点对照')
    if any(r.get('frames') and len(r['frames']) != len(pair['aligned_frames']) for r in (old, new)):
        return keep('抽帧时间未完全对齐')
    if sampling:
        actual = [round(frame['time_seconds'] * 24) for frame in pair['aligned_frames']]
        if sampling['incomplete'] or actual != sampling['frame_indices'] or set(sampling['pinned']) - set(actual):
            return keep('原问题帧缺少同帧对照')
        required = second.get('revision_check_frames', {})
        cross_action = set(sampling.get('structure_anchors', ()))
        if cross_action and (cross_action - set(actual) or cross_action - set().union(*required.values())):
            return keep('人物结构缺少跨动作同帧复核')
        if sampling['concerns'] and not required:
            return keep('缺少原问题复核结果')
        checks = {c['id']: c for c in new.get('visual_checks', ())}
        frames = {f['frame_id']: round(f['time_seconds'] * 24) for f in new['frames']}
        for key, positions in required.items():
            check = checks.get(key, {})
            if context and check.get('status') == 'insufficient_evidence':
                evidence = second.get('expanded_context_review') or second['context_review']
                resolved = evidence['plan']['required_frames'].get(key, ())
                if resolved and not set(positions) - set(resolved):
                    continue
            if (check.get('status') != 'passed'
                    or set(positions) - {frames.get(k) for k in check.get('frame_ids', ())}):
                return keep('原问题未在指定帧复核通过')

    def major(r):
        return Counter(i.get('kind', i.get('category')) for i in r.get('issues', []) if i.get('severity') == 'major')

    def axes(r):
        return {k:v['status'] for k,v in r.get('aesthetics', {}).items() if v['status'] != 'insufficient_evidence'}

    followup = {}
    dispute = second.get('disputed_strength_review')
    if dispute:
        from .production_review_retry import verified_dispute
        from .production_strength_review import DISPUTE
        if not verified_dispute(second, first):
            return keep(DISPUTE)
    incidental = []
    complete = second.get('full_strength_review')
    if complete:
        from .production_review_retry import verified_full_strength
        from .production_strength_review import FULL_MISSING
        if not verified_full_strength(second, first):
            return keep(FULL_MISSING)
        incidental = [k for k, v in axes(complete['result']['clip']).items() if v == 'advisory']
    for prior in (old, original):
        if not prior:
            continue
        if not dispute and second.get('creative_revision_policy') == POLICY_REVISION and lost_strengths(prior, new):
            from .production_strength_review import MISSING, confirmed
            if not complete and not confirmed(second, prior, new):
                return keep(MISSING)
            followup = second['strength_review']['result']['clip']
        if major(new) - major(prior):
            return keep('出现新的严重问题')
        if any(prior.get(k) and prior[k] != new.get(k)
               for k in ('evaluation_skill_sha256', 'aesthetics_skill_sha256')):
            return keep('审阅标准不一致')
        if axes(prior).keys() - axes(new).keys():
            return keep('修订版缺少原有美学证据')
        if any(v == 'visible_harm' and axes(prior).get(k) != v for k,v in axes(new).items()):
            return keep('出现新的美学损害')

    # An edit can remove several local defects at the cost of one broken
    # gesture. Never let an aggregate score pay for that regression.
    findings = followup.get('issues', [])
    current = new.get('issues', [])
    if any(action_risk(i) for i in [*current, *findings]):
        return keep('修订后仍有动作、人物结构或物理问题')
    if second.get('review_intent', {}).get('review_priorities'):
        if any(i.get('kind') == 'motion' for i in [*current, *findings]):
            return keep('修订后仍有动作问题')
        if any(c.get('status') == 'needs_revision' for c in new.get('visual_checks', ())):
            return keep('必检项未通过')
        if partition_findings([*current, *findings])[0]:
            return keep('修订后仍有影响理解、连续性或其他必修问题')

    common = sorted(axes(old).keys() & axes(new).keys())

    def penalty(r):
        ordinary = sum(not incidental_occlusion(i) for i in r.get('issues', []))
        return (1000 * sum(major(r).values()) + 10 * ordinary +
                sum({'positive':0, 'advisory':1, 'visible_harm':30}[axes(r)[k]] for k in common))

    before, after = penalty(old), penalty(new)
    # Score the additional report once, even when both baselines needed citations.
    # Never lower a penalty because the targeted review did not repeat a finding.
    if findings:
        from .production_strength_review import separate_findings
        if not all(separate_findings(second, prior, followup) for prior in (old, original) if prior):
            return keep('补查发现严重问题或未排除必检项风险')
        if any(v == 'positive' and axes(followup).get(k) == 'advisory'
               for p in (old, original) for k, v in axes(p).items()):
            return keep('补查发现原有美学亮点下降')
        after += 10 * len(findings) + sum(axes(new)[k] == 'positive' and axes(followup).get(k) == 'advisory'
                                          for k in common)
    # Main and targeted reports were positive. Count each additional
    # full-citation advisory once and insist on a strict net improvement.
    after += len(incidental)
    better = after < before or (mandatory and not findings and not dispute and not incidental and after == before)
    choice = dict(improved=better, reason=('必检项修复且综合评价未下降' if mandatory else '同时间点综合评价改善')
                if better else '综合评价未改善', before=before, after=after, dimensions=common)
    if findings:
        choice.update(followup_review_id=followup['review_id'],
                      followup_issue_ids=[i['issue_id'] for i in findings])
    if context:
        choice['context_review_id'] = context['review_id']
    if complete:
        choice['full_strength_review_id'] = complete['result']['clip']['review_id']
        if incidental:
            choice.update(advisory_dimensions=incidental, followup_review_id=choice['full_strength_review_id'])
    if dispute:
        choice['disputed_review_id'] = dispute['result']['clip']['review_id']
        choice['advisory_dimensions'] = sorted(k for k in common if axes(new)[k] == 'advisory')
    return choice
