"""Operational report and competition-batch views."""

import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .models import AnalysisDeliverable, AnalysisJob, CompetitionBatchRun, Event
from .pipeline_artifacts import publish_pipeline_artifact
from .reporting import generate_score_verification, plan_event_analysis, publish_structured_report
from .reviewed_scoring import freeze_reviewed_dscore, reconstruct_scores
from .views import _can_review, active_organization


@login_required
def reports(request):
    organization = active_organization(request)
    if not organization:
        return HttpResponseForbidden()
    return render(request, "wagvid/reports.html", {
        "organization": organization,
        "reports": organization.analysis_deliverables.select_related("gymnast", "event", "analysis_job")[:100],
        "batches": organization.competition_batches.select_related("event", "requested_by")[:50],
        "gymnasts": organization.gymnasts.filter(archived_at__isnull=True),
        "events": organization.events.filter(kind=Event.Kind.COMPETITION),
        "report_kinds": [(AnalysisDeliverable.Kind.PERFORMANCE, "Performance"), (AnalysisDeliverable.Kind.LONGITUDINAL, "Longitudinal")],
    })


@login_required
def report_detail(request, report_id):
    organization = active_organization(request)
    if not organization:
        return HttpResponseForbidden()
    report = get_object_or_404(organization.analysis_deliverables.select_related("gymnast", "event", "analysis_job", "generated_by"), pk=report_id)
    payload, origin = report.payload, report.provenance.get("origin")
    dscore = payload if report.kind == AnalysisDeliverable.Kind.DSCORE_LEDGER else None
    deductions = payload if report.kind == AnalysisDeliverable.Kind.DEDUCTION_LEDGER else None
    evidence = report.provenance.get("evidence")
    if report.kind == AnalysisDeliverable.Kind.SCORE_VERIFICATION:
        ledger = payload.get("score_ledger", {})
        if ledger.get("origin") == "reviewed-evidence":
            origin = "reviewed-evidence"
            dscore, deductions = ledger.get("dscore"), ledger.get("deductions")
            evidence = ledger.get("evidence")
    linked = None
    if origin == "reviewed-evidence" and report.kind == AnalysisDeliverable.Kind.DSCORE_LEDGER:
        linked = report.analysis_job.deliverables.filter(
            kind=AnalysisDeliverable.Kind.DEDUCTION_LEDGER, provenance__origin=origin,
            provenance__evidence_digest=report.provenance["evidence_digest"],
        ).first()
        if linked:
            deductions = linked.payload
    can_freeze = (
        origin == "reviewed-evidence" and report.kind == AnalysisDeliverable.Kind.DSCORE_LEDGER
        and not hasattr(report.analysis_job, "result") and dscore.get("resolved_score") is not None
        and not dscore.get("ambiguities") and not dscore.get("evaluation_blockers")
        and (not deductions or deductions.get("fully_resolved"))
        and _can_review(request, organization)
    )
    return render(request, "wagvid/report_detail.html", {
        "organization": organization, "report": report, "origin": origin, "dscore": dscore,
        "deductions": deductions, "linked": linked, "evidence": evidence, "can_freeze": can_freeze,
        "pretty_payload": json.dumps(report.payload, indent=2, ensure_ascii=False),
        "pretty_provenance": json.dumps(report.provenance, indent=2, ensure_ascii=False),
    })


@login_required
def report_json(request, report_id):
    organization = active_organization(request)
    if not organization:
        return HttpResponseForbidden()
    report = get_object_or_404(organization.analysis_deliverables, pk=report_id)
    response = JsonResponse(report.payload)
    response["Content-Disposition"] = f'attachment; filename="wagvid-{report.kind}-{report.id}.json"'
    response["ETag"] = f'"{report.payload_digest}"'
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_POST
def reviewed_scores(request, job_id):
    organization = active_organization(request)
    if not organization or not _can_review(request, organization):
        return HttpResponseForbidden()
    job = get_object_or_404(organization.analysis_jobs, pk=job_id)
    try:
        ledgers = reconstruct_scores(job=job, actor=request.user)
    except (PermissionError, TypeError, ValueError) as error:
        messages.error(request, str(error))
    except OSError:
        messages.error(request, "Tidslinjen er ikke tilgængelig. Kontrollér videolageret.")
    else:
        return redirect("report-detail", report_id=ledgers.dscore.pk)
    return redirect("analysis-review", job_id=job_id)


@login_required
@require_POST
def reviewed_dscore_freeze(request, report_id):
    organization = active_organization(request)
    if not organization or not _can_review(request, organization):
        return HttpResponseForbidden()
    report = get_object_or_404(
        organization.analysis_deliverables, pk=report_id, kind=AnalysisDeliverable.Kind.DSCORE_LEDGER,
        provenance__origin="reviewed-evidence", analysis_job__organization=organization,
    )
    try:
        frozen = freeze_reviewed_dscore(
            job=report.analysis_job, actor=request.user, expected_digest=report.provenance["evidence_digest"],
        )
    except (PermissionError, TypeError, ValueError) as error:
        messages.error(request, str(error))
    except OSError:
        messages.error(request, "Kildens tidslinje kunne ikke læses.")
    else:
        messages.success(request, "D-scoren og dens evidens er låst i en delrapport.")
        return redirect("report-detail", report_id=frozen.pk)
    return redirect("analysis-review", job_id=report.analysis_job_id)


@login_required
@require_POST
def score_report_generate(request, job_id):
    organization = active_organization(request)
    if not organization:
        return HttpResponseForbidden()
    job = get_object_or_404(AnalysisJob.objects.select_related("organization", "media__gymnast", "media__routine__event", "result"), pk=job_id, organization=organization)
    try:
        report = generate_score_verification(job=job, actor=request.user)
    except (PermissionError, ValueError) as error:
        messages.error(request, str(error))
        return redirect("analysis-review", job_id=job.id)
    messages.success(request, "Den immutable scoreverifikationsrapport er genereret.")
    return redirect("report-detail", report_id=report.id)


@login_required
@require_POST
def structured_report_publish(request):
    organization = active_organization(request)
    if not organization:
        return HttpResponseForbidden()
    try:
        payload = json.loads(request.POST.get("payload", "{}"))
        gymnast = organization.gymnasts.filter(pk=request.POST.get("gymnast_id")).first()
        event = organization.events.filter(pk=request.POST.get("event_id")).first()
        report = publish_structured_report(organization=organization, actor=request.user, kind=request.POST.get("kind", ""), payload=payload, gymnast=gymnast, event=event)
    except (TypeError, json.JSONDecodeError, PermissionError, ValueError) as error:
        messages.error(request, str(error))
        return redirect("reports")
    messages.success(request, "Den validerede rapport er publiceret som immutable artifact.")
    return redirect("report-detail", report_id=report.id)


@login_required
@require_POST
def pipeline_artifact_publish(request, job_id):
    organization = active_organization(request)
    if not organization:
        return HttpResponseForbidden()
    job = get_object_or_404(AnalysisJob, pk=job_id, organization=organization)
    try:
        payload = json.loads(request.POST.get("payload", "{}"))
        upstream = tuple(
            item.strip()
            for item in request.POST.get("upstream_digests", "").splitlines()
            if item.strip()
        )
        report = publish_pipeline_artifact(
            job=job,
            actor=request.user,
            payload=payload,
            upstream_digests=upstream,
        )
    except (TypeError, json.JSONDecodeError, PermissionError, ValueError) as error:
        messages.error(request, str(error))
        return redirect("analysis-review", job_id=job.id)
    messages.success(request, "Pipeline-artifactet er valideret, bundet til kilden og frosset.")
    return redirect("report-detail", report_id=report.id)


@login_required
@require_POST
def competition_batch_plan(request, event_id):
    organization = active_organization(request)
    if not organization:
        return HttpResponseForbidden()
    event = get_object_or_404(organization.events, pk=event_id, kind=Event.Kind.COMPETITION)
    try:
        run = plan_event_analysis(event=event, actor=request.user, analysis_profile_digest=request.POST.get("analysis_profile_digest", ""))
    except (PermissionError, ValueError) as error:
        messages.error(request, str(error))
    else:
        messages.success(request, f"Batchplanen er oprettet med {run.task_count} identitetsminimerede tasks og {run.excluded_count} udelukkelser.")
    return redirect("reports")


@login_required
def competition_batch_json(request, batch_id):
    organization = active_organization(request)
    if not organization:
        return HttpResponseForbidden()
    batch = get_object_or_404(CompetitionBatchRun, pk=batch_id, organization=organization)
    response = JsonResponse(batch.control_plan)
    response["Content-Disposition"] = f'attachment; filename="wagvid-competition-batch-{batch.id}.json"'
    response["ETag"] = f'"{batch.plan_digest}"'
    response["Cache-Control"] = "private, no-store"
    return response
