import shutil
import subprocess

import pytest

from video_workbench.formal_timeline_sampling import _frame_selector
from video_workbench.visual_sampling import MAX_FRAMES


@pytest.mark.parametrize('count', [1, 16, 17, 100, 131, 225, MAX_FRAMES])
def test_selector_bounds_expression_depth_and_preserves_indices(count):
    indices = [i * 17 for i in range(count)]
    selector = _frame_selector(indices)
    groups = selector[1:-1].split(')+(')
    assert len(groups) <= 16
    assert all(len(group.split('+')) <= 16 for group in groups)
    assert '+'.join(groups) == '+'.join(r'eq(n\,%d)' % i for i in indices)


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='requires ffmpeg')
def test_ffmpeg_decodes_exactly_the_requested_frames_at_full_budget():
    # Give every frame a unique two-byte identity so duplicates cannot hide gaps.
    frames = [i.to_bytes(2, 'little') * 8 for i in range(4501)]
    indices = [i * 4500 // (MAX_FRAMES - 1) for i in range(MAX_FRAMES)]
    result = subprocess.run([
        'ffmpeg', '-v', 'error', '-nostdin', '-f', 'rawvideo', '-pixel_format', 'gray',
        '-video_size', '4x4', '-framerate', '24', '-i', 'pipe:0',
        '-vf', 'select=' + _frame_selector(indices), '-fps_mode', 'passthrough',
        '-threads', '1', '-f', 'rawvideo', 'pipe:1',
    ], input=b''.join(frames), capture_output=True, check=True, timeout=30)
    assert result.stdout == b''.join(frames[i] for i in indices)
