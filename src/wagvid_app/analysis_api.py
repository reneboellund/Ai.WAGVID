import json
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_GET, require_POST

from .media_processing import MEDIA_PROFILE, MEDIA_SCOPE, queue_media_review
from .media_views import can_prepare_media
from .models import MediaAsset, Membership
from .operations import queue_analysis
from .organization_context import active_organization


def _active_organization(request: HttpRequest):
    organization_slug = request.headers.get("X-WAGVID-Organization")
    if not organization_slug:
        return active_organization(request)
    membership = Membership.objects.filter(
        user=request.user, active=True, organization__active=True, organization__slug=organization_slug
    ).select_related("organization").first()
    return membership.organization if membership else None


def _job_payload(job) -> dict:
    result = getattr(job, "result", None)
    return {
        "analysis_id": str(job.id),
        "media_id": str(job.media_id),
        "state": job.state,
        "progress_percent": job.progress_percent,
        "revision": job.revision,
        "scope": job.scope,
        "rulepack_id": job.rulepack_id,
        "model_profile": job.model_profile,
        "error_code": job.error_code or None,
        "attempts": job.attempts,
        "progress_events": [
            {
                "sequence": event.sequence,
                "stage": event.stage,
                "progress_percent": event.progress_percent,
                "message": event.message,
                "occurred_at": event.occurred_at.isoformat(),
            }
            for event in job.progress_events.all()
        ],
        "result": (
            {
                "state": result.state,
                "proposed_d_score": result.proposed_d_score,
                "proposed_e_score": result.proposed_e_score,
                "proposed_neutral": result.proposed_neutral,
                "proposed_final_score": result.proposed_final_score,
            }
            if result
            else None
        ),
    }


@login_required
@require_POST
def analyses_create(request: HttpRequest) -> JsonResponse:
    organization = _active_organization(request)
    if not organization:
        return JsonResponse({"error": "active-organization-required"}, status=403)
    try:
        payload = json.loads(request.body)
        media = MediaAsset.objects.get(
            pk=UUID(payload["media_id"]), organization=organization
        )
        if payload.get("model_profile") == MEDIA_PROFILE or payload.get("scope") == MEDIA_SCOPE:
            if not can_prepare_media(request.user, organization):
                return JsonResponse({"error": "media-role-required"}, status=403)
            if payload.get("model_profile") != MEDIA_PROFILE or payload.get("scope") != MEDIA_SCOPE:
                raise ValueError("media-review requires the media-review-v1 profile")
            job, created = queue_media_review(media)
            return JsonResponse(_job_payload(job), status=201 if created else 200)
        job, created = queue_analysis(
            organization=organization,
            media=media,
            client_request_id=str(payload["client_request_id"]),
            scope=str(payload["scope"]),
            rulepack_id=str(payload["rulepack_id"]),
            model_profile=str(payload["model_profile"]),
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError, MediaAsset.DoesNotExist) as error:
        return JsonResponse({"error": "invalid-analysis-request", "detail": str(error)}, status=400)
    return JsonResponse(_job_payload(job), status=201 if created else 200)


@login_required
@require_GET
def analysis_detail(request: HttpRequest, analysis_id: UUID) -> JsonResponse:
    organization = _active_organization(request)
    if not organization:
        return JsonResponse({"error": "active-organization-required"}, status=403)
    job = (
        organization.analysis_jobs.select_related("result")
        .prefetch_related("progress_events")
        .filter(pk=analysis_id)
        .first()
    )
    if not job:
        return JsonResponse({"error": "analysis-not-found"}, status=404)
    return JsonResponse(_job_payload(job))
