"""Shared lifetime and failure handling for the two Agent dispatch loops."""
from __future__ import annotations

import logging
import sqlite3
import threading


LOG = logging.getLogger(__name__)


def active_agent_status(state):
    # A remote job ID confirms acceptance. Poll the same job until it actually runs.
    return {'queued': 'queued', 'starting': 'submitting'}.get(state, 'running')


class ReconciliationLoop:
    poll_seconds = 2
    failure_threshold = 3

    def __init__(self, name):
        self.name = name
        self.lock = threading.Lock()
        self._lifecycle = threading.Lock()
        self.stopping = threading.Event()
        self.thread = None
        self.failures = 0

    def start(self):
        with self._lifecycle:
            if self.thread is not None and self.thread.is_alive():
                return
            self.stopping.clear()
            self.failures = 0
            self.thread = threading.Thread(target=self._run, name=self.name, daemon=True)
            self.thread.start()

    def stop(self):
        with self._lifecycle:
            self.stopping.set()
            if self.thread is not None:
                self.thread.join(timeout=12)

    def healthy(self, *, readiness=False):
        # No tick deadline. Upload, poll and recovery can legitimately take time.
        thread = self.thread
        return (thread is not None and thread.is_alive() and not self.stopping.is_set()
                and (not readiness or self.failures < self.failure_threshold))

    def _log_error(self, scope, exc):
        # Never include exception messages or tracebacks containing task input.
        code = getattr(exc, 'sqlite_errorcode', None) if isinstance(exc, sqlite3.Error) else None
        LOG.error('Reconciliation failed loop=%s scope=%s error=%s sqlite_code=%s failures=%s',
                  self.name, scope, type(exc).__name__, code, self.failures)

    def _run(self):
        while not self.stopping.is_set():
            try:
                # Includes the queue scan and writes made by per-job error handlers.
                self.tick()
            except Exception as exc:
                self.failures += 1
                if self.failures in (1, self.failure_threshold) or self.failures % 30 == 0:
                    self._log_error('tick', exc)
            else:
                if self.failures:
                    LOG.info('Reconciliation recovered loop=%s failures=%s', self.name, self.failures)
                    self.failures = 0
            self.stopping.wait(self.poll_seconds)
