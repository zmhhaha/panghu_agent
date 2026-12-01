"""Strict binding of the existing formal_legacy sampler and review frame schemas.

These are two different retained metadata records for the same image bytes.
Never overwrite ``original`` or claim the requested grid is measured media PTS.
Pillow only verifies already-retained local image bytes; nothing is extracted,
sampled, rendered, transcoded, submitted to a model, or written back.
"""
from copy import deepcopy
import hashlib
import io
import math
import re

MODEL_FIELDS=frozenset({'frame_id','file_name','time_seconds','sha256'})
ORIGINAL_FIELDS=frozenset({'clock_scope','file_name','frame_id','mime','origin','timestamp_seconds'})
SAMPLE_FIELDS=frozenset({'bytes','decoded_mode','decoded_rgba_sha256','frame_id','height','mime',
    'original','pixel_scope','sha256','timestamp_seconds','width'})
CLOCK_SCOPE='requested_decode_grid_not_measured_original_pts'
PIXEL_SCOPE='Pillow_RGBA8_conversion_without_ICC_color_management'
SHA=re.compile(r'[0-9a-f]{64}\Z')
NAME=re.compile(r'frame-[a-z0-9-]{1,64}\.(png|jpg|jpeg)\Z')

def need(value,code):
    if not value:raise RuntimeError(code)

def sha(raw):return hashlib.sha256(raw).hexdigest()

def number(value):return type(value) in {int,float} and math.isfinite(value) and value>=0

def validate_formal_frames(frames,samples,files):
    """Check every ordered image and preserve both original metadata schemas."""
    need(type(frames)is list and type(samples)is list and 1<=len(frames)==len(samples)<=24,
        'formal_legacy_frame_count_changed')
    need(type(files)is dict,'formal_legacy_frame_files_required')
    identities=set();names=set();previous=-1;receipts=[]
    for index,(frame,sample) in enumerate(zip(frames,samples)):
        need(type(frame)is dict and set(frame)==MODEL_FIELDS,'formal_legacy_model_frame_fields_changed')
        need(type(sample)is dict and set(sample)==SAMPLE_FIELDS,'formal_legacy_sampler_frame_fields_changed')
        original=sample['original']
        need(type(original)is dict and set(original)==ORIGINAL_FIELDS,'formal_legacy_original_frame_fields_changed')
        identity,name=frame['frame_id'],frame['file_name']
        need(type(identity)is str and identity and identity not in identities
            and identity==sample['frame_id']==original['frame_id'],'formal_legacy_frame_identity_changed')
        need(type(name)is str and NAME.fullmatch(name) and name not in names
            and name==original['file_name'] and name in files,'formal_legacy_frame_file_changed')
        identities.add(identity);names.add(name)
        need(number(frame['time_seconds']) and number(sample['timestamp_seconds'])
            and number(original['timestamp_seconds']) and frame['time_seconds']>previous
            and frame['time_seconds']==sample['timestamp_seconds']==original['timestamp_seconds'],
            'formal_legacy_frame_time_changed')
        previous=frame['time_seconds']
        mime='image/png' if name.endswith('.png') else 'image/jpeg'
        need(sample['mime']==original['mime']==mime and original['origin']=='decoded_media'
            and original['clock_scope']==CLOCK_SCOPE and sample['pixel_scope']==PIXEL_SCOPE,
            'formal_legacy_frame_semantics_changed')
        raw=files[name]
        need(type(raw)is bytes and 0<len(raw)<=8*1024*1024
            and type(sample['bytes'])is int and sample['bytes']==len(raw),'formal_legacy_frame_bytes_changed')
        need(type(frame['sha256'])is str and SHA.fullmatch(frame['sha256'])
            and type(sample['sha256'])is str and SHA.fullmatch(sample['sha256'])
            and frame['sha256']==sample['sha256']==sha(raw),'formal_legacy_frame_sha256_changed')
        need(all(type(sample[k])is int and sample[k]>0 for k in ('width','height'))
            and sample['width']*sample['height']<=64*1024*1024
            and type(sample['decoded_mode'])is str
            and type(sample['decoded_rgba_sha256'])is str and SHA.fullmatch(sample['decoded_rgba_sha256']),
            'formal_legacy_frame_pixel_metadata_changed')
        from PIL import Image
        try:
            with Image.open(io.BytesIO(raw))as image:
                need(image.format==('PNG'if mime=='image/png'else'JPEG'), 'formal_legacy_frame_mime_changed')
                need((image.width,image.height)==(sample['width'],sample['height']),
                    'formal_legacy_frame_dimensions_changed')
                image.verify()
            with Image.open(io.BytesIO(raw))as image:
                image.load()
                need(image.mode==sample['decoded_mode'],'formal_legacy_frame_mode_changed')
                need(sha(image.convert('RGBA').tobytes())==sample['decoded_rgba_sha256'],
                    'formal_legacy_frame_decoded_pixels_changed')
        except (OSError,ValueError,SyntaxError,Image.DecompressionBombError):
            raise RuntimeError('formal_legacy_retained_image_invalid')from None
        receipts.append(dict(index=index,frame_id=identity,file_name=name,time_seconds=frame['time_seconds'],
            sha256=sample['sha256'],bytes=sample['bytes'],width=sample['width'],height=sample['height'],
            mime=mime,decoded_mode=sample['decoded_mode'],decoded_rgba_sha256=sample['decoded_rgba_sha256'],
            original=deepcopy(original),clock_scope=CLOCK_SCOPE))
    return dict(schema='formal-retained-frame-binding.v1',strategy='formal_legacy',frame_count=len(receipts),
        frames=receipts,original_metadata_preserved=True,uploaded_bytes_unchanged=True,
        requested_grid_is_not_measured_original_pts=True,service_posts=0,new_samples=0,new_models=0)
