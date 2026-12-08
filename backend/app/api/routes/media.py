from __future__ import annotations

import asyncio
import os
import uuid

from fastapi import APIRouter, Path, Request
from fastapi.responses import Response

from app.core.safe_media import (
    MAX_COVER_BYTES,
    PLACEHOLDER_WEBP_BYTES,
    cover_cache_filename,
    cover_publish_lock,
    transcode_image_bytes_to_webp,
)

router = APIRouter(tags=["Media"])


def _serve_or_fetch_cover_sync(container, work_id: int) -> tuple[bytes, bool]:
    """Return `(webp_bytes, is_cached_hit_or_real)` for `work_id`, falling back to HTTP 200 placeholder WebP on any error.
    Coordinates final identity verification + atomic `os.replace` under `cover_publish_lock` ([P2-2]).
    """
    with container.db.read_connection() as conn:
        wrow = conn.execute(
            "SELECT id, created_at, cover_url FROM works WHERE id = ?",
            (work_id,),
        ).fetchone()

    if not wrow:
        return PLACEHOLDER_WEBP_BYTES, False

    created_at = str(wrow["created_at"])
    cover_url = str(wrow["cover_url"] or "").strip()
    if not cover_url:
        return PLACEHOLDER_WEBP_BYTES, False

    covers_dir = container.config.covers_dir
    covers_dir.mkdir(parents=True, exist_ok=True)
    cache_name = cover_cache_filename(work_id, created_at, cover_url)
    final_path = covers_dir / cache_name

    if final_path.is_file():
        try:
            return final_path.read_bytes(), True
        except OSError:
            pass

    # Outbound download + HEIC/JPEG/PNG/WebP transcode happen completely outside any lock!
    try:
        raw_bytes, _ct = container.media_fetcher.fetch_bytes(
            cover_url,
            max_bytes=MAX_COVER_BYTES,
            total_deadline_sec=8.0,
        )
        webp_bytes = transcode_image_bytes_to_webp(raw_bytes)
    except Exception:
        return PLACEHOLDER_WEBP_BYTES, False

    tmp_path = covers_dir / f".{cache_name}.{uuid.uuid4().hex}.tmp"
    try:
        tmp_path.write_bytes(webp_bytes)
        # Re-verify work identity inside short `cover_publish_lock` before publishing file
        with cover_publish_lock:
            with container.db.read_connection() as conn:
                verify_row = conn.execute(
                    "SELECT created_at, cover_url FROM works WHERE id = ?",
                    (work_id,),
                ).fetchone()
            if (
                verify_row is not None
                and str(verify_row["created_at"]) == created_at
                and str(verify_row["cover_url"] or "").strip() == cover_url
            ):
                os.replace(tmp_path, final_path)
                return webp_bytes, True
            else:
                tmp_path.unlink(missing_ok=True)
                return PLACEHOLDER_WEBP_BYTES, False
    except Exception:
        tmp_path.unlink(missing_ok=True)
        return PLACEHOLDER_WEBP_BYTES, False


@router.get("/media/covers/{work_id}")
async def get_work_cover(request: Request, work_id: int = Path(..., ge=1)) -> Response:
    container = request.app.state.container
    webp_bytes, is_real = await asyncio.to_thread(_serve_or_fetch_cover_sync, container, work_id)
    headers = {
        "Cache-Control": "public, max-age=86400" if is_real else "no-store",
        "X-Cover-Source": "cache_or_transcoded" if is_real else "placeholder",
    }
    return Response(content=webp_bytes, media_type="image/webp", headers=headers)
