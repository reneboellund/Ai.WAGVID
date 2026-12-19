"""Operator actions on existing and newly imported source videos."""

from pathlib import Path
from uuid import uuid4

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .annotation_operations import _require_annotation_reviewer, latest_annotations
from .ingest import VIDEO_EXTENSIONS, import_review_video
from .media_processing import MEDIA_PROFILE, MEDIA_SCOPE, queue_media_review
from .models import (
    AnalysisJob,
    EvidenceAnnotationRevision,
    Gymnast,
    MediaAsset,
    Membership,
    Routine,
)
from .operations import retry_analysis
from .organization_context import active_organization


def can_prepare_media(user, organization):
    return bool(organization) and user.wagvid_memberships.filter(
        organization=organization, active=True,
        role__in=[
            Membership.Role.OPERATOR, Membership.Role.RESEARCHER, Membership.Role.REVIEWER,
            Membership.Role.DOMAIN_REVIEWER, Membership.Role.ORGANIZATION_ADMIN,
            Membership.Role.SYSTEM_ADMIN,
        ],
    ).exists()


class RoutineChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return f"{obj.event.name} · {obj.gymnast.display_name} · {obj.get_apparatus_display()}"


class ReviewVideoForm(forms.Form):
    capture_id = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)
    video = forms.FileField(
        label="Videofil", widget=forms.FileInput(attrs={"accept": "video/*"}),
        help_text="MP4, MOV, M4V, WebM, MKV, AVI, MTS eller M2TS",
    )
    gymnast = forms.ModelChoiceField(label="Gymnast", queryset=Gymnast.objects.none())
    kind = forms.ChoiceField(label="Videoformål", choices=MediaAsset.Kind.choices)
    recorded_at = forms.DateTimeField(
        label="Optaget den", widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
    )
    routine = RoutineChoiceField(
        label="Registreret øvelse", queryset=Routine.objects.none(), required=False,
        empty_label="Ingen tilknyttet øvelse",
    )

    def __init__(self, *args, organization, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["video"].help_text += f" · maks. {settings.WAGVID_MAX_UPLOAD_BYTES // 1024**2} MiB"
        self.fields["gymnast"].queryset = organization.gymnasts.filter(archived_at__isnull=True)
        self.fields["routine"].queryset = organization.routines.select_related(
            "event", "gymnast"
        ).order_by("-event__starts_at", "gymnast__display_name")
        self.fields["recorded_at"].help_text = f"Lokal tid i {settings.TIME_ZONE}"

    def clean_video(self):
        video = self.cleaned_data["video"]
        if video.size > settings.WAGVID_MAX_UPLOAD_BYTES:
            raise forms.ValidationError("Filen overskrider den konfigurerede uploadgrænse.")
        if Path(video.name).suffix.lower() not in VIDEO_EXTENSIONS:
            raise forms.ValidationError("Vælg en understøttet videofil.")
        return video

    def clean(self):
        data = super().clean()
        if data.get("routine") and data.get("gymnast") and data["routine"].gymnast_id != data["gymnast"].pk:
            self.add_error("routine", "Vælg en øvelse for den valgte gymnast.")
        return data


@login_required
def video_import(request):
    organization = active_organization(request)
    if not can_prepare_media(request.user, organization):
        return HttpResponseForbidden()
    form = ReviewVideoForm(
        request.POST if request.method == "POST" else None, request.FILES or None,
        organization=organization,
    )
    if request.method == "POST" and form.is_valid():
        try:
            job = import_review_video(organization=organization, actor=request.user, **form.cleaned_data)
        except OSError:
            form.add_error("video", "Videoen kunne ikke gemmes. Kontrollér lageret og prøv igen.")
        except ValueError as error:
            form.add_error(None, str(error))
        else:
            messages.success(request, "Videoen er verificeret og ligger i analysekøen.")
            return redirect("analysis-review", job_id=job.pk)
    return render(request, "wagvid/video_import.html", {"organization": organization, "form": form})


@login_required
@require_POST
def prepare_video(request, media_id):
    organization = active_organization(request)
    if not can_prepare_media(request.user, organization):
        return HttpResponseForbidden()
    media = get_object_or_404(organization.media, pk=media_id, state=MediaAsset.State.STORED)
    try:
        job, _ = queue_media_review(media)
    except ValueError as error:
        messages.error(request, str(error))
        return redirect("analyses")
    return redirect("analysis-review", job_id=job.pk)


@login_required
@require_POST
@transaction.atomic
def retry_video(request, job_id):
    organization = active_organization(request)
    if not can_prepare_media(request.user, organization):
        return HttpResponseForbidden()
    job = get_object_or_404(
        AnalysisJob, organization=organization, pk=job_id, scope=MEDIA_SCOPE, model_profile=MEDIA_PROFILE
    )
    try:
        retry_analysis(job.pk)
    except ValueError as error:
        messages.error(request, str(error))
    else:
        organization.audit_events.create(
            actor=request.user, action="analysis.retry-requested", object_type="analysis-job",
            object_id=str(job.pk), metadata={"previous_attempts": job.attempts},
        )
        messages.success(request, "Videoen er sat i kø igen.")
    return redirect("analysis-review", job_id=job.pk)


@login_required
@require_POST
@transaction.atomic
def complete_media_review(request, job_id):
    organization = active_organization(request)
    if not organization or not request.user.wagvid_memberships.filter(
        organization=organization, active=True,
        role__in=[
            Membership.Role.SYSTEM_ADMIN, Membership.Role.ORGANIZATION_ADMIN,
            Membership.Role.REVIEWER, Membership.Role.DOMAIN_REVIEWER,
        ],
    ).exists():
        return HttpResponseForbidden()
    job = get_object_or_404(
        AnalysisJob.objects.select_for_update(), organization=organization, pk=job_id,
        scope=MEDIA_SCOPE, model_profile=MEDIA_PROFILE,
    )
    if job.state != AnalysisJob.State.NEEDS_REVIEW or job.review_reason != "media-ready":
        messages.error(request, "Videoen er ikke klar til afslutning.")
        return redirect("analysis-review", job_id=job_id)
    latest = latest_annotations(job)
    if any(item.state in {
        EvidenceAnnotationRevision.State.DRAFT, EvidenceAnnotationRevision.State.SUBMITTED,
    } for item in latest):
        messages.error(request, "Gennemgå alle åbne annotationer før afslutning.")
        return redirect("analysis-review", job_id=job_id)
    job.state = AnalysisJob.State.COMPLETED
    job.save(update_fields=["state", "updated_at"])
    organization.audit_events.create(
        actor=request.user, action="analysis.media-reviewed", object_type="analysis-job",
        object_id=str(job.pk), metadata={"revisions": [str(item.pk) for item in latest]},
    )
    messages.success(request, "Videoreview er afsluttet.")
    return redirect("analysis-review", job_id=job.pk)


@login_required
@require_POST
@transaction.atomic
def reopen_media_review(request, job_id):
    organization = active_organization(request)
    if not organization:
        return HttpResponseForbidden()
    try:
        _require_annotation_reviewer(request.user, organization)
    except PermissionError:
        return HttpResponseForbidden()
    job = get_object_or_404(
        AnalysisJob.objects.select_for_update(), organization=organization, pk=job_id,
        scope=MEDIA_SCOPE, model_profile=MEDIA_PROFILE,
    )
    if job.state != AnalysisJob.State.COMPLETED or hasattr(job, "result"):
        messages.error(request, "Kun afsluttede videoreviews uden låst resultat kan genåbnes.")
    else:
        job.state = AnalysisJob.State.NEEDS_REVIEW
        job.review_reason = "media-ready"
        job.save(update_fields=["state", "review_reason", "updated_at"])
        organization.audit_events.create(
            actor=request.user, action="analysis.media-review-reopened", object_type="analysis-job",
            object_id=str(job.pk),
        )
        messages.success(request, "Videoreview er genåbnet. Tidligere revisioner er bevaret.")
    return redirect("analysis-review", job_id=job.pk)
