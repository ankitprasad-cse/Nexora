"""Unit tests for private Cloudflare R2 S3v4 storage wrapper."""

from __future__ import annotations

import io
from typing import Any

import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.core.exceptions import ServiceUnavailableError
from app.services.r2_storage import R2StorageService


class _FakeClientError(Exception):
    def __init__(self, code: str, status: int) -> None:
        super().__init__(f"{code} ({status})")
        self.response = {
            "Error": {"Code": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


class _FakeS3Client:
    def __init__(self) -> None:
        self.presign_calls: list[dict[str, Any]] = []
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.deleted_keys: list[str] = []

    def generate_presigned_url(
        self,
        *,
        ClientMethod: str,
        Params: dict[str, Any],
        ExpiresIn: int,
    ) -> str:
        self.presign_calls.append(
            {"ClientMethod": ClientMethod, "Params": Params, "ExpiresIn": ExpiresIn}
        )
        return f"https://example.r2.cloudflarestorage.com/{Params['Key']}?method={ClientMethod}"

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        del Bucket
        if Key not in self.objects:
            raise _FakeClientError("404", 404)
        body, ctype = self.objects[Key]
        return {"ContentLength": len(body), "ContentType": ctype}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        del Bucket
        if Key not in self.objects:
            raise _FakeClientError("NoSuchKey", 404)
        body, _ = self.objects[Key]
        return {"Body": io.BytesIO(body)}

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        del Bucket
        self.deleted_keys.append(Key)
        if Key not in self.objects:
            raise _FakeClientError("NoSuchKey", 404)
        del self.objects[Key]
        return {}


def _configured_settings() -> Settings:
    return Settings(
        r2_account_id="acct123",
        r2_access_key_id=SecretStr("key123"),
        r2_secret_access_key=SecretStr("secret123"),
        r2_bucket_name="nexora-private",
        r2_presigned_upload_ttl_seconds=600,
        r2_presigned_url_ttl_seconds=900,
    )


def test_r2_fails_honestly_with_503_when_unconfigured() -> None:
    svc = R2StorageService(settings=Settings())
    with pytest.raises(ServiceUnavailableError) as exc_info:
        svc.ensure_configured()
    assert exc_info.value.code == "R2_UNCONFIGURED"
    assert exc_info.value.status_code == 503


def test_presigned_put_and_get_bind_expected_security_parameters() -> None:
    fake = _FakeS3Client()
    svc = R2StorageService(settings=_configured_settings(), client=fake)

    put_url = svc.generate_presigned_put_url(
        object_key="workspaces/w/documents/d/abc.pdf",
        content_type="application/pdf",
        content_length=4096,
    )
    assert "put_object" in put_url
    put_call = fake.presign_calls[0]
    assert put_call["Params"]["ContentType"] == "application/pdf"
    assert put_call["Params"]["ContentLength"] == 4096
    assert put_call["ExpiresIn"] == 600

    get_url = svc.generate_presigned_get_url(
        object_key="workspaces/w/documents/d/abc.pdf",
        filename='evil"\r\n.pdf',
        content_type="application/pdf",
    )
    assert "get_object" in get_url
    get_call = fake.presign_calls[1]
    disp = get_call["Params"]["ResponseContentDisposition"]
    assert disp.startswith("attachment; filename=")
    assert "\r" not in disp and "\n" not in disp


def test_head_object_returns_none_for_missing_and_delete_is_idempotent() -> None:
    fake = _FakeS3Client()
    svc = R2StorageService(settings=_configured_settings(), client=fake)

    assert svc.head_object("missing-key") is None
    assert svc.delete_object("missing-key") is False

    fake.objects["doc-key"] = (b"%PDF-1.7\nok", "application/pdf")
    meta = svc.head_object("doc-key")
    assert meta is not None
    assert meta.content_length == len(b"%PDF-1.7\nok")
    assert svc.delete_object("doc-key") is True
    assert svc.delete_object("doc-key") is False
