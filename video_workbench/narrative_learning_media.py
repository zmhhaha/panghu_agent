"""Bounded Bilibili captions, speech recognition, and visual evidence acquisition."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import math
import os
from pathlib import Path
import re
import tempfile
import threading
from urllib.parse import urlencode, urlsplit
import wave

from agent_service.contracts import ServiceError
from .alignment_zipformer import MODEL, _asset_paths
from .remote_reference_media import _Budget, _RangeProxy, _url, normalize_source_url

MAX_SECONDS = 3600
MAX_SHOTS = 180
MAX_SCRIPT_FRAMES = 16
MAX_CUT_PEAKS = MAX_SHOTS * 4
MAX_CUT_IMAGE_BYTES = 2 * 1024 * 1024
MIN_SCENE_SCORE = .20
STRONG_SCENE_SCORE = .30
CUT_PEAK_WINDOW = .12
ASR_WINDOW_SECONDS = 15
_PTS = re.compile(r'\bn:\s*\d+\s+pts:\s*-?\d+\s+pts_time:\s*([-\d.e+]+)')
_SCENE_SCORES = re.compile(
    r'frame:\d+\s+pts:-?\d+\s+pts_time:([-\d.e+]+)\s+lavfi\.scene_score=([\d.]+)')


def source_check(condition, code, status=422):
    if not condition:
        raise ServiceError(code, status)


def _public_track(url, domains):
    if not isinstance(url, str):
        return None
    if url.startswith('//'):
        url = 'https:' + url
    if url.startswith('http://'):
        url = 'https://' + url.removeprefix('http://')
    try:
        url = _url(url)
    except ServiceError:
        return None
    host = urlsplit(url).hostname
    return url if any(host == domain or host.endswith('.' + domain) for domain in domains) else None


def _audio_track_url(audio):
    domains = ('bilivideo.com', 'bilivideo.cn', 'bilivideo.net', 'hdslb.com', 'akamaized.net')
    tracks = [track for track in audio if isinstance(track, dict)] if isinstance(audio, list) else []
    for track in tracks:
        url = _public_track(track.get('baseUrl', track.get('base_url')), domains)
        if url is not None:
            return url
    for track in tracks:
        backups = track.get('backupUrl', track.get('backup_url'))
        if isinstance(backups, list):
            for backup in backups[:7]:
                url = _public_track(backup, domains)
                if url is not None:
                    return url
    return None


def _sample_schedule(duration, fps):
    count = min(MAX_SCRIPT_FRAMES, math.ceil(duration / 2))
    # Leave enough room to decode a frame after seeking near the end.
    tail = duration - min(duration / 3, max(.5, 2 / (fps or 1)))
    return count, tail / max(1, count - 1)


def _frame_evidence(identity, seconds, raw):
    return dict(id=identity, evidence_time=seconds, frame_sha256=hashlib.sha256(raw).hexdigest(),
                preview_image='data:image/jpeg;base64,' + base64.b64encode(raw).decode('ascii'))


def _sample_windows(frames, duration):
    source_check(bool(frames), 'narrative_visual_evidence_unavailable', 409)
    # The time windows organize the sampled frames. The timestamp is the observation.
    boundaries = [0.0] + [(left['evidence_time'] + right['evidence_time']) / 2
                          for left, right in zip(frames, frames[1:])] + [duration]
    for index, frame in enumerate(frames):
        frame.update(start_seconds=boundaries[index], end_seconds=boundaries[index + 1])
    return frames


def _cut_peaks(rows):
    """Keep the opening frame and the strongest peak of each brief transition."""
    selected = [rows[0]]
    peak = None
    previous_time = None
    for frame in rows[1:]:
        moment, score, _ = frame
        if peak is None or moment - previous_time > CUT_PEAK_WINDOW:
            if peak is not None:
                selected.append(peak)
            peak = frame
        elif score > peak[1]:
            peak = frame
        previous_time = moment
    if peak is not None:
        selected.append(peak)
    return selected


def _limit_cut_peaks(rows):
    if len(rows) <= MAX_SHOTS:
        return rows
    strong = [row for row in rows[1:] if row[1] >= STRONG_SCENE_SCORE]
    source_check(len(strong) < MAX_SHOTS, 'narrative_shot_limit', 413)
    weak = [row for row in rows[1:] if row[1] < STRONG_SCENE_SCORE]
    weak.sort(key=lambda row: (-row[1], row[0]))
    selected = [rows[0], *strong, *weak[:MAX_SHOTS - len(strong) - 1]]
    return sorted(selected, key=lambda row: row[0])


def _compact_cut_image(raw, maximum):
    from PIL import Image

    with Image.open(io.BytesIO(raw)) as image:
        image = image.convert('RGB')
        for quality in (70, 50, 30, 15):
            output = io.BytesIO()
            image.save(output, format='JPEG', quality=quality)
            raw = output.getvalue()
            if len(raw) <= maximum:
                return raw
    raise ServiceError('remote_reference_frame_too_large', 413)


class BilibiliNarrativeSource:
    def __init__(self, media, recognizer=None):
        self.media = media
        self.recognizer = recognizer

    def acquire(self, domain, url, *, deadline_at=None):
        url = normalize_source_url(url)
        source_check(urlsplit(url).hostname == 'www.bilibili.com', 'narrative_source_bilibili_required')
        budget = _Budget(deadline_at, max_bytes=self.media.max_fetch_bytes)
        descriptor, video_url, headers, cid, audio = self.media._bilibili(url, budget, include_tracks=True)
        duration = descriptor['duration_seconds']
        source_check(0 < duration <= MAX_SECONDS, 'narrative_source_duration_unsupported', 413)
        source = dict(url=descriptor['source_url'], request_url=url, title=descriptor['title'], duration_seconds=duration,
                      source_id=descriptor['source_id'], source_snapshot_sha256=descriptor['source_snapshot_sha256'])
        transcript, transcript_kind = [], None
        shots, visual_samples = [], []
        if domain == 'script':
            try:
                transcript, transcript_kind = self._transcript(descriptor, cid, audio, headers, budget)
            except ServiceError as error:
                if error.code not in {'narrative_source_no_audio', 'narrative_source_no_speech'}:
                    raise
            if not transcript:
                transcript_kind = None
                shots = self._script_frames(descriptor, video_url, headers, budget)
        elif domain == 'storyboard':
            shots, visual_samples = self._storyboard_frames(descriptor, video_url, headers, budget)
        if shots:
            source['duration_seconds'] = shots[-1]['end_seconds']
        return dict(source=source, transcript=transcript, shots=shots, transcript_kind=transcript_kind,
                    visual_samples=visual_samples)

    def _sample_source(self, source, times, deadline_at):
        descriptor = self.media.describe(source['url'], deadline_at=deadline_at)
        source_check(descriptor['source_snapshot_sha256'] == source['source_snapshot_sha256'],
                     'remote_reference_source_changed', 409)
        return self.media.observe(descriptor, times=times, quality='overview', deadline_at=deadline_at)

    def illustrate_storyboard(self, source, baseline, *, deadline_at=None):
        times = [shot['evidence_time'] for shot in baseline]
        observed = self._sample_source(source, times, deadline_at)
        by_id = {frame['frame_id']: frame for frame in observed['frames']}
        for shot, request in zip(baseline, observed['coverage']['requests'], strict=True):
            frame = by_id[request['frame_id']]
            shot.update(preview_image='data:image/jpeg;base64,' + base64.b64encode(frame['content']).decode('ascii'),
                        evidence_time=frame['actual_pts'], frame_sha256=frame['sha256'])

    def motion_window(self, source, start, end, *, deadline_at=None):
        """Decode a bounded, silent, source-clock window from the original video track."""
        url = normalize_source_url(source['url'])
        source_check(urlsplit(url).hostname == 'www.bilibili.com', 'narrative_source_bilibili_required')
        source_check(0 <= start < end <= source['duration_seconds'] and end - start <= 6.001,
                     'narrative_validation_excerpt_invalid')
        budget = _Budget(deadline_at, max_bytes=self.media.max_fetch_bytes)
        descriptor, video, headers, _, _ = self.media._bilibili(url, budget, include_tracks=True)
        source_check(descriptor['source_snapshot_sha256'] == source.get('source_snapshot_sha256'),
                     'remote_reference_source_changed', 409)
        with tempfile.TemporaryDirectory(prefix='storyboard-motion-', dir=self.media.root) as directory:
            folder = Path(directory)
            with _RangeProxy(self.media.transport, video, budget, headers) as proxy:
                metadata = self.media._probe(proxy, budget)
                source_check(abs(metadata['duration'] - source['duration_seconds']) <= 2,
                             'narrative_video_incomplete', 409)
                source_check(all(metadata['selected'][k] == descriptor[k] for k in ('width', 'height')),
                             'remote_reference_quality_changed', 409)
                filters = (f'trim=start={start:.6f}:end={end:.6f},'
                           'scale=288:180:force_original_aspect_ratio=decrease:force_divisible_by=2,showinfo')
                output = self.media._run([self.media.ffmpeg, '-nostdin', '-v', 'info', '-threads', '1',
                    '-filter_threads', '1', '-protocol_whitelist', 'http,tcp',
                    '-format_whitelist', 'mov,matroska,webm', '-rw_timeout', '20000000',
                    '-ss', str(start), '-t', str(end-start+.25), '-copyts',
                    *self.media._demuxer_options(proxy), '-i', proxy.url, '-map', '0:v:0',
                    '-vf', filters, '-an', '-sn', '-dn', '-fps_mode', 'passthrough', '-q:v', '5',
                    '-threads:v', '1', '-frames:v', '361', str(folder/'frame-%04d.jpg')], budget, proxy)
            log = output.stderr.decode(errors='replace')
            clocks = re.findall(r'config in time_base:\s*(\d+)/(\d+)', log)
            ticks = re.findall(r'\bn:\s*\d+\s+pts:\s*(-?\d+)\s+pts_time:', log)
            paths = sorted(folder.glob('frame-*.jpg'))
            source_check(len(clocks) == 1 and int(clocks[0][1]) > 0 and len(paths) == len(ticks)
                         and 1 <= len(paths) <= 360, 'narrative_motion_capture_invalid', 409)
            num, den = map(int, clocks[0])
            times = [int(tick) * num / den for tick in ticks]
            source_check(start-.000001 <= times[0] <= times[-1] < end+.000001
                         and all(a < b for a, b in zip(times, times[1:])),
                         'narrative_motion_capture_invalid', 409)
            return [(t, path.read_bytes()) for t, path in zip(times, paths, strict=True)]

    def observe_tutorial(self, source, cues, *, deadline_at=None):
        times = sorted({round(cue['start_seconds'] + fraction * (cue['end_seconds'] - cue['start_seconds']), 6)
                        for cue in cues for fraction in (1 / 3, 2 / 3)})
        observed = self._sample_source(source, times, deadline_at)
        frames = []
        for frame in observed['frames']:
            time = frame['actual_pts']
            allowed = [cue['id'] for cue in cues if cue['start_seconds'] <= time < cue['end_seconds']]
            raw = frame['content']
            if allowed and raw.startswith(b'\xff\xd8\xff'):
                frames.append(dict(id=frame['frame_id'], evidence_time=time, speech_ids=allowed,
                    frame_sha256=hashlib.sha256(raw).hexdigest(),
                    preview_image='data:image/jpeg;base64,' + base64.b64encode(raw).decode('ascii')))
        return frames

    def _captions(self, descriptor, cid, budget):
        identity = descriptor['source_id'].split(':')[1]
        query = urlencode(dict(bvid=identity, cid=cid))
        for path in ('/x/player/v2', '/x/player/wbi/v2'):
            try:
                response = self.media._json('https://api.bilibili.com' + path + '?' + query, budget)
            except ServiceError as error:
                if error.code not in {'remote_reference_access_required', 'remote_reference_source_unavailable'}:
                    raise
                continue
            data = response.get('data')
            subtitle = data.get('subtitle') if isinstance(data, dict) else None
            tracks = subtitle.get('subtitles') if isinstance(subtitle, dict) else None
            tracks = [track for track in tracks if isinstance(track, dict)] if isinstance(tracks, list) else []
            tracks.sort(key=lambda track: (not str(track.get('lan', '')).removeprefix('ai-').startswith('zh'),
                                           str(track.get('lan', '')).startswith('ai-')))
            for track in tracks[:4]:
                url = _public_track(track.get('subtitle_url'), ('hdslb.com', 'bilibili.com'))
                if not url:
                    continue
                try:
                    document = self.media._json(url, budget)
                except ServiceError as error:
                    if error.code not in {'remote_reference_access_required', 'remote_reference_source_unavailable'}:
                        raise
                    continue
                if isinstance(document.get('body'), list):
                    lines = [dict(start_seconds=row.get('from'), end_seconds=row.get('to'), text=row.get('content'))
                             for row in document['body'] if isinstance(row, dict)]
                    result = _validate_transcript(lines, descriptor['duration_seconds'])
                    if result:
                        kind = 'platform_auto_captions' if str(track.get('lan', '')).startswith('ai-') else 'platform_captions'
                        return result, kind
        return [], None

    def _transcript(self, descriptor, cid, audio, headers, budget):
        transcript, kind = self._captions(descriptor, cid, budget)
        if transcript:
            return transcript, kind
        url = _audio_track_url(audio)
        source_check(url is not None, 'narrative_source_no_audio')
        source_check(self.recognizer is not None, 'narrative_transcription_unavailable', 503)
        with tempfile.TemporaryDirectory(prefix='narrative-audio-', dir=self.media.root) as directory:
            wav_path = Path(directory) / 'audio.wav'
            duration = descriptor['duration_seconds']
            with _RangeProxy(self.media.transport, url, budget, headers) as proxy:
                self.media._run([self.media.ffmpeg, '-nostdin', '-v', 'error', '-threads', '1',
                    '-protocol_whitelist', 'http,tcp', '-format_whitelist', 'mov,matroska,webm',
                    '-rw_timeout', '20000000', *self.media._demuxer_options(proxy), '-i', proxy.url,
                    '-map', '0:a:0', '-vn', '-sn', '-dn', '-ac', '1', '-ar', '16000', '-c:a', 'pcm_s16le',
                    '-t', str(duration + 1), str(wav_path)], budget, proxy)
            with wave.open(str(wav_path), 'rb') as source:
                seconds = source.getnframes() / source.getframerate()
                source_check(abs(seconds - duration) <= 2, 'narrative_audio_incomplete', 409)
            lines = self.recognizer.transcribe(wav_path, deadline_at=budget.deadline_at)
        return _validate_transcript(lines, duration), 'automatic_speech_recognition'

    def _script_frames(self, descriptor, video_url, headers, budget):
        frames = []
        with (tempfile.TemporaryDirectory(prefix='narrative-visual-', dir=self.media.root) as directory,
              _RangeProxy(self.media.transport, video_url, budget, headers) as proxy):
            probe = self.media._probe(proxy, budget)
            duration = probe['duration']
            source_check(abs(duration - descriptor['duration_seconds']) <= 2, 'narrative_video_incomplete', 409)
            source_check(0 < duration <= MAX_SECONDS, 'narrative_source_duration_unsupported', 413)
            video = probe['selected']
            source_check(video['width'] == descriptor['width'] and video['height'] == descriptor['height'],
                         'remote_reference_quality_changed', 409)
            source = dict(descriptor, duration_seconds=duration)
            count, step = _sample_schedule(duration, video['fps'])
            for index in range(count):
                requested = step * index
                target = Path(directory) / f'frame-{index:02d}.png'
                actual, _, _ = self.media._decode(proxy, budget, target, requested, source, None, 'overview')
                if frames and actual == frames[-1]['evidence_time']:
                    continue
                raw, _, _ = self.media._image(target.read_bytes(), 'overview')
                frames.append(_frame_evidence(f'visual-{len(frames) + 1}', actual, raw))
        return _sample_windows(frames, duration)

    def _storyboard_frames(self, descriptor, video_url, headers, budget):
        with tempfile.TemporaryDirectory(prefix='narrative-cuts-', dir=self.media.root) as directory:
            folder = Path(directory)
            with _RangeProxy(self.media.transport, video_url, budget, headers) as proxy:
                probe = self.media._probe(proxy, budget)
                duration = probe['duration']
                source_check(abs(duration - descriptor['duration_seconds']) <= 2, 'narrative_video_incomplete', 409)
                source_check(0 < duration <= MAX_SECONDS, 'narrative_source_duration_unsupported', 413)
                video = probe['selected']
                source_check(video['width'] == descriptor['width'] and video['height'] == descriptor['height'],
                             'remote_reference_quality_changed', 409)
                count, step = _sample_schedule(duration, video['fps'])
                # Scan both branches from a single decode and retain a bounded set of images.
                filters = (
                    '[0:v:0]split=2[cut_source][sample_source];'
                    '[cut_source]scale=320:-2,'
                    f"select='lt(selected_n,{MAX_CUT_PEAKS + 1})*(eq(n,0)+gt(scene,{MIN_SCENE_SCORE}))',"
                    'metadata=mode=print:key=lavfi.scene_score:file=-:direct=1[cuts];'
                    f"[sample_source]select='lt(selected_n,{count})*(eq(n,0)+gte(t,selected_n*{step:.9f}))',"
                    "scale='min(640,iw)':'min(480,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,"
                    'showinfo[samples]'
                )
                output_options = ['-an', '-sn', '-dn', '-fps_mode', 'passthrough', '-q:v', '5', '-threads:v', '1']
                output = self.media._run([self.media.ffmpeg, '-nostdin', '-v', 'info', '-threads', '1',
                    '-filter_complex_threads', '1', '-protocol_whitelist', 'http,tcp',
                    '-format_whitelist', 'mov,matroska,webm',
                    '-rw_timeout', '20000000', *self.media._demuxer_options(proxy), '-i', proxy.url,
                    '-filter_complex', filters,
                    '-map', '[cuts]', *output_options, str(folder / 'cut-%03d.jpg'),
                    '-map', '[samples]', *output_options, str(folder / 'sample-%03d.jpg')], budget, proxy)
            shots = self._selected_cuts(folder, output.stdout, duration)
            samples = []
            longest_shot = max(shot['end_seconds'] - shot['start_seconds'] for shot in shots)
            if len(shots) <= 3 or longest_shot > max(45, duration / 4):
                frames = sorted(folder.glob('sample-*.jpg'))
                times = [float(match) for match in _PTS.findall(output.stderr.decode('utf-8', errors='replace'))]
                source_check(len(frames) == len(times) and 0 < len(frames) <= count
                             and 0 <= times[0] <= times[-1] < duration
                             and all(left < right for left, right in zip(times, times[1:])),
                             'narrative_visual_evidence_unavailable', 409)
                for index, (time, path) in enumerate(zip(times, frames, strict=True), 1):
                    raw, _, _ = self.media._image(path.read_bytes(), 'overview')
                    samples.append(_frame_evidence(f'sample-{index}', time, raw))
                samples = _sample_windows(samples, duration)
            return shots, samples

    @staticmethod
    def _selected_cuts(folder, metadata, duration):
        peaks = [(float(time), float(score)) for time, score in
                 _SCENE_SCORES.findall(metadata.decode('utf-8', errors='replace'))]
        images = sorted(folder.glob('cut-*.jpg'))
        source_check(len(images) == len(peaks) and bool(images), 'narrative_cut_evidence_unavailable', 409)
        source_check(len(peaks) <= MAX_CUT_PEAKS, 'narrative_shot_limit', 413)
        cut_rows = _limit_cut_peaks(_cut_peaks([(time, score, image) for (time, score), image in
                                               zip(peaks, images, strict=True)]))
        shot_ends = [time for time, _, _ in cut_rows[1:]] + [duration]
        max_frame_bytes = min(125 * 1024, MAX_CUT_IMAGE_BYTES // len(cut_rows))
        shots = []
        for index, ((start, score, image), end) in enumerate(zip(cut_rows, shot_ends, strict=True), 1):
            raw = image.read_bytes()
            source_check(raw.startswith(b'\xff\xd8\xff') and 0 <= start < end, 'narrative_cut_evidence_invalid', 409)
            if len(raw) > max_frame_bytes:
                raw = _compact_cut_image(raw, max_frame_bytes)
            shot = dict(_frame_evidence(f'shot-{index}', start, raw), start_seconds=start, end_seconds=end)
            if index > 1:
                shot.update(cut_score=score, cut_confidence='strong' if score >= STRONG_SCENE_SCORE else 'weak')
            shots.append(shot)
        return shots


def _validate_transcript(lines, duration):
    result = []
    for row in lines:
        start, end, text = row.get('start_seconds'), row.get('end_seconds'), row.get('text')
        if (type(start) not in {int, float} or type(end) not in {int, float}
                or not 0 <= start < end <= duration + 0.5 or not isinstance(text, str)
                or not text.strip() or len(text) > 4000):
            continue
        if start < duration:
            result.append(dict(start_seconds=start, end_seconds=min(duration, end), text=text.strip(),
                               needs_review=bool(row.get('needs_review'))))
    result.sort(key=lambda row: (row['start_seconds'], row['end_seconds']))
    source_check(len(result) <= 4000 and sum(len(row['text']) for row in result) <= 140_000,
                 'narrative_transcript_limit', 413)
    for index, row in enumerate(result, 1):
        row['id'] = f'speech-{index}'
    return result


class ZipformerNarrativeASR:
    """Use real CTC speech decoding on bounded windows of verified local assets."""

    def __init__(self, model_dir):
        source_check(importlib.util.find_spec('sherpa_onnx') is not None, 'narrative_transcription_runtime_unavailable', 503)
        self.model_dir = model_dir
        self.state = threading.local()

    @classmethod
    def from_env(cls):
        directory = os.environ.get('NARRATIVE_ASR_MODEL_DIR')
        return cls(directory) if directory else None

    def _recognizer(self):
        if not hasattr(self.state, 'recognizer'):
            import sherpa_onnx
            assets = _asset_paths(self.model_dir)
            self.state.recognizer = sherpa_onnx.OfflineRecognizer.from_zipformer_ctc(
                model=str(assets['model.int8.onnx']), tokens=str(assets['tokens.txt']),
                num_threads=2, sample_rate=16000, feature_dim=80, decoding_method='greedy_search')
        return self.state.recognizer

    def transcribe(self, wav_path, *, deadline_at):
        import numpy as np
        budget = _Budget(deadline_at)
        recognizer = self._recognizer()
        rows = []
        with wave.open(str(wav_path), 'rb') as wav:
            source_check((wav.getframerate(), wav.getsampwidth(), wav.getnchannels()) == (16000, 2, 1),
                         'narrative_audio_format_invalid', 409)
            while True:
                budget.remaining()
                offset = wav.tell() / 16000
                pcm = wav.readframes(ASR_WINDOW_SECONDS * 16000)
                if not pcm:
                    break
                stream = recognizer.create_stream()
                stream.accept_waveform(16000, np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768)
                recognizer.decode_stream(stream)
                text = stream.result.text.replace('<unk>', '［听不清］').strip()
                if text.replace('［听不清］', '').strip():
                    # The seek window is measured in PCM samples and remains
                    # valid even when the recognizer omits token time spans.
                    rows.append(dict(start_seconds=offset, end_seconds=offset + len(pcm) / 32000,
                                     text=text, needs_review=True))
        return rows
