"""Binary film handoff. The source release and hardware execution receipt are distinct."""
from fractions import Fraction
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile

from agent_service.contracts import ServiceError, canonical_bytes, digest
from .hyperframes_film_limits import film_frame_range
from .media import MAX_VIDEO_BYTES

MAGIC = b'PGFILM1\n'
MAX_HEADER = 65536
SHA = re.compile('[a-f0-9]{64}')


def check(ok):
    if not ok:
        raise ServiceError('gpu_render_result_invalid', 409)


def _binding(metadata):
    return digest({k: v for k, v in metadata.items() if k != 'film_export'} |
                  {'film_export': {k: v for k, v in metadata['film_export'].items()
                                   if k != 'job_result_sha256'}})


def validate_provenance(metadata, device_id):
    info = metadata.get('gpu_provenance')
    check(type(info) is dict and set(info) == {'schema', 'gpu', 'chromium', 'encoder', 'device_id',
          'binaries_sha256', 'stability_sha256', 'frame_inventory_sha256', 'fingerprint'})
    check(info['schema'] == 'video.gpu-film.v1' and info['device_id'] == device_id == 'gpu2070super'
          and info['encoder'] == 'h264_nvenc' and type(info['gpu']) is str and len(info['gpu']) <= 512
          and 'RTX 2070 SUPER' in info['gpu'] and 'Direct3D11' in info['gpu']
          and 'swiftshader' not in info['gpu'].lower()
          and type(info['chromium']) is str and re.fullmatch(r'[0-9.]{5,40}', info['chromium']))
    for key in ('binaries_sha256', 'stability_sha256', 'frame_inventory_sha256'):
        check(type(info[key]) is str and SHA.fullmatch(info[key]))
    check(info['fingerprint'] == digest({k: v for k, v in info.items() if k not in
          ('fingerprint', 'frame_inventory_sha256', 'stability_sha256')}))
    elapsed = metadata.get('elapsed_seconds')
    check(type(elapsed) in (int, float) and math.isfinite(elapsed) and elapsed > 0
          and metadata['film_export']['job_result_sha256'] == _binding(metadata))


def pack_result(snapshot, exported, elapsed, device_id):
    receipt, capture = exported.receipt, exported.capture
    media, device = receipt['media'], capture['device']
    stats = capture['gpu_stability']
    n = receipt['clock']['frame_count'] + 3
    extra = stats.get('settle_screenshots', 0)
    check(type(extra) is int and 0 <= extra <= 2*n and extra % 2 == 0
          and media['full_decode_passed'] and media['starts_at_zero']
          and stats['schema'] == 'video.gpu-film-stability.v1'
          and stats['compared_frames'] == n and stats['screenshots'] == 2*n + extra
          and stats['full_dwell_ms'] == 100 and 4 <= stats['full_dwell_frames'] <= n
          and stats['next_paint_frames'] == n - stats['full_dwell_frames'])
    proof = dict(schema='video.gpu-film.v1', device_id=device_id, gpu=device['gpu'],
                 chromium=device['chromium'], encoder=device['encoder'], binaries_sha256=digest(receipt['binaries']))
    proof.update(fingerprint=digest(proof), stability_sha256=digest(capture['gpu_stability']),
                 frame_inventory_sha256=capture['storage']['frame_inventory_sha256'])
    narration = exported.audio_mix['contains_narration']
    duration = receipt['clock']['frame_count'] / 24
    export = {k: receipt[k] for k in ('bundle_sha256', 'film_sha256', 'project_manifest_sha256',
              'concatenated_scene_videos', 'clock', 'capture_sha256', 'audio_mix_sha256', 'frame_window')
              if k in receipt}
    export['export_receipt_sha256'] = receipt['sha256']
    if 'production_timeline_sha256' in snapshot:
        export['production_timeline_sha256'] = snapshot['production_timeline_sha256']
    metadata = dict(bytes=media['bytes'], sha256=media['sha256'], snapshot_sha256=snapshot['sha256'],
        runtime_fingerprint=snapshot['runtime_fingerprint'], gpu_provenance=proof,
        visual_mode='hyperframes-film', quality='draft', video_codec='h264', audio_codec='aac',
        silent=not narration, contains_narration=narration, subtitles=False, audio_sample_rate=48000,
        audio_channels=2, width=media['width'], height=media['height'], fps=24, duration_seconds=duration,
        expected_duration_seconds=duration, elapsed_seconds=elapsed, film_export=export)
    export['job_result_sha256'] = _binding(metadata)
    _validate(metadata, snapshot, device_id, exported.data)
    header = canonical_bytes(metadata)
    check(len(header) <= MAX_HEADER)
    return MAGIC + len(header).to_bytes(4, 'big') + header + exported.data


def _validate(metadata, snapshot, device_id, raw):
    from .film_render_adapter import validate_film_render_result
    validate_film_render_result(metadata, snapshot, runtime_fingerprint=snapshot['runtime_fingerprint'],
                                gpu_device_id=device_id)
    check(len(raw) == metadata['bytes'] and sha256(raw).hexdigest() == metadata['sha256']
          and raw[4:8] == b'ftyp')


def _probe(raw, snapshot):
    """Independently inspect the returned container before publishing any bytes."""
    count = len(film_frame_range(snapshot['clock']['frame_count'], snapshot.get('frame_window')))
    with tempfile.TemporaryDirectory(prefix='gpu-film-probe-') as folder:
        video = Path(folder) / 'film.mp4'
        video.write_bytes(raw)
        probe = subprocess.run(['ffprobe', '-v', 'error', '-protocol_whitelist', 'file', '-f', 'mov',
            '-show_entries', 'stream=codec_type,codec_name,width,height,nb_frames,avg_frame_rate,'
            'time_base,duration_ts,start_time,sample_rate,channels,pix_fmt', '-of', 'json', str(video)],
            capture_output=True, stdin=subprocess.DEVNULL, timeout=45, check=True)
    check(len(probe.stdout) <= MAX_HEADER)
    v, a = json.loads(probe.stdout)['streams']
    check(v['codec_name'] == 'h264' and v['pix_fmt'] == 'yuv420p' and v['width'] == snapshot['width']
          and v['height'] == snapshot['height'] and int(v['nb_frames']) == count
          and Fraction(v['avg_frame_rate']) == 24 and a['codec_name'] == 'aac'
          and a['channels'] == 2 and int(a['sample_rate']) == 48000)
    for stream in (v, a):
        check(Fraction(stream['start_time']) == 0
              and Fraction(stream['time_base']) * stream['duration_ts'] == Fraction(count, 24))


def verify_result(snapshot, packet, device_id):
    try:
        check(packet.startswith(MAGIC) and len(packet) <= MAX_HEADER + MAX_VIDEO_BYTES + 12)
        size = int.from_bytes(packet[8:12], 'big')
        check(0 < size <= MAX_HEADER and size + 12 < len(packet))
        metadata = json.loads(packet[12:12 + size])
        check(canonical_bytes(metadata) == packet[12:12 + size])
        raw = packet[12 + size:]
        _validate(metadata, snapshot, device_id, raw)
        _probe(raw, snapshot)
        return metadata, raw
    except (ServiceError, ValueError, KeyError, TypeError, OSError, RecursionError, ArithmeticError, subprocess.SubprocessError):
        raise ServiceError('gpu_render_result_invalid', 409) from None
