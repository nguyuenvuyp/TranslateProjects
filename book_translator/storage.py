from __future__ import annotations

import shutil
import base64
import os
import re
from pathlib import Path
from collections.abc import Mapping

import boto3
from botocore.client import Config
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .platform_config import PlatformSettings


class ObjectStorage:
    backend: str

    def put_bytes(self, key: str, content: bytes, content_type: str) -> None:
        raise NotImplementedError

    def upload_file(self, key: str, source: Path, content_type: str) -> None:
        raise NotImplementedError

    def download_file(self, key: str, destination: Path) -> Path:
        raise NotImplementedError

    def exists(self, key: str) -> bool:
        raise NotImplementedError

    def delete(self, key: str) -> None:
        raise NotImplementedError

    def local_path(self, key: str) -> Path | None:
        return None

    def presigned_download(self, key: str, expires_seconds: int = 900) -> str | None:
        return None

    def ready(self) -> bool:
        raise NotImplementedError


class LocalObjectStorage(ObjectStorage):
    backend = "local"

    def __init__(self, root: Path):
        self.root = root / ".platform" / "objects"
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if self.root.resolve() not in path.parents:
            raise ValueError("Object key escapes the local storage root.")
        return path

    def put_bytes(self, key: str, content: bytes, content_type: str) -> None:
        destination = self._path(key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(destination.suffix + ".tmp")
        temporary.write_bytes(content)
        temporary.replace(destination)

    def upload_file(self, key: str, source: Path, content_type: str) -> None:
        destination = self._path(key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(destination.suffix + ".tmp")
        shutil.copyfile(source, temporary)
        temporary.replace(destination)

    def download_file(self, key: str, destination: Path) -> Path:
        source = self._path(key)
        if not source.is_file():
            raise FileNotFoundError(key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        return destination

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def local_path(self, key: str) -> Path | None:
        path = self._path(key)
        return path if path.is_file() else None

    def ready(self) -> bool:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            return self.root.is_dir()
        except OSError:
            return False


class S3ObjectStorage(ObjectStorage):
    backend = "s3"

    def __init__(self, settings: PlatformSettings):
        if not all((settings.s3_endpoint_url, settings.s3_access_key, settings.s3_secret_key)):
            raise ValueError("S3 storage requires endpoint, access key, and secret key.")
        self.bucket = settings.s3_bucket
        client_args = dict(
            service_name="s3",
            endpoint_url=settings.s3_endpoint_url,
            aws_access_key_id=settings.s3_access_key,
            aws_secret_access_key=settings.s3_secret_key,
            region_name=settings.s3_region,
            config=Config(signature_version="s3v4"),
        )
        self.client = boto3.client(**client_args)
        public_endpoint = settings.s3_public_endpoint_url or settings.s3_endpoint_url
        self.public_client = boto3.client(**{**client_args, "endpoint_url": public_endpoint})
        self._ensure_bucket()

    def _ensure_bucket(self) -> None:
        try:
            self.client.head_bucket(Bucket=self.bucket)
        except Exception:
            self.client.create_bucket(Bucket=self.bucket)

    def put_bytes(self, key: str, content: bytes, content_type: str) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=content, ContentType=content_type)

    def upload_file(self, key: str, source: Path, content_type: str) -> None:
        self.client.upload_file(
            str(source), self.bucket, key, ExtraArgs={"ContentType": content_type}
        )

    def download_file(self, key: str, destination: Path) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        self.client.download_file(self.bucket, key, str(destination))
        return destination

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=key)
            return True
        except Exception:
            return False

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)

    def presigned_download(self, key: str, expires_seconds: int = 900) -> str | None:
        return self.public_client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": key},
            ExpiresIn=expires_seconds,
        )

    def ready(self) -> bool:
        try:
            self.client.head_bucket(Bucket=self.bucket)
            return True
        except Exception:
            return False


class EncryptedObjectStorage(ObjectStorage):
    """Client-side AES-256-GCM wrapper with backward-compatible key rotation."""

    LEGACY_MAGIC = b"DOCENC1"
    MAGIC = b"DOCENC2"
    KEY_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

    def __init__(
        self,
        inner: ObjectStorage,
        encoded_key: str,
        *,
        active_key_id: str = "primary",
        decryption_keys: Mapping[str, str] | None = None,
    ):
        if not self.KEY_ID_PATTERN.fullmatch(active_key_id):
            raise ValueError(
                "ARTIFACT_ENCRYPTION_KEY_ID must contain 1-64 letters, digits, dots, dashes, "
                "or underscores."
            )
        self.inner = inner
        self.active_key_id = active_key_id
        self.ciphers = {active_key_id: AESGCM(self._decode_key(encoded_key, "active key"))}
        for key_id, previous_key in (decryption_keys or {}).items():
            if not self.KEY_ID_PATTERN.fullmatch(key_id):
                raise ValueError(f"Invalid artifact decryption key ID: {key_id!r}.")
            if key_id == active_key_id:
                raise ValueError("A previous decryption key cannot reuse the active key ID.")
            self.ciphers[key_id] = AESGCM(self._decode_key(previous_key, f"key {key_id!r}"))
        self.backend = f"{inner.backend}+aes256gcm"

    @staticmethod
    def _decode_key(encoded_key: str, label: str) -> bytes:
        try:
            key = base64.urlsafe_b64decode(encoded_key + "=" * (-len(encoded_key) % 4))
        except Exception as error:
            raise ValueError(f"Artifact encryption {label} must be URL-safe base64.") from error
        if len(key) != 32:
            raise ValueError(f"Artifact encryption {label} must decode to exactly 32 bytes.")
        return key

    def _encrypt(self, key: str, content: bytes) -> bytes:
        nonce = os.urandom(12)
        encoded_key_id = self.active_key_id.encode("ascii")
        header = self.MAGIC + bytes((len(encoded_key_id),)) + encoded_key_id + nonce
        associated_data = key.encode("utf-8") + b"\0" + encoded_key_id
        ciphertext = self.ciphers[self.active_key_id].encrypt(
            nonce, content, associated_data
        )
        return header + ciphertext

    def _decrypt(self, key: str, content: bytes) -> bytes:
        associated_data = key.encode("utf-8")
        if content.startswith(self.MAGIC):
            offset = len(self.MAGIC)
            if len(content) < offset + 1:
                raise ValueError("Encrypted object header is truncated.")
            key_id_length = content[offset]
            offset += 1
            if key_id_length < 1 or len(content) < offset + key_id_length + 12:
                raise ValueError("Encrypted object key header is invalid.")
            try:
                key_id = content[offset:offset + key_id_length].decode("ascii")
            except UnicodeDecodeError as error:
                raise ValueError("Encrypted object key ID is invalid.") from error
            offset += key_id_length
            cipher = self.ciphers.get(key_id)
            if cipher is None:
                raise ValueError(f"Artifact requires unavailable decryption key ID {key_id!r}.")
            nonce = content[offset:offset + 12]
            versioned_associated_data = associated_data + b"\0" + key_id.encode("ascii")
            try:
                return cipher.decrypt(
                    nonce, content[offset + 12:], versioned_associated_data
                )
            except InvalidTag as error:
                raise ValueError("Encrypted object authentication failed.") from error

        if content.startswith(self.LEGACY_MAGIC):
            offset = len(self.LEGACY_MAGIC)
            if len(content) < offset + 12:
                raise ValueError("Legacy encrypted object header is invalid.")
            nonce = content[offset:offset + 12]
            for cipher in self.ciphers.values():
                try:
                    return cipher.decrypt(nonce, content[offset + 12:], associated_data)
                except InvalidTag:
                    continue
            raise ValueError("No configured key can decrypt the legacy artifact.")

        raise ValueError("Encrypted object header is invalid.")

    def put_bytes(self, key: str, content: bytes, content_type: str) -> None:
        self.inner.put_bytes(key, self._encrypt(key, content), "application/octet-stream")

    def upload_file(self, key: str, source: Path, content_type: str) -> None:
        self.put_bytes(key, source.read_bytes(), content_type)

    def download_file(self, key: str, destination: Path) -> Path:
        encrypted = destination.with_suffix(destination.suffix + ".encrypted-download")
        try:
            self.inner.download_file(key, encrypted)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(self._decrypt(key, encrypted.read_bytes()))
            return destination
        finally:
            encrypted.unlink(missing_ok=True)

    def exists(self, key: str) -> bool:
        return self.inner.exists(key)

    def delete(self, key: str) -> None:
        self.inner.delete(key)

    def ready(self) -> bool:
        return self.inner.ready()


def build_object_storage(settings: PlatformSettings) -> ObjectStorage:
    if settings.storage_backend == "local":
        storage: ObjectStorage = LocalObjectStorage(settings.root)
    elif settings.storage_backend == "s3":
        storage = S3ObjectStorage(settings)
    else:
        raise ValueError(f"Unknown STORAGE_BACKEND: {settings.storage_backend}")
    if settings.artifact_encryption_key:
        storage = EncryptedObjectStorage(
            storage,
            settings.artifact_encryption_key,
            active_key_id=settings.artifact_encryption_key_id,
            decryption_keys=settings.artifact_decryption_keys,
        )
    return storage
