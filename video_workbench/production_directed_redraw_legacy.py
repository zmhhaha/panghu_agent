"""Rebuild a queued, pre-priority redraw for verification against its frozen digest.

This module is only used to reopen an existing v1 receipt without a request
policy. New redraws cannot use this instruction, including on historical media.
"""

from .production_correction_retry import require
from .production_revision_evidence import revision_instruction


def frozen_request(runs, run, index, row, plan):
    req = runs._film_module_request(run, index, row['project_revision'])
    req['base_module_version_id'] = row['version_id']
    target = plan['target']
    if 'missing' in plan:
        issue=plan['issue']
        req['instruction'] += (
            f"\n仅修订当前稿的两处取景与遮挡。其余帧保持原样，保留现有美术、表演、空间关系、镜头边界与时钟。"
            f"审阅记录中的 F 是原对照图版编号，减去 {target['offset']} 才是本段帧号。附件为本段定位参考，"
            f"请自己逐帧预览。第一处仅在本段 {target['start_frame']}–{target['region_end']} 帧处理。"
            f"观察：{issue['problem'][:450]}。修改方向：{issue['change_target'][:350]}。"
            f"第二处仅在本段 {target['begin']}–{target['end_frame']-1} 帧调整取景，保证观众从头到尾同时看清"
            f"检查涉及的物体和留隙。条件为「{plan['description'][:500]}」。上一版的问题为「{plan['missing'][-550:]}」。"
            "采用连贯的自然构图，适当拉宽并让主体在画幅内尽量大，保持关键细节清晰。不要叠加小窗、分屏或额外解说。")
        require(len(req['instruction'])<=9000)
        return req
    text = ('\n在这份修订稿上局部重绘。保留已通过的动作、镜头、构图与时钟。'
            f"只修改片段第 {target['start_frame']} 至 {target['end_frame']-1} 帧这一镜内的列明问题。"
            '上次并未改到此镜头。请实际预览和核对每个证据帧，验证问题已消除。\n')
    if target['targeted']:
        text=('\n在这份修订稿上局部再修。保留已通过的动作、构图、手势、其他镜头和时钟。'
              f"本段仅第 {target['start_frame']}–{target['end_frame']-1} 帧这一镜可调整。"
              "逐帧检查整个运动物体与目标的完整轮廓。涉及文字遮挡时，核对握持端、连接件、尖端和影子"
              "与整行字的间隔，沿文字旁边的空白安排完整的来回路径，往返和停下时都保持文字清楚。"
              "保留原节奏和末态。\n")
    if 'keep' in plan:
        text+=("上两次修订各解决了一项问题。请把两项作为同一构图问题，"
               "同时满足本次要求并保留上次达成的目标「"+plan['keep'][:520]+"」。"
               "从整镜考虑主体、动作路径和需看清的区域，给整个运动物体留出连续空白，避免将遮挡转移到别处。"
               "若分镜要求悬笔对准待写空行，让笔尖往返都对准该空行，握持端和笔杆避开已写内容。"
               "保留原表演节奏、影子与末态。逐帧检查两项结果再提交。\n")
    req['instruction'] += text + revision_instruction([plan['issue']], row['review_progress']['clip']['frames'], limit=2400)
    require(len(req['instruction']) <= 9000)
    return req
