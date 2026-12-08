"""Private object storage with short-lived signed URLs."""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, urlencode

from app.config import settings
from app.core.security import sign_url_params


class Storage(ABC):
    @abstractmethod
    def put(self, key: str, data: bytes, mime: str) -> None: ...

    @abstractmethod
    def get(self, key: str) -> bytes | None: ...

    @abstractmethod
    def delete(self, key: str) -> None: ...

    @abstractmethod
    def signed_get_url(self, key: str, ttl: int | None = None) -> str: ...

    @abstractmethod
    def signed_put_url(self, key: str, mime: str, ttl: int | None = None) -> str: ...


class LocalStorage(Storage):
    """Filesystem storage for dev/test. URLs are HMAC-signed and served by the API."""

    def __init__(self, root: str):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        p = (self.root / key).resolve()
        if not str(p).startswith(str(self.root.resolve()) + os.sep):
            raise ValueError("invalid object key")
        return p

    def put(self, key, data, mime):
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def get(self, key):
        p = self._path(key)
        return p.read_bytes() if p.exists() else None

    def delete(self, key):
        p = self._path(key)
        if p.exists():
            p.unlink()

    def _signed(self, key: str, method: str, ttl: int | None) -> str:
        exp = int(datetime.now(UTC).timestamp()) + (ttl or settings.signed_url_ttl_seconds)
        qs = urlencode({"exp": exp, "sig": sign_url_params(key, exp, method)})
        return f"{settings.public_base_url}{settings.api_prefix}/media/{quote(key)}?{qs}"

    def signed_get_url(self, key, ttl=None):
        return self._signed(key, "GET", ttl)

    def signed_put_url(self, key, mime, ttl=None):
        return self._signed(key, "PUT", ttl)


class S3Storage(Storage):
    def __init__(self):
        import boto3
        from botocore.config import Config

        self.bucket = settings.s3_bucket

        def make(endpoint: str | None):
            return boto3.client(
                "s3", endpoint_url=endpoint or None, region_name=settings.s3_region,
                aws_access_key_id=settings.s3_access_key_id or None,
                aws_secret_access_key=settings.s3_secret_access_key or None,
                config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
            )

        self.client = make(settings.s3_endpoint_url)
        # presigned URLs handed to browsers/platforms must use the publicly reachable host
        self.public = make(settings.s3_public_endpoint_url or settings.s3_endpoint_url)

    def ensure_bucket(self) -> None:
        from botocore.exceptions import ClientError

        try:
            self.client.head_bucket(Bucket=self.bucket)
        except ClientError:
            self.client.create_bucket(Bucket=self.bucket)

    def put(self, key, data, mime):
        self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=mime)

    def get(self, key):
        try:
            return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except self.client.exceptions.NoSuchKey:
            return None

    def delete(self, key):
        self.client.delete_object(Bucket=self.bucket, Key=key)

    def signed_get_url(self, key, ttl=None):
        return self.public.generate_presigned_url(
            "get_object", Params={"Bucket": self.bucket, "Key": key},
            ExpiresIn=ttl or settings.signed_url_ttl_seconds)

    def signed_put_url(self, key, mime, ttl=None):
        return self.public.generate_presigned_url(
            "put_object", Params={"Bucket": self.bucket, "Key": key, "ContentType": mime},
            ExpiresIn=ttl or 900)


@lru_cache
def get_storage() -> Storage:
    if settings.storage_backend == "s3":
        return S3Storage()
    return LocalStorage(settings.local_storage_path)
