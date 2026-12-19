"""Immutable canonical-frame annotation operations."""

from __future__ import annotations

from django.db import transaction
from django.db.models import Max

from .media_timeline_store import load_media_timeline
from .models import AnalysisJob, EvidenceAnnotationRevision, ExternalMediaReference, Membership


def media_calibration(media):
    """Retain known camera identity without inferring any geometric capability."""
    cameras = set(ExternalMediaReference.objects.filter(
        organization_id=media.organization_id, routine_id=media.routine_id, sha256=media.sha256,
        media_asset=media,
    ).exclude(camera_id="").values_list("camera_id", flat=True))
    if media.device_id:
        cameras.add(str(media.device_id))
    return {"camera_ids": sorted(cameras), "status": "unavailable", "capabilities": []}


def _require_annotator(actor, organization) -> None:
    allowed = [
        Membership.Role.SYSTEM_ADMIN,
        Membership.Role.ORGANIZATION_ADMIN,
        Membership.Role.REVIEWER,
        Membership.Role.DOMAIN_REVIEWER,
        Membership.Role.ANNOTATOR,
        Membership.Role.RESEARCHER,
    ]
    if not actor.wagvid_memberships.filter(organization=organization, active=True, role__in=allowed).exists():
        raise PermissionError("annotation role is required")


@transaction.atomic
def create_annotation_revision(
    *,
    job: AnalysisJob,
    actor,
    kind: str,
    label: str,
    start_frame_index: int,
    end_frame_index: int,
    state: str = EvidenceAnnotationRevision.State.DRAFT,
    parent: EvidenceAnnotationRevision | None = None,
    calibration: dict | None = None,
    attributes: dict | None = None,
    rule_reference: str = "",
    comment: str = "",
    timeline=None,
) -> EvidenceAnnotationRevision:
    job = AnalysisJob.objects.select_for_update().select_related("organization", "media").get(pk=job.pk)
    _require_annotator(actor, job.organization)
    if job.media.organization_id != job.organization_id:
        raise ValueError("Video og analyse tilhører forskellige organisationer.")
    if job.scope == "media-review" and job.state != AnalysisJob.State.NEEDS_REVIEW:
        raise ValueError("Åbn videoen til review før redigering.")
    if kind not in EvidenceAnnotationRevision.Kind.values or state not in EvidenceAnnotationRevision.State.values:
        raise ValueError("annotation kind/state is invalid")
    if state in {EvidenceAnnotationRevision.State.ACCEPTED, EvidenceAnnotationRevision.State.REJECTED}:
        _require_annotation_reviewer(actor, job.organization)
    if len(label.strip()) > 240 or len(rule_reference.strip()) > 240:
        raise ValueError("Label og regelreference må hver højst være 240 tegn.")
    if not label.strip():
        raise ValueError("annotation label is required")
    canonical = timeline or load_media_timeline(job.media)
    if canonical.source_sha256 != job.media.sha256:
        raise ValueError("canonical timeline belongs to another source")
    if start_frame_index < 0 or end_frame_index < start_frame_index or end_frame_index >= len(canonical.frames):
        raise ValueError("annotation frame interval is invalid")
    if parent and (parent.organization_id != job.organization_id or parent.analysis_job_id != job.id):
        raise ValueError("annotation parent belongs to another job or organization")
    if parent and (parent.source_sha256 != job.media.sha256 or parent.timeline_digest != canonical.digest):
        raise ValueError("annotation revision must use the original canonical timeline")
    root = (parent.parent or parent) if parent else None
    if parent:
        latest = root.revisions.order_by("-revision").first() or root
        if latest.pk != parent.pk:
            raise ValueError("only the latest annotation revision can be revised")
    revision = 1 if root is None else (root.revisions.aggregate(value=Max("revision"))["value"] or 1) + 1
    start = canonical.frames[start_frame_index]
    end = canonical.frames[end_frame_index]
    if end.best_effort_timestamp < start.best_effort_timestamp:
        raise ValueError("Tidsstemplerne i intervallet er ikke i rækkefølge.")
    value = EvidenceAnnotationRevision.objects.create(
        organization=job.organization,
        analysis_job=job,
        parent=root,
        revision=revision,
        kind=kind,
        label=label.strip(),
        state=state,
        source_sha256=job.media.sha256,
        timeline_digest=canonical.digest,
        stream_index=canonical.stream_index,
        start_frame_index=start_frame_index,
        end_frame_index=end_frame_index,
        start_timestamp_ticks=start.best_effort_timestamp,
        end_timestamp_ticks=end.best_effort_timestamp,
        time_base_numerator=canonical.time_base.numerator,
        time_base_denominator=canonical.time_base.denominator,
        calibration=calibration if calibration is not None else media_calibration(job.media),
        attributes=attributes or {},
        rule_reference=rule_reference.strip(),
        comment=comment.strip(),
        created_by=actor,
    )
    job.organization.audit_events.create(
        actor=actor,
        action="evidence.annotation-revision-created",
        object_type="evidence-annotation",
        object_id=str(value.id),
        metadata={"analysis_job_id": str(job.id), "revision": revision, "timeline_digest": canonical.digest},
    )
    return value


def _require_annotation_reviewer(actor, organization) -> None:
    roles = {
        Membership.Role.SYSTEM_ADMIN,
        Membership.Role.ORGANIZATION_ADMIN,
        Membership.Role.REVIEWER,
        Membership.Role.DOMAIN_REVIEWER,
    }
    if not actor.wagvid_memberships.filter(
        organization=organization, active=True, role__in=roles
    ).exists():
        raise PermissionError("annotation reviewer role is required")


def revise_annotation(
    *, annotation, actor, state: str, label: str = "", comment: str = "",
    attributes: dict | None = None, rule_reference: str | None = None,
):
    return create_annotation_revision(
        job=annotation.analysis_job,
        actor=actor,
        kind=annotation.kind,
        label=label.strip() or annotation.label,
        start_frame_index=annotation.start_frame_index,
        end_frame_index=annotation.end_frame_index,
        state=state,
        parent=annotation,
        calibration=annotation.calibration,
        attributes=annotation.attributes if attributes is None else attributes,
        rule_reference=annotation.rule_reference if rule_reference is None else rule_reference,
        comment=comment,
    )


def latest_annotations(job):
    """Return one current revision per evidence item in chronological order."""
    latest = {}
    for item in job.annotation_revisions.select_related("parent", "created_by"):
        key = item.parent_id or item.pk
        if key not in latest or item.revision > latest[key].revision:
            latest[key] = item
    return sorted(latest.values(), key=lambda item: (
        item.start_frame_index, item.end_frame_index, str(item.parent_id or item.pk)
    ))
