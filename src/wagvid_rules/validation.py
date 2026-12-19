"""Validate the authoritative rule registry and its cross-record invariants."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator, FormatChecker

from ai_wagvid.rulepack_promotion import (
    RulepackPromotionError,
    evaluate_rulepack_readiness,
    manifest_digest,
)


def load_yaml(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as stream:
        value = yaml.safe_load(stream)
    if not isinstance(value, dict):
        raise TypeError("YAML document root must be a mapping")
    return value


def load_schema(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def validate_registry(registry: dict[str, Any], schema: dict[str, Any]) -> list[str]:
    errors = [
        f"schema:{'/'.join(map(str, error.absolute_path)) or '<root>'}: {error.message}"
        for error in Draft202012Validator(
            schema, format_checker=FormatChecker()
        ).iter_errors(registry)
    ]

    sources = registry.get("sources", [])
    if not isinstance(sources, list):
        return sorted(errors)

    source_ids = [source.get("id") for source in sources if isinstance(source, dict)]
    duplicates = {source_id for source_id in source_ids if source_ids.count(source_id) > 1}
    errors.extend(f"integrity: duplicate source id: {source_id}" for source_id in duplicates)
    known_ids = set(source_ids)

    for source in sources:
        if not isinstance(source, dict):
            continue
        source_id = source.get("id", "<unknown>")
        if source.get("cycle") != registry.get("cycle"):
            errors.append(f"integrity:{source_id}: source cycle differs from registry cycle")
        for replaced_id in source.get("supersedes", []):
            if replaced_id not in known_ids:
                errors.append(f"integrity:{source_id}: unknown supersedes id: {replaced_id}")
            if replaced_id == source_id:
                errors.append(f"integrity:{source_id}: source cannot supersede itself")
        replacement_id = source.get("superseded_by")
        if replacement_id is not None and replacement_id not in known_ids:
            errors.append(f"integrity:{source_id}: unknown superseded_by id: {replacement_id}")
        if source.get("interpretation_status") in {"reviewed", "approved"} and not source.get(
            "review"
        ):
            errors.append(f"integrity:{source_id}: reviewed/approved source needs review metadata")
        if source.get("retention") != "metadata-only" and not source.get("content_sha256"):
            errors.append(f"integrity:{source_id}: retained source needs content_sha256")
        start = source.get("effective_from")
        end = source.get("effective_until")
        if isinstance(start, str) and isinstance(end, str) and end < start:
            errors.append(f"integrity:{source_id}: effective_until precedes effective_from")

    return sorted(errors)


def validate_manifest(
    manifest: dict[str, Any], schema: dict[str, Any], registry: dict[str, Any]
) -> list[str]:
    """Validate a rule-pack manifest and references into the source registry."""
    errors = [
        f"schema:{'/'.join(map(str, error.absolute_path)) or '<root>'}: {error.message}"
        for error in Draft202012Validator(
            schema, format_checker=FormatChecker()
        ).iter_errors(manifest)
    ]
    sources = {
        source.get("id"): source
        for source in registry.get("sources", [])
        if isinstance(source, dict) and source.get("id")
    }
    for source_id in manifest.get("source_ids", []):
        if source_id not in sources:
            errors.append(f"integrity: unknown registry source id: {source_id}")

    if manifest.get("cycle") != registry.get("cycle"):
        errors.append("integrity: manifest cycle differs from registry cycle")

    pins = manifest.get("source_sha256")
    if isinstance(pins, dict):
        if set(pins) != set(manifest.get("source_ids", [])):
            errors.append("integrity: source_sha256 must cover exactly the listed sources")
        for source_id, digest in pins.items():
            if sources.get(source_id, {}).get("content_sha256") != digest:
                errors.append(f"integrity: source digest differs from registry: {source_id}")
    if manifest.get("manifest_sha256") and manifest.get("manifest_sha256") != manifest_digest(manifest):
        errors.append("integrity: manifest SHA-256 mismatch")
    status = manifest.get("status")
    if status in {"reviewed", "approved"} and not manifest.get("review"):
        errors.append("integrity: reviewed/approved manifest needs review metadata")
    if status == "approved":
        for source_id in manifest.get("source_ids", []):
            source = sources.get(source_id, {})
            if source.get("status") != "current":
                errors.append(
                    f"integrity: approved manifest requires current source: {source_id}"
                )
        for artifact in manifest.get("artifacts", []):
            if isinstance(artifact, dict) and not artifact.get("sha256"):
                errors.append(
                    f"integrity: approved manifest artifact needs sha256: {artifact.get('path')}"
                )
        if not manifest.get("manifest_sha256"):
            errors.append("integrity: approved manifest needs manifest_sha256")
        if not errors:
            try:
                readiness = evaluate_rulepack_readiness(manifest=manifest, registry=registry)
                errors.extend(f"integrity: {item}" for item in readiness.blockers)
            except RulepackPromotionError as error:
                errors.append(f"integrity: {error}")

    return sorted(errors)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    registry_parser = subparsers.add_parser("validate", help="validate source registry")
    registry_parser.add_argument("registry", type=Path)
    registry_parser.add_argument("--schema", type=Path)
    manifest_parser = subparsers.add_parser("manifest", help="validate rule-pack manifest")
    manifest_parser.add_argument("manifest", type=Path)
    manifest_parser.add_argument("--registry", type=Path, required=True)
    manifest_parser.add_argument("--schema", type=Path)
    ready_parser = subparsers.add_parser("readiness", help="verify a local release rulepack")
    ready_parser.add_argument("manifest", type=Path)
    ready_parser.add_argument("--registry", type=Path, required=True)
    args = parser.parse_args()
    root = Path(__file__).parents[2]
    if args.command == "readiness":
        from .release import inspect_release

        release = inspect_release(args.manifest, args.registry)
        print(json.dumps(release.summary(), sort_keys=True, indent=2))
        return 0 if release.ready else 1
    if args.command == "validate":
        schema_path = args.schema or root / "schemas" / "rule-registry-v1.schema.json"
        errors = validate_registry(load_yaml(args.registry), load_schema(schema_path))
        target = args.registry
    else:
        schema_path = args.schema or root / "schemas" / "rulepack-manifest-v1.schema.json"
        errors = validate_manifest(
            load_yaml(args.manifest), load_schema(schema_path), load_yaml(args.registry)
        )
        target = args.manifest
    if errors:
        print("Validation failed:")
        for error in errors:
            print(f"- {error}")
        return 1
    print(f"Valid: {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
