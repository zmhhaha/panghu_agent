import io
import json

from PIL import Image

from agent_service.contracts import ServiceError
from video_workbench.sound_reference_subtitles import SoundReferenceSubtitles


URL = 'https://www.bilibili.com/video/BV1qxBiBRENm/?p=1'


class _Media:
    max_fetch_bytes = 1024 * 1024

    def __init__(self):
        self.descriptor = {'duration_seconds': 100}
        self.observation = None

    def _bilibili(self, url, budget, *, include_tracks):
        assert url == URL and include_tracks is True
        return self.descriptor, None, None, 1234, []

    def observe(self, descriptor, *, times, crop, quality, deadline_at):
        assert descriptor is self.descriptor and quality == 'detail'
        self.observation = (times, crop)
        with io.BytesIO() as stream:
            Image.new('RGB', (80, 20), 'white').save(stream, format='JPEG')
            image = stream.getvalue()
        frames = [dict(actual_pts=at + 0.02, content=image) for at in times]
        frames.append(dict(actual_pts=30, content=image))
        return {'frames': list(reversed(frames))}


class _Source:
    def __init__(self, captions):
        self.captions = captions
        self.media = _Media()

    def _captions(self, descriptor, cid, budget):
        assert descriptor is self.media.descriptor and cid == 1234
        if isinstance(self.captions, Exception):
            raise self.captions
        return self.captions, 'platform_captions'


class _OCR:
    def __init__(self, texts):
        self.texts = texts
        self.calls = []

    def review(self, messages):
        self.calls.append(messages)
        return json.dumps({'frames': [dict(frame=index, text=text)
                        for index, text in enumerate(self.texts, 1)]}), None


def _cue(start, end, text):
    return dict(start_seconds=start, end_seconds=end, text=text)


def test_timed_captions_precede_reading_video_and_keep_punctuation():
    source = _Source([_cue(8, 9.5, 'Earlier.'), _cue(10.1, 12, '第一句话。'),
                      _cue(12.1, 14.8, '然后呢？'), _cue(16, 17, 'Later.')])
    assert SoundReferenceSubtitles(source).read(URL, 10, 15) == ('第一句话。\n然后呢？', 'platform_subtitles')
    assert source.media.observation is None


def test_visible_subtitles_use_selected_clock_and_deduplicate_consecutive_frames():
    source = _Source([_cue(9, 11, '包含选择区间之外的字。')])
    ocr = _OCR(['第一句话。', '第一句话。', '然后呢?', '然后呢?'])
    assert SoundReferenceSubtitles(source, ocr).read(URL, 10, 12.5) == ('第一句话。\n然后呢?', 'video_subtitles')
    times, crop = source.media.observation
    assert len(times) == 4 and all(10 <= time < 12.5 for time in times)
    assert crop == dict(x=0, y=0.60, width=1, height=0.40)
    request = ocr.calls[0][1]['content']
    assert [part['text'] for part in request[::2]] == [f'Frame {i} at source time {at + 0.02:.3f}s'
                                                        for i, at in enumerate(times, 1)]
    assert all(part['image_url']['url'].startswith('data:image/jpeg;base64,') for part in request[1::2])


def test_sparse_or_unavailable_subtitles_fall_back_to_audio():
    source = _Source(ServiceError('remote_reference_source_unavailable', 502))
    assert SoundReferenceSubtitles(source, _OCR(['', '零星文本', '', ''])).read(URL, 10, 12.5) == ('', None)
    assert SoundReferenceSubtitles(source, _OCR(['first frame only'])).read(URL, 10, 12.5) == ('', None)
    assert SoundReferenceSubtitles(source).read(URL, 10, 12.5) == ('', None)
    assert SoundReferenceSubtitles(source).read(URL, 0, 61) == ('', None)
