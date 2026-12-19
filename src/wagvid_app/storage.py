import hashlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from django.conf import settings


class ObjectIntegrityError(ValueError):
    pass


@dataclass(frozen=True)
class StoredObject:
    key: str
    size: int
    sha256: str


class LocalObjectStore:
    """Development object store with production-compatible integrity semantics."""

    def __init__(self, root: Path | None = None):
        self.root = (root or settings.WAGVID_OBJECT_ROOT).resolve()

    def _path(self, key: str) -> Path:
        normalized = PurePosixPath(key)
        if normalized.is_absolute() or ".." in normalized.parts:
            raise ValueError("Unsafe object key")
        path = (self.root / Path(*normalized.parts)).resolve()
        if self.root not in path.parents:
            raise ValueError("Object key escapes storage root")
        return path

    @staticmethod
    def _io_path(path: Path) -> Path:
        """Use Win32 extended paths after the key has passed normal-path safety checks."""
        if os.name == "nt" and not str(path).startswith("\\\\?\\"):
            return Path(f"\\\\?\\{path}")
        return path

    def put_verified(
        self, key: str, source: BinaryIO, *, expected_size: int, expected_sha256: str
    ) -> StoredObject:
        destination = self._io_path(self._path(key))
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            existing = self.inspect(key)
            if existing.size == expected_size and existing.sha256 == expected_sha256:
                return existing
            raise ObjectIntegrityError("Immutable object key already contains different content")
        digest = hashlib.sha256()
        size = 0
        # Competing workers must never share a partial file or replace a published object.
        with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
            temporary = Path(staging) / "upload.partial"
            with temporary.open("xb") as target:
                while chunk := source.read(1024 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
                    target.write(chunk)
            if size != expected_size or digest.hexdigest() != expected_sha256:
                raise ObjectIntegrityError("Uploaded object does not match size/checksum")
            return self._publish_verified(temporary, key, size, expected_sha256)

    def _publish_verified(self, temporary: Path, key: str, size: int, sha256: str) -> StoredObject:
        destination = self._io_path(self._path(key))
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(temporary, destination)
        except FileExistsError:
            existing = self.inspect(key)
            if existing.size != size or existing.sha256 != sha256:
                raise ObjectIntegrityError("Immutable object key already contains different content")
            return existing
        return StoredObject(key=key, size=size, sha256=sha256)

    def local_path(self, key: str) -> Path:
        path = self._io_path(self._path(key))
        if not path.is_file():
            raise FileNotFoundError(key)
        return path

    def exists(self, key: str) -> bool:
        return self._io_path(self._path(key)).is_file()

    def inspect(self, key: str) -> StoredObject:
        path = self._io_path(self._path(key))
        if not path.is_file():
            raise FileNotFoundError(key)
        digest, size = hashlib.sha256(), 0
        with path.open("rb") as source:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
        return StoredObject(key, size, digest.hexdigest())

    def open_read(self, key: str) -> BinaryIO:
        return self.local_path(key).open("rb")

    def verified_open(self, key: str) -> tuple[StoredObject, BinaryIO]:
        return self.inspect(key), self.open_read(key)

    def append_chunk(self, key: str, source: BinaryIO, *, offset: int, max_bytes: int) -> int:
        destination = self._io_path(self._path(key))
        destination.parent.mkdir(parents=True, exist_ok=True)
        if offset < 0 or max_bytes < 1:
            raise ValueError("Invalid chunk bounds")
        payload = source.read(max_bytes + 1)
        if not payload or len(payload) > max_bytes:
            raise ValueError("Invalid chunk size")
        with destination.open("a+b") as target:
            target.seek(0, os.SEEK_END)
            current = target.tell()
            if offset < current:
                # The last write may have reached disk before the database checkpoint.
                target.seek(offset)
                overlap = target.read(len(payload))
                if not payload.startswith(overlap) or offset + len(payload) < current:
                    raise ValueError(f"Expected offset {current}, received {offset}")
                payload = payload[len(overlap):]
            elif offset != current:
                raise ValueError(f"Expected offset {current}, received {offset}")
            target.seek(0, os.SEEK_END)
            target.write(payload)
        return current + len(payload)

    def finalize_partial(
        self,
        partial_key: str,
        final_key: str,
        *,
        expected_size: int,
        expected_sha256: str,
    ) -> StoredObject:
        partial = self._io_path(self._path(partial_key))
        if not partial.is_file():
            # A previous finalize may have published the file before its database commit.
            existing = self.inspect(final_key)
            if existing.size != expected_size or existing.sha256 != expected_sha256:
                raise ObjectIntegrityError("Existing object does not match size/checksum")
            return existing
        digest = hashlib.sha256()
        size = 0
        with partial.open("rb") as source:
            while chunk := source.read(1024 * 1024):
                size += len(chunk)
                digest.update(chunk)
        actual_sha256 = digest.hexdigest()
        if size != expected_size or actual_sha256 != expected_sha256:
            raise ObjectIntegrityError("Partial upload does not match size/checksum")
        stored = self._publish_verified(partial, final_key, size, actual_sha256)
        partial.unlink(missing_ok=True)
        return stored


def object_store():
    """Select one durable backend. A failing remote store never falls back to local disk."""
    if getattr(settings, "WAGVID_R2_BUCKET", None):
        from .r2_storage import R2ObjectStore

        return R2ObjectStore()
    return LocalObjectStore()
