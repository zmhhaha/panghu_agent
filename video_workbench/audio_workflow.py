"""One serial speech worker; claimed requests are never automatically repeated."""
from __future__ import annotations

import hashlib
import logging
import threading

from agent_service.contracts import ServiceError

from .speech import SpeechPlanningRejected

LOG = logging.getLogger(__name__)


class _Cancellation:
    def __init__(self, workflow, operation_id):
        self.workflow, self.operation_id = workflow, operation_id

    def is_set(self):
        return (self.workflow.stopping.is_set()
                or self.workflow.store.audio_operation(self.operation_id)['cancel_requested'])


class AudioWorkflow:
    def __init__(self, store, speech_client=None):
        self.store, self.speech_client = store, speech_client
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.thread = None
        self._recovered = False

    def require_client(self):
        if self.speech_client is None:
            raise ServiceError('speech_not_configured', 503)
        return self.speech_client

    def start(self):
        self.thread = threading.Thread(target=self._run, name='video-speech', daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()
        if self.thread:
            self.thread.join(timeout=12)

    def _run(self):
        while not self.stopping.is_set():
            self.tick()
            self.stopping.wait(1)

    def tick(self):
        """Process at most one queued request, blocking until that request exits."""
        if not self.lock.acquire(blocking=False):
            return
        try:
            if not self._recovered:
                self.store.recover_audio_operations()
                self._recovered = True
            if self.speech_client is None or self.stopping.is_set():
                return
            for operation in self.store.active_audio_operations():
                op = self.store.claim_audio(operation['id'])
                if op is None:
                    continue
                try:
                    available = {v['id'] for v in getattr(self.speech_client, 'voice_catalog',
                                 [{'id': self.speech_client.settings.voice}])}
                    if (op['input']['settings']['model'] != self.speech_client.settings.model
                            or op['input']['settings']['voice'] not in self.store.speech_voices
                            or op['input']['settings']['voice'] not in available):
                        # The dispatch was claimed, but this branch has never
                        # entered synthesize(). Persist that precise evidence;
                        # exception codes after the call cannot establish it.
                        self.store.finish_audio(op['id'], error='speech_provider_changed',
                            interrupted=self.stopping.is_set(), submission_not_started=True)
                        break
                    settings = op['input']['settings']
                    repair = op.get('repair')
                    text = repair['text'] if repair else op['input']['spoken_text']
                    result = self.speech_client.synthesize(text,
                        voice=settings['voice'], speed=op.get('provider_speed', settings['speed']),
                        cancel_event=_Cancellation(self, op['id']))
                    if repair:
                        from .narration_review import splice_repair

                        if (result.input_sha256 != op['provider_input_sha256']
                                or hashlib.sha256(result.data).hexdigest() != result.sha256):
                            raise ServiceError('speech_input_mismatch', 502)
                        source = self.store.audio_version(op['owner'], repair['audio_version_id'])
                        result = splice_repair(source['data'], result, repair)
                    self.store.finish_audio(op['id'], audio=result)
                except SpeechPlanningRejected as exc:
                    self.store.finish_audio(op['id'], error=exc.code,
                                            provider_rejection_sha256=exc.input_sha256)
                except ServiceError as exc:
                    self.store.finish_audio(op['id'], error=exc.code,
                                            interrupted=self.stopping.is_set())
                except Exception:
                    # Error strings may contain upstream credentials or text.
                    LOG.error('Speech operation failed: %s', op['id'])
                    self.store.finish_audio(op['id'], error='speech_generation_failed',
                                            interrupted=self.stopping.is_set())
                break
        finally:
            self.lock.release()
