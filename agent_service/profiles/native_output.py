"""Bind a controller-observed Pi write to the last stopped output.json."""

from hashlib import sha256
import os
from pathlib import Path


class LatestOutputWrite:
    """Track the latest attempted replacement, retaining only its digest and length."""

    def __init__(self, workspace, max_bytes):
        self.workspace = Path(workspace).absolute()
        self.max_bytes = max_bytes
        self._write_id = None
        self._expected_write = None
        self._successful = False
        self.verified_write = None

    def observe(self, event):
        if event.get('toolName') != 'write':
            return
        self.verified_write = None
        identity = event.get('toolCallId')
        if event.get('type') == 'tool_execution_end':
            if identity != self._write_id or event.get('isError') is not False:
                self._expected_write = None
            else:
                self._successful = True
            return
        if event.get('type') != 'tool_execution_start':
            return
        # The only allowed output is output.json. Even a malformed replacement
        # invalidates the earlier receipt before any of its fields are read.
        self._write_id = self._expected_write = None
        self._successful = False
        args = event.get('args')
        if type(args) is not dict or type(identity) is not str or not 0 < len(identity) <= 200:
            return
        name, content = args.get('path'), args.get('content')
        if (type(name) is not str or '\x00' in name
                or Path(os.path.abspath(self.workspace / name)) != self.workspace / 'output.json'
                or type(content) is not str or not 0 < len(content) <= self.max_bytes):
            return
        # Match Node's UTF-8 encoding, including replacement of unpaired surrogates.
        raw = content.encode('utf-16-le', 'surrogatepass').decode('utf-16-le', 'replace').encode('utf-8')
        if len(raw) <= self.max_bytes:
            self._write_id = identity
            self._expected_write = sha256(raw).hexdigest(), len(raw)

    def expected_write(self, *, allow_pending=False):
        # A deadline stop can interrupt delivery of the final tool end event.
        # Callers must still match the stopped file against the complete bytes.
        return self._expected_write if self._successful or allow_pending else None
