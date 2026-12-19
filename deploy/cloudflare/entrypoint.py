"""Initialize an empty installation and supervise the web and media processes."""

import os
import signal
import subprocess
import sys
import time
from uuid import uuid4

import django
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.management import call_command
from django.db import connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor


def prepare():
    django.setup()
    from wagvid_app.models import Organization
    from wagvid_app.storage import object_store

    call_command("check", verbosity=0)
    object_store().probe()
    password = os.environ.pop("WAGVID_BOOTSTRAP_PASSWORD", "")
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [735982054])
        tables = set(connection.introspection.table_names())
        if not tables:
            if len(password) < 16:
                raise RuntimeError("Initial setup requires WAGVID_BOOTSTRAP_PASSWORD (16+ characters).")
            validate_password(password, user=get_user_model()(username="admin"))
            call_command("migrate", interactive=False, verbosity=0)
            call_command("bootstrap_wagvid", username="admin", organization="Ai.WAGVID", slug="ai-wagvid")
            admin = get_user_model().objects.get(username="admin")
            admin.set_password(password)
            admin.save(update_fields=["password"])
        else:
            if "wagvid_app_organization" not in tables or "django_migrations" not in tables:
                raise RuntimeError("Use a dedicated empty database for a first deployment.")
            executor = MigrationExecutor(connection)
            if executor.migration_plan(executor.loader.graph.leaf_nodes()):
                raise RuntimeError("Pending migrations require a verified backup and a planned upgrade.")
            if not Organization.objects.exists():
                raise RuntimeError("Existing database needs an administrator. Automatic bootstrap refused.")
    connections.close_all()


def serve():
    workers = []
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        workers.append(subprocess.Popen([
            sys.executable, "manage.py", "run_media_worker",
            "--name", f"cf-media-{uuid4().hex[:16]}", "--poll-seconds", "5",
        ]))
        workers.append(subprocess.Popen([
            sys.executable, "-m", "gunicorn", "wagvid_web.wsgi:application",
            "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "4", "--timeout", "120",
        ]))
        while not stopping:
            if any(process.poll() is not None for process in workers):
                raise RuntimeError("A required process exited. Restart the container.")
            time.sleep(1)
    finally:
        for process in workers:
            if process.poll() is None:
                process.terminate()
        for process in workers:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    try:
        prepare()
    except Exception as error:  # noqa: BLE001 - prevent provider exceptions leaking credentials
        # Never put connection strings, user input or provider response bodies in build logs.
        print("Startup failed:", type(error).__name__, file=sys.stderr)
        if isinstance(error, RuntimeError):
            print(str(error), file=sys.stderr)
        sys.exit(1)
    serve()
