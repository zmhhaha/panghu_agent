"""Frame-based caption checks for the existing formal visual reviewer."""

SUBTITLE_REVIEW_GUIDANCE = (
    '检查画面中可见的字幕或题注。字幕在画面边缘或可见的容器边界被裁断时，'
    '用 subtitle-clipping- 开头的 issue_id 记录。字幕、关键标注或必须看全的图解侵入画面四边各 5% '
    '的安全边距时，用 subtitle-safe-area- 开头的 issue_id 记录。每条问题引用显示该现象的实际抽帧，'
    '指出受影响的内容和画面边缘。背景和有意出血的装饰可以延伸至画面边缘。'
    '只有画面证据清楚才报告，无法判断时写入 limitations。'
)


def subtitle_check_for_issue(issue):
    """Map a validated reviewer issue ID to the requested check."""
    if issue['kind'] not in ('composition', 'clarity'):
        return None
    issue_id = issue['issue_id']
    if issue_id.startswith('subtitle-clipping-'):
        return 'subtitle_clipping'
    if issue_id.startswith('subtitle-safe-area-'):
        return 'subtitle_safe_area'
    return None
