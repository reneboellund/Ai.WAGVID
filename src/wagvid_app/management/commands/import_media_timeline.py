"""Persist a validated canonical frame timeline from an existing FFprobe JSON payload."""

from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from ai_wagvid.media_timeline_handoff import ffprobe_import_payload, load_worker_timeline
from ai_wagvid.media_worker import MediaWorkerError
from wagvid_app.media_timeline_store import persist_media_timeline, timeline_object_key
from wagvid_app.models import MediaAsset


class Command(BaseCommand):
    help = "Persist canonical PTS/DTS frame metadata for a verified MediaAsset"

    def add_arguments(self, parser):
        parser.add_argument("media_id")
        parser.add_argument("ffprobe_json", type=Path)
        parser.add_argument(
            "--worker-artifact-sha256",
            help="Import a worker frame-timeline.json verified against its processing manifest",
        )
        parser.add_argument("--stream-index", type=int, default=0)

    def handle(self, *args, **options):
        try:
            media = MediaAsset.objects.get(pk=options["media_id"])
        except (MediaAsset.DoesNotExist, ValueError) as error:
            raise CommandError("MediaAsset was not found") from error
        path = options["ffprobe_json"]
        try:
            digest = options.get("worker_artifact_sha256")
            if digest is None:
                payload = json.loads(path.read_text(encoding="utf-8"))
            else:
                artifact = load_worker_timeline(
                    path, expected_source_sha256=media.sha256, expected_artifact_sha256=digest
                )
                payload = ffprobe_import_payload(artifact)
                if not payload.get("streams"):
                    raise CommandError("Worker artifact lacks integer timing metadata. Re-probe the source.")
        except (OSError, json.JSONDecodeError, MediaWorkerError) as error:
            raise CommandError(f"Cannot read FFprobe JSON: {error}") from error
        try:
            timeline = persist_media_timeline(
                media,
                payload,
                stream_index=options["stream_index"],
            )
        except (ValueError, OSError) as error:
            raise CommandError(str(error)) from error
        self.stdout.write(
            self.style.SUCCESS(
                f"Persisted {len(timeline.frames)} canonical frames "
                f"({timeline.digest[:12]}…) at {timeline_object_key(media)}"
            )
        )
