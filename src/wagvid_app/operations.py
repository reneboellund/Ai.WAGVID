from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from django.db import connection, transaction
from django.db.models import F, Max, Q
from django.utils import timezone

from .models import (
    AnalysisJob,
    AnalysisProgressEvent,
    AnalysisResult,
    Gymnast,
    MaintenanceState,
    MediaAsset,
    Organization,
    ScoreComparisonReview,
    UploadSession,
    WorkerNode,
)


class InvalidStateTransition(ValueError):
    pass


ANALYSIS_TRANSITIONS = {
    AnalysisJob.State.DRAFT: {AnalysisJob.State.QUEUED, AnalysisJob.State.CANCELLED},
    AnalysisJob.State.QUEUED: {
        AnalysisJob.State.RUNNING,
        AnalysisJob.State.BLOCKED,
        AnalysisJob.State.CANCELLED,
    },
    AnalysisJob.State.BLOCKED: {AnalysisJob.State.QUEUED, AnalysisJob.State.CANCELLED},
    AnalysisJob.State.RUNNING: {
        AnalysisJob.State.NEEDS_REVIEW,
        AnalysisJob.State.COMPLETED,
        AnalysisJob.State.FAILED_RETRYABLE,
        AnalysisJob.State.FAILED_TERMINAL,
        AnalysisJob.State.CANCELLED,
    },
    AnalysisJob.State.FAILED_RETRYABLE: {
        AnalysisJob.State.QUEUED,
        AnalysisJob.State.CANCELLED,
    },
    AnalysisJob.State.NEEDS_REVIEW: {AnalysisJob.State.COMPLETED},
}


@transaction.atomic
def transition_analysis(job_id: UUID, target: str, *, error_code: str = "") -> AnalysisJob:
    job = AnalysisJob.objects.select_for_update().get(pk=job_id)
    if target not in ANALYSIS_TRANSITIONS.get(job.state, set()):
        raise InvalidStateTransition(f"Cannot move analysis from {job.state} to {target}")
    job.state = target
    job.error_code = error_code
    if target == AnalysisJob.State.COMPLETED:
        job.progress_percent = 100
    job.save(update_fields=["state", "error_code", "progress_percent", "updated_at"])
    return job


@dataclass(frozen=True)
class UploadRequest:
    capture_id: UUID
    idempotency_key: str
    local_filename: str
    expected_bytes: int
    expected_sha256: str
    gymnast: Gymnast
    kind: str
    recorded_at: datetime


@transaction.atomic
def open_upload(
    organization: Organization, request: UploadRequest, *, device=None
) -> tuple[UploadSession, bool]:
    if request.gymnast.organization_id != organization.pk or (
        device and device.organization_id != organization.pk
    ):
        raise ValueError("Upload belongs to a different organization")
    if not request.idempotency_key or len(request.idempotency_key) > 160:
        raise ValueError("Invalid upload request key")
    fields = {
        "capture_id": request.capture_id, "local_filename": request.local_filename,
        "expected_bytes": request.expected_bytes, "expected_sha256": request.expected_sha256,
        "gymnast": request.gymnast, "kind": request.kind, "recorded_at": request.recorded_at,
        "device": device,
    }
    session, created = UploadSession.objects.select_for_update().get_or_create(
        organization=organization, idempotency_key=request.idempotency_key, defaults=fields,
    )
    if not created and any(getattr(session, field) != value for field, value in fields.items()):
        raise ValueError("Idempotency key was reused with a different upload")
    return session, created


@transaction.atomic
def checkpoint_upload(session_id: UUID, received_bytes: int) -> UploadSession:
    session = UploadSession.objects.select_for_update().get(pk=session_id)
    if session.state in {UploadSession.State.COMPLETED, UploadSession.State.FAILED}:
        raise InvalidStateTransition(f"Upload is already {session.state}")
    if received_bytes < session.received_bytes or received_bytes > session.expected_bytes:
        raise ValueError("Invalid upload checkpoint")
    session.received_bytes = received_bytes
    session.state = UploadSession.State.UPLOADING
    session.save(update_fields=["received_bytes", "state", "updated_at"])
    return session


@transaction.atomic
def lease_next_analysis(
    worker: WorkerNode,
    *,
    lease_seconds: int = 300,
    model_profiles: tuple[str, ...] | None = None,
    scope: str | None = None,
) -> AnalysisJob | None:
    if lease_seconds < 1:
        raise ValueError("lease duration must be positive")
    if MaintenanceState.objects.filter(pk=1, active=True).exists():
        return None
    if not WorkerNode.objects.filter(pk=worker.pk, state=WorkerNode.State.ONLINE).exists():
        return None
    now = timezone.now()
    candidates = AnalysisJob.objects.select_for_update(
        skip_locked=connection.features.has_select_for_update_skip_locked
    ).filter(
        Q(state=AnalysisJob.State.QUEUED)
        | Q(state=AnalysisJob.State.RUNNING, lease_expires_at__lte=now)
    )
    if model_profiles is not None:
        candidates = candidates.filter(model_profile__in=model_profiles)
    if scope is not None:
        candidates = candidates.filter(scope=scope)
    job = candidates.order_by("created_at", "pk").first()
    if not job:
        return None
    job.state = AnalysisJob.State.RUNNING
    job.progress_percent = 0
    job.leased_by = worker
    job.lease_expires_at = now + timedelta(seconds=lease_seconds)
    job.attempts = F("attempts") + 1
    job.save(
        update_fields=[
            "state",
            "leased_by",
            "progress_percent",
            "lease_expires_at",
            "attempts",
            "updated_at",
        ]
    )
    job.refresh_from_db()
    return job


def require_active_lease(job: AnalysisJob, worker: WorkerNode, attempt: int | None = None):
    if job.state != AnalysisJob.State.RUNNING or job.leased_by_id != worker.id:
        raise InvalidStateTransition("Worker does not own this active analysis")
    if attempt is not None and job.attempts != attempt:
        raise InvalidStateTransition("Worker does not own this analysis attempt")
    if not job.lease_expires_at or job.lease_expires_at <= timezone.now():
        raise InvalidStateTransition("Analysis lease has expired")


@transaction.atomic
def extend_analysis_lease(
    job_id: UUID, worker: WorkerNode, *, lease_seconds: int = 300, attempt: int | None = None,
) -> None:
    if lease_seconds < 1:
        raise ValueError("lease duration must be positive")
    job = AnalysisJob.objects.select_for_update().get(pk=job_id)
    require_active_lease(job, worker, attempt)
    job.lease_expires_at = timezone.now() + timedelta(seconds=lease_seconds)
    job.save(update_fields=["lease_expires_at", "updated_at"])


@transaction.atomic
def report_analysis_progress(
    job_id: UUID,
    worker: WorkerNode,
    *,
    stage: str,
    progress_percent: int,
    message: str = "",
    attempt: int | None = None,
) -> AnalysisProgressEvent:
    if not stage or len(stage) > 80:
        raise ValueError("stage is required and must be at most 80 characters")
    if not 0 <= progress_percent <= 100:
        raise ValueError("progress_percent must be between 0 and 100")
    job = AnalysisJob.objects.select_for_update().get(pk=job_id)
    require_active_lease(job, worker, attempt)
    if progress_percent < job.progress_percent:
        raise ValueError("analysis progress cannot move backwards")
    sequence = job.progress_events.aggregate(latest=Max("sequence"))["latest"] or 0
    event = AnalysisProgressEvent.objects.create(
        analysis_job=job,
        sequence=sequence + 1,
        stage=stage,
        progress_percent=progress_percent,
        message=message,
        worker=worker,
    )
    job.progress_percent = progress_percent
    job.save(update_fields=["progress_percent", "updated_at"])
    return event


@transaction.atomic
def fail_analysis(
    job_id: UUID,
    worker: WorkerNode,
    *,
    error_code: str,
    retryable: bool,
    max_attempts: int = 3,
    attempt: int | None = None,
) -> AnalysisJob:
    job = AnalysisJob.objects.select_for_update().get(pk=job_id)
    require_active_lease(job, worker, attempt)
    can_retry = retryable and job.attempts < max_attempts
    job.state = (
        AnalysisJob.State.FAILED_RETRYABLE if can_retry else AnalysisJob.State.FAILED_TERMINAL
    )
    job.error_code = error_code[:100]
    job.leased_by = None
    job.lease_expires_at = None
    job.save(
        update_fields=["state", "error_code", "leased_by", "lease_expires_at", "updated_at"]
    )
    return job


@transaction.atomic
def retry_analysis(job_id: UUID) -> AnalysisJob:
    job = AnalysisJob.objects.select_for_update().get(pk=job_id)
    if job.state != AnalysisJob.State.FAILED_RETRYABLE:
        raise InvalidStateTransition("Only retryable failures can be requeued")
    job.state = AnalysisJob.State.QUEUED
    job.error_code = ""
    job.save(update_fields=["state", "error_code", "updated_at"])
    return job


@transaction.atomic
def cancel_analysis(job_id: UUID, *, actor, reason: str) -> AnalysisJob:
    job = AnalysisJob.objects.select_for_update().select_related("organization").get(pk=job_id)
    if job.state not in {
        AnalysisJob.State.DRAFT,
        AnalysisJob.State.QUEUED,
        AnalysisJob.State.BLOCKED,
        AnalysisJob.State.RUNNING,
        AnalysisJob.State.FAILED_RETRYABLE,
    }:
        raise InvalidStateTransition(f"Analysis in state {job.state} cannot be cancelled")
    if not reason.strip():
        raise ValueError("cancellation reason is required")
    if not actor.wagvid_memberships.filter(
        organization=job.organization,
        active=True,
        role__in=["operator", "organization-admin", "system-admin"],
    ).exists():
        raise PermissionError("Operator role is required")
    previous = job.state
    job.state = AnalysisJob.State.CANCELLED
    job.leased_by = None
    job.lease_expires_at = None
    job.error_code = "CANCELLED_BY_OPERATOR"
    job.save(
        update_fields=["state", "leased_by", "lease_expires_at", "error_code", "updated_at"]
    )
    job.organization.audit_events.create(
        actor=actor, action="analysis.cancelled", object_type="analysis-job",
        object_id=str(job.id), reason=reason.strip(), metadata={"previous_state": previous},
    )
    return job


@transaction.atomic
def record_score_comparison_review(
    *,
    result_id: UUID,
    reviewer,
    decision: str,
    accepted_scores: dict[str, object] | None = None,
    notes: str = "",
) -> ScoreComparisonReview:
    result = (
        AnalysisResult.objects.select_for_update(of=("self", "analysis_job"))
        .select_related("analysis_job__organization", "analysis_job__media__routine")
        .get(pk=result_id)
    )
    job = result.analysis_job
    if job.state != AnalysisJob.State.NEEDS_REVIEW:
        raise InvalidStateTransition("Score comparison can only review a pending analysis")
    if decision not in ScoreComparisonReview.Decision.values:
        raise ValueError("Unknown score comparison decision")
    membership = reviewer.wagvid_memberships.filter(
        organization=job.organization,
        active=True,
        role__in=["reviewer", "domain-reviewer", "organization-admin", "system-admin"],
    ).exists()
    if not membership:
        raise PermissionError("Reviewer role is required")

    accepted_scores = accepted_scores or {}
    score_fields = {
        "accepted_d_score": accepted_scores.get("d_score"),
        "accepted_e_score": accepted_scores.get("e_score"),
        "accepted_neutral": accepted_scores.get("neutral"),
        "accepted_final_score": accepted_scores.get("final_score"),
    }
    if decision == ScoreComparisonReview.Decision.CORRECTED_LABELS and any(
        value is None for value in score_fields.values()
    ):
        raise ValueError("Corrected labels require D, E, neutral and final scores")

    review = ScoreComparisonReview.objects.create(
        result=result,
        reviewer=reviewer,
        decision=decision,
        notes=notes,
        **score_fields,
    )
    result.state = AnalysisResult.State.HUMAN_CONFIRMED
    result.save(update_fields=["state", "updated_at"])
    job.state = AnalysisJob.State.COMPLETED
    job.progress_percent = 100
    job.save(update_fields=["state", "progress_percent", "updated_at"])
    job.organization.audit_events.create(
        actor=reviewer,
        action="analysis.score-comparison-reviewed",
        object_type="analysis-result",
        object_id=str(result.id),
        reason=notes,
        metadata={
            "decision": decision,
            "accepted_scores": {
                key: str(value) if value is not None else None
                for key, value in accepted_scores.items()
            },
        },
    )
    return review


@transaction.atomic
def queue_analysis(
    *,
    organization: Organization,
    media: MediaAsset,
    client_request_id: str,
    scope: str,
    rulepack_id: str,
    model_profile: str,
) -> tuple[AnalysisJob, bool]:
    if media.organization_id != organization.id:
        raise ValueError("analysis requires stored media in the active organization")
    if not client_request_id or len(client_request_id) > 160:
        raise ValueError("client_request_id is required and must be at most 160 characters")
    for label, value, maximum in (
        ("scope", scope, 32),
        ("rulepack_id", rulepack_id, 200),
        ("model_profile", model_profile, 120),
    ):
        if not value or len(value) > maximum:
            raise ValueError(f"{label} is required and must be at most {maximum} characters")
    locked_media = MediaAsset.objects.select_for_update().get(
        pk=media.id, organization=organization
    )
    if locked_media.state != MediaAsset.State.STORED:
        raise ValueError("analysis requires stored media in the active organization")
    existing = AnalysisJob.objects.filter(
        organization=organization, client_request_id=client_request_id
    ).first()
    if existing:
        matches = (
            existing.media_id == locked_media.id
            and existing.scope == scope
            and existing.rulepack_id == rulepack_id
            and existing.model_profile == model_profile
        )
        if not matches:
            raise ValueError("client_request_id was reused with a different analysis request")
        return existing, False
    latest = locked_media.analysis_jobs.aggregate(latest=Max("revision"))["latest"] or 0
    job = AnalysisJob.objects.create(
        organization=organization,
        media=locked_media,
        state=AnalysisJob.State.QUEUED,
        scope=scope,
        rulepack_id=rulepack_id,
        model_profile=model_profile,
        revision=latest + 1,
        client_request_id=client_request_id,
    )
    organization.audit_events.create(
        action="analysis.queued",
        object_type="analysis-job",
        object_id=str(job.id),
        metadata={"media_id": str(locked_media.id), "revision": job.revision},
    )
    return job, True
