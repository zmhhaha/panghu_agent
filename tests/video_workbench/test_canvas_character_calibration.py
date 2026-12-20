"""Offline preference checks. Only the first test uses the documented review data."""
import json
from pathlib import Path

import pytest

from scripts.calibrate_canvas_characters import calibrate


def test_published_examples_and_missing_evidence():
    folder = Path(__file__).resolve().parents[2] / "video_workbench/docs/evidence/canvas-character-20261220"
    groups = json.loads((folder / "preference-calibration.json").read_text(encoding="utf-8"))["groups"]
    report = calibrate(groups)["groups"]
    assert set(report) == {g["id"] for g in groups if not g["revoked"] and g["split"] == "calibration"}
    if "ultra-appearance" in report:
        assert report["ultra-appearance"]["blind"]["agreement"] == {"count": 0, "observed": 1, "rate": 0}
    if "expression-style" in report:
        faces = report["expression-style"]
        assert faces["user_pairs"] == 2 and faces["targets"] == 5
        assert faces["blind"]["agreement"]["observed"] == 0
        assert faces["blind"]["misread"] == {"count": 2, "observed": 2, "rate": None}
        assert faces["blind"]["retention"]["rate"] is None and faces["context"] is None


@pytest.fixture
def group():
    return dict(id="test", authorization="offline-review", revoked=False, split="calibration",
                character="x", style="test", user_feedback="A and B over C", source="fixture",
                candidates=["A", "B", "C", "D"], user_pairs=[["A", "C"], ["B", "C"]])


@pytest.mark.parametrize("policy", [
    {"authorization": None}, {"authorization": "publish"}, {"revoked": True}, {"revoked": 0},
])
def test_invalid_permissions_exclude_even_incomplete_groups(group, policy):
    group.pop("source")
    assert calibrate([{**group, **policy}])["groups"] == {}


def test_holdout_is_by_character(group):
    other = dict(group, id="new", split="holdout")
    with pytest.raises(ValueError, match="同一角色"):
        calibrate([group, other])
    other["character"] = "y"
    assert set(calibrate([group, other])["groups"]) == {"test"}
    assert set(calibrate([group, other], split="holdout")["groups"]) == {"new"}


def test_only_common_pairs_and_decisive_reviews_count(group):
    group.update(targets={"A": ["one", "two"]},
                 blind={"pairs": [["B", "A"], ["C", "B"]], "decisions": {"B": "inspect"}},
                 context={"pairs": [["A", "C"], ["B", "C"]],
                          "readings": [
                              dict(candidate="A", target="one", perceived="similar", misread=False),
                              dict(candidate="A", target="two", perceived="different", misread=True),
                          ],
                          "decisions": {"A": "keep", "B": "revise", "C": "blocked", "D": "inspect"}})
    result = calibrate([group])["groups"]["test"]
    assert result["blind"]["agreement"] == {"count": 0, "observed": 1, "rate": 0}
    assert result["blind"]["retention"]["rate"] is None
    assert result["context"]["agreement"]["rate"] == 1
    assert result["context"]["misread"] == {"count": 1, "observed": 2, "rate": 0.5}
    assert result["context"]["retention"] == {"count": 1, "observed": 2, "rate": 0.5}


@pytest.mark.parametrize("pairs", [[["A", "external"]], [["A", "A"]], [["A", "B"], ["B", "A"]]])
def test_invalid_pairs_do_not_enter_statistics(group, pairs):
    with pytest.raises(ValueError):
        calibrate([dict(group, blind={"pairs": pairs})])


def test_duplicate_reading_cannot_complete_coverage(group):
    row = dict(candidate="A", target="one", perceived="other", misread=True)
    with pytest.raises(ValueError, match="读图记录重复"):
        calibrate([dict(group, targets={"A": ["one", "two"]}, blind={"readings": [row, row]})])
