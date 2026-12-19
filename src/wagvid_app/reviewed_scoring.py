"""Construct evidence-bound ledgers without reading official score values."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from ai_wagvid.deductions import (
    DecisionAction,
    DeductionCandidate,
    DeductionDecision,
    DeductionDecisionLedger,
    DeductionScope,
    ProposalState,
    build_deduction_ledger,
    evaluate_deduction_candidate,
)
from ai_wagvid.dscore import (
    AcceptedAdjustmentFact,
    AcceptedConnectionFact,
    AcceptedElementFact,
    DeterministicDScoreEngine,
)
from wagvid_rules.release import inspect_release

from .annotation_operations import _require_annotation_reviewer, latest_annotations
from .media_timeline_store import load_media_timeline
from .models import (
    AnalysisJob,
    AnalysisResult,
    EvidenceAnnotationRevision,
    Gymnast,
    MediaAsset,
)
from .pipeline_artifacts import publish_pipeline_artifact
from .reporting import canonical_digest, generate_score_verification

Kind = EvidenceAnnotationRevision.Kind
State = EvidenceAnnotationRevision.State
SCORING_KINDS = {Kind.ELEMENT, Kind.CONNECTION, Kind.ADJUSTMENT, Kind.DEDUCTION}


@dataclass(frozen=True)
class ReviewedLedgers:
    dscore: object
    deductions: object | None
    review_digest: str
    can_freeze: bool


def configured_release():
    return inspect_release(Path(settings.WAGVID_RULEPACK_MANIFEST), Path(settings.WAGVID_RULE_REGISTRY))


def release_blockers(job, release):
    routine = job.media.routine
    manifest = release.manifest
    blockers = list(release.blockers)
    if not routine:
        blockers.append("missing-routine")
    elif (
        routine.organization_id != job.organization_id or routine.event.organization_id != job.organization_id
        or routine.gymnast_id != job.media.gymnast_id or job.media.organization_id != job.organization_id
        or job.media.gymnast.organization_id != job.organization_id
        or job.media.gymnast.discipline != Gymnast.Discipline.WAG
    ):
        blockers.append("routine-context-invalid")
    else:
        if manifest.get("rulepack_id") != job.rulepack_id or job.rulepack_id != routine.rulepack_id:
            blockers.append("rulepack-id-mismatch")
        if routine.apparatus not in release.policies:
            blockers.append("missing-apparatus-policy")
        performed = timezone.localdate(routine.performed_at or routine.event.starts_at)
        try:
            start = date.fromisoformat(manifest.get("effective_from") or "")
            end = date.fromisoformat(manifest.get("effective_until") or "9999-12-31")
        except (TypeError, ValueError):
            blockers.append("rulepack-effective-date-unconfirmed")
        else:
            if not start <= performed <= end:
                blockers.append("rulepack-date-mismatch")
    if not release.ready and not blockers:
        blockers.append("rulepack-incomplete")
    return sorted(set(blockers))


def scoring_context(job, current):
    if not job.media.routine_id:
        return None
    release = configured_release()
    blockers = release_blockers(job, release)
    policy = release.policies.get(job.media.routine.apparatus)
    deductions = release.deductions.get(job.media.routine.apparatus)
    return {
        "id": release.manifest.get("rulepack_id"),
        "sha256": release.manifest.get("manifest_sha256"),
        "blockers": blockers,
        "ready": not blockers,
        "elements": policy.elements if policy and not blockers else (),
        "deductions": deductions.rules if deductions and not blockers else (),
        "targets": [
            item for item in current if item.state == State.ACCEPTED
            and item.kind in {Kind.ELEMENT, Kind.PHASE}
        ],
        "ledgers": job.deliverables.filter(
            provenance__origin="reviewed-evidence", kind__in=("dscore-ledger", "deduction-ledger")
        ).order_by("-generated_at")[:10],
    }


def _fact_id(item):
    return str(item.parent_id or item.pk)


def _verify_revision(job, timeline, timeline_digest, item):
    start, end = item.start_frame_index, item.end_frame_index
    if (
        item.organization_id != job.organization_id or item.analysis_job_id != job.pk
        or item.source_sha256 != job.media.sha256 or item.timeline_digest != timeline_digest
        or item.stream_index != timeline.stream_index or not 0 <= start <= end < len(timeline.frames)
        or item.time_base_numerator != timeline.time_base.numerator
        or item.time_base_denominator != timeline.time_base.denominator
        or item.start_timestamp_ticks != timeline.frames[start].best_effort_timestamp
        or item.end_timestamp_ticks != timeline.frames[end].best_effort_timestamp
    ):
        raise ValueError("En godkendt revision passer ikke til videoens aktuelle tidslinje.")
    if not isinstance(item.attributes, dict) or not isinstance(item.calibration, dict):
        raise TypeError("Annotationens metadata er ugyldige.")


def _snapshot_item(item):
    return {
        "fact_id": _fact_id(item), "revision_id": str(item.pk), "revision": item.revision,
        "reviewer_id": str(item.created_by_id), "reviewed_at": item.created_at.isoformat(),
        "kind": item.kind, "state": item.state,
        "start": item.start_frame_index, "end": item.end_frame_index,
        "start_ticks": item.start_timestamp_ticks, "end_ticks": item.end_timestamp_ticks,
        "attributes": item.attributes, "calibration": item.calibration,
        "rule_reference": item.rule_reference, "comment_digest": canonical_digest(item.comment),
    }


def _target(by_id, key, kind):
    target = by_id.get(key) if isinstance(key, str) else None
    if not target or target.kind != kind:
        raise ValueError("En henvisning mangler eller er forældet. Vælg den nyeste godkendte revision.")
    return target


def _dscore(policy, items, by_id):
    elements, connections, adjustments = [], [], []
    starts = set()
    for item in items:
        attrs = item.attributes
        evidence = (str(item.pk),)
        if item.kind == Kind.ELEMENT:
            choices = attrs.get("element_ids")
            if not isinstance(choices, list) or not choices or not all(isinstance(c, str) for c in choices):
                raise ValueError("Hvert godkendt element skal have mindst én kode fra regelpakken.")
            if item.start_frame_index in starts:
                raise ValueError("To elementer har samme startbillede. Afklar rækkefølgen før beregning.")
            starts.add(item.start_frame_index)
            elements.append(AcceptedElementFact(_fact_id(item), len(elements), tuple(choices), evidence))
        elif item.kind == Kind.CONNECTION:
            left = _target(by_id, attrs.get("left_revision_id"), Kind.ELEMENT)
            right = _target(by_id, attrs.get("right_revision_id"), Kind.ELEMENT)
            if attrs.get("continuity") not in {"continuous", "interrupted"}:
                raise ValueError("Forbindelsen mangler en vurdering af kontinuitet.")
            if item.end_frame_index < left.start_frame_index or item.start_frame_index > right.end_frame_index:
                raise ValueError("Forbindelsens interval ligger uden for de valgte elementer.")
            connections.append(AcceptedConnectionFact(
                _fact_id(item), _fact_id(left), _fact_id(right), attrs["continuity"] == "continuous",
                evidence + (str(left.pk), str(right.pk)),
            ))
        elif item.kind == Kind.ADJUSTMENT:
            adjustments.append(AcceptedAdjustmentFact(_fact_id(item), attrs.get("rule_id", ""), evidence))
    return DeterministicDScoreEngine(policy).evaluate(
        elements=elements, connections=connections, adjustments=adjustments,
    )


def _deduction_ledger(job, policy, items, by_id):
    proposals, decisions = [], []
    routine_id = str(job.media.routine_id)
    for item in items:
        if item.kind != Kind.DEDUCTION:
            continue
        attrs = item.attributes
        rule = policy.rule_map.get(attrs.get("rule_id"))
        if rule is None:
            raise ValueError("Fradraget mangler en gyldig regelkode.")
        scope_ref = routine_id
        if rule.scope in {DeductionScope.ELEMENT, DeductionScope.PHASE}:
            target = _target(by_id, attrs.get("scope_revision_id"), rule.scope.value)
            if item.end_frame_index < target.start_frame_index or item.start_frame_index > target.end_frame_index:
                raise ValueError("Fradraget ligger uden for det valgte element eller den valgte fase.")
            scope_ref = _fact_id(target)
        if not item.comment.strip() or not attrs.get("severity_id"):
            raise ValueError("Godkendte fradrag skal have en sværhedsgrad og en faglig begrundelse.")
        candidate = DeductionCandidate(
            candidate_id=_fact_id(item), rule_id=rule.rule_id, scope_ref=scope_ref,
            evidence_ids=(str(item.pk),), observation_ids=(),
            proposed_severity_id=attrs["severity_id"], model_confidence_milli=None,
            evidence_quality_milli=attrs.get("evidence_quality_milli"),
            camera_ids=tuple(item.calibration.get("camera_ids", ())),
            camera_capabilities=frozenset(item.calibration.get("capabilities", ())),
            producer_id="human-evidence-review", producer_digest=canonical_digest(_snapshot_item(item)),
        )
        proposal = evaluate_deduction_candidate(policy, candidate)
        proposals.append(proposal)
        if proposal.state == ProposalState.UNAVAILABLE:
            continue
        decisions.append(DeductionDecision(
            decision_id=str(item.pk), proposal_digest=proposal.digest, candidate_id=candidate.candidate_id,
            action=DecisionAction.ACCEPT, author_id=str(item.created_by_id), created_at=item.created_at,
            reason=item.comment, selected_severity_id=candidate.proposed_severity_id,
        ))
    return build_deduction_ledger(policy, proposals, DeductionDecisionLedger(policy, proposals, decisions))


def _locked_source(job, actor):
    job = AnalysisJob.objects.select_for_update(of=("self", "media")).select_related(
        "organization", "media__gymnast", "media__routine__event",
    ).get(pk=job.pk)
    _require_annotation_reviewer(actor, job.organization)
    if job.media.state != MediaAsset.State.STORED or job.state not in {
        AnalysisJob.State.NEEDS_REVIEW, AnalysisJob.State.COMPLETED,
    }:
        raise ValueError("Videoen er endnu ikke klar til beregning.")
    if job.media.routine_id and job.media.routine.organization_id != job.organization_id:
        raise ValueError("Øvelsen tilhører en anden organisation.")
    if job.media.routine_id:
        # Keep the scored routine stable while the two ledgers are written.
        job.media.routine = job.organization.routines.select_for_update(of=("self",)).select_related(
            "event"
        ).get(pk=job.media.routine_id)
    return job


@transaction.atomic
def reconstruct_scores(*, job, actor):
    job = _locked_source(job, actor)
    release = configured_release()
    blockers = release_blockers(job, release)
    if blockers:
        raise ValueError("Beregning er blokeret. Se regelpanelet for manglende godkendelser og kilder.")
    timeline = load_media_timeline(job.media)
    current = latest_annotations(job)
    if any(item.state in {State.SUBMITTED, State.DRAFT} and item.kind in SCORING_KINDS for item in current):
        raise ValueError("Afklar åbne elementer, forbindelser, reguleringer og fradrag før beregning.")
    accepted = [item for item in current if item.state == State.ACCEPTED]
    timeline_digest = timeline.digest
    for item in accepted:
        _verify_revision(job, timeline, timeline_digest, item)
    by_id = {str(item.pk): item for item in accepted}
    routine = job.media.routine
    policy = release.policies[routine.apparatus]
    dscore = _dscore(policy, accepted, by_id)
    deduction_policy = release.deductions.get(routine.apparatus)
    has_deductions = any(item.kind == Kind.DEDUCTION for item in accepted)
    if has_deductions and not deduction_policy:
        raise ValueError("Der mangler en godkendt fradragspolitik for redskabet.")
    deductions = _deduction_ledger(job, deduction_policy, accepted, by_id) if has_deductions else None
    snapshot = {
        "schema": "ai.wagvid.reviewed-evidence.v1",
        "media_id": str(job.media_id), "source_sha256": job.media.sha256,
        "routine_id": str(routine.pk), "apparatus": routine.apparatus,
        "performed_at": (routine.performed_at or routine.event.starts_at).isoformat(),
        "stream_index": timeline.stream_index, "timeline_digest": timeline.digest,
        "time_base": str(timeline.time_base), "manifest_sha256": policy.rulepack_digest,
        "source_sha256_by_id": release.manifest["source_sha256"],
        "counting_reference": policy.counting.source_rule_id,
        "element_references": {
            code: policy.element_map[code].source_rule_id
            for item in accepted if item.kind == Kind.ELEMENT for code in item.attributes["element_ids"]
        },
        "revisions": [_snapshot_item(item) for item in current if item.state in {State.ACCEPTED, State.REJECTED}],
    }
    digest = canonical_digest(snapshot)

    def publish(ledger):
        return publish_pipeline_artifact(
            job=job, actor=actor, payload=ledger.normalized_dict(), evidence_snapshot=snapshot,
            upstream_digests=(digest, timeline.digest, policy.rulepack_digest, ledger.policy_digest),
        )

    return ReviewedLedgers(
        publish(dscore), publish(deductions) if deductions else None, digest,
        dscore.identity_resolved and dscore.score_resolved and (not deductions or deductions.fully_resolved),
    )


@transaction.atomic
def freeze_reviewed_dscore(*, job, actor, expected_digest):
    """Rebuild from the locked source. Do not invent E, neutral or final values."""
    job = _locked_source(job, actor)
    if AnalysisResult.objects.filter(analysis_job=job).exists():
        raise ValueError("Analysen har allerede et resultat. Bevar det og opret en ny analyse ved ændringer.")
    if any(item.state in {State.DRAFT, State.SUBMITTED} for item in latest_annotations(job)):
        raise ValueError("Afslut åbne annotationer før låsning.")
    ledgers = reconstruct_scores(job=job, actor=actor)
    if expected_digest != ledgers.review_digest:
        raise ValueError("Evidensgrundlaget er ændret. Gennemgå den nye beregning først.")
    if not ledgers.can_freeze:
        raise ValueError("Uafklarede elementer eller fradrag forhindrer låsning.")
    score = Decimal(ledgers.dscore.payload["resolved_score"])
    if score != score.quantize(Decimal("0.001")) or abs(score) >= 100:
        raise ValueError("D-scoren kan ikke repræsenteres uden præcisionstab.")
    snapshot = ledgers.dscore.provenance["evidence"]
    result = AnalysisResult.objects.create(
        analysis_job=job, state=AnalysisResult.State.FROZEN, proposed_d_score=score,
        score_ledger={
            "origin": "reviewed-evidence", "coverage": "difficulty-only",
            "review_digest": ledgers.review_digest,
            "dscore_report_id": str(ledgers.dscore.pk),
            "dscore_digest": ledgers.dscore.payload_digest,
            "dscore": ledgers.dscore.payload,
            "deduction_report_id": str(ledgers.deductions.pk) if ledgers.deductions else None,
            "deduction_digest": ledgers.deductions.payload_digest if ledgers.deductions else None,
            "deductions": ledgers.deductions.payload if ledgers.deductions else None,
            "evidence": snapshot,
        },
        model_run={"origin": "human-reviewed", "rulepack_digest": snapshot["manifest_sha256"]},
        frozen_at=timezone.now(),
    )
    job.state = AnalysisJob.State.COMPLETED
    job.progress_percent = 100
    job.save(update_fields=["state", "progress_percent", "updated_at"])
    job.organization.audit_events.create(
        actor=actor, action="analysis.reviewed-dscore-frozen", object_type="analysis-result",
        object_id=str(result.pk), metadata={"review_digest": ledgers.review_digest, "job": str(job.pk)},
    )
    return generate_score_verification(job=job, actor=actor)
