FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app/src
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates tini \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system wagvid && useradd --system --gid wagvid --home-dir /work wagvid \
    && install -d -o wagvid -g wagvid /work /work/objects /work/jobs
COPY deploy/cloudflare/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check -r /app/requirements.txt
COPY manage.py /app/
COPY src/ /app/src/
COPY templates/ /app/templates/
COPY schemas/ /app/schemas/
COPY config/ /app/config/
COPY rules/ /app/rules/
COPY assets/ /app/assets/
COPY release/manifest.build.json /app/release/manifest.json
COPY deploy/cloudflare/entrypoint.py /app/entrypoint.py
RUN python manage.py collectstatic --noinput --verbosity 0
ENV DJANGO_SETTINGS_MODULE=wagvid_web.cloudflare_settings WAGVID_DEBUG=0 \
    WAGVID_OBJECT_ROOT=/work/objects WAGVID_MEDIA_WORK_ROOT=/work/jobs \
    WAGVID_MAX_UPLOAD_BYTES=94371840 WAGVID_MIN_FREE_BYTES=536870912
USER wagvid
EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini","--","python","/app/entrypoint.py"]
