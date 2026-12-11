"""Content-addressed object storage (S3-compatible via SigV4 + local filesystem backend).

Files are stored under org-scoped content-addressed keys:
    orgs/<org_id>/sha256/<aa>/<bb>/<sha256>

- Reads verify the SHA-256 digest before returning bytes.
- Downloads are issued as short-lived signed URLs (SigV4 presigned URLs on S3, or
  HMAC-signed time-limited API tokens on local storage).
- Legacy rows whose bytes are still in Postgres (`storage_key IS NULL`) continue to
  read transparently until migrated via `python -m app.storage_migrate`.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol
from urllib.parse import quote, urlencode, urlparse

import httpx
from fastapi import HTTPException
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import models as M
from ..config import settings

logger = logging.getLogger("veyra.storage")

_DOWNLOAD_SALT = "veyra-storage-download-v1"


class StorageError(RuntimeError):
    """Raised on object storage transport or missing-object failures."""


class StorageIntegrityError(StorageError):
    """Raised when retrieved object bytes do not match their expected SHA-256 digest."""


def compute_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def object_key(org_id: uuid.UUID, digest: str) -> str:
    d = digest.lower()
    if len(d) != 64 or any(c not in "0123456789abcdef" for c in d):
        raise ValueError("Invalid SHA-256 digest")
    return f"orgs/{org_id}/sha256/{d[:2]}/{d[2:4]}/{d}"


def safe_filename(name: str) -> str:
    return "".join(ch for ch in name if ch.isalnum() or ch in "-_ .").strip() or "download"


def _download_signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.secret_key, salt=_DOWNLOAD_SALT)


def make_download_token(
    org_id: uuid.UUID,
    storage_key: str,
    filename: str,
    content_type: str,
    expected_sha256: str,
    *,
    entity_type: str | None = None,
    entity_id: uuid.UUID | None = None,
) -> str:
    payload: dict[str, str] = {
        "org": str(org_id),
        "key": storage_key,
        "fn": safe_filename(filename),
        "ct": content_type or "application/octet-stream",
        "sha": expected_sha256,
    }
    if entity_type and entity_id is not None:
        payload["et"] = entity_type
        payload["eid"] = str(entity_id)
    return _download_signer().dumps(payload)


def load_download_token(token: str, max_age: int | None = None) -> dict[str, str]:
    ttl = max_age if max_age is not None else settings.signed_url_ttl_seconds
    try:
        data = _download_signer().loads(token, max_age=ttl)
    except (BadSignature, SignatureExpired) as exc:
        raise HTTPException(401, "Download link is invalid or expired.") from exc
    if not isinstance(data, dict) or not {"org", "key", "fn", "ct", "sha"}.issubset(data):
        raise HTTPException(401, "Download link is invalid.")
    out = {k: str(data[k]) for k in ("org", "key", "fn", "ct", "sha")}
    if "et" in data and "eid" in data:
        out["et"] = str(data["et"])
        out["eid"] = str(data["eid"])
    return out


class ObjectStore(Protocol):
    def put_bytes(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None: ...
    def get_bytes(self, key: str, expected_sha256: str | None = None) -> bytes: ...
    def delete(self, key: str) -> bool: ...
    def exists(self, key: str) -> bool: ...
    def presign_get(
        self,
        *,
        org_id: uuid.UUID,
        key: str,
        filename: str,
        content_type: str,
        expected_sha256: str,
        ttl_seconds: int,
        entity_type: str | None = None,
        entity_id: uuid.UUID | None = None,
    ) -> str: ...


class LocalObjectStore:
    """Content-addressed local filesystem object store for dev/test and single-node deployments."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        clean = key.lstrip("/")
        p = (self.root / clean).resolve()
        if not p.is_relative_to(self.root):
            raise StorageError("Invalid storage key path")
        return p

    def put_bytes(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        dest = self._path(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            return  # content-addressed; identical key == identical bytes
        fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, dest)
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def get_bytes(self, key: str, expected_sha256: str | None = None) -> bytes:
        path = self._path(key)
        if not path.exists():
            raise StorageError(f"Object not found: {key}")
        data = path.read_bytes()
        if expected_sha256 and compute_sha256(data) != expected_sha256.lower():
            raise StorageIntegrityError(f"SHA-256 mismatch for object {key}")
        return data

    def delete(self, key: str) -> bool:
        path = self._path(key)
        if not path.exists():
            return False
        path.unlink()
        return True

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def presign_get(
        self,
        *,
        org_id: uuid.UUID,
        key: str,
        filename: str,
        content_type: str,
        expected_sha256: str,
        ttl_seconds: int,
        entity_type: str | None = None,
        entity_id: uuid.UUID | None = None,
    ) -> str:
        tok = make_download_token(
            org_id,
            key,
            filename,
            content_type,
            expected_sha256,
            entity_type=entity_type,
            entity_id=entity_id,
        )
        return f"/api/v1/storage/download?token={quote(tok, safe='')}"


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sigv4_signing_key(secret_key: str, date_stamp: str, region: str, service: str = "s3") -> bytes:
    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


class S3ObjectStore:
    """Minimal S3-compatible object store using AWS Signature Version 4 (works with S3, R2, MinIO)."""

    def __init__(
        self,
        *,
        bucket: str,
        region: str,
        access_key_id: str,
        secret_access_key: str,
        endpoint_url: str = "",
        force_path_style: bool = False,
    ):
        if not bucket or not access_key_id or not secret_access_key:
            raise StorageError(
                "S3 storage requires VEYRA_S3_BUCKET, VEYRA_S3_ACCESS_KEY_ID, VEYRA_S3_SECRET_ACCESS_KEY"
            )
        self.bucket = bucket
        self.region = region or "us-east-1"
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.endpoint_url = endpoint_url.rstrip("/")
        if self.endpoint_url:
            parsed = urlparse(self.endpoint_url)
            scheme = (parsed.scheme or "https").lower()
            if settings.env == "production" and scheme != "https":
                raise StorageError("S3 endpoint_url must use https:// in production.")
            if scheme not in ("http", "https") or not parsed.netloc:
                raise StorageError("Invalid S3 endpoint_url.")
        self.force_path_style = force_path_style or bool(endpoint_url)

    def _target(self, key: str) -> tuple[str, str, str]:
        """Return (scheme, host, canonical_uri) for key."""
        encoded_key = quote(key.lstrip("/"), safe="/-_.~")
        if self.endpoint_url:
            parsed = urlparse(self.endpoint_url)
            scheme = parsed.scheme or "https"
            host = parsed.netloc
            if self.force_path_style:
                return scheme, host, f"/{self.bucket}/{encoded_key}"
            return scheme, f"{self.bucket}.{host}", f"/{encoded_key}"
        if self.force_path_style:
            return "https", f"s3.{self.region}.amazonaws.com", f"/{self.bucket}/{encoded_key}"
        return "https", f"{self.bucket}.s3.{self.region}.amazonaws.com", f"/{encoded_key}"

    def _signed_headers(
        self,
        method: str,
        key: str,
        payload_hash: str,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[str, dict[str, str]]:
        now = datetime.now(UTC)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        scheme, host, uri = self._target(key)
        headers: dict[str, str] = {
            "host": host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        if extra_headers:
            for k, v in extra_headers.items():
                headers[k.lower()] = v.strip()
        sorted_keys = sorted(headers)
        canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted_keys)
        signed_headers = ";".join(sorted_keys)
        canonical_request = "\n".join([method, uri, "", canonical_headers, signed_headers, payload_hash])
        credential_scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )
        signing_key = _sigv4_signing_key(self.secret_access_key, date_stamp, self.region)
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        auth_header = (
            f"AWS4-HMAC-SHA256 Credential={self.access_key_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        out_headers = {k: v for k, v in headers.items() if k != "host"}
        out_headers["Authorization"] = auth_header
        return f"{scheme}://{host}{uri}", out_headers

    def put_bytes(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        digest = compute_sha256(data)
        url, headers = self._signed_headers("PUT", key, digest, {"content-type": content_type})
        resp = httpx.put(url, content=data, headers=headers, timeout=30.0)
        if resp.status_code not in (200, 201, 204):
            raise StorageError(f"S3 PUT failed ({resp.status_code})")

    def get_bytes(self, key: str, expected_sha256: str | None = None) -> bytes:
        empty_hash = compute_sha256(b"")
        url, headers = self._signed_headers("GET", key, empty_hash)
        resp = httpx.get(url, headers=headers, timeout=30.0)
        if resp.status_code == 404:
            raise StorageError(f"Object not found: {key}")
        if resp.status_code != 200:
            raise StorageError(f"S3 GET failed ({resp.status_code})")
        data = resp.content
        if expected_sha256 and compute_sha256(data) != expected_sha256.lower():
            raise StorageIntegrityError(f"SHA-256 mismatch for object {key}")
        return data

    def delete(self, key: str) -> bool:
        empty_hash = compute_sha256(b"")
        url, headers = self._signed_headers("DELETE", key, empty_hash)
        resp = httpx.delete(url, headers=headers, timeout=15.0)
        if resp.status_code == 404:
            return False
        if resp.status_code not in (200, 204):
            raise StorageError(f"S3 DELETE failed ({resp.status_code})")
        return True

    def exists(self, key: str) -> bool:
        empty_hash = compute_sha256(b"")
        url, headers = self._signed_headers("HEAD", key, empty_hash)
        resp = httpx.head(url, headers=headers, timeout=15.0)
        return resp.status_code == 200

    def presign_get(
        self,
        *,
        org_id: uuid.UUID,
        key: str,
        filename: str,
        content_type: str,
        expected_sha256: str,
        ttl_seconds: int,
        entity_type: str | None = None,
        entity_id: uuid.UUID | None = None,
    ) -> str:
        _ = (org_id, expected_sha256, entity_type, entity_id)
        now = datetime.now(UTC)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        scheme, host, uri = self._target(key)
        credential_scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        params = {
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": f"{self.access_key_id}/{credential_scope}",
            "X-Amz-Date": amz_date,
            "X-Amz-Expires": str(max(1, min(ttl_seconds, 604800))),
            "X-Amz-SignedHeaders": "host",
            "response-content-disposition": f'attachment; filename="{safe_filename(filename)}"',
            "response-content-type": content_type or "application/octet-stream",
        }
        canonical_qs = urlencode(sorted(params.items()), quote_via=quote)
        canonical_headers = f"host:{host}\n"
        canonical_request = "\n".join(["GET", uri, canonical_qs, canonical_headers, "host", "UNSIGNED-PAYLOAD"])
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )
        signing_key = _sigv4_signing_key(self.secret_access_key, date_stamp, self.region)
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{scheme}://{host}{uri}?{canonical_qs}&X-Amz-Signature={signature}"


_store_override: ObjectStore | None = None


def set_store(store: ObjectStore | None) -> None:
    """Override the active ObjectStore (used in tests)."""
    global _store_override
    _store_override = store


def get_store() -> ObjectStore:
    if _store_override is not None:
        return _store_override
    if settings.storage_backend == "s3" or settings.s3_bucket:
        return S3ObjectStore(
            bucket=settings.s3_bucket,
            region=settings.s3_region,
            access_key_id=settings.s3_access_key_id,
            secret_access_key=settings.s3_secret_access_key,
            endpoint_url=settings.s3_endpoint_url,
            force_path_style=settings.s3_force_path_style,
        )
    root = (
        Path(settings.storage_local_dir)
        if settings.storage_local_dir
        else Path(__file__).resolve().parents[2] / ".veyra_storage"
    )
    return LocalObjectStore(root)


def lock_storage_key(db: Session, key: str) -> None:
    """Acquire a Postgres transaction-scoped advisory lock on a content-addressed storage key.

    Serializes concurrent uploads and retention purges that target the same SHA-256 blob.
    """
    lock_id = int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:8], "big", signed=True)
    db.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})


def store_blob(
    org_id: uuid.UUID,
    data: bytes,
    content_type: str = "application/octet-stream",
    *,
    db: Session | None = None,
) -> tuple[str, str]:
    """Compute SHA-256, upload bytes to object storage, and return (sha256, storage_key)."""
    digest = compute_sha256(data)
    key = object_key(org_id, digest)
    if db is not None:
        lock_storage_key(db, key)
    get_store().put_bytes(key, data, content_type=content_type)
    return digest, key


def read_source_file(sf: M.SourceFile) -> bytes:
    """Read verified bytes for a SourceFile (from ObjectStore or legacy DB content)."""
    if sf.purged_at is not None:
        raise HTTPException(410, "This source file was purged under the organization's retention policy.")
    if sf.storage_key:
        return get_store().get_bytes(sf.storage_key, expected_sha256=sf.sha256)
    if sf.content is not None:
        if compute_sha256(sf.content) != sf.sha256.lower():
            raise StorageIntegrityError(f"SHA-256 mismatch for source file {sf.id}")
        return sf.content
    raise StorageError(f"SourceFile {sf.id} has neither storage_key nor content")


def read_artifact(art: M.WorkflowArtifact) -> bytes:
    """Read verified bytes for a WorkflowArtifact (from ObjectStore or legacy DB content)."""
    if art.purged_at is not None:
        raise HTTPException(410, "This artifact was purged under the organization's retention policy.")
    if art.storage_key:
        return get_store().get_bytes(art.storage_key, expected_sha256=art.sha256)
    if art.content is not None:
        if compute_sha256(art.content) != art.sha256.lower():
            raise StorageIntegrityError(f"SHA-256 mismatch for artifact {art.id}")
        return art.content
    raise StorageError(f"WorkflowArtifact {art.id} has neither storage_key nor content")


def signed_download_url(
    *,
    org_id: uuid.UUID,
    storage_key: str,
    filename: str,
    content_type: str,
    expected_sha256: str,
    ttl_seconds: int | None = None,
    entity_type: str | None = None,
    entity_id: uuid.UUID | None = None,
) -> tuple[str, datetime]:
    ttl = ttl_seconds if ttl_seconds is not None else settings.signed_url_ttl_seconds
    url = get_store().presign_get(
        org_id=org_id,
        key=storage_key,
        filename=filename,
        content_type=content_type,
        expected_sha256=expected_sha256,
        ttl_seconds=ttl,
        entity_type=entity_type,
        entity_id=entity_id,
    )
    return url, datetime.now(UTC) + timedelta(seconds=ttl)
