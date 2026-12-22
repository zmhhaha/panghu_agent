"""Shared validation for trusted, complete-scene pose observations."""
import re


POSE_ASSET = 'assets/film_pose.mjs'
POSE_SCHEMA = 'video.film-pose-report.v1'


def pose_required(context, engine='canvas'):
    from .profiles.video_animation_film_module_mixed_contract import character_study
    return (engine == 'canvas' and not character_study(context)
            and context.get('constraints', {}).get('online_characters', {}).get('required') is True
            and POSE_ASSET in context.get('assets', {}))


def validate_pose_report(report, frame_count, *, bound=False):
    """No pixels, authored counters, arbitrary text or unbounded lists cross this boundary."""
    fields = {'frames', 'errors', 'risks', 'events'}
    if bound:
        fields |= {'schema', 'output_sha256', 'module_sha256', 'asset_sha256',
                   'fps', 'start_frame', 'end_frame'}
    if (type(report) is not dict or set(report) != fields
            or type(report['frames']) is not int or report['frames'] != frame_count):
        raise ValueError('pose_report_incomplete')
    if bound:
        if (report['schema'] != POSE_SCHEMA or type(report['fps']) is not int or report['fps'] != 24
                or type(report['start_frame']) is not int or type(report['end_frame']) is not int
                or not 0 <= report['start_frame'] < report['end_frame'] <= 14400
                or not 1 <= frame_count <= 1440
                or report['end_frame'] - report['start_frame'] != frame_count
                or any(type(report[key]) is not str or re.fullmatch(r'[0-9a-f]{64}', report[key]) is None
                       for key in ('output_sha256', 'module_sha256', 'asset_sha256'))):
            raise ValueError('pose_report_binding_invalid')
    for key in ('errors', 'risks', 'events'):
        rows = report[key]
        if type(rows) is not list or len(rows) > 24:
            raise ValueError('pose_report_invalid')
        for row in rows:
            if (type(row) is not dict or set(row) != {'frame', 'code'}
                    or type(row['frame']) is not int or not 0 <= row['frame'] < frame_count
                    or type(row['code']) is not str
                    or re.fullmatch(r'[a-z0-9_]{1,40}', row['code']) is None):
                raise ValueError('pose_report_invalid')
    return report
