"""Private Cloudflare R2 (S3v4-compatible) storage service with presigned URL generation.

Never exposes R2 credentials to the frontend, never creates public bucket URLs, and
fails honestly with HTTP 503 ``R2_UNCONFIGURED`` when real credentials are unset.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from app.core.config import Settings
from app.core.exceptions import ServiceUnavailableError
from app.services.base import BaseService
from app.services.file_validation import ReadableStream, safe_download_filename

logger = logging.getLogger("nexora.storage.r2")


@dataclass(frozen=True)
class R2ObjectMetadata:
    content_length: int
    content_type: str | None


@lru_cache(maxsize=4)
def _cached_s3_client(
    secret_fingerprint: str,
    endpoint_url: str,
    access_key_id: str,
    secret_access_key: str,
    connect_timeout: int,
    read_timeout: int,
) -> Any:
    del secret_fingerprint
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
        region_name="auto",
        config=Config(
            signature_version="s3v4",
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
            retries={"max_attempts": 1, "mode": "standard"},
        ),
    )


def _is_not_found_error(exc: Exception) -> bool:
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    error = response.get("Error") or {}
    code = str(error.get("Code") or "")
    status = str((response.get("ResponseMetadata") or {}).get("HTTPStatusCode") or "")
    return code in {"NoSuchKey", "NotFound", "404"} or status == "404"


class R2StorageService(BaseService):
    """Server-side wrapper around a private Cloudflare R2 bucket via boto3 S3v4."""

    def __init__(self, settings: Settings | None = None, client: Any | None = None) -> None:
        super().__init__(settings)
        self._client_override = client

    def _require_bucket(self) -> str:
        if not self.settings.is_r2_configured or not self.settings.r2_bucket_name:
            raise ServiceUnavailableError(
                "Cloudflare R2 storage is not configured. Set R2_* credentials in backend/.env.",
                code="R2_UNCONFIGURED",
            )
        return self.settings.r2_bucket_name.strip()

    def ensure_configured(self) -> None:
        """Fail fast with HTTP 503 if Cloudflare R2 credentials are missing."""
        if self._client_override is not None:
            self._require_bucket()
            return
        self._get_client()
        self._require_bucket()

    def _get_client(self) -> Any:
        if self._client_override is not None:
            return self._client_override
        if (
            not self.settings.is_r2_configured
            or not self.settings.r2_account_id
            or self.settings.r2_access_key_id is None
            or self.settings.r2_secret_access_key is None
        ):
            raise ServiceUnavailableError(
                "Cloudflare R2 storage is not configured. Set R2_* credentials in backend/.env.",
                code="R2_UNCONFIGURED",
            )
        account_id = self.settings.r2_account_id.strip()
        access_key = self.settings.r2_access_key_id.get_secret_value().strip()
        secret_key = self.settings.r2_secret_access_key.get_secret_value().strip()
        endpoint = f"https://{account_id}.r2.cloudflarestorage.com"
        fingerprint = hashlib.sha256(f"{endpoint}:{access_key}:{secret_key}".encode()).hexdigest()[
            :16
        ]
        return _cached_s3_client(
            fingerprint,
            endpoint,
            access_key,
            secret_key,
            self.settings.r2_connect_timeout_seconds,
            self.settings.r2_read_timeout_seconds,
        )

    def generate_presigned_put_url(
        self,
        *,
        object_key: str,
        content_type: str,
        content_length: int,
        expires_in: int | None = None,
    ) -> str:
        bucket = self._require_bucket()
        client = self._get_client()
        ttl = expires_in or self.settings.r2_presigned_upload_ttl_seconds
        return str(
            client.generate_presigned_url(
                ClientMethod="put_object",
                Params={
                    "Bucket": bucket,
                    "Key": object_key,
                    "ContentType": content_type,
                    "ContentLength": content_length,
                },
                ExpiresIn=ttl,
            )
        )

    def generate_presigned_get_url(
        self,
        *,
        object_key: str,
        filename: str,
        content_type: str,
        expires_in: int | None = None,
    ) -> str:
        bucket = self._require_bucket()
        client = self._get_client()
        ttl = expires_in or self.settings.r2_presigned_url_ttl_seconds
        safe_name = safe_download_filename(filename)
        return str(
            client.generate_presigned_url(
                ClientMethod="get_object",
                Params={
                    "Bucket": bucket,
                    "Key": object_key,
                    "ResponseContentDisposition": f'attachment; filename="{safe_name}"',
                    "ResponseContentType": content_type,
                },
                ExpiresIn=ttl,
            )
        )

    def head_object(self, object_key: str) -> R2ObjectMetadata | None:
        bucket = self._require_bucket()
        client = self._get_client()
        try:
            resp = client.head_object(Bucket=bucket, Key=object_key)
        except Exception as exc:
            if _is_not_found_error(exc):
                return None
            logger.warning("R2 head_object failed: %s", type(exc).__name__)
            raise ServiceUnavailableError(
                "Unable to verify uploaded object in Cloudflare R2.",
                code="R2_UNAVAILABLE",
            ) from exc
        return R2ObjectMetadata(
            content_length=int(resp.get("ContentLength") or 0),
            content_type=str(resp["ContentType"]) if resp.get("ContentType") else None,
        )

    def open_object_stream(self, object_key: str) -> ReadableStream:
        bucket = self._require_bucket()
        client = self._get_client()
        try:
            resp = client.get_object(Bucket=bucket, Key=object_key)
        except Exception as exc:
            logger.warning("R2 get_object failed: %s", type(exc).__name__)
            raise ServiceUnavailableError(
                "Unable to read uploaded object from Cloudflare R2.",
                code="R2_UNAVAILABLE",
            ) from exc
        return resp["Body"]

    def delete_object(self, object_key: str) -> bool:
        """Delete an R2 object idempotently (returns False when already missing)."""
        bucket = self._require_bucket()
        client = self._get_client()
        try:
            client.delete_object(Bucket=bucket, Key=object_key)
            return True
        except Exception as exc:
            if _is_not_found_error(exc):
                return False
            logger.warning("R2 delete_object failed: %s", type(exc).__name__)
            raise ServiceUnavailableError(
                "Unable to remove object from Cloudflare R2.",
                code="R2_UNAVAILABLE",
            ) from exc
