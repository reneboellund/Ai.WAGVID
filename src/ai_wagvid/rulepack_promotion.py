"""Release-readiness checks for governed WAG rulepack snapshots.

The registry can be structurally valid while still being unreviewed/draft. Apparatus promotion must
not treat that as a release-approved scoring source.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date


class RulepackPromotionError(ValueError):
    pass


@dataclass(frozen=True)
class RulepackReadiness:
    rulepack_id: str
    ready: bool
    blockers: tuple[str, ...]
    manifest_sha256: str | None
    source_ids: tuple[str, ...]


def manifest_digest(manifest: Mapping[str, object]) -> str:
    """Hash the canonical manifest, excluding only its own checksum field."""
    content = {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    encoded = json.dumps(content, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _has_review(review: object) -> bool:
    if not isinstance(review, Mapping):
        return False
    for field in ("reviewer", "qualification_ref", "decision_ref", "reviewed_at"):
        if not isinstance(review.get(field), str) or not review[field].strip():
            return False
    try:
        date.fromisoformat(review["reviewed_at"])
    except ValueError:
        return False
    return True


def evaluate_rulepack_readiness(
    *,
    manifest: Mapping[str, object],
    registry: Mapping[str, object],
) -> RulepackReadiness:
    rulepack_id = _required_string(manifest, "rulepack_id")
    status = _required_string(manifest, "status")
    source_ids = _string_sequence(manifest.get("source_ids"), "source_ids")
    manifest_sha = manifest.get("manifest_sha256")
    review = manifest.get("review")

    blockers: list[str] = []
    if status != "approved":
        blockers.append("rulepack-manifest-not-approved")
    if not _is_sha256(manifest_sha):
        blockers.append("rulepack-manifest-sha256-missing-or-invalid")
    elif manifest_sha != manifest_digest(manifest):
        blockers.append("rulepack-manifest-digest-mismatch")
    if not manifest.get("effective_from"):
        blockers.append("rulepack-effective-date-unconfirmed")
    if not _has_review(review):
        blockers.append("rulepack-review-metadata-missing")
    source_hashes = manifest.get("source_sha256")
    if not isinstance(source_hashes, Mapping) or set(source_hashes) != set(source_ids):
        blockers.append("rulepack-source-hash-set-mismatch")
        source_hashes = {}

    sources_raw = registry.get("sources")
    if not isinstance(sources_raw, Sequence) or isinstance(sources_raw, (str, bytes)):
        raise RulepackPromotionError("registry sources must be a sequence")
    sources_by_id: dict[str, Mapping[str, object]] = {}
    for source in sources_raw:
        if not isinstance(source, Mapping):
            raise RulepackPromotionError("registry source must be an object")
        source_id = _required_string(source, "id")
        if source_id in sources_by_id:
            blockers.append(f"rulepack-source-duplicate:{source_id}")
        sources_by_id[source_id] = source

    for source_id in source_ids:
        source = sources_by_id.get(source_id)
        if source is None:
            blockers.append(f"rulepack-source-missing:{source_id}")
            continue
        if source.get("status") != "current":
            blockers.append(f"rulepack-source-not-current:{source_id}")
        if source.get("interpretation_status") != "approved":
            blockers.append(f"rulepack-source-not-approved:{source_id}")
        source_review = source.get("review")
        if not _has_review(source_review):
            blockers.append(f"rulepack-source-review-missing:{source_id}")
        digest = source.get("content_sha256")
        if not _is_sha256(digest):
            blockers.append(f"rulepack-source-hash-missing:{source_id}")
        elif source_hashes.get(source_id) != digest:
            blockers.append(f"rulepack-source-hash-mismatch:{source_id}")
        if isinstance(source_review, Mapping) and source_review.get("content_sha256") != digest:
            blockers.append(f"rulepack-source-review-digest-mismatch:{source_id}")
        effective = source.get("effective_from")
        start = manifest.get("effective_from")
        end = source.get("effective_until")
        if not isinstance(effective, str):
            blockers.append(f"rulepack-source-effective-date-unconfirmed:{source_id}")
        elif isinstance(start, str) and (start < effective or (isinstance(end, str) and start > end)):
            blockers.append(f"rulepack-source-outside-effective-period:{source_id}")

    artifact_hashes = {}
    covered = set()
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, Sequence) or isinstance(artifacts, (str, bytes)):
        blockers.append("rulepack-artifacts-invalid")
    elif not artifacts:
        blockers.append("rulepack-artifacts-not-frozen")
    else:
        for index, artifact in enumerate(artifacts):
            if not isinstance(artifact, Mapping):
                blockers.append(f"rulepack-artifact-invalid:{index}")
                continue
            digest = artifact.get("sha256") or artifact.get("content_sha256")
            if not _is_sha256(digest):
                blockers.append(f"rulepack-artifact-hash-missing:{index}")
            path = artifact.get("path")
            if not isinstance(path, str) or not path or path in artifact_hashes:
                blockers.append(f"rulepack-artifact-path-invalid:{index}")
                continue
            artifact_hashes[path] = digest
            kind, apparatus = artifact.get("kind"), artifact.get("apparatus")
            if isinstance(kind, str) and isinstance(apparatus, str):
                if kind in {"apparatus", "deductions"} and (kind, apparatus) in covered:
                    blockers.append(f"rulepack-duplicate-policy:{kind}:{apparatus}")
                covered.add((kind, apparatus))
    if isinstance(review, Mapping) and review.get("artifact_sha256") != artifact_hashes:
        blockers.append("rulepack-reviewed-artifacts-mismatch")
    for apparatus in ("VT", "UB", "BB", "FX"):
        for kind in ("apparatus", "tests"):
            if (kind, apparatus) not in covered:
                blockers.append(f"rulepack-artifact-required:{apparatus}:{kind}")

    normalized = tuple(sorted(set(blockers)))
    return RulepackReadiness(
        rulepack_id=rulepack_id,
        ready=not normalized,
        blockers=normalized,
        manifest_sha256=manifest_sha if isinstance(manifest_sha, str) else None,
        source_ids=source_ids,
    )


def _required_string(mapping: Mapping[str, object], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise RulepackPromotionError(f"{key} must be a non-empty string")
    return value


def _string_sequence(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise RulepackPromotionError(f"{label} must be a sequence")
    result = tuple(value)
    if not result or any(not isinstance(item, str) or not item for item in result):
        raise RulepackPromotionError(f"{label} must contain non-empty strings")
    if len(result) != len(set(result)):
        raise RulepackPromotionError(f"{label} must be unique")
    return result


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(char in "0123456789abcdef" for char in value)
