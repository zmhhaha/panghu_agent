"""Immutable project PNGs and adopted image manifests for film assembly."""
import hashlib
from io import BytesIO
import json
import re
import time

from PIL import Image

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_resource_plan_contract import IMAGE_POSTPROCESS


MAX_PNG = 6 * 1024 * 1024
SHA256 = re.compile('[a-f0-9]{64}')
PREFIX = 'assets/generated/'


def inspect_png(data):
    """Check size before decompression, verify PNG chunks and actually decode pixels."""
    if (type(data) is not bytes or not 0 < len(data) <= MAX_PNG
            or not data.endswith(b'\x00\x00\x00\x00IEND\xaeB\x60\x82')):
        raise ValueError('generated_image_png_invalid')
    try:
        with Image.open(BytesIO(data), formats=['PNG']) as image:
            width, height = image.size
            if max(width, height) > 1536 or image.n_frames != 1:
                raise ValueError('generated_image_png_invalid')
            image.verify()
        with Image.open(BytesIO(data), formats=['PNG']) as image:
            image.load()
    except (Image.DecompressionBombError, OSError, SyntaxError, ValueError, OverflowError) as exc:
        raise ValueError('generated_image_png_invalid') from exc
    return dict(sha256=hashlib.sha256(data).hexdigest(), width=width, height=height, bytes=len(data))


def require(value, code='generated_image_manifest_changed', status=409):
    if not value:
        raise ServiceError(code, status)


def verify_auxiliary(candidate, depth_png):
    """Validate the optional map against the exact color plate sent for review."""
    steps = candidate.get('postprocess', [])
    require(type(steps) is list and steps == [op for op in IMAGE_POSTPROCESS if op in steps])
    if 'depth' not in steps:
        require('depth_png' not in candidate and depth_png is None)
        return None
    require(depth_png is not None)
    info = inspect_png(depth_png)
    main = candidate['png']
    scale = 2 if 'upscale' in steps else 1
    require(info == candidate.get('depth_png') and info['sha256'] != main['sha256']
            and info['width'] * scale == main['width'] and info['height'] * scale == main['height'])
    with Image.open(BytesIO(depth_png), formats=['PNG']) as image:
        require(image.mode == 'L' and 'transparency' not in image.info)
    return info


def asset_path(sha256):
    if type(sha256) is not str or not SHA256.fullmatch(sha256):
        raise ValueError('generated_image_sha256_invalid')
    return PREFIX + sha256 + '.png'


class GeneratedImageStore:
    """Service-side storage. A successful put alone never grants permission to render."""
    def __init__(self, business_store):
        self.business = business_store
        with business_store.transaction() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS generated_image_files (
                    owner TEXT NOT NULL, project_id TEXT NOT NULL, sha256 TEXT NOT NULL,
                    data BLOB NOT NULL, PRIMARY KEY(owner,project_id,sha256));
                CREATE TABLE IF NOT EXISTS generated_image_adoptions (
                    owner TEXT NOT NULL, project_id TEXT NOT NULL, sha256 TEXT NOT NULL,
                    manifest TEXT NOT NULL, adopted_by TEXT NOT NULL, adopted_at REAL NOT NULL,
                    PRIMARY KEY(owner,project_id,sha256));
            ''')

    def put(self, owner, project_id, png_bytes):
        info = inspect_png(png_bytes)
        with self.business.transaction() as db:
            self.business._project(db, owner, project_id)
            key = (owner, project_id, info['sha256'])
            db.execute('INSERT OR IGNORE INTO generated_image_files VALUES(?,?,?,?)', (*key, png_bytes))
            require(self._read(db, *key) == png_bytes, 'generated_image_file_changed')
        return info

    def read(self, owner, project_id, sha256):
        with self.business.transaction() as db:
            self.business._project(db, owner, project_id)
            return self._read(db, owner, project_id, sha256)

    def is_adopted(self, owner, project_id, sha256):
        asset_path(sha256)
        with self.business.transaction() as db:
            self.business._project(db, owner, project_id)
            rows = db.execute('SELECT manifest,sha256 FROM generated_image_adoptions '
                              'WHERE owner=? AND project_id=?', (owner, project_id))
            for row in rows:
                manifest = json.loads(row['manifest'])
                require(digest(manifest) == row['sha256'])
                if any(item['candidate']['png']['sha256'] == sha256 for item in manifest['images']):
                    return True
        return False

    @staticmethod
    def _read(db, owner, project_id, sha256):
        asset_path(sha256)
        row = db.execute('SELECT data FROM generated_image_files WHERE owner=? AND project_id=? AND sha256=?',
                         (owner, project_id, sha256)).fetchone()
        require(row is not None, 'generated_image_not_found', 404)
        data = row['data']
        require(type(data) is bytes and hashlib.sha256(data).hexdigest() == sha256,
                'generated_image_file_changed')
        return data

    def adopt(self, db, run, expected_sha256, actor):
        """Call inside the same transaction as the assets checkpoint."""
        manifest = run['image_manifest']
        owner, project_id = run['owner'], run['project_id']
        self.business._project(db, owner, project_id)
        require(not run.get('cancel_requested') and not run.get('draining')
                and manifest['run_id'] == run['id'] and manifest['project_id'] == project_id
                and manifest['film_sha256'] == digest(run['film'])
                and expected_sha256 == digest(manifest) == run['image_manifest_sha256'])
        for item in manifest['images']:
            candidate, review = item['candidate'], item['review']
            require(review['passed'] is True and review['candidate_sha256'] == digest(candidate))
            info = candidate['png']
            require(inspect_png(self._read(db, owner, project_id, info['sha256'])) == info)
            depth = candidate.get('depth_png')
            data = None
            if depth is not None:
                require(type(depth) is dict and type(depth.get('sha256')) is str
                        and SHA256.fullmatch(depth['sha256']))
                data = self._read(db, owner, project_id, depth['sha256'])
            verified = verify_auxiliary(candidate, data)
            if verified is not None:
                require(review.get('seen_sha256') == info['sha256']
                        and review.get('depth_sha256') == verified['sha256'])
            else:
                require('depth_sha256' not in review)
        db.execute('INSERT OR IGNORE INTO generated_image_adoptions VALUES(?,?,?,?,?,?)',
                   (owner, project_id, expected_sha256, json.dumps(manifest), actor, time.time()))
        run['adopted_image_manifest_sha256'] = expected_sha256

    def resolve(self, db, owner, project_id, film_sha256, scene_id, reference):
        """Resolve one scene from the immutable adopted batch, never from user-supplied paths."""
        require(type(reference) is dict and set(reference) == {'kind', 'manifest_sha256'}
                and reference['kind'] == 'image' and type(reference['manifest_sha256']) is str
                and SHA256.fullmatch(reference['manifest_sha256']), 'film_resource_references_invalid', 422)
        row = db.execute('SELECT manifest FROM generated_image_adoptions '
                         'WHERE owner=? AND project_id=? AND sha256=?',
                         (owner, project_id, reference['manifest_sha256'])).fetchone()
        require(row is not None, 'generated_image_not_adopted', 409)
        manifest = json.loads(row['manifest'])
        require(digest(manifest) == reference['manifest_sha256'] and manifest['project_id'] == project_id
                and manifest['film_sha256'] == film_sha256)
        assets, instructions = {}, []
        for item in manifest['images']:
            candidate = item['candidate']
            rows = [p for p in candidate['placements'] if p['scene_id'] == scene_id]
            if not rows:
                continue
            info = candidate['png']
            path = asset_path(info['sha256'])
            if path not in assets:
                assets[path] = self._read(db, owner, project_id, info['sha256'])
            instruction = dict(path=path, width=info['width'], height=info['height'],
                objective=candidate['objective'], placements=[{k: p[k] for k in
                    ('placement_id', 'shot_id', 'start_frame', 'frame_count', 'fit')} for p in rows])
            if candidate.get('postprocess'):
                instruction['postprocess'] = candidate['postprocess']
            if 'depth_png' in candidate:
                depth = candidate['depth_png']
                depth_path = asset_path(depth['sha256'])
                if depth_path not in assets:
                    assets[depth_path] = self._read(db, owner, project_id, depth['sha256'])
                instruction['depth'] = dict(path=depth_path, width=depth['width'], height=depth['height'])
            instructions.append(instruction)
        require(bool(instructions), 'generated_image_scene_not_authorized')
        return assets, instructions


def image_reference(ref):
    return type(ref) is dict and ref.get('kind') == 'image'


def merge_images(assets, images):
    for path, raw in images.items():
        require(path not in assets or assets[path] == raw, 'generated_image_path_collision')
        assets[path] = raw
    require(len(assets) <= 128 and sum(map(len, assets.values())) <= 48 * 1024 * 1024,
            'production_run_resource_budget_exceeded', 413)
