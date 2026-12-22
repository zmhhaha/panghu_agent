"""Task-local frozen pose helper custody and authenticated report admission."""
from copy import deepcopy
import hashlib
from pathlib import Path
from agent_service.contracts import ServiceError

ASSET = 'assets/film_pose.mjs'


def require(value):
    if not value:
        raise ServiceError('film_pose_evidence_invalid', 409)


def enabled(core):
    from agent_service.film_pose import pose_required
    return pose_required(core)


def freeze_asset():
    path = Path(__file__).parent / 'motion_renderer' / 'film_pose.mjs'
    require(path.is_file() and not path.is_symlink())
    raw = path.read_bytes()
    require(0 < len(raw) <= 1024 * 1024)
    return raw.decode('utf-8')


def restore_asset(source, core):
    require(type(source) is str)
    raw = source.encode('utf-8')
    require(hashlib.sha256(raw).hexdigest() == core['assets'].get(ASSET))
    return raw


def frame_count(core):
    context = core['film_context']
    scene = context['film']['scenes'][context['current_scene_index']]
    return round(scene['end_seconds'] * 24) - round(scene['start_seconds'] * 24)


def validate_report(report, frames):
    from agent_service.film_pose import validate_pose_report
    try:
        validate_pose_report(report, frames, bound=True)
    except ValueError:
        require(False)
    require(report['errors'] == [])
    return deepcopy(report)


def validate_binding(core, receipt):
    report = validate_report(receipt.get('pose_report'), frame_count(core))
    context = core['film_context']
    scene = context['film']['scenes'][context['current_scene_index']]
    require(report.get('asset_sha256') == core['assets'][ASSET]
            and report.get('module_sha256') == receipt.get('module_sha256')
            and report.get('output_sha256') == receipt.get('output_sha256')
            and report.get('fps') == 24
            and report.get('start_frame') == round(scene['start_seconds'] * 24)
            and report.get('end_frame') == round(scene['end_seconds'] * 24))
    return report
