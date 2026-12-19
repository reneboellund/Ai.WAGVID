# Rule-source governance

## Purpose

Ai.WAGVID must reproduce historical analyses and explain every scoring interpretation. A rule
update therefore creates a new immutable rule-pack version; it never edits the meaning of a pack
already referenced by an analysis.

## Source states

- `discovered`: listed by World Gymnastics, but direct artifact and metadata are not fully verified.
- `current`: artifact, edition, dates, and URL have been verified by a reviewer.
- `superseded`: retained for historical analyses and linked to its replacement.
- `withdrawn`: publisher withdrew the source; it remains addressable for audit history.

Interpretation review is tracked separately as `unreviewed`, `draft`, `reviewed`, or `approved`.
Only approved interpretations may enter a production scoring rule pack.

## Stable citation format

Rule interpretations cite a registry source ID plus a locator. Prefer the document's semantic
structure over page number alone:

`wag-cop-2025-2028-2026-03#section:8.3/page:44/table:CR`

Locators are stored as opaque strings in downstream contracts so a future resolver can support
articles, sections, apparatus, tables, figures, and pages without changing the score engine.

## Update procedure

1. Check the official World Gymnastics rules index and record the check date.
2. Register a new publication as `discovered`; never reuse an existing source ID.
3. Verify title, discipline, language, publication/effective dates, and direct URL.
4. If retention is lawful, store the copy outside the public repository and record SHA-256.
5. Link both directions using `supersedes` and `superseded_by`.
6. Diff and interpret changes as reviewable machine-rule changes.
7. Obtain named review and record the decision reference.
8. Publish a new rule-pack version and regression-test known routines.
9. Re-analysis creates a new analysis version; old output remains pinned and unchanged.

## Copyright and retention

This public repository stores metadata, original structured interpretations, short citations, and
source links. It does not store full copyrighted rule publications unless redistribution permission
is documented. Licensed/private copies belong in controlled object storage; their hashes may be
recorded here to make the reviewed artifact unambiguous.

## Required automation

CI must run `wagvid-rules validate rules/registry.yaml` and `pytest`. A later scheduled checker may
flag changed URLs or bytes, but it must never automatically promote a source or interpretation.

## Candidate verification on 2026-12-19

The [World Gymnastics index](https://www.gymnastics.sport/site/rules/) listed the
[October Code of Points](https://www.gymnastics.sport/publicdir/rules/files/en_1.1%20-%20WAG%20COP%202025-2028.pdf)
on 16 October. Its cover gives 14 October 2026 as the publication date. The
effective date for competitions needs confirmation. The official August Help Desk
link still serves a document whose cover reads April 2026. Both revisions remain
under discovery pending clarification. The source audit records the four exact
PDF hashes and sizes in `research/source-audits/wag-release-sources-2026-12-19.yaml`.
The prior candidate is retained in `rules/history/`.

Run `wagvid-rules readiness rules/rulepack-manifest.release-candidate.yaml --registry rules/registry.yaml`
to inspect the local package. Exit code 1 indicates blockers. A draft can have
a reproducible digest while waiting for an effective date or qualified review.
Calculate the digest over compact key-sorted JSON using `manifest_digest`.
The digest excludes only `manifest_sha256`. Bind every source ID to its document
hash in `source_sha256`. Each source review records the same `content_sha256`,
a reviewer, qualification reference, review date and decision reference.
The manifest review also binds the reviewed paths to hashes under `artifact_sha256`.

Paths are relative to the manifest directory. The loader verifies raw file
bytes before parsing YAML. For each of VT, UB, BB and FX provide an `apparatus`
D-score policy and a `tests` artifact. Optional `deductions` policies are loaded
through the existing deduction policy contract. Store the rulepack ID in each
policy and omit the envelope digest from the file. The loader injects it after
hash verification to avoid a circular dependency. Each scoring rule including
counting constraints and quotas must provide a `source_rule_id` locator.

A test artifact uses schema `ai.wagvid.dscore-vectors.v1`, `rulepack_id`,
`apparatus` and a nonempty `cases` list. Each case carries its ID, source locator,
accepted `elements`, optional `connections` and `adjustments`, and `expected`
ledger fields. Pin at least `possible_total_units` and `evaluation_blockers`.
Include the reviewed positive, negative, repetition, connection, ambiguity and
boundary cases applicable to the apparatus. A mismatch blocks operational use.
