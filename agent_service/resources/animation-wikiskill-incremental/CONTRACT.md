# Frozen compilation revision 4

The immutable input manifest is inputs/animation-wikiskill-input.json. Records
are addressed as records/NNNNNN.json. Each record is at most 4 MiB; snapshots
are at most 600 MiB, manifests 64 MiB, combined inputs 664 MiB, records 65535.
Reader replies remain bounded to 32 KiB. Read originals selectively and state
that archive integrity/navigation is not a model reading receipt.

Prefer compact incremental output (the host only expands evidence addresses):

```json
{"schema":"video.animation-wikiskill-incremental-patch.v2","plan_sha256":"PLAN_SHA","base_release_sha256":"BASE_SHA","current_snapshot_sha256":"CURRENT_SOURCE_SHA","summary":"Authored summary","packages":[],"index":[],"retained_package_ids":[],"removed_package_ids":[],"exclusions":[],"limitations":["No new video, motion or audio validation was performed by this compilation."]}
```

packages contains complete replacements or new packages, each with skill_id,
version=1, kind=foundation|expression, files, runtime_requirements={engines:[...]};
the existing package contract also permits its computed metadata. SKILL.md has
only name and description frontmatter and nonempty authored guidance. Names
are lowercase hyphenated identifiers. Other files use references/, assets/ or
scripts/, with valid local links. No runtime external dependencies. Do not run
scripts. Allowed engines: html-svg, canvas, three.

index has one row for every replacement/new package, exactly {skill_id,
parent_skill_id,source_record_ranges:[[start,end]]}. Ranges are nonempty,
ordered, disjoint half-open positions in the actual compiler input manifest,
not the archived source manifests. They must address real current source
records; ranges including synthetic incremental context are rejected.
Every old package must be retained,
replaced or removed once. Affected packages cannot be retained. Retained files
and index rows are copied exactly by the host. The merged library has exactly
one foundation root, no cycles and no stale/deleted evidence references.

exclusions contains only new/changed/reclassified evidence decisions as
{record_ranges:[[start,end]],reason}, using the same compiler-manifest
positions. Group many records under one authored reason when appropriate.
Do not repeat thousands of old record IDs or exclusion reasons. The host
retains unchanged old exclusion reasons exactly,
discards exclusions for removed or newly used records, and never invents a
new reason. Final used evidence plus exclusions covers the full current source
manifest. summary and limitations are authored here, not by the host.

The expanded patch.v1 form is also accepted: its index uses source_record_ids
and exclusions uses record_id. Expansion never writes new reasons or prose.

First full compilation instead uses schema video.animation-wikiskill-result.v2
with exactly input_sha256, snapshot_sha256, evidence_scope=
frozen_records_only_no_new_media_validation, summary, packages, index,
exclusions and limitations. index rows use {skill_id,parent_skill_id,
source_record_ranges:[[start,end]]}; exclusions use {record_ranges:[[start,end]],
reason}. Ranges are nonempty, ordered, disjoint half-open manifest positions.
Every source position is used or excluded. Use 1–256 packages, version=1,
exactly one foundation root. The same package, hierarchy and limitation rules
apply. Output output.json only, at most 16 MiB, valid UTF-8 JSON without
duplicate keys. The host normalizes hashes/addresses and merges authored
content; it does not repair prose or claim sources were all read.
