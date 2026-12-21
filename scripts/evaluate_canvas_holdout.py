"""Offline held-out audit; no network, rendering, training or publication."""
import argparse
import json
import math
import re
from pathlib import Path

from scripts.calibrate_canvas_characters import calibrate


def valid_digest(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def evaluate(data):
    groups = data['groups']
    metrics = calibrate(groups, split='holdout')
    included = set(metrics['groups'])
    runs = data.get('runs', [])
    by_group = {}
    for run in runs:
        name = run.get('group_id')
        if name not in included:
            continue  # revoked/unapproved/calibration records never enter the audit
        if name in by_group:
            raise ValueError('duplicate holdout run')
        cost = run.get('cost_usd')
        if cost is not None and (type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0):
            raise ValueError('invalid actual cost')
        counts = {}
        for key in ('requests', 'renders', 'images'):
            value = run.get(key)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError('invalid actual usage')
            counts[key] = value
        rollback = run.get('rollback', {})
        outcome = rollback.get('outcome', 'unobserved')
        if outcome not in ('not-needed', 'restored', 'blocked', 'unobserved'):
            raise ValueError('invalid rollback outcome')
        if outcome == 'restored' and not (valid_digest(rollback.get('source_sha256')) and rollback.get('evidence_id')):
            raise ValueError('restoration requires source and observation evidence')
        replay = run.get('replay', {})
        verified = replay.get('new_creation_enabled') is False and all(
            valid_digest(replay.get(key + '_before_sha256')) and
            replay.get(key + '_before_sha256') == replay.get(key + '_after_sha256')
            for key in ('frozen_input', 'output'))
        by_group[name] = {'usage': counts, 'cost_usd': cost, 'rollback': rollback,
                          'replay_verified': verified, 'replay': replay}
    return {**metrics, 'runs': by_group, 'missing_runs': sorted(included - by_group.keys()),
            'limitations': ['Offline observations only; missing values are unknown, not zero.',
                            'No generalization claim; no inferred cross-group preference.']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('file', type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(evaluate(json.loads(args.file.read_text(encoding='utf-8'))), ensure_ascii=False, indent=2))
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
