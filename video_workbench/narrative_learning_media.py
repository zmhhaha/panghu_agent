"""Bounded Bilibili captions, speech recognition, and visual evidence acquisition."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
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
ASR_WINDOW_SECONDS = 15
_PTS = re.compile(r'\bn:\s*\d+\s+pts:\s*-?\d+\s+pts_time:\s*([-\d.e+]+)')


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
        shots = []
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
            shots = self._shots(video_url, headers, budget, duration)
        if shots:
            source['duration_seconds'] = shots[-1]['end_seconds']
        return dict(source=source, transcript=transcript, shots=shots, transcript_kind=transcript_kind)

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
            count = min(MAX_SCRIPT_FRAMES, math.ceil(duration / 2))
            # Seek close to the end but leave room for the next presentation frame.
            tail = duration - min(duration / 3, max(.5, 2 / (video['fps'] or 1)))
            for index in range(count):
                requested = tail * index / max(1, count - 1)
                target = Path(directory) / f'frame-{index:02d}.png'
                actual, _, _ = self.media._decode(proxy, budget, target, requested, source, None, 'overview')
                if frames and actual == frames[-1]['evidence_time']:
                    continue
                raw, _, _ = self.media._image(target.read_bytes(), 'overview')
                frames.append(dict(id=f'visual-{len(frames) + 1}', evidence_time=actual,
                    frame_sha256=hashlib.sha256(raw).hexdigest(),
                    preview_image='data:image/jpeg;base64,' + base64.b64encode(raw).decode('ascii')))
        source_check(bool(frames), 'narrative_visual_evidence_unavailable', 409)
        # These windows partition the timeline for chapter reconstruction. The
        # measured evidence is the single frame time, not a continuous recording.
        boundaries = [0.0] + [(left['evidence_time'] + right['evidence_time']) / 2
                              for left, right in zip(frames, frames[1:])] + [duration]
        for index, frame in enumerate(frames):
            frame.update(start_seconds=boundaries[index], end_seconds=boundaries[index + 1])
        return frames

    def _shots(self, media_url, headers, budget, duration):
        with tempfile.TemporaryDirectory(prefix='narrative-cuts-', dir=self.media.root) as directory:
            folder = Path(directory)
            with _RangeProxy(self.media.transport, media_url, budget, headers) as proxy:
                probe = self.media._probe(proxy, budget)
                source_check(abs(probe['duration'] - duration) <= 2, 'narrative_video_incomplete', 409)
                output = self.media._run([self.media.ffmpeg, '-nostdin', '-v', 'info', '-threads', '1',
                    '-filter_threads', '1', '-protocol_whitelist', 'http,tcp', '-format_whitelist', 'mov,matroska,webm',
                    '-rw_timeout', '20000000', *self.media._demuxer_options(proxy), '-i', proxy.url,
                    '-map', '0:v:0', '-an', '-sn', '-dn',
                    '-vf', r"scale=320:-2,select=eq(n\,0)+gt(scene\,0.30),showinfo",
                    '-fps_mode', 'passthrough', '-q:v', '5', '-threads:v', '1', '-frames:v', str(MAX_SHOTS + 1),
                    str(folder / 'shot-%03d.jpg')], budget, proxy)
            images = sorted(folder.glob('shot-*.jpg'))
            times = [float(match) for match in _PTS.findall(output.stderr.decode('utf-8', errors='replace'))]
            source_check(len(images) == len(times) and bool(images), 'narrative_cut_evidence_unavailable', 409)
            source_check(len(images) <= MAX_SHOTS, 'narrative_shot_limit', 413)
            shots = []
            for index, (start, end, image) in enumerate(zip(times, times[1:] + [probe['duration']], images), 1):
                raw = image.read_bytes()
                source_check(raw.startswith(b'\xff\xd8\xff') and len(raw) <= 125 * 1024
                             and 0 <= start < end, 'narrative_cut_evidence_invalid', 409)
                shots.append(dict(id=f'shot-{index}', start_seconds=start, end_seconds=end,
                    evidence_time=start, frame_sha256=hashlib.sha256(raw).hexdigest(),
                    preview_image='data:image/jpeg;base64,' + base64.b64encode(raw).decode('ascii')))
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
