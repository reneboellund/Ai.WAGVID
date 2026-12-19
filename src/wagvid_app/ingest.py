"""Common original registration for resumable device uploads and browser imports."""

from __future__ import annotations

import mimetypes
from pathlib import PurePosixPath

from django.db import transaction
from django.utils import timezone

from ai_wagvid.media_timeline import sha256_stream

from .media_processing import queue_media_review
from .models import ExternalMediaReference, MediaAsset, UploadSession
from .operations import UploadRequest, open_upload
from .storage import LocalObjectStore, ObjectIntegrityError

VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".mts", ".m2ts"}


def register_upload(session, stored, *, actor=None, routine=None):
    """Call with the upload row locked in the caller's transaction."""
    if stored.sha256 != session.expected_sha256 or stored.size != session.expected_bytes:
        raise ObjectIntegrityError("Verified source differs from the upload request")
    content_type = mimetypes.guess_type(session.local_filename)[0] or ""
    media = MediaAsset.objects.create(
        organization=session.organization, gymnast=session.gymnast, device=session.device,
        routine=routine, kind=session.kind, state=MediaAsset.State.STORED,
        object_key=stored.key, sha256=stored.sha256, original_filename=session.local_filename,
        content_type=content_type if content_type.startswith("video/") else "application/octet-stream",
        size_bytes=stored.size, recorded_at=session.recorded_at, original_retained=True,
    )
    session.state = UploadSession.State.COMPLETED
    session.received_bytes = stored.size
    session.object_key = stored.key
    session.last_error = ""
    session.save(update_fields=["state", "received_bytes", "object_key", "last_error", "updated_at"])
    session.organization.audit_events.create(
        actor=actor, action="upload.completed", object_type="media-asset", object_id=str(media.pk),
        metadata={
            "device_id": str(session.device_id) if session.device_id else None,
            "capture_id": str(session.capture_id), "sha256": stored.sha256,
        },
    )
    return media


def import_review_video(*, organization, actor, video, gymnast, kind, recorded_at, capture_id, routine):
    digest, size = sha256_stream(video)
    video.seek(0)
    if routine and (routine.gymnast_id != gymnast.pk or routine.organization_id != organization.pk):
        raise ValueError("Øvelsen tilhører en anden gymnast eller organisation.")
    references = ExternalMediaReference.objects.filter(organization=organization, sha256=digest)
    if references.filter(analysis_allowed=False).exists() or references.filter(
        retention_until__lt=timezone.localdate()
    ).exists():
        raise ValueError("Videoens registrerede rettigheder tillader ikke analyse.")
    if routine and routine.external_media_references.exists() and not references.filter(routine=routine).exists():
        raise ValueError("Videoens kontrolsum matcher ingen af øvelsens registrerede kameravinkler.")
    filename = PurePosixPath(video.name.replace(chr(92), "/")).name
    request = UploadRequest(
        capture_id=capture_id, idempotency_key=f"web:{capture_id}",
        local_filename=filename, expected_bytes=size, expected_sha256=digest,
        gymnast=gymnast, kind=kind, recorded_at=recorded_at,
    )
    extension = PurePosixPath(filename).suffix.lower()
    key = f"originals/{organization.pk}/web/{capture_id}/source{extension}"
    stored = LocalObjectStore().put_verified(key, video, expected_sha256=digest, expected_size=size)
    with transaction.atomic():
        session, _ = open_upload(organization, request)
        if session.state == UploadSession.State.COMPLETED:
            media = organization.media.get(object_key=session.object_key)
            if media.routine_id != (routine.pk if routine else None):
                raise ValueError("Denne upload er allerede knyttet til en anden øvelse.")
        else:
            media = register_upload(session, stored, actor=actor, routine=routine)
            if routine:
                references.filter(routine=routine, media_asset__isnull=True).update(
                    media_asset=media, state=ExternalMediaReference.State.IMPORTED,
                )
        job, _ = queue_media_review(media)
    return job
