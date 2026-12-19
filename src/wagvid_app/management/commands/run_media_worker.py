"""Process review-media jobs from the existing database queue."""

import os
import socket
import time
from shutil import which

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from django.utils import timezone

from ai_wagvid.media_worker import WorkerTools
from wagvid_app.media_processing import MEDIA_PROFILE, run_next_media_job
from wagvid_app.models import AnalysisJob, WorkerNode


class Command(BaseCommand):
    help = "Prepare stored video for review with FFprobe and FFmpeg"

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Claim at most one matching job")
        parser.add_argument("--name", default=f"media-{socket.gethostname()}-{os.getpid()}")
        parser.add_argument("--poll-seconds", type=int, default=5)
        parser.add_argument("--timeout-seconds", type=int, default=900)
        parser.add_argument("--ffprobe", default="ffprobe")
        parser.add_argument("--ffmpeg", default="ffmpeg")

    def handle(self, *args, **options):
        if not 1 <= options["poll_seconds"] <= 60:
            raise CommandError("--poll-seconds must be between 1 and 60")
        if not 1 <= len(options["name"].strip()) <= 120:
            raise CommandError("A worker name of at most 120 characters is required")
        try:
            tools = WorkerTools(options["ffprobe"], options["ffmpeg"], options["timeout_seconds"])
        except ValueError as error:
            raise CommandError(str(error)) from error
        for tool in (tools.ffmpeg, tools.ffprobe):
            if which(tool) is None:
                raise CommandError(f"Media tool unavailable: {tool}")
        worker, _ = WorkerNode.objects.get_or_create(name=options["name"].strip())
        started = WorkerNode.objects.filter(pk=worker.pk, state=WorkerNode.State.OFFLINE).update(
            state=WorkerNode.State.ONLINE, capabilities=[MEDIA_PROFILE], active_jobs=0,
            last_heartbeat_at=timezone.now(),
        )
        if not started:
            raise CommandError("Worker name is already online or draining")
        try:
            while True:
                close_old_connections()
                if not WorkerNode.objects.filter(pk=worker.pk, state=WorkerNode.State.ONLINE).update(
                    last_heartbeat_at=timezone.now()
                ):
                    break
                job = run_next_media_job(worker, tools=tools)
                if job:
                    self.stdout.write(f"{job.pk} {job.state} {job.error_code}".rstrip())
                if options["once"]:
                    if job and job.state in {
                        AnalysisJob.State.FAILED_RETRYABLE, AnalysisJob.State.FAILED_TERMINAL
                    }:
                        raise CommandError(job.error_code)
                    break
                if job is None:
                    time.sleep(options["poll_seconds"])
        except KeyboardInterrupt:
            self.stdout.write("Stopping media worker")
        finally:
            WorkerNode.objects.filter(pk=worker.pk).update(
                state=WorkerNode.State.OFFLINE, active_jobs=0, last_heartbeat_at=timezone.now()
            )
