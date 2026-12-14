"""Verify candidate recording times without a project, scene, or production clock."""
from __future__ import annotations

from copy import deepcopy
import hashlib

from agent_service.contracts import ServiceError

from .audio_store import _wav
from .staged_narration_cues import _alignment_beats, _spoken_boundary, build_narration_text_map
from .word_alignment import resolve_word_anchor, validate_word_alignment


def _prepare(wav, audio_input, anchors):
    info = _wav(wav)
    if (type(audio_input) is not dict or type(audio_input.get('settings')) is not dict
            or type(audio_input['settings'].get('pronunciation')) is not dict
            or type(audio_input.get('spoken_text')) is not str
            or not 0 < len(audio_input['spoken_text']) <= 10000
            or type(anchors) is not list or not 1 <= len(anchors) <= 300):
        raise ServiceError('recording_evidence_input_invalid', 422)
    source, spoken = audio_input.get('narration'), audio_input['spoken_text']
    mapping = build_narration_text_map(source, audio_input['settings']['pronunciation'], spoken_text=spoken)
    beats = _alignment_beats(source, spoken, mapping)
    spans = []
    for anchor in anchors:
        if (type(anchor) is not dict or type(anchor.get('start')) is not int or type(anchor.get('end')) is not int
                or not 0 <= anchor['start'] < anchor['end'] <= len(source)
                or anchor.get('excerpt') != source[anchor['start']:anchor['end']]):
            raise ServiceError('staged_cue_source_changed', 422)
        start, end = (_spoken_boundary(mapping, anchor[key]) for key in ('start', 'end'))
        if start is None or end is None:
            raise ServiceError('staged_cue_pronunciation_boundary', 422)
        spans.append((start, end))
    return hashlib.sha256(wav).hexdigest(), info.duration_seconds, beats, spans


def _verify(alignment, checksum, duration, beats, spans):
    document = validate_word_alignment(alignment, beats)
    if document['audio_sha256'] != checksum or document['audio_seconds'] != duration:
        raise ServiceError('word_alignment_audio_mismatch', 409)
    return [float(resolve_word_anchor(document, beats, start, end)['start']) for start, end in spans]


def verify_recording_evidence(wav: bytes, audio_input: dict, alignment: dict, anchors: list[dict]) -> list[float]:
    """Resolve half-open original Unicode spans to WAV-relative onsets in caller order.

    Use narration_document input, a video.word-alignment.v1 document and
    {start, end, excerpt} anchors. No partial results or estimated timing.
    """
    return _verify(alignment, *_prepare(wav, audio_input, anchors))


def retry_recording_alignment(wav: bytes, audio_input: dict, anchors: list[dict], *, align,
                              upstream_stopped: bool, attempts_remaining: int, budget_available: bool) -> dict:
    """Dispatch at most one alignment against the original bytes, never synthesis.

    The caller owns the attempt ledger, budget reservation and reconciliation.
    align(wav, beats) returns a word-alignment document or raises TimeoutError
    for an unknown outcome. No inference is repeated within this call.
    """
    if (type(upstream_stopped) is not bool or type(budget_available) is not bool
            or type(attempts_remaining) is not int or attempts_remaining < 0 or not callable(align)):
        raise ServiceError('recording_alignment_retry_invalid', 422)
    checksum, duration, beats, spans = _prepare(wav, audio_input, anchors)
    receipt = dict(audio_sha256=checksum, audio_seconds=duration, alignment_calls=0)
    if not upstream_stopped:
        return dict(receipt, status='pending_reconciliation', reason='upstream_status_unknown')
    if not attempts_remaining or not budget_available:
        reason = 'attempts_exhausted' if not attempts_remaining else 'budget_insufficient'
        return dict(receipt, status='manual_required', reason=reason)
    receipt['alignment_calls'] = 1
    try:
        alignment = align(wav, deepcopy(beats))
    except TimeoutError:
        return dict(receipt, status='pending_reconciliation', reason='alignment_timeout')
    onsets = _verify(alignment, checksum, duration, beats, spans)
    return dict(receipt, status='aligned', alignment=alignment, onsets=onsets)
