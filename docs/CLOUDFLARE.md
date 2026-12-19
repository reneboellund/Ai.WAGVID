# Ai.WAGVID on Cloudflare

Official address [ai-wagvid.gymnastik.app](https://ai-wagvid.gymnastik.app/).
The first alpha runs the Django app and FFprobe/FFmpeg worker in one Cloudflare Container.
PostgreSQL holds application data. A dedicated private R2 bucket holds original media,
resumable chunks, manifests, proxies and frame timelines. Local disk is temporary.

## Connect the GitHub repository

Use [Workers Builds](https://developers.cloudflare.com/workers/ci-cd/builds/) with
[Containers](https://developers.cloudflare.com/containers/get-started/).
This uses the [Workers Paid plan](https://developers.cloudflare.com/containers/platform/pricing/).
Connect the existing Worker if the hostname is already attached to it.

| Setting | Value |
| --- | --- |
| Repository | `reneboellund/Ai.WAGVID` |
| Worker name | `ai-wagvid` |
| Production branch | `main` |
| Root directory | Repository root |
| Build command | Leave blank. Wrangler runs the manifest build. |
| Deploy command | `npx wrangler deploy` |
| Preview branches | Disable for this first deployment |
| Custom domain | `ai-wagvid.gymnastik.app` |

Wrangler declares the custom domain and disables workers.dev and preview URLs.
Keep the [domain](https://developers.cloudflare.com/workers/configuration/routing/custom-domains/)
attached to the same Worker. A conflicting CNAME or a different Worker must be resolved
by the zone owner before deployment. Review any proposed DNS change. Avoid caching dynamic
responses and bypass caching for the signed media endpoint.

## Runtime secrets

Use Worker **Settings → Variables and Secrets**. Add the values as **secrets**.
Keep them out of source control, build variables, Docker layers and the release archive.
See [passing secrets to the container](https://developers.cloudflare.com/containers/examples/env-vars-and-secrets/).
The Worker passes only the required fields into the container.

Before any application secrets are set, only GET and HEAD on `/` serve a public release page.
It uses the bundled application stylesheet, links to the published source and never starts
the container. Login, uploads, health and readiness return HTTP 503. With a partial
configuration the whole site returns HTTP 503. Once all required settings are present,
the Worker delegates requests to Django. Monitor `/ready/` to check application readiness.

| Secret | Value |
| --- | --- |
| `WAGVID_DATABASE_URL` | Dedicated empty PostgreSQL 17 database reachable over TLS. Use `postgresql://USER:PASSWORD@HOST:5432/DB?sslmode=verify-full` with URL-encoded credentials and a publicly trusted certificate. Use a direct connection for initialization. |
| `WAGVID_SECRET_KEY` | Random Django key, at least 50 characters |
| `WAGVID_OBJECT_SIGNING_SECRET` | A different random key of at least 50 characters |
| `WAGVID_R2_ENDPOINT` | Bucket's S3 API endpoint, for example `https://ACCOUNT_ID.r2.cloudflarestorage.com`. Omit the bucket name. |
| `WAGVID_R2_BUCKET` | Dedicated private bucket name |
| `WAGVID_R2_ACCESS_KEY_ID` | [R2 S3 access key](https://developers.cloudflare.com/r2/api/tokens/) scoped to that bucket, Object Read & Write |
| `WAGVID_R2_SECRET_ACCESS_KEY` | Matching R2 secret access key |
| `WAGVID_BOOTSTRAP_PASSWORD` | One-time strong random password of at least 16 characters for the first `admin` login |

Generate each random key independently, for example with `python -c "import secrets; print(secrets.token_urlsafe(64))"`.
Disable public access to the R2 bucket. Add an [expiry rule](https://developers.cloudflare.com/r2/buckets/object-lifecycles/)
for **only** the `ai-wagvid/staging/` prefix to expire chunks after seven days.
Finish resumable uploads within that window. Preserve original media and derived objects.
Cloudflare [conditional creates](https://developers.cloudflare.com/r2/api/s3/conditional-operations/)
and SHA-256 checks protect existing objects against accidental replacement.

## Release acceptance

A successful production deployment on Cloudflare completes this alpha release.
No manual live acceptance test is required. Application readiness is tracked separately
and depends on the database, private storage and runtime secrets.

## Enabling the application after deployment

1. Set the runtime secrets and deploy from the production branch. The first request starts the container.
2. The operator can check [health](https://ai-wagvid.gymnastik.app/health/) and [readiness](https://ai-wagvid.gymnastik.app/ready/).
   Allow for initial startup and migrations. Expect HTTP 200 and a ready status.
3. Sign in at [the login page](https://ai-wagvid.gymnastik.app/accounts/login/) as `admin`.
   Remove `WAGVID_BOOTSTRAP_PASSWORD` after verifying access and redeploy. The stored password is preserved.
4. Keep real athlete data out of the system until access controls and private storage are verified.
   Browser and device uploads on this alpha are capped at 90 MiB per recording.
   Processing runs while the container is active. It sleeps after 15 minutes without requests.
   New traffic wakes it and expired processing leases can be reclaimed.

The first startup creates tables, a workspace and an application administrator only on an empty
database. A populated, unrecognized database or pending migrations stop startup. Back up
PostgreSQL and R2 before upgrading. Follow [upgrade and rollback](UPGRADE_AND_ROLLBACK.md).
An older application image cannot safely reverse a schema migration on its own.

## Release boundary

The tracked `release/manifest.json` is the source template. The build writes the exact Git SHA
to `release/manifest.build.json` and installs that file as `/app/release/manifest.json`.
The release archive includes the generated manifest. The Android source uses protocol v1.
No app store submission, trained checkpoint, official scoring authorization or live provider
validation accompanies this alpha.
