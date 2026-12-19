# Media worker pipeline

Ai.WAGVID media preparation is content-addressed, VFR-safe and fail-closed. Ordinary CI uses fake command runners; it does not run FFprobe/FFmpeg against real video.

## Import and review

Choose **Analyser → Upload video** to associate a recording with an active
gymnast and optionally a matching routine. Import checks the size, SHA-256,
known usage restrictions and any existing camera references for the routine.
The operator is responsible for rights on new material. A verified web import
queues preparation immediately. Existing stored originals can be queued from
the same list. Search by gymnast, license, event or filename to narrow that list.

The review page shows job progress, diagnostic metadata and retry controls.
The browser references the original for annotations. Frame numbers are
zero-based throughout. The timeline API retains the original timestamps and
adds playback seconds relative to the container start for seeking. Playback
precision depends on the browser and codec. Each annotation keeps the actual
source ticks, stream, time base and digest. The separately signed MP4 proxy
is for viewing. A grant for it cannot authorize the original.

Reviewers can resolve pending annotations and finish media review without
creating a score. A new media preparation does not supersede an earlier
confirmed result in a KIGA export.

## Django worker

Apply the additive 0023 migration with the regular Django migration process.
Install FFprobe and FFmpeg with libx264 on the worker host, then run
`python manage.py run_media_worker --name review-1` against the same database
and object root as the web service. Use `--once` to process at most one matching
job. Paths and timeouts are configurable with `--ffprobe`, `--ffmpeg` and
`--timeout-seconds`.

A completed device upload queues one `media-review-v1` job by default.
Set `WAGVID_PREPARE_UPLOADS=0` to opt out. The worker claims only that profile
and the `media-review` scope. It stops claiming during maintenance or drain.
Each attempt checks the source digest and size before launching either tool.
The default work directory is `media-worker/`. Set `WAGVID_MEDIA_WORK_ROOT`
to a private, persistent path with sufficient room for retained processing sets.
Keep this path out of web serving. A retry can reuse a verified manifest from a
previous attempt. A failed partial run stays isolated from the next attempt.

After publication, the organization-scoped object store holds the probe,
manifest, proxy and canonical timeline. The MediaPreparation record links their
receipts and source diagnostics. The job enters review with reason `media-ready`.
This stage produces no model predictions or score. A worker holding an old lease
cannot finish, renew or fail a job after reassignment.

## Processing identity

The worker first hashes the exact staged source file. `processing_id` is derived from source SHA-256, source size and proxy-profile digest, so changing source bytes or normalization policy creates a different processing directory. A verified matching set is reused idempotently; a corrupt verified output is rejected rather than silently regenerated under the same identity.

## Canonical frame timeline

FFprobe is executed as argv without a shell and selects the first video stream. The worker requests `best_effort_timestamp_time`, `pts_time`, packet duration and key-frame state for every frame. A frame artifact is accepted only when it is non-empty and presentation timestamps are monotonic.

The timeline artifact records exact source SHA-256/size, FFprobe version, command digest, raw FFprobe payload digest, frame count and whether varying presentation deltas were observed. `media_timeline_handoff.py` verifies both source identity and optional artifact SHA before producing the FFprobe-compatible payload used by the existing canonical-timeline import path. No constant frame rate, DTS value or missing timestamp is invented.

## Review proxy

FFmpeg writes `review-proxy.partial.mp4`. The command uses `-copyts`, `-start_at_zero` and `-fps_mode passthrough`; it intentionally contains no fixed `-r` or FPS filter. The proxy is SHA-256 hashed, required to be non-empty, and atomically renamed only after FFmpeg reports success. The verified manifest binds proxy hash/size, source hash, profile digest, FFmpeg version and command digest.

The review proxy is derived media. The immutable source remains the evidence/provenance authority.

## Journal and failure semantics

Every processing set has a JSONL append-only hash chain with legal transitions:

`planned -> probing -> timeline-written -> normalizing -> proxy-written -> verified`

Any nonterminal stage may transition to `failed`. The worker refuses to overwrite an incomplete work directory on a later run. Terminally failed directories can be atomically moved to a quarantine root with journal/timeline/partial files preserved, after which the same content-addressed source/profile may be retried in a clean directory. Verified sets cannot enter the failed-set recovery path.

## Publication boundary

Local processing success does not itself publish canonical application state. A later publisher must:

1. re-verify `manifest.json`, timeline SHA and proxy SHA/size;
2. write derived artifacts to provider-neutral object storage under immutable/content-addressed keys;
3. verify remote metadata/hash semantics;
4. persist the canonical timeline only against the exact source MediaAsset SHA;
5. persist proxy provenance separately from the original;
6. make publication idempotent by processing ID and artifact SHA.

Publication/provider failures must leave the local verified set intact and retryable. They must never downgrade or overwrite the original source object.

## Validation boundary

A short synthetic H.264 clip exercised upload, the real FFprobe/FFmpeg worker,
Django publication, signed partial proxy access and annotation review on Windows.
Representative competition media, VFR, long GOPs, damaged inputs, calibration,
device behaviour and remote providers still need separate acceptance evidence.

New worker artifacts retain the FFprobe video stream time base and original integer
frame timestamps for the canonical timeline importer. Video selection uses the
video-stream ordinal while frame matching uses the container stream index.
Older artifacts still expose their recorded seconds through the legacy handoff.
Re-probe the original media when integer timestamps are required for an older artifact.

To register a worker timeline with Django, pass the probe_artifact_sha256 from
the processing manifest and the ID of the stored MediaAsset:

    python manage.py import_media_timeline MEDIA_ID frame-timeline.json --worker-artifact-sha256 DIGEST

The importer checks both the artifact digest and the source media binding before
persisting the timeline. Raw FFprobe JSON imports keep their existing syntax.
