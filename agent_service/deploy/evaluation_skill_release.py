"""Compile exact Git content into an immutable local evaluation release.

This creates files only. It does not publish, modify routes, call models, build
images or access a network. The application separately admits the catalog SHA.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import stat
import subprocess

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.evaluation_skills import (CATALOG_SCHEMA, SOURCE_REPOSITORY, CURRENT_SKILLS,
    NARRATION_FILES, NARRATION_SKILL_ID, VISUAL_FILES, EDITORIAL_SKILL_ID,
    EvaluationSkillRepository, require)


def _git(source, *args):
    try:
        result = subprocess.run(['git', '-C', str(source), *args], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise ServiceError('evaluation_skill_source_git_unavailable', 503) from None
    require(result.returncode == 0 and len(result.stdout) <= 256*1024,
        'evaluation_skill_source_git_invalid')
    return result.stdout


def build_release(source_repo, output, *, commit, content_version=None,
                  include_joint_plan_editorial_review=False, combined_reviews=False):
    require(type(commit) is str and re.fullmatch('[0-9a-f]{40}', commit),
        'evaluation_skill_source_commit_required')
    source = Path(source_repo)
    remote = _git(source, 'remote', 'get-url', 'origin').decode('utf-8').strip()
    require(remote in {SOURCE_REPOSITORY, SOURCE_REPOSITORY+'.git',
        'git@github.com:zmhhaha/panghu_skills.git'}, 'evaluation_skill_source_repository_changed')
    require(_git(source, 'rev-parse', commit+'^{commit}').decode('ascii').strip() == commit,
        'evaluation_skill_source_commit_changed')
    content_version = commit if content_version is None else content_version
    require(type(content_version) is str and re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.:@+-]{0,127}', content_version),
        'evaluation_skill_content_version_invalid')
    root = Path(output).absolute()
    require(not any(p.is_symlink() or getattr(p, 'is_junction', lambda: False)()
        for p in (root, *root.parents)), 'evaluation_skill_output_path_invalid')
    root.mkdir(parents=True, exist_ok=False)
    catalog = dict(schema=CATALOG_SCHEMA, source_repository=SOURCE_REPOSITORY,
        source_commit=commit, content_version=content_version, skills=[])
    paths = []
    skill_ids = ['picture-learning-review', 'video-learning-review', 'effect-review',
                 'capability-review', 'production-review']
    require(not (combined_reviews and include_joint_plan_editorial_review), 'evaluation_skill_modes_conflict')
    if combined_reviews:
        source_catalog = json.loads(_git(source, 'show', commit+':catalog.json'))
        rows = source_catalog['skills']
        require(source_catalog['schema'] == 'panghu.skills.catalog.v1' and len(rows) == len(CURRENT_SKILLS)
            and {row['id'] for row in rows} == CURRENT_SKILLS, 'evaluation_skill_source_catalog_invalid')
        skill_ids = sorted(CURRENT_SKILLS)
    elif include_joint_plan_editorial_review:
        skill_ids.append(EDITORIAL_SKILL_ID)
    for skill_id in skill_ids:
        prefix = 'skills/evaluation/' + skill_id + '/'
        files = []
        names = ('SKILL.md', 'references/guidance.md', 'provenance.json')
        if combined_reviews:
            package = next(row for row in rows if row['id'] == skill_id)
            declared = {entry['path']: entry for entry in package['files']}
            require(len(declared) == len(package['files']) and package['path'] == prefix.rstrip('/'),
                'evaluation_skill_source_catalog_invalid')
            names = sorted((NARRATION_FILES if skill_id == NARRATION_SKILL_ID else VISUAL_FILES) | {'provenance.json'})
        for name in names:
            raw = _git(source, 'show', commit+':'+prefix+name)
            if combined_reviews:
                entry = declared.get(prefix + name)
                require(entry and entry['sha256'] == hashlib.sha256(raw).hexdigest() and entry['bytes'] == len(raw),
                    'evaluation_skill_source_catalog_changed')
            target = root/skill_id/name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw); paths.append(target)
            if name != 'provenance.json':
                files.append(dict(path=name, sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw)))
            else:
                provenance_sha256 = hashlib.sha256(raw).hexdigest()
        files.sort(key=lambda item: item['path'])
        catalog['skills'].append(dict(id=skill_id, files=files,
            package_sha256=digest(dict(skill_id=skill_id, files=files)),
            provenance_sha256=provenance_sha256))
    raw = canonical_bytes(catalog)
    checksum = hashlib.sha256(raw).hexdigest()
    catalog_path = root/'catalog.json'; catalog_path.write_bytes(raw); paths.append(catalog_path)
    repository = EvaluationSkillRepository(root, checksum)
    for skill_id in skill_ids:
        repository.freeze(skill_id)
    for path in paths:
        path.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    return dict(schema=CATALOG_SCHEMA, source_commit=commit, content_version=content_version,
        catalog_sha256=checksum, skills=skill_ids,
        files=len(paths),
        model_requests=0, published=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-repo', required=True, type=Path)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--content-version')
    parser.add_argument('--include-joint-plan-editorial-review', action='store_true')
    parser.add_argument('--combined-reviews', action='store_true',
        help='Compile the nine-skill release including both editorial stages and visual aesthetics')
    args = parser.parse_args()
    print(json.dumps(build_release(args.source_repo, args.output, commit=args.commit,
        content_version=args.content_version,
        include_joint_plan_editorial_review=args.include_joint_plan_editorial_review,
        combined_reviews=args.combined_reviews), sort_keys=True))


if __name__ == '__main__':
    main()
