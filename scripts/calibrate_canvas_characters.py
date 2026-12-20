"""离线复盘自绘角色的审美偏好。仅统计人工整理的数据，不调用创作或发布服务。"""

import argparse
import json
from pathlib import Path


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _ids(values):
    _require(isinstance(values, list) and all(isinstance(v, str) and v.strip() for v in values),
             "标识应为非空字符串列表")
    _require(len(set(values)) == len(values), "标识重复")
    return set(values)


def _preferences(pairs, candidates):
    result = {}
    for pair in pairs:
        key = frozenset(_ids(pair))
        _require(len(key) == 2 and key <= candidates, "必须在本组内比较两个不同候选")
        _require(key not in result, "同一对候选出现重复或相反判断")
        result[key] = pair[0]
    return result


def _metric(count, observed, expected=None):
    complete = expected is None or observed == expected
    return {"count": count, "observed": observed, "rate": count / observed if observed and complete else None}


def _score(review, candidates, user, targets):
    model = _preferences(review.get("pairs", []), candidates)
    shared = model.keys() & user.keys()
    matches = sum(user[pair] == model[pair] for pair in shared)

    seen = set()
    misreads = 0
    for reading in review.get("readings", []):
        key = (reading["candidate"], reading["target"])
        _require(key in targets and key not in seen, "读图记录重复或不属于本组目标")
        _require(type(reading["misread"]) is bool and reading["perceived"].strip(),
                 "读图记录需有明确的判断和第一感受")
        seen.add(key)
        misreads += reading["misread"]

    decisions = review.get("decisions", {})
    _require(decisions.keys() <= candidates and
             set(decisions.values()) <= {"keep", "revise", "inspect", "blocked"}, "未知候选或决定")
    final = [value for value in decisions.values() if value in {"keep", "revise"}]
    return {
        "agreement": _metric(matches, len(shared)),
        "misread": _metric(misreads, len(seen), len(targets)),
        "retention": _metric(final.count("keep"), len(final)),
    }


def calibrate(groups, *, split="calibration"):
    """Never infer transitive rankings or pool unrelated groups, styles or phases."""
    _require(split in {"calibration", "holdout"}, "未知样本集")
    report = {"split": split, "groups": {}}
    characters = {}
    ids = set()
    for group in groups:
        if group.get("authorization") != "offline-review" or group.get("revoked") is not False:
            continue
        _require(all(isinstance(group.get(k), str) and group[k].strip()
                     for k in ("id", "character", "style", "source", "user_feedback")), "缺少组别或复盘依据")
        name = group["id"]
        _require(name not in ids, "组别重复")
        ids.add(name)
        part = group["split"]
        _require(part in {"calibration", "holdout"}, "未知样本集")
        _require(characters.setdefault(group["character"], part) == part, "同一角色不能同时用于校准和留出验证")
        if part != split:
            continue

        candidates = _ids(group["candidates"])
        user = _preferences(group["user_pairs"], candidates)
        _require(user, "缺少用户明确比较")
        targets = group.get("targets", {})
        _require(targets.keys() <= candidates, "表情目标超出本组")
        views = {(candidate, label) for candidate, labels in targets.items() for label in _ids(labels)}
        report["groups"][name] = {
            "style": group["style"], "user_pairs": len(user), "targets": len(views),
            **{phase: _score(group[phase], candidates, user, views) if phase in group else None
               for phase in ("blind", "context")},
        }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--split", choices=("calibration", "holdout"), default="calibration")
    args = parser.parse_args()
    try:
        data = json.loads(args.file.read_text(encoding="utf-8"))
        result = calibrate(data["groups"], split=args.split)
    except (OSError, KeyError, ValueError, TypeError, AttributeError) as error:
        parser.error(str(error))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
