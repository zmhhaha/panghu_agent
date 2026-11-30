"""Pure evidence deltas and compiler-authored patches; no publication or prose repair.

An archive exposes ``header``, ``iter_records()`` (or ``page(offset, limit)``)
and ``read_record(record_id)``. Only record metadata stays resident while its
originals are streamed and hashed. A standard frozen snapshot dict also works.
Delivered context is not proof that a model read every original or understood it.
"""
from copy import deepcopy
import hashlib
import json

from . import animation_wikiskill_contract as C
from .animation_skills_contract import validate_skill_package
from .contracts import canonical_bytes, digest

PLAN_SCHEMA = 'video.animation-wikiskill-incremental-plan.v1'
PATCH_SCHEMA = 'video.animation-wikiskill-incremental-patch.v1'
PATCH_COMPACT_SCHEMA = 'video.animation-wikiskill-incremental-patch.v2'
CONTEXT_KIND = 'wikiskill_incremental_context'
SCOPE = 'delta_and_dependency_context_not_all_originals_read'
_HEADER = {'schema', 'id', 'owner', 'captured_at', 'sha256'}
_PREFIX = 'wikiskill-incremental:'


def expand_incremental_patch(value, compiler_document):
    """Expand only compact evidence addresses, never reasons or Skill text."""
    if type(value) is dict and value.get('schema') == PATCH_SCHEMA:
        return deepcopy(value)
    _require(type(value) is dict and value.get('schema') == PATCH_COMPACT_SCHEMA,
             'patch_schema_required')
    from .animation_wikiskill_compact import expand_ranges
    document = C.validate_input(compiler_document, compilation_revision='4')
    result = deepcopy(value)
    _require(type(result.get('index')) is list and type(result.get('exclusions')) is list, 'patch_invalid')
    context = {row['record_id'] for row in document['records'] if row['kind'] == CONTEXT_KIND}
    result['schema'] = PATCH_SCHEMA
    for row in result['index']:
        _require(type(row) is dict and set(row) == {'skill_id', 'parent_skill_id', 'source_record_ranges'}, 'index_invalid')
        sources = expand_ranges(row.pop('source_record_ranges'), document)
        _require(not context & set(sources), 'synthetic_context_is_not_source')
        row['source_record_ids'] = sources
    exclusions = []
    for row in result['exclusions']:
        _require(type(row) is dict and set(row) == {'record_ranges', 'reason'}, 'exclusion_invalid')
        identities = expand_ranges(row['record_ranges'], document)
        _require(not context & set(identities), 'synthetic_context_is_not_source')
        exclusions.extend(dict(record_id=identity, reason=row['reason']) for identity in identities)
    result['exclusions'] = exclusions
    return result


def _require(ok, suffix='invalid'):
    C.require(ok, 'animation_wikiskill_incremental_' + suffix, 409)


def _record(row):
    _require(type(row) is dict and set(row) == {'record_id', 'kind', 'content', 'sha256'}, 'record_invalid')
    C.identity(row['record_id']); C.identity(row['kind']); C.checksum(row['sha256'])
    _require(type(row['content']) is dict and digest(row['content']) == row['sha256'], 'record_changed')
    raw = canonical_bytes(row)
    _require(len(raw) <= C.RECORD_MAX_BYTES, 'record_too_large')
    return raw


def _links(value):
    """Structured evidence identities only; never interpret code or free prose."""
    result = set()
    if type(value) is dict:
        for key, child in value.items():
            if key in {'files', 'source', 'prompt', 'instructions', 'knowledge_snapshot'}:
                continue
            if key in {'record_id', 'source_record_ids', 'evidence_ids', 'feedback_id',
                       'commission_id', 'project_id', 'experiment_id', 'operation_id',
                       'candidate_id', 'method_version_id', 'research_record_ids'}:
                result.update(item for item in (child if type(child) is list else [child])
                              if type(item) is str)
            if type(child) in (dict, list):
                result.update(_links(child))
    elif type(value) is list:
        for child in value:
            if type(child) in (dict, list):
                result.update(_links(child))
    return result


class _Snapshot:
    def __init__(self, source):
        self.source, self.refs, self.aliases, self.hints, self.withdrawals = source, {}, {}, {}, {}
        self.inline = type(source) is dict
        if self.inline:
            _require(set(source) == _HEADER | {'records'} and type(source['records']) is list, 'snapshot_invalid')
            header = {key: source[key] for key in _HEADER}
            self.originals = {}
        else:
            header = getattr(source, 'header', None)
            header = header() if callable(header) else header
            _require(type(header) is dict and _HEADER <= set(header), 'archive_header_invalid')
            header = {key: header[key] for key in _HEADER}
            _require(callable(getattr(source, 'read_record', None)), 'archive_reader_required')
        _require(header['schema'] == C.SNAPSHOT_SCHEMA, 'snapshot_invalid')
        C.uuid_identity(header['id']); C.identity(header['owner']); C.checksum(header['sha256'])
        _require(type(header['captured_at']) in (int, float) and header['captured_at'] > 0, 'snapshot_invalid')
        self.header = dict(header)
        hasher, previous = hashlib.sha256(), None
        hasher.update(b'{')
        keys = sorted((_HEADER - {'sha256'}) | {'records'})
        for index, key in enumerate(keys):
            if index:
                hasher.update(b',')
            hasher.update(canonical_bytes(key) + b':')
            if key != 'records':
                hasher.update(canonical_bytes(header[key]))
                continue
            hasher.update(b'[')
            for count, row in enumerate(self._iter()):
                raw = _record(row)
                identity = row['record_id']
                _require(previous is None or previous < identity, 'record_order_or_duplicate')
                previous = identity
                if count:
                    hasher.update(b',')
                hasher.update(raw)
                self.refs[identity] = dict(record_id=identity, kind=row['kind'], sha256=row['sha256'],
                    file_sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))
                self.aliases.setdefault(identity, set()).add(identity)
                own_id = row['content'].get('id')
                if type(own_id) is str:
                    self.aliases.setdefault(own_id, set()).add(identity)
                self.hints[identity] = _links(row['content'])
                if self.inline:
                    self.originals[identity] = row  # References only, no copied source bodies.
                if row['kind'] == 'feedback_withdrawal':
                    target = row['content'].get('feedback_id')
                    _require(type(target) is str and bool(target), 'withdrawal_invalid')
                    self.withdrawals.setdefault('feedback:' + target, set()).add(identity)
                elif row['kind'] == 'feedback' and row['content'].get('withdrawn') is True:
                    self.withdrawals.setdefault(identity, set()).add(identity)
            hasher.update(b']')
        hasher.update(b'}')
        _require(hasher.hexdigest() == header['sha256'], 'snapshot_changed')

    def _iter(self):
        if self.inline:
            yield from self.source['records']
        elif callable(getattr(self.source, 'iter_records', None)):
            yield from self.source.iter_records()
        else:
            page = getattr(self.source, 'page', None)
            _require(callable(page), 'archive_iterator_required')
            offset = 0
            while offset is not None:
                value = page(offset=offset, limit=128)
                _require(type(value) is dict and type(value.get('records')) is list, 'archive_page_invalid')
                yield from value['records']
                next_offset = value.get('next_offset')
                _require(next_offset is None or type(next_offset) is int and next_offset > offset, 'archive_page_invalid')
                offset = next_offset

    def read(self, identity):
        _require(identity in self.refs, 'record_not_found')
        row = self.originals[identity] if self.inline else self.source.read_record(identity)
        raw = _record(row)
        _require(row['record_id'] == identity and hashlib.sha256(raw).hexdigest() == self.refs[identity]['file_sha256'],
                 'archive_record_changed')
        return row

    def document(self, *, note='', compilation_revision='4'):
        rows = [dict(ref, file_name=f'records/{index:06d}.json')
                for index, ref in enumerate(self.refs.values())]
        return C.validate_input(dict(schema=C.INPUT_SCHEMA, snapshot=dict(self.header), records=rows,
            note=note, evidence_scope=C.EVIDENCE_SCOPE), compilation_revision=compilation_revision)


def _inputs(base_release, base_snapshot, current_snapshot):
    release = C.validate_release(base_release)
    old, current = _Snapshot(base_snapshot), _Snapshot(current_snapshot)
    _require(release['owner'] == old.header['owner'] == current.header['owner']
        and release['snapshot_id'] == old.header['id']
        and release['snapshot_sha256'] == old.header['sha256'], 'base_binding_changed')
    used = {identity for row in release['index'] for identity in row['source_record_ids']}
    excluded = {row['record_id'] for row in release['exclusions']}
    _require(not used & excluded and used | excluded == set(old.refs), 'base_coverage_incomplete')
    return release, old, current


def _ancestors(identities, parents):
    result = set()
    for identity in identities:
        seen = set()
        while identity is not None:
            _require(identity not in seen and identity in parents, 'hierarchy_invalid')
            seen.add(identity); result.add(identity)
            identity = parents[identity]
    return result


def _plan(release, old, current):
    before, after = set(old.refs), set(current.refs)
    added, removed = after - before, before - after
    changed = {key for key in before & after
               if any(old.refs[key][field] != current.refs[key][field] for field in ('kind', 'sha256'))}
    aliases = {}
    for view in (old, current):
        for key, values in view.aliases.items():
            aliases.setdefault(key, set()).update(values)
    dependencies = {}
    for view in (old, current):
        for key, hints in view.hints.items():
            dependencies.setdefault(key, set()).update(
                target for hint in hints for target in aliases.get(hint, ()) if target != key)
    invalid = changed | removed
    withdrawals = []
    for target, markers in sorted(current.withdrawals.items()):
        present = target in after or target in before
        _require(present, 'withdrawal_target_missing')
        withdrawals.append(dict(record_id=target, withdrawal_record_ids=sorted(markers)))
        if markers & (added | changed) or target in changed:
            invalid.add(target)
        for row in release['index']:
            if target in row['source_record_ids'] and not markers & set(row['source_record_ids']):
                invalid.add(target)
    reverse = {}
    for key, targets in dependencies.items():
        for target in targets:
            reverse.setdefault(target, set()).add(key)
    pending = list(invalid)
    while pending:
        for key in reverse.get(pending.pop(), set()) - invalid:
            invalid.add(key); pending.append(key)
    parents = {row['skill_id']: row['parent_skill_id'] for row in release['index']}
    affected = _ancestors({row['skill_id'] for row in release['index']
        if invalid & set(row['source_record_ids'])}, parents)
    decisions = (added | changed | invalid) & after
    selected = set(decisions)
    for row in release['index']:
        if row['skill_id'] in affected:
            selected.update(set(row['source_record_ids']) & after)
    for row in withdrawals:
        if row['record_id'] in selected or row['record_id'] in invalid or set(row['withdrawal_record_ids']) & selected:
            selected.update({row['record_id']} & after)
            selected.update(row['withdrawal_record_ids'])
    pending = list(selected)
    while pending:
        for key in (dependencies.get(pending.pop(), set()) & after) - selected:
            selected.add(key); pending.append(key)
    refs = lambda keys, view: [{field: view.refs[key][field] for field in ('record_id', 'kind', 'sha256')}
                              for key in sorted(keys)]
    value = dict(schema=PLAN_SCHEMA, base_release_sha256=release['sha256'],
        base_snapshot=dict(old.header), current_snapshot=dict(current.header),
        added=refs(added, current), changed=[dict(row, previous_sha256=old.refs[row['record_id']]['sha256'],
            previous_kind=old.refs[row['record_id']]['kind']) for row in refs(changed, current)],
        removed=refs(removed, old), invalidated_record_ids=sorted(invalid), withdrawals=withdrawals,
        affected_package_ids=sorted(affected), retained_package_ids=sorted(set(parents) - affected),
        decision_record_ids=sorted(decisions), selected_original_record_ids=sorted(selected),
        context_record_ids=sorted(selected - added - changed), archived_current_record_count=len(after),
        requires_compilation=bool(added or changed or removed or affected), evidence_scope=SCOPE)
    return dict(value, sha256=digest(value))


def plan_incremental(base_release, base_snapshot, current_snapshot):
    """Bind real source identities and find invalidated packages and ancestors."""
    return _plan(*_inputs(base_release, base_snapshot, current_snapshot))


def _context_records(label, value, namespace):
    """Lossless UTF-8 JSON fragments also handle a base release above 4 MiB."""
    raw = canonical_bytes(value)
    # Escaping a JSON fragment into a context string can expand it sixfold.
    size = max(1, (C.RECORD_MAX_BYTES - 4096) // 6)
    content = raw.decode('utf-8')
    count = max(1, (len(content) + size - 1) // size)
    payload_hash = hashlib.sha256(raw).hexdigest()
    for index in range(count):
        chunk = content[index * size:(index + 1) * size]
        payload = dict(role=label, encoding='utf-8-json-fragments', part_index=index,
            part_count=count, payload_sha256=payload_hash, text=chunk)
        row = dict(record_id=f'{_PREFIX}{namespace}:{label}:{index:06d}',
                   kind=CONTEXT_KIND, content=payload, sha256=digest(payload))
        _record(row)
        yield row


def iter_incremental_records(base_release, base_snapshot, current_snapshot, *, plan=None,
                             note='', compilation_revision='4'):
    """Return only base text, effective deltas and necessary current originals.

    The caller archives the full current snapshot independently. Synthetic
    context records are compiler navigation, never new source evidence.
    """
    release, old, current = _inputs(base_release, base_snapshot, current_snapshot)
    expected = _plan(release, old, current)
    _require(plan is None or plan == expected, 'plan_changed')
    namespace = expected['sha256']
    yield from _context_records('plan-summary', dict(
        plan_sha256=namespace, base_release_sha256=release['sha256'],
        current_snapshot_sha256=current.header['sha256'],
        added_count=len(expected['added']), changed_count=len(expected['changed']), removed_count=len(expected['removed']),
        selected_original_record_count=len(expected['selected_original_record_ids']),
        archived_current_record_count=expected['archived_current_record_count'],
        affected_package_ids=expected['affected_package_ids'], retained_package_ids=expected['retained_package_ids'],
        requires_compilation=expected['requires_compilation'], evidence_scope=SCOPE), namespace)
    yield from _context_records('plan', expected, namespace)
    head = {key: value for key, value in release.items() if key not in {'packages', 'index', 'exclusions'}}
    yield from _context_records('base-release', head, namespace)
    rows = {row['skill_id']: row for row in release['index']}
    yield from _context_records('base-package-catalog', [dict(
        skill_id=package['skill_id'], name=package['name'], description=package['description'],
        package_sha256=package['sha256'], parent_skill_id=rows[package['skill_id']]['parent_skill_id'],
        source_record_count=len(rows[package['skill_id']]['source_record_ids']),
        context_role=f'base-package-{index:06d}',
        affected=package['skill_id'] in expected['affected_package_ids'])
        for index, package in enumerate(release['packages'])], namespace)
    for index, package in enumerate(release['packages']):
        yield from _context_records(f'base-package-{index:06d}', package, namespace)
    yield from _context_records('base-index', release['index'], namespace)
    yield from _context_records('base-exclusions', release['exclusions'], namespace)
    yield from _context_records('base-source-manifest', old.document(compilation_revision=compilation_revision), namespace)
    yield from _context_records('current-source-manifest',
        current.document(note=note, compilation_revision=compilation_revision), namespace)
    for ref in expected['removed']:
        yield from _context_records('removed-' + hashlib.sha256(ref['record_id'].encode()).hexdigest(), ref, namespace)
    for identity in expected['selected_original_record_ids']:
        _require(not identity.startswith(_PREFIX), 'reserved_record_identity')
        yield deepcopy(current.read(identity))


def build_incremental_records(base_release, base_snapshot, current_snapshot, **options):
    """Small-fixture convenience; production should stream iter_incremental_records."""
    records = list(iter_incremental_records(base_release, base_snapshot, current_snapshot, **options))
    _require(len({row['record_id'] for row in records}) == len(records), 'duplicate_record')
    return sorted(records, key=lambda row: row['record_id'])


def _merge(patch, plan, release, old, current, input_document, compilation_revision):
    fields = {'schema', 'plan_sha256', 'base_release_sha256', 'current_snapshot_sha256',
              'summary', 'packages', 'index', 'retained_package_ids', 'removed_package_ids', 'exclusions', 'limitations'}
    _require(type(patch) is dict and set(patch) == fields and patch['schema'] == PATCH_SCHEMA
        and patch['plan_sha256'] == plan['sha256'] and patch['base_release_sha256'] == release['sha256']
        and patch['current_snapshot_sha256'] == current.header['sha256'], 'patch_binding_changed')
    for field in ('packages', 'index', 'retained_package_ids', 'removed_package_ids', 'exclusions'):
        _require(type(patch[field]) is list, 'patch_invalid')
    base_packages = {row['skill_id']: row for row in release['packages']}
    base_index = {row['skill_id']: row for row in release['index']}
    _require(all(type(key) is str for field in ('retained_package_ids', 'removed_package_ids')
                 for key in patch[field]), 'package_partition_invalid')
    retained, removed = set(patch['retained_package_ids']), set(patch['removed_package_ids'])
    _require(len(retained) == len(patch['retained_package_ids']) and len(removed) == len(patch['removed_package_ids'])
        and retained <= set(base_packages) and removed <= set(base_packages), 'package_partition_invalid')
    replacements = [validate_skill_package(row) for row in
        C.normalize_agent_result(dict(packages=patch['packages']))['packages']]
    replaced = {row['skill_id'] for row in replacements}
    _require(len(replaced) == len(replacements) and not retained & replaced and not retained & removed
        and not replaced & removed and (retained | removed | (replaced & set(base_packages))) == set(base_packages)
        and not retained & set(plan['affected_package_ids']), 'package_partition_invalid')
    packages = [deepcopy(row) for row in release['packages'] if row['skill_id'] in retained] + deepcopy(replacements)
    _require(all(type(row) is dict and set(row) == {'skill_id', 'parent_skill_id', 'source_record_ids'}
        and type(row['skill_id']) is str and type(row['source_record_ids']) is list
        and all(type(key) is str for key in row['source_record_ids']) for row in patch['index']), 'index_invalid')
    _require({row['skill_id'] for row in patch['index']} == replaced and len(patch['index']) == len(replaced), 'index_invalid')
    index = [deepcopy(row) for row in release['index'] if row['skill_id'] in retained] + deepcopy(patch['index'])
    parents = {row['skill_id']: row['parent_skill_id'] for row in index}
    _ancestors(set(parents), parents)
    old_parents = {key: row['parent_skill_id'] for key, row in base_index.items()}
    structural = replaced - set(base_packages)
    moved = {row['skill_id'] for row in patch['index'] if row['skill_id'] in old_parents
             and row['parent_skill_id'] != old_parents[row['skill_id']]}
    required = _ancestors(removed | moved, old_parents) | _ancestors(structural | moved, parents)
    _require(not required & retained, 'structural_ancestor_not_recompiled')
    used = {key for row in index for key in row['source_record_ids']}
    _require(used <= set(current.refs), 'evidence_not_current')
    for row in plan['withdrawals']:
        for item in index:
            sources = set(item['source_record_ids'])
            _require(row['record_id'] not in sources or bool(sources & set(row['withdrawal_record_ids'])),
                     'withdrawal_context_required')
    mutable = set(plan['decision_record_ids'])
    for identity in replaced | removed:
        if identity in base_index:
            mutable.update(base_index[identity]['source_record_ids'])
    inherited = [deepcopy(row) for row in release['exclusions']
        if row['record_id'] in current.refs and row['record_id'] not in used
        and row['record_id'] not in mutable
        and all(old.refs[row['record_id']][key] == current.refs[row['record_id']][key] for key in ('kind', 'sha256'))]
    inherited_ids = {row['record_id'] for row in inherited}
    for row in patch['exclusions']:
        _require(type(row) is dict and set(row) == {'record_id', 'reason'}
            and type(row['record_id']) is str and row['record_id'] in mutable & set(current.refs)
            and row['record_id'] not in inherited_ids, 'exclusion_not_a_new_decision')
    if input_document is None:
        input_document = current.document(compilation_revision=compilation_revision)
    else:
        checked = C.validate_input(input_document, compilation_revision=compilation_revision)
        _require(checked['snapshot'] == current.header
            and checked == current.document(note=checked['note'], compilation_revision=compilation_revision),
            'input_binding_changed')
    value = dict(schema=C.RESULT_SCHEMA, input_sha256=digest(input_document), snapshot_sha256=current.header['sha256'],
        evidence_scope=C.EVIDENCE_SCOPE, summary=patch['summary'], packages=packages, index=index,
        exclusions=inherited + deepcopy(patch['exclusions']), limitations=deepcopy(patch['limitations']))
    return C.validate_result(value, digest(input_document), input_document, compilation_revision=compilation_revision)


def merge_incremental_patch(patch, plan, base_release, base_snapshot, current_snapshot, *,
                            input_document=None, compilation_revision='4'):
    """Authoritative host merge: check actual archived originals and the plan."""
    release, old, current = _inputs(base_release, base_snapshot, current_snapshot)
    _require(plan == _plan(release, old, current), 'plan_changed')
    return _merge(patch, plan, release, old, current, input_document, compilation_revision)


class _Manifest:
    """Frozen inventory for worker feedback; this is not original-file custody."""
    def __init__(self, document, compilation_revision):
        self.document_value = C.validate_input(document, compilation_revision=compilation_revision)
        self.header = dict(self.document_value['snapshot'])
        self.refs = {row['record_id']: {key: row[key] for key in
            ('record_id', 'kind', 'sha256', 'file_sha256', 'bytes')} for row in self.document_value['records']}

    def document(self, *, note='', compilation_revision='4'):
        result = deepcopy(self.document_value)
        result['note'] = note
        return C.validate_input(result, compilation_revision=compilation_revision)


def preflight_incremental_patch(patch, plan, base_release, base_input, current_input, *, compilation_revision='4'):
    """Read-only worker feedback from the host's frozen plan and inventories.

    This intentionally cannot prove source custody or recompute dependency
    discovery. Publication must use ``merge_incremental_patch`` with the real
    archived originals, never accept this diagnostic as that final proof.
    """
    release = C.validate_release(base_release)
    old, current = _Manifest(base_input, compilation_revision), _Manifest(current_input, compilation_revision)
    _require(type(plan) is dict and plan.get('schema') == PLAN_SCHEMA
        and plan.get('sha256') == digest({key: value for key, value in plan.items() if key != 'sha256'})
        and plan.get('base_release_sha256') == release['sha256']
        and plan.get('base_snapshot') == old.header and plan.get('current_snapshot') == current.header
        and release['snapshot_sha256'] == old.header['sha256'] and release['snapshot_id'] == old.header['id']
        and release['owner'] == old.header['owner'] == current.header['owner'], 'plan_changed')
    return _merge(patch, plan, release, old, current, current_input, compilation_revision)


def reconstruct_incremental_context(records):
    """Recover exact base text and manifests from fixed compiler input records."""
    groups = {}
    for row in records:
        if row.get('kind') != CONTEXT_KIND:
            continue
        _record(row)
        value = row['content']
        _require(set(value) == {'role', 'encoding', 'part_index', 'part_count', 'payload_sha256', 'text'}
            and value['encoding'] == 'utf-8-json-fragments' and type(value['role']) is str
            and type(value['part_index']) is int and type(value['part_count']) is int
            and 0 <= value['part_index'] < value['part_count'] and type(value['text']) is str, 'context_invalid')
        C.checksum(value['payload_sha256'])
        groups.setdefault(value['role'], []).append(value)
    decoded = {}
    for role, parts in groups.items():
        parts.sort(key=lambda row: row['part_index'])
        _require(len(parts) == parts[0]['part_count']
            and [row['part_index'] for row in parts] == list(range(len(parts)))
            and all(row['part_count'] == len(parts) and row['payload_sha256'] == parts[0]['payload_sha256'] for row in parts),
            'context_incomplete')
        raw = ''.join(row['text'] for row in parts).encode('utf-8')
        _require(hashlib.sha256(raw).hexdigest() == parts[0]['payload_sha256'], 'context_changed')
        try:
            decoded[role] = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            _require(False, 'context_invalid')
        _require(canonical_bytes(decoded[role]) == raw, 'context_invalid')
    required = {'plan', 'base-release', 'base-index', 'base-exclusions', 'base-source-manifest', 'current-source-manifest'}
    _require(required <= set(decoded), 'context_incomplete')
    packages = sorted(role for role in decoded if role.startswith('base-package-')
        and len(role) == len('base-package-') + 6 and role[-6:].isascii() and role[-6:].isdigit())
    _require(packages == [f'base-package-{index:06d}' for index in range(len(packages))], 'context_incomplete')
    release = dict(decoded['base-release'], packages=[decoded[role] for role in packages],
                   index=decoded['base-index'], exclusions=decoded['base-exclusions'])
    C.validate_release(release)
    return dict(plan=decoded['plan'], base_release=release,
                base_input=decoded['base-source-manifest'], current_input=decoded['current-source-manifest'])
