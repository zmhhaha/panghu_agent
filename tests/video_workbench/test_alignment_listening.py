import hashlib
import io
import json
import wave

import pytest

from video_workbench import alignment_listening as listening


@pytest.fixture
def sample(tmp_path):
    wav, text, spans, refs = [tmp_path / name for name in ('clip.wav', 'n.txt', 's.json', 'r.json')]
    with wave.open(str(wav), 'wb') as output:
        output.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        output.writeframes(b'\x01\x02' * 8000)
    text.write_text('abc abc', encoding='utf-8')
    spans.write_text(json.dumps([dict(start=i, end=i+3, excerpt='abc') for i in (0, 4)]))
    assert listening.main(['prepare', '--audio', str(wav), '--narration', str(text),
                           '--anchors', str(spans), '--output', str(refs)]) == 0
    return wav, text, spans, refs


def test_prepare_is_blind_and_exclusive(sample):
    wav, text, spans, refs = sample
    data = json.loads(refs.read_bytes())
    assert data['audio_sha256'] == hashlib.sha256(wav.read_bytes()).hexdigest()
    assert data['reviewer'] is None
    assert data['anchors'] == [dict(r, reference_ms=None) for r in json.loads(spans.read_bytes())]
    with pytest.raises(listening.ServiceError):
        listening.prepare(*sample)
    rows = data['anchors']
    rows[0]['reference_ms'] = 300
    spans.write_text(json.dumps(rows))
    with pytest.raises(ValueError):
        listening.prepare(wav, text, spans, refs.with_suffix('.new'))


def test_listen_preview_adjust_resume(sample, monkeypatch):
    wav, text, _, refs = sample
    sizes = []

    def playback(clip):
        with wave.open(io.BytesIO(clip), 'rb') as part:
            sizes.append(part.getnframes())

    commands = iter(['m', '-100', '250 500', 'b', '+10', 'm', 'q', '700', '-20', 'm'])
    monkeypatch.setattr('builtins.input', lambda _: next(commands))
    monkeypatch.setattr(listening, '_play', playback)
    args = ['listen', '--audio', str(wav), '--narration', str(text),
            '--references', str(refs), '--reviewer', 'A']
    assert listening.main(args) == 0
    assert sizes == [2000, 2000, 5920]
    data = json.loads(refs.read_bytes())
    assert data['reviewer'] == 'A'
    assert [r['reference_ms'] for r in data['anchors']] == [260, None]
    with pytest.raises(ValueError):
        listening.listen(wav, text, refs, 'B')
    assert listening.main(args) == 0
    assert [r['reference_ms'] for r in json.loads(refs.read_bytes())['anchors']] == [260, 680]


def test_wrong_wav_or_narration_rejected(sample):
    wav, text, _, refs = sample
    text.write_text('abd abc', encoding='utf-8')
    with pytest.raises(ValueError, match='spans'):
        listening.listen(wav, text, refs, 'A')
    text.write_text('abc abc', encoding='utf-8')
    wav.write_bytes(wav.read_bytes()[:-2] + b'\x01\x03')
    with pytest.raises(ValueError, match='audio'):
        listening.listen(wav, text, refs, 'A')


def test_does_not_mark_without_listening_or_overwrite_a_concurrent_change(sample, monkeypatch):
    wav, text, _, refs = sample
    pending = refs.read_bytes()
    commands = iter(['m', 'q', '0', 'm'])
    monkeypatch.setattr('builtins.input', lambda _: next(commands))
    monkeypatch.setattr(listening, '_play', lambda _: refs.write_bytes(b'{}'))
    listening.listen(wav, text, refs, 'A')
    assert refs.read_bytes() == pending
    with pytest.raises(ValueError, match='References changed'):
        listening.listen(wav, text, refs, 'A')
    assert refs.read_bytes() == b'{}'
