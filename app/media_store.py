from __future__ import annotations

import base64
import binascii
import json
import logging
from datetime import datetime
import re
from typing import Any, Iterable

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .config import settings
from .models import MediaArtifact, MediaArtifactBlob
from .security import generate_id


logger = logging.getLogger("coincoin.media_store")

_HTTP_PREFIXES = ("http://", "https://")
_DATA_IMAGE_RE = re.compile(r"^data:(image/[a-z0-9.+-]+);base64,(.+)$", re.IGNORECASE | re.DOTALL)
_IMAGE_MIME_TYPES = frozenset({"image/jpeg", "image/jpg", "image/png", "image/webp", "image/gif"})
# Images of one request that are recorded, counted separately for URLs and inline data.
_MAX_IMAGES_PER_REQUEST = 16
# Its images are already stored in the job row, see `job_result_image`.
IMAGE_JOB_SOURCE = "image_job"


def _http_url(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("url")
    if not isinstance(value, str):
        return ""
    cleaned = value.strip()
    return cleaned if cleaned.startswith(_HTTP_PREFIXES) else ""


def _image_candidates(payload: dict[str, Any]) -> list[Any]:
    candidates: list[Any] = []

    def add_items(value: Any) -> None:
        if isinstance(value, list):
            candidates.extend(value)

    result = payload.get("result")
    output = payload.get("output")
    add_items(payload.get("data"))
    add_items(payload.get("images"))
    if isinstance(result, dict):
        add_items(result.get("data"))
        add_items(result.get("images"))
        result_output = result.get("output")
        if isinstance(result_output, dict):
            add_items(result_output.get("data"))
    if isinstance(output, dict):
        add_items(output.get("data"))
    return candidates


def _extract_image_urls(payload: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    for item in _image_candidates(payload):
        if not isinstance(item, dict):
            continue
        url = _http_url(item.get("url")) or _http_url(item.get("image_url")) or _http_url(item.get("download_url"))
        if url:
            urls.append(url)
    return urls


def _extract_inline_images(payload: dict[str, Any] | None) -> list[dict[str, str]]:
    if not isinstance(payload, dict):
        return []
    images: list[dict[str, str]] = []
    for item in _image_candidates(payload):
        if not isinstance(item, dict):
            continue
        mime_type = str(item.get("mime_type") or item.get("content_type") or "image/png").strip() or "image/png"
        value = item.get("b64_json") or item.get("base64") or item.get("image_base64")
        source = "b64_json"
        raw_url = item.get("url")
        if not value and isinstance(raw_url, str):
            match = _DATA_IMAGE_RE.match(raw_url.strip())
            if match:
                mime_type = match.group(1).lower()
                value = match.group(2)
                source = "data_url"
        if isinstance(value, str) and value.strip():
            images.append({"b64": value.strip(), "mime_type": mime_type.lower(), "source": source})
    return images


def _decode_image(value: str) -> bytes | None:
    try:
        return base64.b64decode("".join(value.split()), validate=True) or None
    except (binascii.Error, ValueError):
        return None


def job_result_image(result_payload_json: str | None, index: int) -> bytes | None:
    """Return the image an async job's artifact points at.

    `index` is the one `record_media_artifacts` put in the artifact's metadata:
    URL images are numbered first, then inline ones.
    """
    try:
        payload = json.loads(result_payload_json or "")
    except ValueError:
        return None
    images = _extract_inline_images(payload)
    if not images:
        return None
    position = index - len(_extract_image_urls(payload)[:_MAX_IMAGES_PER_REQUEST])
    if not 0 <= position < len(images):
        return None
    return _decode_image(images[position]["b64"])


def _extract_video_url(payload: dict[str, Any]) -> str:
    data = payload.get("data") if isinstance(payload, dict) else None
    result = payload.get("result") if isinstance(payload, dict) else None
    candidates: list[Any] = []
    if isinstance(data, dict):
        candidates.extend([data.get("output"), data])
    if isinstance(result, dict):
        result_data = result.get("data")
        if isinstance(result_data, dict):
            candidates.extend([result_data.get("output"), result_data])
        candidates.extend([result.get("output"), result])
    candidates.extend([payload.get("output"), payload])
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        url = _http_url(candidate.get("url")) or _http_url(candidate.get("video_url"))
        if url:
            return url
    return ""


def extract_media_urls(media_type: str, payload: dict[str, Any] | None) -> list[str]:
    if not isinstance(payload, dict):
        return []
    if media_type == "image":
        return _extract_image_urls(payload)
    if media_type == "video":
        url = _extract_video_url(payload)
        return [url] if url else []
    return []


async def record_media_artifacts(
    db: AsyncSession,
    *,
    user_id: str,
    api_key_id: str | None = None,
    media_type: str,
    endpoint: str,
    model: str,
    provider_model: str = "",
    payload: dict[str, Any] | None = None,
    urls: Iterable[str] | None = None,
    status: str = "completed",
    source_type: str = "",
    source_id: str = "",
    upstream_request_id: str = "",
    route_reason: str = "",
    cost_cents: int = 0,
    completed_at: datetime | None = None,
) -> int:
    media_urls = list(urls or extract_media_urls(media_type, payload))
    media_urls = [url.strip() for url in media_urls if isinstance(url, str) and url.strip().startswith(_HTTP_PREFIXES)]
    inline_images = _extract_inline_images(payload) if media_type == "image" else []
    if not media_urls and not inline_images:
        return 0

    # One request can carry several upstream ids; the columns hold 128 characters.
    source_id = str(source_id or "")[:128]
    upstream_request_id = str(upstream_request_id or "")[:128]
    route_reason = str(route_reason or "")[:128]

    created = 0
    for index, url in enumerate(media_urls[:_MAX_IMAGES_PER_REQUEST]):
        db.add(
            MediaArtifact(
                id=generate_id("ma_"),
                user_id=user_id,
                api_key_id=api_key_id or None,
                media_type=media_type,
                endpoint=endpoint,
                model=model,
                provider_model=provider_model,
                status=status,
                url=url.strip(),
                thumbnail_url="",
                source_type=source_type,
                source_id=source_id,
                upstream_request_id=upstream_request_id,
                route_reason=route_reason,
                cost_cents=int(cost_cents or 0),
                metadata_json=json.dumps({"index": index}, separators=(",", ":")),
                completed_at=completed_at or datetime.utcnow(),
            )
        )
        created += 1
    for index, image in enumerate(inline_images[:_MAX_IMAGES_PER_REQUEST], start=created):
        artifact_id = generate_id("ma_")
        mime_type = image["mime_type"] if image["mime_type"] in _IMAGE_MIME_TYPES else "image/png"
        if _decode_image(image["b64"]) is None:
            logger.warning("skip invalid inline image artifact payload source_id=%s index=%s", source_id, index)
            continue
        if source_type != IMAGE_JOB_SOURCE:
            # MySQL decodes the image: escaping raw bytes in the driver blocks the
            # event loop for about 100 ms per image, base64 text for about 3 ms.
            content = func.from_base64(image["b64"])
            db.add(MediaArtifactBlob(artifact_id=artifact_id, user_id=user_id, content=content))
        db.add(
            MediaArtifact(
                id=artifact_id,
                user_id=user_id,
                api_key_id=api_key_id or None,
                media_type=media_type,
                endpoint=endpoint,
                model=model,
                provider_model=provider_model,
                status=status,
                url=f"/v1/media-artifacts/{artifact_id}/content",
                thumbnail_url="",
                source_type=source_type,
                source_id=source_id,
                upstream_request_id=upstream_request_id,
                route_reason=route_reason,
                cost_cents=int(cost_cents or 0),
                metadata_json=json.dumps(
                    {
                        "index": index,
                        "source": image.get("source") or "b64_json",
                        "content_type": mime_type,
                    },
                    separators=(",", ":"),
                ),
                completed_at=completed_at or datetime.utcnow(),
            )
        )
        created += 1
    return created


async def _delete_old_blobs(db: AsyncSession, user_id: str) -> None:
    """Keep only the user's newest images, so API traffic cannot fill the database disk."""
    keep = settings.media_artifact_keep_per_user
    if keep <= 0:
        return
    old_ids = (
        await db.execute(
            select(MediaArtifactBlob.artifact_id)
            .where(MediaArtifactBlob.user_id == user_id)
            .order_by(MediaArtifactBlob.created_at.desc(), MediaArtifactBlob.artifact_id.desc())
            .offset(keep)
            .limit(100)
        )
    ).scalars().all()
    if old_ids:
        await db.execute(delete(MediaArtifactBlob).where(MediaArtifactBlob.artifact_id.in_(old_ids)))
        await db.commit()


async def record_media_artifacts_best_effort(db: AsyncSession, **kwargs: Any) -> int:
    should_commit = bool(kwargs.pop("commit", False))
    try:
        created = await record_media_artifacts(db, **kwargs)
        if created and should_commit:
            await db.commit()
            if kwargs["media_type"] == "image" and kwargs.get("source_type") != IMAGE_JOB_SOURCE:
                await _delete_old_blobs(db, kwargs["user_id"])
        return created
    except Exception:
        if should_commit:
            try:
                await db.rollback()
            except Exception:
                logger.exception("failed to rollback media artifact write")
        logger.exception("failed to record media artifacts")
        return 0
