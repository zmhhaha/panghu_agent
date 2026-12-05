"""Collect playable and measured evidence from a bounded video source."""
from array import array
import hashlib
import json
import math
from pathlib import Path
import re
import sys
import tempfile
from types import SimpleNamespace
from urllib.parse import urlsplit
import wave

from agent_service.contracts import ServiceError

from .narrative_learning_media import MAX_SECONDS, _audio_track_url, _validate_transcript, source_check
from .remote_reference_media import _Budget, _RangeProxy, normalize_source_url


SOUND_TARGETS = frozenset({'narration', 'music', 'sound_effects'})
WINDOW_SECONDS = 12
MAX_WINDOW_SECONDS = 60
MAX_WINDOWS = 4
SAMPLE_RATE = 48000
LEVEL_INTERVAL = 0.1
QUIET_DBFS = -45
_LOCAL = SimpleNamespace(error=None)
_FRAME_PTS = re.compile(r'\bpts_time:(-?\d+(?:\.\d+)?)')


def _windows(duration, sample_seconds=WINDOW_SECONDS):
    if sample_seconds == WINDOW_SECONDS:
        count = min(MAX_WINDOWS, math.ceil(duration / WINDOW_SECONDS))
        length = min(WINDOW_SECONDS, duration / count)
    else:
        count = min(MAX_WINDOWS, max(1, math.floor(duration / sample_seconds)))
        length = min(sample_seconds, duration)
    if count == 1:
        return [(0, length)]
    return [(round(start, 6), round(start + length, 6)) for start in
            ((duration - length) * index / (count - 1) for index in range(count))]


def _dbfs(amplitude):
    return round(20 * math.log10(max(amplitude / 32768, 1e-6)), 1)


def _measure(wav_path, start):
    with wave.open(str(wav_path), 'rb') as source:
        channels = source.getnchannels()
        sample_rate = source.getframerate()
        duration = source.getnframes() / sample_rate
        block_size = round(sample_rate * LEVEL_INTERVAL)
        peak, total_energy, sample_count = 0, 0, 0
        levels = []
        while raw := source.readframes(block_size):
            block = array('h', raw)
            if sys.byteorder == 'big':
                block.byteswap()
            energy = sum(sample * sample for sample in block)
            total_energy += energy
            sample_count += len(block)
            peak = max(peak, -min(block), max(block))
            levels.append(_dbfs(math.sqrt(energy / len(block))))
    source_check(sample_count and duration > 0, 'sound_learning_audio_empty')
    level_changes = [
        {'at_seconds': round(start + index * LEVEL_INTERVAL, 6), 'delta_db': round(right - left, 1)}
        for index, (left, right) in enumerate(zip(levels, levels[1:]), 1)
        if abs(right - left) >= 10 and max(left, right) > QUIET_DBFS
    ]
    strongest = sorted(level_changes, key=lambda item: abs(item['delta_db']), reverse=True)[:8]
    quiet = []
    quiet_start = None
    for index, level in enumerate([*levels, 0]):
        if level <= QUIET_DBFS and quiet_start is None:
            quiet_start = index * LEVEL_INTERVAL
        elif level > QUIET_DBFS and quiet_start is not None:
            quiet_end = min(index * LEVEL_INTERVAL, duration)
            if quiet_end - quiet_start >= 0.19:
                quiet.append({'start_seconds': round(start + quiet_start, 6),
                              'end_seconds': round(start + quiet_end, 6)})
            quiet_start = None
    return duration, {
        'scope': 'source_mix', 'analysis_sample_rate_hz': sample_rate, 'analysis_channel_count': channels,
        'rms_dbfs': _dbfs(math.sqrt(total_energy / sample_count)), 'peak_dbfs': _dbfs(peak),
        'quiet_threshold_dbfs': QUIET_DBFS, 'quiet_intervals': quiet,
        'level_changes': sorted(strongest, key=lambda item: item['at_seconds']),
        'level_interval_seconds': LEVEL_INTERVAL,
    }


class SoundLearningMedia:
    def __init__(self, source):
        self.source = source
        self.media = source.media

    def _local(self, args, budget, *, log='error'):
        return self.media._run([self.media.ffmpeg, '-nostdin', '-v', log, '-threads', '1',
                                '-filter_complex_threads', '1', *args], budget, _LOCAL)

    def _input(self, proxy, start):
        return ['-protocol_whitelist', 'http,tcp', '-format_whitelist', 'mov,matroska,webm',
                '-rw_timeout', '20000000', *self.media._demuxer_options(proxy),
                '-ss', str(start), '-i', proxy.url]

    def _audio_coverage_end(self, proxy, budget):
        try:
            probe = self.media._run([self.media.ffprobe, '-v', 'error', '-protocol_whitelist', 'http,tcp',
                '-format_whitelist', 'mov,matroska,webm', '-rw_timeout', '20000000',
                '-probesize', '4194304', '-analyzeduration', '2000000', '-select_streams', 'a:0',
                '-show_entries', 'stream=start_time,duration', '-of', 'json',
                *self.media._demuxer_options(proxy), proxy.url], budget, proxy)
        except ServiceError as error:
            if error.code != 'remote_reference_decode_failed':
                raise
            return None
        try:
            stream, = json.loads(probe.stdout)['streams']
            start, duration = float(stream['start_time']), float(stream['duration'])
        except (KeyError, TypeError, ValueError):
            return None
        # The separated DASH track shares the page clock when it starts at zero.
        if start == 0 and math.isfinite(duration) and duration > 0:
            return duration
        return None

    def collect(self, source_url, targets, *, evidence_dir, deadline_at=None, sample_seconds=WINDOW_SECONDS):
        url = normalize_source_url(source_url)
        selected = set(targets)
        source_check(bool(selected) and selected <= SOUND_TARGETS, 'sound_learning_target_invalid')
        source_check(type(sample_seconds) is int and WINDOW_SECONDS <= sample_seconds <= MAX_WINDOW_SECONDS,
                     'sound_learning_sample_seconds_invalid')
        budget = _Budget(deadline_at, max_bytes=self.media.max_fetch_bytes)
        cid = None
        if urlsplit(url).hostname == 'www.bilibili.com':
            descriptor, video_url, headers, cid, audio_tracks = self.media._bilibili(url, budget, include_tracks=True)
            audio_url = _audio_track_url(audio_tracks)
        else:
            descriptor, video_url, headers, _ = self.media._resolve(url, budget)
            audio_url = video_url if descriptor['has_audio'] else None
        duration = descriptor['duration_seconds']
        source_check(0 < duration <= MAX_SECONDS, 'narrative_source_duration_unsupported', 413)
        warnings, captions = [], []
        windows = []
        result = {'title': descriptor['title'], 'duration_seconds': duration, 'windows': windows,
                  'source_id': descriptor['source_id'], 'source_snapshot_sha256': descriptor['source_snapshot_sha256'],
                  'warnings': warnings}
        if audio_url is None:
            warnings.append('sound_learning_no_audio')
            return result
        wants_speech = bool(selected & {'narration', 'music'})
        if wants_speech and cid is not None:
            try:
                captions, _ = self.source._captions(descriptor, cid, budget)
            except ServiceError:
                warnings.append('sound_learning_captions_unavailable')
        evidence_dir = Path(evidence_dir)
        evidence_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='sound-media-', dir=evidence_dir) as scratch:
            scratch = Path(scratch)
            with _RangeProxy(self.media.transport, audio_url, budget, headers) as proxy:
                sampling_duration = duration
                if cid is not None:
                    audio_end = self._audio_coverage_end(proxy, budget)
                    if audio_end is not None:
                        sampling_duration = min(duration, audio_end)
                for index, (start, end) in enumerate(_windows(sampling_duration, sample_seconds), 1):
                    prefix = scratch / f'source-{index:02d}'
                    wav_path = prefix.with_suffix('.wav')
                    self.media._run([self.media.ffmpeg, '-nostdin', '-v', 'error', '-threads', '1',
                        *self._input(proxy, start), '-map', '0:a:0', '-vn', '-sn', '-dn',
                        '-t', str(end - start), '-ar', str(SAMPLE_RATE), '-ac', '2',
                        '-c:a', 'pcm_s16le', str(wav_path)], budget, proxy)
                    windows.append(self._audio_window(prefix, start, end, budget))
            for row in windows:
                start, end = row['start_seconds'], row['end_seconds']
                stem = scratch / Path(row['filename']).stem
                if wants_speech:
                    row['speech'] = [{**cue, 'kind': 'platform_caption'} for cue in captions
                                     if start <= cue['start_seconds'] < cue['end_seconds'] <= end]
                    if row['speech']:
                        row['speech_status'] = 'observed'
                    else:
                        row['speech'] = self._transcribe(row, stem, budget)
                if 'sound_effects' in selected:
                    try:
                        self._video_window(row, stem, video_url, headers, budget)
                    except ServiceError:
                        row['warnings'].append('sound_learning_visual_unavailable')
                for key in ('waveform_path', 'spectrogram_path'):
                    if key in row:
                        row[key] = self._publish(row[key], evidence_dir)
                for frame in row.get('frames', []):
                    frame['path'] = self._publish(frame['path'], evidence_dir)
                for key in ('filename', 'visual_filename'):
                    if key in row:
                        self._publish(scratch / row[key], evidence_dir)
        return result

    def _audio_window(self, stem, start, requested_end, budget):
        wav_path = stem.with_suffix('.wav')
        duration, measurements = _measure(wav_path, start)
        source_check(duration >= requested_end - start - 0.4, 'sound_learning_audio_incomplete', 409)
        end = round(min(requested_end, start + duration), 6)
        playback = stem.with_suffix('.m4a')
        self._local(['-i', str(wav_path), '-map', '0:a:0', '-c:a', 'aac',
                     '-b:a', '128k', '-movflags', '+faststart', str(playback)], budget)
        measurements['audio_sha256'] = hashlib.sha256(playback.read_bytes()).hexdigest()
        row = {'start_seconds': start, 'end_seconds': end, 'filename': playback.name,
               'measurements': measurements, 'warnings': []}
        for key, label, filters in (
            ('waveform_path', 'waveform', 'showwavespic=s=840x140:colors=0x52C8F5'),
            ('spectrogram_path', 'spectrogram', 'showspectrumpic=s=840x260:legend=0:scale=log:fscale=log'),
        ):
            image = stem.with_name(f'{stem.name}-{label}.png')
            try:
                self._local(['-i', str(wav_path), '-filter_complex', filters, '-frames:v', '1',
                             '-threads:v', '1', '-update', '1', str(image)], budget)
                row[key] = image
            except ServiceError:
                row['warnings'].append(f'sound_learning_{label}_unavailable')
        return row

    def _transcribe(self, row, stem, budget):
        row['speech_status'] = 'unavailable'
        if self.source.recognizer is None:
            row['warnings'].append('sound_learning_transcription_unavailable')
            return []
        speech_path = stem.with_name(f'{stem.name}-speech.wav')
        try:
            self._local(['-i', str(stem.with_suffix('.wav')), '-map', '0:a:0', '-ac', '1', '-ar', '16000',
                         '-c:a', 'pcm_s16le', str(speech_path)], budget)
            with wave.open(str(speech_path), 'rb') as sample:
                duration = sample.getnframes() / sample.getframerate()
            cues = self.source.recognizer.transcribe(speech_path, deadline_at=budget.deadline_at)
            cues = _validate_transcript(cues, duration)
        except (ServiceError, OSError, RuntimeError, ValueError):
            row['warnings'].append('sound_learning_transcription_unavailable')
            return []
        start, end = row['start_seconds'], row['end_seconds']
        transcript = [{**cue, 'start_seconds': round(start + cue['start_seconds'], 6),
                       'end_seconds': round(min(end, start + cue['end_seconds']), 6),
                       'kind': 'automatic_speech_recognition'} for cue in cues if start + cue['start_seconds'] < end]
        row['speech_status'] = 'observed' if transcript else 'no_speech'
        return transcript

    def _video_window(self, row, stem, video_url, headers, budget):
        duration = round(row['end_seconds'] - row['start_seconds'], 6)
        video = stem.with_suffix('.mp4')
        with _RangeProxy(self.media.transport, video_url, budget, headers) as proxy:
            self.media._run([self.media.ffmpeg, '-nostdin', '-v', 'error', '-threads', '1', '-filter_threads', '1',
                *self._input(proxy, row['start_seconds']), '-i', str(stem.with_suffix('.m4a')),
                '-map', '0:v:0', '-map', '1:a:0', '-t', str(duration),
                '-vf', "scale='min(480,iw)':'min(480,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
                '-c:v', 'libx264', '-preset', 'veryfast',
                '-pix_fmt', 'yuv420p', '-threads:v', '1', '-c:a', 'copy', '-movflags', '+faststart',
                str(video)], budget, proxy)
        probe = self.media._run([self.media.ffprobe, '-v', 'error', '-show_entries', 'stream=codec_type,start_time,duration',
                                 '-of', 'json', str(video)], budget, _LOCAL)
        try:
            timings = {stream['codec_type']: (float(stream['start_time']), float(stream['duration']))
                       for stream in json.loads(probe.stdout)['streams']}
            sync_ok = all(abs(timings[track][0]) <= 0.12 and abs(timings[track][1] - duration) <= 0.20
                          for track in ('audio', 'video'))
        except (ValueError, KeyError, TypeError):
            sync_ok = False
        source_check(sync_ok, 'sound_learning_visual_incomplete', 409)
        row['visual_filename'] = video.name
        row['measurements']['visual_sha256'] = hashlib.sha256(video.read_bytes()).hexdigest()
        frames = []
        for index, relative in enumerate(self._frame_times(row, duration), 1):
            frame = stem.with_name(f'{stem.name}-frame-{index}.jpg')
            try:
                result = self._local(['-i', str(video), '-an', '-vf', f"select='gte(t,{relative})',showinfo",
                                      '-frames:v', '1', '-threads:v', '1', '-update', '1', str(frame)],
                                     budget, log='info')
                match = _FRAME_PTS.search(result.stderr.decode(errors='replace'))
                source_check(match and frame.is_file(), 'sound_learning_frame_unavailable', 409)
                measured_seconds = row['start_seconds'] + float(match[1])
                source_check(row['start_seconds'] <= measured_seconds < row['end_seconds'],
                             'sound_learning_frame_unavailable', 409)
                if not frames or measured_seconds > frames[-1]['at_seconds']:
                    frames.append({'at_seconds': round(measured_seconds, 6), 'path': frame,
                                   'sha256': hashlib.sha256(frame.read_bytes()).hexdigest()})
            except ServiceError:
                row['warnings'].append('sound_learning_frame_unavailable')
                break
        row['frames'] = frames

    @staticmethod
    def _frame_times(row, duration):
        rises = [change for change in row['measurements']['level_changes'] if change['delta_db'] > 0]
        if not rises or duration < 1:
            return (0, duration / 2)
        onset = max(rises, key=lambda item: item['delta_db'])['at_seconds'] - row['start_seconds']
        return (max(0, onset - 0.45), min(duration - 0.15, onset + 0.45))

    @staticmethod
    def _publish(source, evidence_dir):
        target = evidence_dir / source.name
        source.replace(target)
        return target
