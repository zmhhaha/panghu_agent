"""Single flight, offline recipe worker. No project access or user-provided file paths."""
import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import tempfile
from pathlib import Path
from .production_layer_producers import produce


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        try:
            size = int(self.headers.get('Content-Length',0))
            if not 0 < size <= 131072 or self.path!='/render':
                self.send_error(400)
                return
            self.connection.settimeout(60)
            body = json.loads(self.rfile.read(size))
            recipe = body['recipe'] if 'start' in body else body
            window = (body['start'],body['end']) if 'start' in body else None
            with tempfile.TemporaryDirectory() as folder:
                frames = worker_frames(recipe,folder,window)
                payload = json.dumps([base64.b64encode(x).decode() for x in frames]).encode()
            self.send_response(200)
            self.send_header('Content-Type','application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except Exception:
            self.send_error(422)


def worker_frames(recipe, folder, window=None):
    from contextlib import contextmanager
    import sqlite3
    class Workspace:
        @contextmanager
        def transaction(self):
            db = sqlite3.connect(Path(folder)/'temporary.db')
            try:
                with db:
                    yield db
            finally:
                db.close()
        def _project(self,*args):
            return {}
    class Frames:
        store = Workspace()
        def store_asset(self,owner,pid,mime,data):
            from hashlib import sha256
            if len(data)>2097152:
                raise ValueError()
            frames.append(data)
            return dict(sha256=sha256(data).hexdigest())
    frames=[]
    produce(Frames(),'renderer','local',recipe,worker=True,window=window)
    return frames


if __name__=='__main__':
    HTTPServer(('',8090),Handler).serve_forever()
