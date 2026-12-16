"""Preview or publish a Canvas library addition against an exact archived release.

Run inside the creation executor. Without --apply only temporary archive
storage is used. Live learning records stay pending for the next compilation.
"""
import argparse
from contextlib import closing, nullcontext
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from agent_service.animation_wikiskill_contract import (
    RESULT_SCHEMA, require, validate_release, validate_result,
)
from agent_service.contracts import digest
from .ink_landscape_knowledge import capture_ink_landscape_records
from .wikiskill_archive import WikiSkillArchive
from .wikiskill_canvas_library import attach_canvas_library, INK_SKILL
from .wikiskill_publication import snapshot_input


def _base(path, release_id, checksum):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        row = db.execute('SELECT r.document,s.document FROM wikiskill_releases r '
            'JOIN wikiskill_active a ON a.release_id=r.id AND a.owner=r.owner '
            "JOIN wikiskill_snapshots s ON s.owner=r.owner AND s.id=json_extract(r.document, '$.snapshot_id') "
            'WHERE r.id=?', (release_id,)).fetchone()
        require(row is not None, 'animation_wikiskill_base_changed', 409)
        base = validate_release(json.loads(row[0]))
        require(base['id'] == release_id and base['sha256'] == checksum, 'animation_wikiskill_base_changed', 409)
        require(db.execute("SELECT id FROM wikiskill_jobs WHERE owner=? AND state NOT IN ('published','failed')",
            (base['owner'],)).fetchone() is None, 'animation_wikiskill_publication_in_progress', 409)
        return base, json.loads(row[1])


def _prepare(base, previous, archive):
    excluded = {row['record_id'] for row in base['exclusions']}
    removed = {item['record_id'] for item in previous.manifest_entries()
        if item['kind'] in ('drawing_library', 'drawing_library_documentation')
        and item['record_id'].startswith('drawing-library:ink-landscape:')}
    require(removed <= excluded and all(item['skill_id'] != INK_SKILL for item in base['packages']),
        'animation_wikiskill_canvas_requires_compilation', 409)
    library = capture_ink_landscape_records()

    def records():
        for row in previous.iter_records():
            if row['record_id'] not in removed:
                yield row
        yield from library

    # Re-freeze only immutable records. Capturing live projects here would
    # consume pending changes without their normal incremental compilation.
    source = archive.freeze(base['owner'], records())
    with archive.open(base['owner'], source['snapshot']['id'], expected_sha256=source['snapshot']['sha256'],
            expected_archive_sha256=source['sha256']) as current:
        document = snapshot_input(current)
        exclusions = [row for row in base['exclusions'] if row['record_id'] not in removed]
        exclusions.extend(dict(record_id=row['record_id'], reason='原始研究资料留作后续编译，当前只发布绘图库接口与创作参考。')
                          for row in library)
        result = dict(schema=RESULT_SCHEMA, input_sha256=digest(document), snapshot_sha256=current.header['sha256'],
            evidence_scope=base['evidence_scope'], limitations=base['limitations'],
            summary=f"基于 v{base['sequence']} 补充 Canvas 可选绘图库 ink-landscape。保留原有技能，未调用模型或编译新作品。",
            packages=base['packages'], index=base['index'], exclusions=exclusions)
        result = attach_canvas_library(result, current)
        require(result['packages'][:len(base['packages'])] == base['packages']
                and result['index'][:len(base['index'])] == base['index'],
                'animation_wikiskill_canvas_requires_compilation', 409)
        validate_result(result, digest(document), document, compilation_revision='4',
            require_admitted_video_evidence=True)
    return source, document, result


def update(database, release_id, checksum, *, apply=False):
    path = Path(database).absolute()
    base, previous_ref = _base(path, release_id, checksum)
    archive = WikiSkillArchive(path.parent / 'wikiskill-record-archive')
    with archive.open(base['owner'], base['snapshot_id'], expected_sha256=base['snapshot_sha256'],
            expected_archive_sha256=previous_ref['sha256']) as previous:
        with (nullcontext() if apply else TemporaryDirectory(prefix='canvas-preview-')) as temporary:
            source, document, result = _prepare(base, previous, archive if apply else WikiSkillArchive(temporary))
    child, = [item for item in result['packages'] if item['skill_id'] == INK_SKILL]
    report = dict(base_release_id=base['id'], base_sequence=base['sequence'], base_sha256=base['sha256'],
        package_sha256=child['sha256'], source_records=source['record_count'], packages=len(result['packages']),
        source_revision=child['runtime_requirements']['drawing_libraries']['ink-landscape']['source_revision'],
        no_model_request=True, applied=False)
    if apply:
        from .animation_wikiskill_store import AnimationWikiSkillStore
        release = AnimationWikiSkillStore(path)._publish_canvas_update(base, source, document, result)
        report.update(applied=True, release_id=release['id'], sequence=release['sequence'], sha256=release['sha256'])
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--base-release-id', required=True)
    parser.add_argument('--base-sha256', required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    print(json.dumps(update(args.database, args.base_release_id, args.base_sha256, apply=args.apply)))


if __name__ == '__main__':
    main()
