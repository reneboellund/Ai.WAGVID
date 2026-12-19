"""Run the existing media pipeline against leased, organization-scoped Django jobs."""

from __future__ import annotations

import logging
import subprocess
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from ai_wagvid.media_inspection import parse_ffprobe
from ai_wagvid.media_publication import (
    ProxyPersistenceReceipt,
    RemoteArtifactReceipt,
    TimelinePersistenceReceipt,
    publish_processing_set,
)
from ai_wagvid.media_timeline_handoff import load_worker_timeline
from ai_wagvid.media_worker import (
    CommandResult,
    MediaWorkerError,
    ProxyProfile,
    SourceIdentity,
    SourceMismatch,
    WorkerTools,
    process_media,
    processing_id,
)

from .media_timeline_store import load_media_timeline, persist_media_timeline
from .models import AnalysisJob, MediaAsset, MediaPreparation, WorkerNode
from .operations import (
    InvalidStateTransition,
    extend_analysis_lease,
    fail_analysis,
    lease_next_analysis,
    queue_analysis,
    report_analysis_progress,
    require_active_lease,
)
from .storage import ObjectIntegrityError, object_store

logger = logging.getLogger(__name__)
MEDIA_PROFILE = "media-review-v1"
MEDIA_SCOPE = "media-review"


@transaction.atomic
def queue_media_review(media: MediaAsset) -> tuple[AnalysisJob, bool]:
    media = MediaAsset.objects.select_for_update().get(pk=media.pk)
    if media.state != MediaAsset.State.STORED or not media.object_key or len(media.sha256) != 64:
        raise ValueError("A stored, checksum-bound source video is required")
    latest = media.analysis_jobs.filter(
        model_profile=MEDIA_PROFILE, scope=MEDIA_SCOPE
    ).order_by("-revision").first()
    if latest and latest.state not in {AnalysisJob.State.CANCELLED, AnalysisJob.State.FAILED_TERMINAL}:
        return latest, False
    return queue_analysis(
        organization=media.organization,
        media=media,
        client_request_id=f"{MEDIA_PROFILE}:{media.pk}:{media.sha256}:{latest.revision if latest else 0}",
        scope=MEDIA_SCOPE,
        rulepack_id=media.routine.rulepack_id if media.routine_id else "unassigned",
        model_profile=MEDIA_PROFILE,
    )


class MediaCommandRunner:
    """Keep long-running FFmpeg calls cancellable and renew the lease while waiting."""

    def __init__(self, heartbeat):
        self.heartbeat = heartbeat

    def run(self, argv, *, timeout_seconds):
        self.heartbeat()
        deadline = time.monotonic() + timeout_seconds
        with subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding="utf-8", errors="replace",
        ) as process:
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Media tool exceeded its timeout")
                    try:
                        stdout, stderr = process.communicate(timeout=min(remaining, 15))
                        return CommandResult(stdout, stderr, process.returncode)
                    except subprocess.TimeoutExpired:
                        self.heartbeat()
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()


class LocalMediaPublication:
    """Persist content-addressed artifacts inside the source organization's namespace."""

    def __init__(self, media, store):
        self.video_info = None
        self.media = media
        self.store = store
        self.prefix = f"organizations/{media.organization_id}/"
        self.provider_id = f"{getattr(store, 'provider', 'local')}:{media.organization_id}:{media.pk}"

    def put_verified_file(
        self, *, key, local_path, expected_sha256, expected_size, metadata, idempotency_key,
    ):
        if metadata["source-sha256"] != self.media.sha256:
            raise SourceMismatch("Publication belongs to different source media")
        with local_path.open("rb") as source:
            stored = self.store.put_verified(
                self.prefix + key, source, expected_size=expected_size,
                expected_sha256=expected_sha256,
            )
        return RemoteArtifactReceipt(self.provider_id, key, stored.sha256, stored.size)

    def persist_timeline(
        self, *, source_sha256, processing_id, artifact_sha256, ffprobe_payload,
        remote_artifact, idempotency_key,
    ):
        if source_sha256 != self.media.sha256:
            raise SourceMismatch("Timeline belongs to different source media")
        self.video_info = _video_metadata(ffprobe_payload)
        timeline = persist_media_timeline(self.media, ffprobe_payload, store=self.store)
        return TimelinePersistenceReceipt(timeline.digest, source_sha256, artifact_sha256)

    def persist_proxy(
        self, *, source_sha256, processing_id, profile_id, profile_digest, artifact_sha256,
        size_bytes, remote_artifact, idempotency_key,
    ):
        if source_sha256 != self.media.sha256 or remote_artifact.sha256 != artifact_sha256:
            raise SourceMismatch("Proxy does not match the source or published artifact")
        return ProxyPersistenceReceipt(self.prefix + remote_artifact.key, source_sha256, artifact_sha256)


def _video_metadata(payload):
    video = parse_ffprobe(payload).video
    return {
        "codec": video.codec, "width": video.width, "height": video.height,
        "rotation": video.rotation_degrees, "pixel_format": video.pixel_format,
        "bit_rate": payload["streams"][0].get("bit_rate"),
        "format": payload.get("format", {}).get("format_name"),
        "start_time": payload.get("format", {}).get("start_time"),
    }


def _work_directory(job, source_path, profile):
    # A worker that loses its lease cannot write into its successor's partial directory.
    root = Path(settings.WAGVID_MEDIA_WORK_ROOT) / str(job.pk)
    if job.attempts > 1 and job.media.size_bytes is not None:
        identity = SourceIdentity(job.media.sha256, job.media.size_bytes, source_path.name)
        pid = processing_id(identity, profile)
        for previous in range(job.attempts - 1, 0, -1):
            attempt = root / str(previous)
            if (attempt / pid / "manifest.json").is_file():
                return attempt
    return root / str(job.attempts)


def _prepare(job, worker, *, tools, runner, store):
    if getattr(store, "provider", None) == "r2":
        # The container filesystem is only per-attempt scratch. Completed artifacts live in R2.
        with tempfile.TemporaryDirectory(dir=settings.WAGVID_MEDIA_WORK_ROOT) as staging:
            return _process_source(job, worker, tools=tools, runner=runner, store=store, staging=Path(staging))
    return _process_source(job, worker, tools=tools, runner=runner, store=store, staging=None)


def _process_source(job, worker, *, tools, runner, store, staging):
    media = job.media
    if (
        media.organization_id != job.organization_id
        or media.state != MediaAsset.State.STORED
        or not media.object_key
        or not media.organization.active
    ):
        raise SourceMismatch("Media is unavailable in this organization")

    def heartbeat():
        extend_analysis_lease(job.pk, worker, attempt=job.attempts)
        WorkerNode.objects.filter(pk=worker.pk).update(last_heartbeat_at=timezone.now())

    def progress(stage, percent):
        heartbeat()
        report_analysis_progress(
            job.pk, worker, stage=stage, progress_percent=percent, attempt=job.attempts,
        )

    progress("verify-source", 5)
    profile = ProxyProfile()
    if staging:
        source_path = store.materialize(media.object_key, staging)
        root = staging / "processing"
    else:
        source_path = store.local_path(media.object_key)
        root = _work_directory(job, source_path, profile)
    progress("probe-and-transcode", 15)
    manifest = process_media(
        source_path,
        work_root=root,
        runner=runner or MediaCommandRunner(heartbeat),
        tools=tools,
        profile=profile,
        expected_sha256=media.sha256,
        expected_size=media.size_bytes,
    )
    progress("publish-media", 80)
    destination = LocalMediaPublication(media, store)
    directory = root / manifest.processing_id
    receipt = publish_processing_set(directory, store=destination, sink=destination)
    timeline = load_media_timeline(media, store=store)
    proxy_key = destination.prefix + receipt.proxy_remote.key
    if (
        receipt.timeline_persistence.timeline_id != timeline.digest
        or receipt.timeline_remote.sha256 != manifest.probe_artifact_sha256
        or receipt.proxy_persistence.proxy_id != proxy_key
        or receipt.proxy_remote.sha256 != manifest.proxy.output_sha256
        or store.inspect(proxy_key).sha256 != manifest.proxy.output_sha256
    ):
        raise ObjectIntegrityError("Published media do not match the verified processing set")
    if destination.video_info is None:
        artifact = load_worker_timeline(
            directory / manifest.probe_artifact,
            expected_source_sha256=media.sha256,
            expected_artifact_sha256=manifest.probe_artifact_sha256,
        )
        destination.video_info = _video_metadata(artifact.get("ffprobe_payload", {}))
    progress("verify-publication", 95)
    return {
        "source_sha256": media.sha256,
        "profile_digest": profile.digest,
        "timeline_digest": timeline.digest,
        "proxy_key": proxy_key,
        "proxy_sha256": manifest.proxy.output_sha256,
        "publication": asdict(receipt),
        "diagnostics": {**asdict(timeline.diagnostics), "video": destination.video_info},
    }


@transaction.atomic
def _finish(job, worker, prepared):
    locked = AnalysisJob.objects.select_for_update().get(pk=job.pk)
    require_active_lease(locked, worker, job.attempts)
    media = MediaAsset.objects.select_for_update().get(pk=locked.media_id)
    if (
        media.organization_id != locked.organization_id
        or media.state != MediaAsset.State.STORED
        or media.sha256 != prepared["source_sha256"]
        or media.object_key != job.media.object_key
    ):
        raise SourceMismatch("Source changed during processing")
    preparation, _ = MediaPreparation.objects.get_or_create(
        media=media, source_sha256=media.sha256, profile_digest=prepared["profile_digest"],
        defaults=prepared,
    )
    if preparation.timeline_digest != prepared["timeline_digest"]:
        raise ObjectIntegrityError("A different canonical timeline has already been published")
    report_analysis_progress(
        locked.pk, worker, stage="review-ready", progress_percent=100, attempt=job.attempts,
    )
    locked.state = AnalysisJob.State.NEEDS_REVIEW
    locked.review_reason = "media-ready"
    locked.leased_by = None
    locked.lease_expires_at = None
    locked.error_code = ""
    locked.save(update_fields=[
        "state", "review_reason", "leased_by", "lease_expires_at", "error_code", "updated_at",
    ])
    locked.organization.audit_events.create(
        action="analysis.media-prepared", object_type="analysis-job", object_id=str(locked.pk),
        metadata={
            "worker_id": str(worker.pk), "attempt": job.attempts,
            "preparation_id": str(preparation.pk), "source_sha256": media.sha256,
            "timeline_digest": preparation.timeline_digest, "proxy_sha256": preparation.proxy_sha256,
        },
    )


def run_next_media_job(worker, *, tools=None, runner=None, store=None):
    """Claim only the media-review profile. A prepared video carries no inferred scores."""
    job = lease_next_analysis(worker, model_profiles=(MEDIA_PROFILE,), scope=MEDIA_SCOPE)
    if job is None:
        return None
    WorkerNode.objects.filter(pk=worker.pk).update(active_jobs=1, last_heartbeat_at=timezone.now())
    try:
        try:
            prepared = _prepare(
                job, worker, tools=tools or WorkerTools(), runner=runner,
                store=store or object_store(),
            )
            _finish(job, worker, prepared)
        except (MediaWorkerError, OSError, ValueError) as error:
            if isinstance(error, InvalidStateTransition):
                raise
            if isinstance(error, (SourceMismatch, ObjectIntegrityError)):
                code, retryable = "MEDIA_INTEGRITY_MISMATCH", False
            elif isinstance(error, TimeoutError):
                code, retryable = "MEDIA_TOOL_TIMEOUT", True
            elif isinstance(error, OSError):
                code, retryable = "MEDIA_IO_ERROR", True
            else:
                code, retryable = "MEDIA_PROCESSING_FAILED", True
            logger.warning("Media job %s failed (%s, %s)", job.pk, code, type(error).__name__)
            fail_analysis(job.pk, worker, error_code=code, retryable=retryable, attempt=job.attempts)
    except InvalidStateTransition:
        logger.info("Media job %s was cancelled or reassigned", job.pk)
    finally:
        WorkerNode.objects.filter(pk=worker.pk).update(active_jobs=0, last_heartbeat_at=timezone.now())
    job.refresh_from_db()
    return job
