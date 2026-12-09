"""The real planner prompt must deliver its strict spatial schema to the model."""
import json

import pytest

from agent_service.contracts import ServiceError
from agent_service.mixed_rendering_contract import validate_rendering_choices
from agent_service.profiles.video_joint_plan_mixed import VideoJointPlanMixedProfile
from agent_service.spatial_rendering_contract import FEATURES


def test_real_planner_prompt_supplies_complete_usable_spatial_option_vocabulary():
    prompt=VideoJointPlanMixedProfile().build_prompt({'input_sha256':'a'*64})
    assert 'preserve_script' not in prompt
    begin='\nAPP-FROZEN-MIXED-RENDERING-GUIDANCE\n'
    end='\nEND-APP-FROZEN-MIXED-RENDERING-GUIDANCE\n'
    assert prompt.count(begin)==prompt.count(end)==1
    guidance=json.loads(prompt.split(begin,1)[1].split(end,1)[0])
    option=guidance['option_guidance']
    assert option['space_modes']==['planar','layered','geometric']
    assert option['camera_modes']==['static','animated']
    assert set(option['features'])==FEATURES
    assert 'contain only those feature enum values' in prompt
    assert 'does not grant any runtime capability' in prompt
    for engine in option['engines']:
        intent=dict(schema=option['intent_schema'],engine=engine,
            space_mode='geometric' if engine=='three' else 'planar',camera_mode='static',
            required_features=['form','scale','coverage'],optional_features=[],
            quality={'structural_errors':'block','optional_degradation':'declared'})
        choices=dict(schema=guidance['choices_schema'],preferred_engine=engine,options=[intent])
        assert validate_rendering_choices(choices)==choices


@pytest.mark.parametrize('feature',['canvas2d_radial_pulse','svg_text','shared_timeline','frame_aligned_peak'])
def test_drawing_technique_names_remain_invalid_in_structured_feature_fields(feature):
    intent=dict(schema='video.spatial-rendering-intent.v1',engine='canvas',
        space_mode='planar',camera_mode='static',required_features=[feature],optional_features=[],
        quality={'structural_errors':'block','optional_degradation':'declared'})
    with pytest.raises(ServiceError,match='spatial_rendering_feature_unknown'):
        validate_rendering_choices(dict(schema='video.rendering-choices.v1',
            preferred_engine='canvas',options=[intent]))


def test_unoffered_spatial_mode_remains_invalid():
    intent=dict(schema='video.spatial-rendering-intent.v1',engine='three',
        space_mode='spatial',camera_mode='animated',required_features=['form'],optional_features=[],
        quality={'structural_errors':'block','optional_degradation':'declared'})
    with pytest.raises(ServiceError,match='spatial_rendering_intent_invalid'):
        validate_rendering_choices(dict(schema='video.rendering-choices.v1',
            preferred_engine='three',options=[intent]))
