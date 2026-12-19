"""Private R2 objects and resumable chunks for the Cloudflare deployment."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from contextlib import ExitStack, closing
from functools import lru_cache
from io import BytesIO

from django.conf import settings

from .storage import ObjectIntegrityError, StoredObject


@lru_cache(maxsize=1)
def _client():
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3", endpoint_url=settings.WAGVID_R2_ENDPOINT, region_name="auto",
        aws_access_key_id=os.environ["WAGVID_R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["WAGVID_R2_SECRET_ACCESS_KEY"],
        config=Config(
            signature_version="s3v4", connect_timeout=5, read_timeout=45,
            retries={"mode": "standard", "total_max_attempts": 3},
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required", response_checksum_validation="when_required",
        ),
    )


def _safe_key(key):
    if (
        not isinstance(key, str) or any(part in {"", ".", ".."} for part in key.split("/"))
        or chr(92) in key or any(ord(char) < 32 for char in key)
    ):
        raise ValueError("Invalid media object key")
    return "ai-wagvid/" + key


def _copy(source, target, limit):
    digest = hashlib.sha256()
    size = 0
    while block := source.read(1024 * 1024):
        size += len(block)
        if size > limit:
            raise ObjectIntegrityError("Object exceeds the expected length")
        digest.update(block)
        if target is not None:
            target.write(block)
    return size, digest.hexdigest()


class R2ObjectStore:
    """Expose the upload and worker store interface without publishing public URLs."""

    provider = "r2"

    def __init__(self, *, client=None, bucket=None):
        self.client = client if client is not None else _client()
        self.bucket = bucket or settings.WAGVID_R2_BUCKET

    def _call(self, operation, **kwargs):
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            return getattr(self.client, operation)(Bucket=self.bucket, **kwargs)
        except ClientError as error:
            status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if status == 404 and operation in {"head_object", "get_object"}:
                raise FileNotFoundError("Object is unavailable") from None
            if status == 412 and operation == "put_object":
                raise FileExistsError("Object is already published") from None
            raise OSError("R2 request failed") from None
        except BotoCoreError:
            raise OSError("R2 transport failed") from None

    def probe(self):
        self._call("head_bucket")

    def exists(self, key):
        try:
            self._call("head_object", Key=_safe_key(key))
        except FileNotFoundError:
            return False
        return True

    def _download(self, key, target=None, *, limit=512 * 1024 * 1024):
        from botocore.exceptions import BotoCoreError

        response = self._call("get_object", Key=_safe_key(key))
        with closing(response["Body"]) as source:
            size = response["ContentLength"]
            if size > limit:
                raise ObjectIntegrityError("Remote object exceeds size limit")
            try:
                actual, digest = _copy(source, target, size)
            except BotoCoreError:
                raise OSError("R2 stream interrupted") from None
        if actual != size or digest != response.get("Metadata", {}).get("sha256"):
            raise ObjectIntegrityError("Invalid remote object checksum or length")
        return StoredObject(key, size, digest)

    def inspect(self, key):
        return self._download(key)

    def verified_open(self, key):
        with ExitStack() as stack:
            handle = stack.enter_context(tempfile.TemporaryFile(dir=settings.WAGVID_OBJECT_ROOT))
            stored = self._download(key, handle)
            handle.seek(0)
            stack.pop_all()  # The response owns the verified stream until it closes.
            return stored, handle

    def open_read(self, key):
        return self.verified_open(key)[1]

    def materialize(self, key, directory):
        # Use a fixed local basename. Remote paths are never used as filesystem paths.
        path = directory / "source.video"
        with path.open("xb") as target:
            self._download(key, target, limit=settings.WAGVID_MAX_UPLOAD_BYTES)
        return path

    def put_verified(self, key, source, *, expected_sha256, expected_size):
        remote = _safe_key(key)
        if not re.fullmatch("[a-f0-9]{64}", expected_sha256) or not 0 <= expected_size <= 512 * 1024 * 1024:
            raise ObjectIntegrityError("Invalid expected object metadata")
        with tempfile.TemporaryFile(dir=settings.WAGVID_OBJECT_ROOT) as body:
            size, digest = _copy(source, body, expected_size)
            if digest != expected_sha256 or size != expected_size:
                raise ObjectIntegrityError("Upload does not match the declared content")
            body.seek(0)
            try:
                self._call(
                    "put_object", Key=remote, Body=body, ContentLength=size,
                    Metadata={"sha256": digest}, IfNoneMatch="*",
                )
            except FileExistsError:
                # A previous attempt can have finished before the DB checkpoint.
                pass
        stored = self.inspect(key)
        if stored.sha256 != digest or stored.size != size:
            raise ObjectIntegrityError("Refusing to overwrite an immutable remote object")
        return stored

    @staticmethod
    def _part(key, offset):
        if not key.startswith("uploads/") or not key.endswith(".partial") or offset < 0:
            raise ValueError("Invalid pending upload key or offset")
        return f"staging/{key}/{offset:020d}"

    def append_chunk(self, key, source, *, offset, max_bytes):
        # The existing PostgreSQL session row lock serializes offsets across containers.
        if not 0 < max_bytes <= settings.WAGVID_MAX_CHUNK_BYTES:
            raise ValueError("Invalid chunk bounds")
        payload = source.read(max_bytes + 1)
        if not payload or len(payload) > max_bytes:
            raise ValueError("Invalid chunk size")
        self.put_verified(
            self._part(key, offset), BytesIO(payload), expected_size=len(payload),
            expected_sha256=hashlib.sha256(payload).hexdigest(),
        )
        return offset + len(payload)

    def finalize_partial(self, partial_key, final_key, *, expected_size, expected_sha256):
        if not 0 < expected_size <= settings.WAGVID_MAX_UPLOAD_BYTES:
            raise ObjectIntegrityError("Invalid upload length")
        if self.exists(final_key):
            stored = self.inspect(final_key)
            if stored.size != expected_size or stored.sha256 != expected_sha256:
                raise ObjectIntegrityError("The completed upload has different content")
            return stored
        with tempfile.TemporaryFile(dir=settings.WAGVID_OBJECT_ROOT) as joined:
            while joined.tell() < expected_size:
                offset = joined.tell()
                part = self._download(
                    self._part(partial_key, offset), joined,
                    limit=min(expected_size - offset, settings.WAGVID_MAX_CHUNK_BYTES),
                )
                if not part.size:
                    raise ObjectIntegrityError("Empty upload chunk")
            joined.seek(0)
            return self.put_verified(
                final_key, joined, expected_sha256=expected_sha256, expected_size=expected_size,
            )
