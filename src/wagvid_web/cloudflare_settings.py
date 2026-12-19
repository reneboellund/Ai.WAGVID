"""Production settings for the single, domain-bound Cloudflare Container."""

import os
import re
from urllib.parse import parse_qs, unquote, urlsplit

from django.core.exceptions import ImproperlyConfigured

from . import settings as defaults
from .settings import *

HOST = "ai-wagvid.gymnastik.app"
if defaults.DEBUG or defaults.ALLOWED_HOSTS != [HOST]:
    raise ImproperlyConfigured("Cloudflare requires production mode and the official hostname.")
if (
    len(defaults.SECRET_KEY) < 50 or len(defaults.WAGVID_OBJECT_SIGNING_SECRET) < 50
    or defaults.WAGVID_OBJECT_SIGNING_SECRET == defaults.SECRET_KEY
):
    raise ImproperlyConfigured("Configure two distinct random secrets of at least 50 characters.")

url = urlsplit(os.environ.get("WAGVID_DATABASE_URL", ""))
if (
    url.scheme not in {"postgres", "postgresql"} or not url.hostname or not url.username
    or not url.password or not url.path.lstrip("/")
):
    raise ImproperlyConfigured("A dedicated PostgreSQL database URL is required.")
options = parse_qs(url.query)
ssl_mode = options.get("sslmode", ["verify-full"])[0]
if ssl_mode not in {"require", "verify-full"}:
    raise ImproperlyConfigured("PostgreSQL TLS is required.")
db = defaults.DATABASES["default"].copy()
db.update({
    "USER": unquote(url.username),
    "PASSWORD": unquote(url.password),
    "NAME": unquote(url.path.lstrip("/")),
    "OPTIONS": {"sslmode": ssl_mode, "connect_timeout": 10, "prepare_threshold": None},
    "CONN_MAX_AGE": 30,
})
if ssl_mode == "verify-full":
    db["OPTIONS"]["sslrootcert"] = "/etc/ssl/certs/ca-certificates.crt"
if "channel_binding" in options:
    db["OPTIONS"]["channel_binding"] = options["channel_binding"][0]
DATABASES = {"default": db}

WAGVID_R2_ENDPOINT = os.environ.get("WAGVID_R2_ENDPOINT", "").rstrip("/")
WAGVID_R2_BUCKET = os.environ.get("WAGVID_R2_BUCKET", "")
if not re.fullmatch(r"https://[a-f0-9]{32}(?:\.(?:eu|fedramp))?\.r2\.cloudflarestorage\.com", WAGVID_R2_ENDPOINT):
    raise ImproperlyConfigured("A Cloudflare R2 S3 API endpoint is required.")
if (
    not re.fullmatch("[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", WAGVID_R2_BUCKET)
    or not os.environ.get("WAGVID_R2_ACCESS_KEY_ID") or not os.environ.get("WAGVID_R2_SECRET_ACCESS_KEY")
):
    raise ImproperlyConfigured("Configure the private R2 bucket and scoped API credentials.")

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True
CSRF_TRUSTED_ORIGINS = [f"https://{HOST}"]
SECURE_SSL_REDIRECT = True
SECURE_REFERRER_POLICY = "same-origin"
STATIC_URL = "/static/"
MIDDLEWARE = [
    defaults.MIDDLEWARE[0], "whitenoise.middleware.WhiteNoiseMiddleware", *defaults.MIDDLEWARE[1:],
]
