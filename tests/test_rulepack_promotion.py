from pathlib import Path

from ai_wagvid.rulepack_promotion import evaluate_rulepack_readiness, manifest_digest
from wagvid_rules.validation import load_yaml

ROOT = Path(__file__).parents[1]


def test_current_repository_example_rulepack_is_not_release_ready():
    manifest = load_yaml(ROOT / "rules" / "rulepack-manifest.example.yaml")
    registry = load_yaml(ROOT / "rules" / "registry.yaml")
    result = evaluate_rulepack_readiness(manifest=manifest, registry=registry)
    assert result.ready is False
    assert "rulepack-manifest-not-approved" in result.blockers
    assert "rulepack-manifest-sha256-missing-or-invalid" in result.blockers
    assert "rulepack-review-metadata-missing" in result.blockers
    assert any(item.startswith("rulepack-source-not-approved:") for item in result.blockers)


def test_current_release_candidate_stays_blocked_until_qualified_review():
    manifest = load_yaml(ROOT / "rules" / "rulepack-manifest.release-candidate.yaml")
    registry = load_yaml(ROOT / "rules" / "registry.yaml")
    result = evaluate_rulepack_readiness(manifest=manifest, registry=registry)
    assert result.ready is False
    assert "rulepack-manifest-not-approved" in result.blockers
    assert "rulepack-review-metadata-missing" in result.blockers
    assert any(item.startswith("rulepack-source-not-approved:") for item in result.blockers)


def test_reviewed_frozen_rulepack_snapshot_can_be_release_ready():
    source_id = "wag-source-fixture"
    review = {
        "reviewer": "test-reviewer", "qualification_ref": "test-qualification",
        "decision_ref": "test-decision", "reviewed_at": "2026-08-17",
    }
    registry = {"sources": [{
        "id": source_id, "status": "current", "effective_from": "2026-08-01",
        "interpretation_status": "approved", "content_sha256": "a" * 64,
        "review": {**review, "content_sha256": "a" * 64},
    }]}
    artifacts = [
        {"path": f"{code}-{kind}.yaml", "kind": kind, "apparatus": code, "sha256": "b" * 64}
        for code in ("VT", "UB", "BB", "FX") for kind in ("apparatus", "tests")
    ]
    manifest = {
        "rulepack_id": "FIG-WAG-fixture-approved",
        "status": "approved",
        "effective_from": "2026-08-17",
        "source_ids": [source_id],
        "source_sha256": {source_id: "a" * 64},
        "review": {**review, "artifact_sha256": {a["path"]: a["sha256"] for a in artifacts}},
        "artifacts": artifacts,
    }
    manifest["manifest_sha256"] = manifest_digest(manifest)
    assert evaluate_rulepack_readiness(manifest=manifest, registry=registry).ready
    artifacts[0]["sha256"] = "c" * 64
    blocked = evaluate_rulepack_readiness(manifest=manifest, registry=registry)
    assert not blocked.ready
    assert "rulepack-manifest-digest-mismatch" in blocked.blockers
    assert "rulepack-reviewed-artifacts-mismatch" in blocked.blockers
