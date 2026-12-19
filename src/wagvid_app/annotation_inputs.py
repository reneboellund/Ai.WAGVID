"""Map explicit reviewer inputs to revision attributes. Labels remain descriptive only."""

from uuid import UUID

from .models import EvidenceAnnotationRevision

Kind = EvidenceAnnotationRevision.Kind


def _identifier(value):
    clean = value.strip()
    if len(clean) > 160 or any(ord(char) < 32 for char in clean):
        raise ValueError("En regel- eller elementkode er ugyldig.")
    return clean


def _revision(value):
    try:
        return str(UUID(value)) if value else ""
    except ValueError as error:
        raise ValueError("Den valgte evidensrevision er ugyldig.") from error


def review_attributes(kind, data, previous=None):
    """Only parse known fields. Revision edits preserve unrelated annotation metadata."""
    attrs = dict(previous or {})
    if kind == Kind.ELEMENT and "element_ids" in data:
        codes = [_identifier(code) for code in data["element_ids"].split(",") if code.strip()]
        if len(codes) > 16 or len(codes) != len(set(codes)):
            raise ValueError("Angiv højst 16 forskellige elementkoder.")
        attrs["element_ids"] = codes
    if kind == Kind.CONNECTION and "continuity" in data:
        continuity = data["continuity"]
        if continuity not in {"", "continuous", "interrupted"}:
            raise ValueError("Vælg en gyldig forbindelsestype.")
        attrs.update({
            "left_revision_id": _revision(data.get("left_revision_id", "")),
            "right_revision_id": _revision(data.get("right_revision_id", "")),
            "continuity": continuity,
        })
    if kind in {Kind.ADJUSTMENT, Kind.DEDUCTION} and "rule_id" in data:
        attrs["rule_id"] = _identifier(data["rule_id"])
    if kind == Kind.DEDUCTION and "severity_id" in data:
        quality = data.get("evidence_quality_milli", "").strip()
        if quality and (not quality.isdecimal() or len(quality) > 4 or int(quality) > 1000):
            raise ValueError("Evidenskvalitet skal være et heltal mellem 0 og 1000.")
        attrs.update({
            "severity_id": _identifier(data["severity_id"]),
            "scope_revision_id": _revision(data.get("scope_revision_id", "")),
            "evidence_quality_milli": int(quality) if quality else None,
        })
    return attrs
