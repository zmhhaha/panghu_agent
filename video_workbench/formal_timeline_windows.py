"""Sampling hints from simple local-time gates in verified frozen modules."""
from decimal import Decimal, ROUND_CEILING
import hashlib
import json
import re

from .hyperframes_film_snapshot import decode_film_execution_snapshot
from .production_sequence_store import require


_NUMBER = r'-?(?:\d+(?:\.\d*)?|\.\d+)'
_VALUE = rf'(?:{_NUMBER}|[A-Za-z_]\w*)(?:\s*[+-]\s*{_NUMBER})?'
_GATE = rf'smooth\(\s*({_VALUE})\s*,\s*({_VALUE})\s*,\s*t\s*\)'
_WINDOW = re.compile(rf'{_GATE}\s*(?:-\s*{_GATE}|\*\s*\(1\s*-\s*{_GATE}\))')
_LOCAL_FRAME = re.compile(r'const frame\s*=\s*Math\.max\(START,\s*Math\.min\(END,\s*context\.global_frame\)\)')
_LOCAL_SECONDS = re.compile(r'const t\s*=\s*\(frame\s*-\s*START\)\s*/\s*(\d+)(?=\s*[,;])')
_CONSTANTS = re.compile(r'^const\s+([^;\n]+);', re.MULTILINE)
_DECLARATION = re.compile(rf'\s*([A-Za-z_]\w*)\s*=\s*({_NUMBER})\s*')
_BOUND = re.compile(rf'({_NUMBER}|[A-Za-z_]\w*)(?:\s*([+-])\s*({_NUMBER}))?')


def _bound(expression, constants):
    token, op, offset = _BOUND.fullmatch(expression).groups()
    value = constants[token] if token[0].isalpha() or token[0] == '_' else Decimal(token)
    if op:
        value += Decimal(offset) if op == '+' else -Decimal(offset)
    return value


def _module_windows(raw, shot, fps):
    text = raw.decode('utf-8')
    constants = {}
    for line in _CONSTANTS.findall(text):
        for assignment in line.split(','):
            match = _DECLARATION.fullmatch(assignment)
            if match:
                constants[match[1]] = Decimal(match[2])
    start, end = shot['start_frame'], shot['end_frame']
    clock = _LOCAL_SECONDS.search(text)
    if (clock is None or int(clock[1]) != fps or not _LOCAL_FRAME.search(text)
            or constants.get('START') != start or constants.get('END') not in (end - 1, end)):
        return []
    duration = Decimal(end - start) / fps
    windows = set()
    for match in _WINDOW.finditer(text):
        rise_start, rise_end, fall_start, fall_end = (match.groups()[:4]
            if match[3] is not None else match.groups()[:2] + match.groups()[4:])
        try:
            begin, visible_start, visible_end, finish = (
                _bound(expression, constants) for expression in (rise_start, rise_end, fall_start, fall_end))
        except KeyError:
            continue
        if not 0 <= begin < visible_start < visible_end < finish <= duration:
            continue
        first = start + int((visible_start * fps).to_integral_value(rounding=ROUND_CEILING))
        last = start + int((visible_end * fps).to_integral_value(rounding=ROUND_CEILING))
        if first < last:
            windows.add((first, last))
    return sorted(windows)


def frozen_state_windows(snapshot, shots, fps):
    """Keep conservative sampling hints bound to the export's module bytes."""
    files = decode_film_execution_snapshot(snapshot, expected_snapshot_sha256=snapshot['sha256'],
        runtime_fingerprint=snapshot['runtime_fingerprint'], trusted_host_sha256=snapshot['trusted_host_sha256'],
        image=snapshot['image'])
    project = json.loads(files['project/manifest.json'])
    by_scene = {module['scene_id']: module for module in project['modules']}
    windows = []
    for shot in shots:
        module = by_scene[shot['shot_id']]
        entry = module['entry']
        raw = files['project/' + entry]
        checksum = hashlib.sha256(raw).hexdigest()
        require(checksum == project['resources'][entry]['sha256'],
            'production_refinement_timeline_source_changed', 409)
        for first, last in _module_windows(raw, shot, fps):
            windows.append(dict(window_id=f'source-{checksum[:16]}-{first}-{last}', shot_id=shot['shot_id'],
                start_frame=first, end_frame=last))
    return windows
