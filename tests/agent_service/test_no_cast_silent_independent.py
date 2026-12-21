"""Visible performers remain available when audio is silent."""
from agent_service.profiles.video_joint_plan_direction import validate_direction
from test_joint_plan_direction import fixtures


def test_silent_audio_keeps_explicit_visible_performer():
    board, _, _ = fixtures()
    assert board['direction']['lead']
    assert any(shot['actor'] for shot in board['direction']['shots'])
    validate_direction(board, {'allowed_engines': ['canvas'], 'audio_mode': 'silent', 'visual_cast': 'auto'})
