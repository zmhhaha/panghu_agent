"""Offline, blind marking of word onsets. No alignment output is read.

python -m video_workbench.alignment_listening prepare --audio A.wav --narration A.txt --anchors spans.json --output refs.json
python -m video_workbench.alignment_listening listen --audio A.wav --narration A.txt --references refs.json --reviewer NAME

spans.json is an ordered array of {start, end, excerpt} in source code points.
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import wave

from agent_service.contracts import ServiceError
from .alignment_lab import (MAX_AUDIO_BYTES, MAX_REPORT_BYTES, MAX_TEXT_BYTES,
                            inspect_recording, read_bounded, write_report)


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _validate(rows, text, seconds):
    _check(type(rows) is list and 0 < len(rows) <= 300, 'Expected 1-300 anchors')
    last_end, last_time = 0, -1
    for row in rows:
        _check(type(row) is dict and set(row) == {'start', 'end', 'excerpt', 'reference_ms'},
               'Unexpected anchor fields')
        start, end = row['start'], row['end']
        _check(type(start) is int and type(end) is int and last_end <= start < end <= len(text)
               and text[start:end] == row['excerpt'] and any(c.isalnum() for c in row['excerpt']),
               'Expected ordered, disjoint spans matching narration')
        last_end = end
        value = row['reference_ms']
        if value is not None:
            _check(type(value) is int and last_time < value < seconds * 1000,
                   'Onsets must increase and lie inside the recording')
            last_time = value


def prepare(audio, narration, anchors, output):
    info = inspect_recording(audio)
    text = read_bounded(narration, MAX_TEXT_BYTES).decode('utf-8-sig')
    spans = json.loads(read_bounded(anchors, MAX_REPORT_BYTES))
    _check(type(spans) is list and all(type(s) is dict and set(s) == {'start', 'end', 'excerpt'}
                                      for s in spans), 'Provide only source text ranges and excerpts')
    rows = [dict(s, reference_ms=None) for s in spans]
    _validate(rows, text, info['duration_seconds'])
    write_report(output, dict(audio_sha256=info['sha256'], reviewer=None, anchors=rows),
                 input_paths=[audio, narration, anchors])


def _play(data):
    try:
        import winsound
    except ImportError as exc:
        raise ValueError('Listening requires Windows audio playback') from exc
    winsound.PlaySound(data, winsound.SND_MEMORY | winsound.SND_NODEFAULT)


def _slice(recording, start_ms, end_ms):
    rate = recording.getframerate()
    start = start_ms * rate // 1000
    end = min(end_ms * rate // 1000, recording.getnframes())
    _check(0 <= start < end, 'Select a non-empty range in the recording')
    recording.setpos(start)
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as part:
        part.setparams(recording.getparams())
        part.writeframes(recording.readframes(end - start))
    return buffer.getvalue()


def _save(path, expected, document):
    # Do not replace a newer reviewer edit or leave a half-written annotation.
    data = (json.dumps(document, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp = Path(tmp.name)
    try:
        temp.write_bytes(data)
        _check(read_bounded(path, MAX_REPORT_BYTES) == expected, 'References changed; reopen the session')
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return data


def listen(audio, narration, references, reviewer):
    info = inspect_recording(audio)
    text = read_bounded(narration, MAX_TEXT_BYTES).decode('utf-8-sig')
    path = Path(references)
    _check(not path.is_symlink() and not path.samefile(audio) and not path.samefile(narration),
           'Use a separate references file')
    current = read_bounded(path, MAX_REPORT_BYTES)
    doc = json.loads(current)
    _check(type(doc) is dict and set(doc) == {'audio_sha256', 'reviewer', 'anchors'}
           and doc['audio_sha256'] == info['sha256'], 'Wrong audio or references format')
    _check(type(reviewer) is str and reviewer == reviewer.strip() and 0 < len(reviewer) <= 120
           and reviewer.isprintable() and doc['reviewer'] in (None, reviewer), 'Invalid or different reviewer')
    rows = doc['anchors']
    seconds = info['duration_seconds']
    _validate(rows, text, seconds)
    _check(doc['reviewer'] or all(r['reference_ms'] is None for r in rows), 'Unattributed marks')
    data = read_bounded(audio, MAX_AUDIO_BYTES)
    _check(hashlib.sha256(data).hexdigest() == doc['audio_sha256'], 'Recording changed')
    print('Enter a start in ms to audition, +/-ms to nudge, or START END to play a range.')
    print('Enter replays; b plays before the cursor; m saves onset; q exits. Resume with the same reviewer.')
    with wave.open(io.BytesIO(data), 'rb') as wav:
        for index, row in enumerate(rows):
            if row['reference_ms'] is not None:
                continue
            start, end = row['start'], row['end']
            print(f'{index+1}/{len(rows)}: {text[max(0,start-12):start]}'
                  f'[{row["excerpt"]}]{text[end:end+12]} ({seconds*1000:g} ms)')
            cursor = (rows[index-1]['reference_ms'] or 0) if index else 0
            heard = False
            while True:
                command = input(f'{cursor} ms > ').strip()
                if command == 'q':
                    return
                if command == 'm':
                    if not heard or (index and cursor <= rows[index-1]['reference_ms']):
                        print('Audition a start after the previous onset before saving.')
                        continue
                    row['reference_ms'] = cursor
                    doc['reviewer'] = reviewer
                    _validate(rows, text, seconds)
                    current = _save(path, current, doc)
                    break
                try:
                    if command == 'b':
                        _play(_slice(wav, max(0, cursor-700), cursor))
                        continue
                    args = command.split()
                    _check(len(args) <= 2, 'Expected START [END]')
                    pos = int(args[0]) if args else cursor
                    if command.startswith(('+', '-')):
                        pos += cursor
                    clip = _slice(wav, pos, int(args[1]) if len(args) == 2 else pos+1200)
                except ValueError as exc:
                    print(exc)
                    continue
                _play(clip)
                cursor, heard = pos, True
    print('All anchor onsets marked.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(required=True)
    for action, names in [(prepare, ('anchors', 'output')), (listen, ('references', 'reviewer'))]:
        cmd = sub.add_parser(action.__name__)
        cmd.set_defaults(action=action)
        for key in ('audio', 'narration', *names):
            cmd.add_argument('--'+key, required=True, type=str if key == 'reviewer' else Path)
    args = vars(parser.parse_args(argv))
    try:
        action = args.pop('action')
        action(**args)
    except (EOFError, KeyboardInterrupt):
        return 130
    except (ServiceError, OSError, ValueError, RuntimeError) as error:
        parser.exit(2, str(error) + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
