"""Offline checks for same-media supplemental effect review."""
from copy import deepcopy
import hashlib
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError
from agent_service.profiles import video_animation_method as protocol
from video_workbench import effect_review_sampling as sampling
from video_workbench.visual_sampling import uniform_indices


def _grid(count):
    return {i: dict(frame_id='c' + str(n)) for n, i in enumerate(uniform_indices(count, 12))}


@pytest.mark.parametrize('summary', [
    '5.42 秒机翼和桥墩重叠，6.54 秒位于洞内',
    '5.42–6.54 秒',
    '5.42s to 6.54s',
    '见 c5 到 c6',
])
def test_bracket_preserves_context_and_passed_stills(summary):
    grid = _grid(288)
    keep, extra = sampling._plan(288, grid, (['c1'], [summary], ['c2、c3']), [159])
    assert {grid[i]['frame_id'] for i in keep} == {'c0', 'c1', 'c5', 'c6', 'c11'}
    assert sorted(i for i in extra if 130 < i < 157) == [137, 143, 149]
    assert 159 in extra and 65 in extra and not set(extra).intersection(grid)
    assert len(keep) + len(extra) <= 12


def test_precise_time_uses_immediate_neighbors_and_separate_intervals():
    keep, extra = sampling._plan(240, _grid(240), ([], ['约 5 秒'], ['c2 到 c3', 'c9、c10']), [147])
    assert {119, 120, 121, 54, 206, 147} <= set(extra)
    assert {0, 239} <= set(keep)


def test_no_room_for_extra_if_all_existing_frames_needed():
    grid = _grid(240)
    notes = ([' '.join(row['frame_id'] for row in grid.values())], [], ['c2 到 c3'])
    assert sampling._plan(240, grid, notes, [80]) == (list(grid), [])


def test_without_explicit_references_uses_visual_change():
    _, extra = sampling._plan(240, _grid(240), ([], [], ['缺少接触画面']), [27, 185])
    assert {26, 27, 28, 185} <= set(extra)


@pytest.mark.parametrize('reason', ['requires_audio', 'requires_motion', 'failed', 'passed'])
def test_no_decode_for_stills_ineligible_or_non_gap_reviews(reason):
    doc = dict(criteria=[dict(id='shape'), dict(id='sound')])
    results = [dict(criterion_id='shape', status='passed', evidence='c1'),
               dict(criterion_id='sound', status='insufficient_evidence', evidence='c2')]
    if reason.startswith('requires_'):
        doc['criteria'][1][reason] = True
    elif reason == 'failed':
        results[0]['status'] = reason
    else:
        results[1]['status'] = reason
    parent = dict(input=doc, result=dict(review=dict(criteria_results=results)))
    assert sampling.supplemental_review_document(None, 'owner', {}, parent) is None


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def review(tmp_path):
    folder = tmp_path / 'frame-inputs'
    folder.mkdir()
    candidates = {}
    frames = []
    for prefix in 'bc':
        candidate = dict(id=prefix, media=dict(sha256=_sha(prefix.encode()), duration_seconds=10),
                         technical=dict(status='passed'))
        candidates[prefix] = candidate
        for n, index in enumerate(uniform_indices(240, 12)):
            name = prefix + str(n)
            image = name.encode()
            (folder / _sha(image)).write_bytes(image)
            frames.append(dict(frame_id=name, file_name=f'frame-{name}.jpg', sha256=_sha(image),
                               timestamp_seconds=index / 24, candidate_id=prefix,
                               media_sha256=candidate['media']['sha256']))
    doc = dict(schema=protocol.INPUT_SCHEMA, mode='review', goal='Reveal a bridge',
               criteria=[dict(id='entry', description='Wing crosses the arch')], methods=[],
               constraints=dict(width=1280, height=720, fps=24, duration_seconds=10, allowed_engines=['three']),
               feedback='', base_source=None, reference=None, assets={},
               observation=dict(frames=frames, audio_observed=False, motion_observed=False, limitations=['Stills']),
               comparison=dict(candidate_id='c', baseline_candidate_id='b'))
    parent = dict(input=doc, result=dict(review=dict(summary='约 5 秒', criteria_results=[
        dict(criterion_id='entry', status='insufficient_evidence', evidence='b5 和 c5')])))
    run = dict(id='recheck', frozen=dict(base_candidate=candidates['c'], review_baseline=candidates['b']),
               candidates=[], deadline_at=100)

    def artifact(owner, commission, candidate, kind):
        assert (owner, commission, kind) == ('owner', 'recheck', 'media')
        return candidate.encode(), 'video/mp4'

    service = SimpleNamespace(root=tmp_path, artifact=artifact, _protocol=lambda _: protocol, clock=lambda: 1)
    return service, 'owner', run, parent


def _additional(raw, count, previous, notes, check):
    keep, new = sampling._plan(count, previous, notes, [147, 39, 75, 178])
    return keep, {index: raw + str(index).encode() + b'-extra' for index in new}


def test_frozen_baseline_and_candidate_remain_bound_across_replay(review, monkeypatch):
    monkeypatch.setattr(sampling, '_additional', _additional)
    service, _, run, parent = review
    original = deepcopy(parent)
    updated = sampling.supplemental_review_document(*review)
    assert updated == sampling.supplemental_review_document(*review)
    assert parent == original
    assert updated['comparison'] == parent['input']['comparison']
    assert updated['criteria'] == parent['input']['criteria']
    obs = updated['observation']
    assert obs['motion_observed'] is False and obs['audio_observed'] is False
    for key in ('base_candidate', 'review_baseline'):
        candidate = run['frozen'][key]
        rows = [row for row in obs['frames'] if row['candidate_id'] == candidate['id']]
        assert len(rows) == 12
        assert rows[0] in original['input']['observation']['frames']
        assert any('-extra-' in row['frame_id'] for row in rows)
        for row in rows:
            assert row['media_sha256'] == candidate['media']['sha256']
            assert _sha((service.root / 'frame-inputs' / row['sha256']).read_bytes()) == row['sha256']


def test_single_input_no_fake_baseline_or_duplicate_review(review, monkeypatch):
    service, _, run, parent = review
    run['candidates'].append(run['frozen'].pop('base_candidate'))
    run['frozen'].pop('review_baseline')
    parent['input']['comparison']['baseline_candidate_id'] = None
    parent['input']['observation']['frames'] = parent['input']['observation']['frames'][12:]
    monkeypatch.setattr(sampling, '_additional', _additional)
    updated = sampling.supplemental_review_document(*review)
    assert {f['candidate_id'] for f in updated['observation']['frames']} == {'c'}
    assert updated['comparison']['baseline_candidate_id'] is None
    monkeypatch.setattr(sampling, '_additional', lambda *_: ([], {}))
    assert sampling.supplemental_review_document(*review) is None


def test_total_input_limit_checked_before_writing_frames(review, monkeypatch):
    monkeypatch.setattr(sampling, '_additional', _additional)
    monkeypatch.setattr(sampling, '_TOTAL_LIMIT', 1024)
    folder = review[0].root / 'frame-inputs'
    before = set(folder.iterdir())
    assert sampling.supplemental_review_document(*review) is None
    assert set(folder.iterdir()) == before


@pytest.mark.parametrize('change, code', [
    ('media', 'animation_method_media_changed'),
    ('frame', 'animation_method_frame_changed'),
    ('timestamp', 'effect_review_parent_changed'),
    ('expired', 'effect_review_sampling_deadline'),
    ('missing', 'animation_method_candidate_not_found'),
])
def test_rejects_changed_or_expired_sources(review, monkeypatch, change, code):
    service, _, run, parent = review
    monkeypatch.setattr(sampling, '_additional', _additional)
    if change == 'media':
        service.artifact = lambda *_: (b'other', 'video/mp4')
    elif change == 'frame':
        (service.root / 'frame-inputs' / _sha(b'c0')).write_bytes(b'changed')
    elif change == 'timestamp':
        parent['input']['observation']['frames'][0]['timestamp_seconds'] = .01
    elif change == 'expired':
        run['deadline_at'] = 1
    else:
        run['frozen'].pop('review_baseline')
    with pytest.raises(ServiceError, match=code):
        sampling.supplemental_review_document(*review)


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='requires ffmpeg and ffprobe')
@pytest.mark.parametrize('source', ['testsrc2', 'color=blue'])
def test_real_decode_static_or_incremental_with_clock_bound(tmp_path, source):
    path = tmp_path / 'clip.mp4'
    source += (':' if '=' in source else '=') + 'size=192x108:rate=24:duration=2'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', source, '-c:v', 'mpeg4', str(path)], check=True)
    raw = path.read_bytes()
    notes = [], ['1 秒'], ['c5 至 c6']
    keep, extra = sampling._additional(raw, 48, _grid(48), notes, lambda: None)
    if source.startswith('color'):
        assert extra == {}
    else:
        assert 24 in extra and len(keep) + len(extra) <= 12
        assert all(raw.startswith(b'\xff\xd8') for raw in extra.values())
    with pytest.raises(ServiceError, match='visual_sampling_formal_clock_changed'):
        sampling._additional(raw, 49, _grid(49), notes, lambda: None)
