"""Inspect governed, local WAG rulepack artifacts and run the reviewed scoring vectors."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from ai_wagvid.deduction_policy import deduction_policy_from_mapping
from ai_wagvid.deductions import DeductionPolicy
from ai_wagvid.dscore import (
    AcceptedAdjustmentFact,
    AcceptedConnectionFact,
    AcceptedElementFact,
    DeterministicDScoreEngine,
    DScorePolicy,
)
from ai_wagvid.dscore_policy import dscore_policy_from_mapping
from ai_wagvid.rulepack_promotion import evaluate_rulepack_readiness, manifest_digest

from .validation import load_schema, load_yaml, validate_manifest, validate_registry

SCHEMAS = Path(__file__).resolve().parents[2] / "schemas"
APPARATUSES = ("VT", "UB", "BB", "FX")


@dataclass
class RulepackRelease:
    manifest: dict
    blockers: list[str] = field(default_factory=list)
    policies: dict[str, DScorePolicy] = field(default_factory=dict)
    deductions: dict[str, DeductionPolicy] = field(default_factory=dict)
    vector_counts: dict[str, int] = field(default_factory=dict)

    @property
    def ready(self):
        return not self.blockers and set(self.policies) == set(APPARATUSES)

    def summary(self):
        return {
            "rulepack_id": self.manifest.get("rulepack_id"),
            "manifest_sha256": self.manifest.get("manifest_sha256"),
            "ready": self.ready,
            "blockers": sorted(set(self.blockers)),
            "dscore_policy_digests": {k: v.digest for k, v in self.policies.items()},
            "deduction_policy_digests": {k: v.digest for k, v in self.deductions.items()},
            "verified_vectors": self.vector_counts,
        }


def _verified_payload(root: Path, artifact: dict) -> dict:
    path = (root / artifact["path"]).resolve()
    if not path.is_relative_to(root):
        raise ValueError("rule artifact escapes the manifest directory")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != artifact.get("sha256"):
        raise ValueError("artifact SHA-256 mismatch")
    value = yaml.safe_load(data)
    if not isinstance(value, dict):
        raise TypeError("expected an artifact mapping")
    return value


def _check_locator(locator, source_ids):
    if not isinstance(locator, str):
        raise TypeError("missing rule locator")
    source, _, location = locator.partition("#")
    if source not in source_ids or not location.strip():
        raise ValueError("missing or unregistered rule locator")


def _load_policy(release, artifact, payload):
    code = artifact.get("apparatus")
    if code not in APPARATUSES or payload.get("apparatus") != code:
        raise ValueError("policy apparatus differs from manifest")
    if payload.get("rulepack_id") != release.manifest["rulepack_id"]:
        raise ValueError("policy rulepack ID differs from manifest")
    # Bind the envelope digest after verifying the file to avoid a circular file hash.
    digest = manifest_digest(release.manifest)
    if payload.setdefault("rulepack_digest", digest) != digest:
        raise ValueError("policy rulepack digest differs from manifest")
    dscore = artifact["kind"] == "apparatus"
    schema = "dscore-policy-v1.schema.json" if dscore else "deduction-policy-v1.schema.json"
    validator = Draft202012Validator(load_schema(SCHEMAS / schema))
    invalid = next(validator.iter_errors(payload), None)
    if invalid is not None:
        raise ValueError(invalid.message)
    if dscore:
        policy = dscore_policy_from_mapping(payload)
        rules = (
            policy.counting, *policy.counting.quotas, *policy.elements, *policy.composition,
            *policy.connections, *policy.adjustments,
        )
        target = release.policies
    else:
        policy = deduction_policy_from_mapping(payload)
        rules = (*policy.rules, *(severity for rule in policy.rules for severity in rule.severities))
        target = release.deductions
    for rule in rules:
        _check_locator(rule.source_rule_id, release.manifest["source_ids"])
    if code in target:
        raise ValueError("duplicate apparatus policy")
    target[code] = policy


def _check_vectors(release, code, payload):
    if (
        payload.get("schema") != "ai.wagvid.dscore-vectors.v1"
        or payload.get("rulepack_id") != release.manifest["rulepack_id"]
        or payload.get("apparatus") != code
        or code not in release.policies
    ):
        raise ValueError("test vectors require a matching rulepack and apparatus policy")
    cases = payload.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError("expected a non-empty list of reviewed vectors")
    engine = DeterministicDScoreEngine(release.policies[code])
    case_ids = set()
    for case in cases:
        if not isinstance(case, dict) or not case.get("id") or case["id"] in case_ids:
            raise ValueError("each reviewed vector must have a unique ID")
        case_ids.add(case["id"])
        _check_locator(case.get("source_rule_id"), release.manifest["source_ids"])
        ledger = engine.evaluate(
            elements=tuple(AcceptedElementFact(**entry) for entry in case["elements"]),
            connections=tuple(AcceptedConnectionFact(**entry) for entry in case.get("connections", [])),
            adjustments=tuple(AcceptedAdjustmentFact(**entry) for entry in case.get("adjustments", [])),
        )
        actual = ledger.normalized_dict()
        expected = case.get("expected")
        if not isinstance(expected, dict) or not {"possible_total_units", "evaluation_blockers"} <= set(expected):
            raise ValueError("each vector must pin possible totals and evaluation blockers")
        if any(key not in actual or actual[key] != value for key, value in expected.items()):
            raise ValueError(f"reviewed vector failed: {case['id']}")
    release.vector_counts[code] = release.vector_counts.get(code, 0) + len(cases)


def inspect_release(manifest_path: Path, registry_path: Path) -> RulepackRelease:
    """Verify on-disk bytes before exposing policies to the operational scoring service."""
    try:
        manifest = load_yaml(manifest_path)
        registry = load_yaml(registry_path)
        release = RulepackRelease(manifest)
        release.blockers.extend(validate_registry(registry, load_schema(SCHEMAS / "rule-registry-v1.schema.json")))
        release.blockers.extend(validate_manifest(
            manifest, load_schema(SCHEMAS / "rulepack-manifest-v1.schema.json"), registry
        ))
        if release.blockers:
            return release
        readiness = evaluate_rulepack_readiness(manifest=manifest, registry=registry)
        release.blockers.extend(readiness.blockers)
    except (OSError, ValueError, TypeError, yaml.YAMLError) as error:
        return RulepackRelease({}, [f"rulepack-input-invalid:{error}"])
    root = manifest_path.resolve().parent
    vectors = []
    for artifact in manifest["artifacts"]:
        try:
            payload = _verified_payload(root, artifact)
            if artifact["kind"] in {"apparatus", "deductions"}:
                _load_policy(release, artifact, payload)
            elif artifact["kind"] == "tests":
                vectors.append((artifact.get("apparatus"), payload))
        except (OSError, ValueError, TypeError, KeyError, yaml.YAMLError) as error:
            release.blockers.append(f"{artifact['path']}:{error}")
    for code, payload in vectors:
        try:
            _check_vectors(release, code, payload)
        except (KeyError, ValueError, TypeError, AttributeError) as error:
            release.blockers.append(f"rulepack-vectors-invalid:{code}:{error}")
    for code in APPARATUSES:
        if not release.vector_counts.get(code):
            release.blockers.append(f"rulepack-vectors-unverified:{code}")
    return release
