"""Bounded Python 2D adapter for the shared resource workflow.

The resource ledger owns dependencies, budgets and retries.  This private
store only keeps renderer receipts and validated, content-addressed PNGs.
"""
from contextlib import closing, contextmanager
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryFile
import time

from agent_service.contracts import ServiceError, digest
from .resource_plan import packed, require


CHUNK = 48
MAX_FRAME_BYTES = 4 * 1024 * 1024
MAX_ENCODED_BYTES = 96 * 1024 * 1024
MAX_PIXELS = 1280 * 720 * 192
CAPABILITIES = ['python2d', 'transparent-png-sequence', 'local-frame-clock']


def validate_inputs(inputs, local_timing):
    from .python2d_renderer import validate_recipe
    require(type(inputs) is dict and set(inputs) <= {'recipe', 'library_binding'}
            and type(inputs.get('recipe')) is dict, 'python2d_recipe_required')
    recipe = inputs['recipe']
    packed(recipe, 128 * 1024)
    try:
        validate_recipe(recipe)
    except (ValueError, TypeError, KeyError, OverflowError):
        raise ServiceError('python2d_recipe_invalid', 422) from None
    require(local_timing == dict(fps=24, frame_count=recipe['frame_count']),
            'production_resource_local_clock_required')
    return recipe


def plan_node(node_id, scene_id, recipe, objective, *, start_frame=0, dependencies=()):
    timing = dict(fps=24, frame_count=recipe.get('frame_count'))
    inputs = dict(recipe=recipe)
    validate_inputs(inputs, timing)
    require(type(start_frame) is int and start_frame >= 0, 'production_resource_placement_invalid')
    return dict(id=node_id, kind='animation', producer='python2d', inputs=inputs,
        dependencies=list(dependencies), objective=objective, required_capabilities=list(CAPABILITIES),
        key_effects=[], local_timing=timing, placement=dict(scene_id=scene_id, start_frame=start_frame))


def _inspect(png, recipe):
    from PIL import Image
    require(type(png) is bytes and 0 < len(png) <= MAX_FRAME_BYTES, 'python2d_frame_budget', 413)
    with Image.open(BytesIO(png), formats=['PNG']) as image:
        require(image.mode == 'RGBA' and image.size == (recipe['width'], recipe['height'])
                and not image.is_animated, 'python2d_frame_invalid', 409)
        image.load()
    return sha256(png).hexdigest()


def placement_for(descriptor, offset, scene, total_seconds):
    start = round(scene['start_seconds'] * 24) + offset
    end = start + descriptor['frame_count']
    require(type(offset) is int and offset >= 0 and descriptor['fps'] == 24
            and 0 <= start < end <= round(scene['end_seconds'] * 24) <= round(total_seconds * 24),
            'production_resource_clock_outside_scene', 409)
    return dict(schema='video.python2d-placement.v1', binding=descriptor['binding'],
                global_start_frame=start, frame_count=descriptor['frame_count'],
                project_frame_count=round(total_seconds * 24))


def _binding(task):
    require(task['producer'] == 'python2d' and task['kind'] == 'animation'
            and task['request_sha256'] == digest({k: v for k, v in task.items() if k != 'request_sha256'}),
            'python2d_task_mismatch', 409)
    return digest(dict(owner=task['owner'], project=task['project_id'], runtime=task['producer_revision'],
        recipe=task['inputs']['recipe'], timing=task['local_timing'],
        dependencies={k: v['resource_version_id'] for k, v in task['dependency_outputs'].items()}))


def _receipt(task, state, **fields):
    return dict(task_id=task['task_id'], request_sha256=task['request_sha256'], status=state,
                stop_proven=state in ('completed', 'failed', 'cancelled'), **fields)


class Python2DProducer:
    """Explicitly injected producer. One poll advances at most one block."""

    def __init__(self, path, renderer, *, clock=time.time):
        self.path = str(Path(path).resolve())
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.renderer, self.clock = renderer, clock
        self.revision = 'python2d-v1-' + digest(renderer.identity)
        with self._db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, request TEXT NOT NULL, receipt TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS frames (
                    binding TEXT NOT NULL, frame INTEGER NOT NULL, checksum TEXT NOT NULL,
                    png BLOB NOT NULL, PRIMARY KEY(binding, frame));
            ''')

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                yield db

    def capabilities(self):
        return dict(admitted=True, kind='animation', revision=self.revision,
                    capabilities=list(CAPABILITIES), key_effects=[])

    @staticmethod
    def _save(db, receipt):
        db.execute('INSERT OR REPLACE INTO jobs VALUES(?,?,?)',
                   (receipt['task_id'], receipt['request_sha256'], packed(receipt)))
        return receipt

    def _stored(self, db, task):
        row = db.execute('SELECT request,receipt FROM jobs WHERE id=?', (task['task_id'],)).fetchone()
        if row:
            require(row[0] == task['request_sha256'], 'python2d_task_mismatch', 409)
            return json.loads(row[1])

    def submit(self, task):
        _binding(task)
        with self._db() as db:
            stored = self._stored(db, task)
            if stored:
                return stored
            try:
                require(task['producer_revision'] == self.revision, 'python2d_runtime_changed', 409)
                validate_inputs(task['inputs'], task['local_timing'])
            except ServiceError as error:
                return self._save(db, _receipt(task, 'failed', error=error.code))
            return self._save(db, _receipt(task, 'running', next_frame=0, rendered=0, reused=0))

    def cancel(self, task):
        _binding(task)
        with self._db() as db:
            stored = self._stored(db, task)
            if stored and stored['stop_proven']:
                return stored
            if stored and stored.get('drawing'):
                return self._save(db, dict(stored, status='cancelling'))
            return self._save(db, _receipt(task, 'cancelled'))

    def _output(self, db, task, key, recipe):
        rows = list(db.execute('SELECT frame,checksum,length(png) FROM frames WHERE binding=? ORDER BY frame',
                               (key,)))
        size = sum(row[2] for row in rows)
        require([r[0] for r in rows] == list(range(recipe['frame_count']))
                and size <= MAX_ENCODED_BYTES, 'python2d_incomplete_resource', 409)
        descriptor = dict(schema='video.python2d-frames.v1', binding=key, width=recipe['width'],
            height=recipe['height'], fps=24, frame_count=len(rows), chunk_size=CHUNK, encoded_bytes=size,
            hashes=[r[1] for r in rows], recipe_sha256=digest(recipe), runtime=self.revision)
        return dict(content=dict(operation_id=task['task_id'], descriptor=descriptor,
                    expression_acceptance='not_assessed'), local_timing=task['local_timing'],
                    capabilities=list(CAPABILITIES), key_effects=task['key_effects'])

    def _draw(self, task, key, recipe, start, end, size):
        # Spool the block to bound resident memory; only publish after the
        # worker has closed cleanly, with the exact requested number of PNGs.
        lengths = []
        with TemporaryFile() as pending, closing(sqlite3.connect(self.path)) as monitor:
            with closing(self.renderer.frames(recipe, start, end, task['deadline_at'])) as frames:
                for index in range(start, end):
                    png = next(frames)
                    checksum = _inspect(png, recipe)
                    size += len(png)
                    require(size <= MAX_ENCODED_BYTES, 'python2d_resource_budget', 413)
                    if self._stored(monitor, task)['status'] == 'cancelling' or self.clock() >= task['deadline_at']:
                        raise ServiceError('python2d_stopped', 409)
                    lengths.append((index, checksum, len(png)))
                    pending.write(png)
                sentinel = object()
                require(next(frames, sentinel) is sentinel, 'python2d_extra_frame', 409)
            pending.seek(0)
            with self._db() as db:
                if self._stored(db, task)['status'] == 'cancelling' or self.clock() >= task['deadline_at']:
                    raise ServiceError('python2d_stopped', 409)
                db.executemany('INSERT OR REPLACE INTO frames VALUES(?,?,?,?)',
                               ((key, i, checksum, pending.read(n)) for i, checksum, n in lengths))

    def lookup(self, task):
        key = _binding(task)
        recipe = task['inputs']['recipe']
        with self._db() as db:
            row = self._stored(db, task)
            if not row or row['stop_proven']:
                return row
            if row.get('drawing'):
                return _receipt(task, 'submission_unknown', error='python2d_stop_unknown')
            if self.clock() >= task['deadline_at']:
                return self._save(db, _receipt(task, 'cancelled'))
            require(task['producer_revision'] == self.revision, 'python2d_runtime_changed', 409)
            start = row['next_frame']
            end = min(start + CHUNK, recipe['frame_count'])
            # A crashed worker must not be mistaken for proof of a stopped job.
            self._save(db, dict(row, drawing=True))
        try:
            used = 0
            with closing(sqlite3.connect(self.path)) as cache:
                size = cache.execute('SELECT COALESCE(SUM(length(png)),0) FROM frames WHERE binding=? AND frame<?',
                                     (key, start)).fetchone()[0]
                for index, checksum, png in cache.execute('''SELECT frame,checksum,png FROM frames
                        WHERE binding=? AND frame>=? AND frame<? ORDER BY frame''', (key, start, end)):
                    if index != start + used or sha256(png).hexdigest() != checksum:
                        break
                    used += 1
            reused = used == end - start
            if not reused:
                self._draw(task, key, recipe, start, end, size)
            with self._db() as db:
                if self._stored(db, task)['status'] == 'cancelling' or self.clock() >= task['deadline_at']:
                    return self._save(db, _receipt(task, 'cancelled'))
                row['next_frame'] = end
                row['reused' if reused else 'rendered'] += end - start
                if end == recipe['frame_count']:
                    row.update(status='completed', stop_proven=True, output=self._output(db, task, key, recipe))
                return self._save(db, row)
        except (ServiceError, OSError, ValueError, StopIteration, ImportError, RuntimeError) as error:
            code = getattr(error, 'code', 'python2d_render_failed')
            if code == 'python2d_stop_unknown':
                return _receipt(task, 'submission_unknown', error=code)
            with self._db() as db:
                if code == 'python2d_stopped' or self._stored(db, task)['status'] == 'cancelling':
                    return self._save(db, _receipt(task, 'cancelled'))
                return self._save(db, _receipt(task, 'failed', error=code))

    def validate_output(self, task, output):
        key = _binding(task)
        with closing(sqlite3.connect(self.path)) as db:
            stored = self._stored(db, task)
            require(stored and stored['status'] == 'completed' and stored['output'] == output
                    and task['producer_revision'] == self.revision
                    and output == self._output(db, task, key, task['inputs']['recipe']),
                    'python2d_output_changed', 409)
            for checksum, png in db.execute('SELECT checksum,png FROM frames WHERE binding=?', (key,)):
                require(sha256(png).hexdigest() == checksum, 'python2d_frame_changed', 409)
        return True

    def frame(self, task, output, index):
        key = _binding(task)
        require(type(index) is int and 0 <= index < task['local_timing']['frame_count'],
                'python2d_frame_outside_resource', 422)
        with closing(sqlite3.connect(self.path)) as db:
            stored = self._stored(db, task)
            require(stored and stored['status'] == 'completed' and stored['output'] == output,
                    'python2d_output_changed', 409)
            row = db.execute('SELECT png FROM frames WHERE binding=? AND frame=?', (key, index)).fetchone()
        require(row and sha256(row[0]).hexdigest() == output['content']['descriptor']['hashes'][index],
                'python2d_frame_changed', 409)
        return row[0]
