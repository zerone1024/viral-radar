from __future__ import annotations

import asyncio
import sqlite3
from typing import Any

from fastapi import APIRouter, HTTPException, Path, Query, Request, status

from app.core.clock import normalize_observed_at, shanghai_date_from_iso
from app.core.safe_media import cleanup_work_cover_files
from app.core.scorer import compute_window_baseline, resolve_metric_name, tier_of
from app.core.url_safety import is_valid_platform_work_url
from app.schemas.api import CreatorCreatePayload, CreatorsImportPayload, CreatorUpdatePayload
from app.services.settings_service import load_system_config_in_conn

router = APIRouter(tags=["Creators"])


def _format_creator(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    d["is_demo"] = bool(d["is_demo"])
    d["is_active"] = bool(d["is_active"])
    return d


def _list_creators_sync(
    container,
    *,
    platform: str | None,
    is_active: bool | None,
    include_demo: bool,
    q: str | None,
    page: int,
    page_size: int,
) -> dict[str, Any]:
    with container.db.read_connection() as conn:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_demo:
            clauses.append("c.is_demo = 0")
        if platform in ("douyin", "xhs", "youtube"):
            clauses.append("c.platform = ?")
            params.append(platform)
        if is_active is not None:
            clauses.append("c.is_active = ?")
            params.append(1 if is_active else 0)
        if q and q.strip():
            kw = f"%{q.strip()}%"
            clauses.append("(c.name LIKE ? OR c.platform_id LIKE ? OR c.notes LIKE ?)")
            params.extend([kw, kw, kw])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        total = int(
            conn.execute(f"SELECT COUNT(*) AS cnt FROM creators c {where_sql}", tuple(params)).fetchone()["cnt"]
        )
        offset = (page - 1) * page_size
        rows = conn.execute(
            f"SELECT c.*, "
            f"(SELECT COUNT(*) FROM works w WHERE w.creator_id = c.id) AS works_count, "
            f"(SELECT COUNT(*) FROM works w WHERE w.creator_id = c.id AND w.grade IN ('T3', 'T2', 'T1')) AS booms_count "
            f"FROM creators c {where_sql} "
            f"ORDER BY c.is_demo ASC, c.followers DESC, c.id DESC LIMIT ? OFFSET ?",
            (*params, page_size, offset),
        ).fetchall()

        return {
            "total": total,
            "page": page,
            "page_size": page_size,
            "items": [_format_creator(r) for r in rows],
        }


def _create_creator_sync(container, payload: CreatorCreatePayload) -> dict[str, Any]:
    now_iso = container.clock.now_shanghai_iso()
    is_demo_int = 1 if payload.is_demo else 0
    with container.db.write_transaction() as conn:
        dup = conn.execute(
            "SELECT id FROM creators WHERE is_demo = ? AND platform = ? AND platform_id = ?",
            (is_demo_int, payload.platform, payload.platform_id),
        ).fetchone()
        if dup:
            raise HTTPException(status_code=409, detail="creator_already_exists_in_domain")

        sys_cfg = load_system_config_in_conn(conn)
        c_tier, _ = tier_of(payload.followers, sys_cfg["scoring"]["tiers"])
        # Note: manual creation intentionally leaves last_observed_at = NULL so first scan updates cleanly ([P1-2])
        cur = conn.execute(
            "INSERT INTO creators("
            "is_demo, platform, platform_id, name, avatar_url, profile_url, "
            "followers, tier, is_active, notes, last_scanned_at, last_observed_at, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)",
            (
                is_demo_int,
                payload.platform,
                payload.platform_id,
                payload.name.strip() or payload.platform_id,
                payload.avatar_url.strip(),
                payload.profile_url.strip(),
                int(payload.followers),
                c_tier,
                1 if payload.is_active else 0,
                payload.notes,
                now_iso,
                now_iso,
            ),
        )
        cid = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM creators WHERE id = ?", (cid,)).fetchone()
        return _format_creator(row)


def _import_creators_sync(container, payload: CreatorsImportPayload) -> dict[str, Any]:
    is_demo_int = 1 if payload.is_demo else 0
    has_batch_id = bool(payload.batch_id and payload.batch_id.strip())
    scan_id: int | None = None

    if has_batch_id:
        claim = container.ingestion_service.claim_batch_in_tx(
            is_demo=is_demo_int,
            scope="sync:creators",
            trigger_type="import",
            collector_mode=container.config.collector_mode,
            batch_id=payload.batch_id,
            total_creators=len(payload.items),
            requested_observed_at=payload.observed_at,
        )
        if not claim["claimed"]:
            return {
                "scan_id": claim["scan_id"],
                "batch_id": payload.batch_id,
                "status": claim["status"],
                "in_progress": bool(claim.get("in_progress")),
                "deduplicated_batch": True,
                "created": 0,
                "updated": 0,
                "total": len(payload.items),
            }
        scan_id = int(claim["scan_id"])

    created = 0
    updated = 0
    errors: list[dict[str, Any]] = []
    error_count = 0

    try:
        with container.db.write_transaction() as conn:
            now_iso = container.clock.now_shanghai_iso()
            sys_cfg = load_system_config_in_conn(conn)
            tiers_cfg = sys_cfg["scoring"]["tiers"]
            for item in payload.items:
                explicit_obs_raw = item.observed_at if item.observed_at is not None else payload.observed_at
                explicit_obs = normalize_observed_at(explicit_obs_raw, now_iso) if explicit_obs_raw is not None else None
                existing = conn.execute(
                    "SELECT * FROM creators WHERE is_demo = ? AND platform = ? AND platform_id = ?",
                    (is_demo_int, item.platform, item.platform_id),
                ).fetchone()
                if existing is None:
                    eff_f = int(item.followers) if item.followers is not None else 0
                    c_tier, _ = tier_of(eff_f, tiers_cfg)
                    init_obs = explicit_obs if (explicit_obs is not None and item.followers is not None) else None
                    cur = conn.execute(
                        "INSERT INTO creators("
                        "is_demo, platform, platform_id, name, avatar_url, profile_url, "
                        "followers, tier, is_active, notes, last_scanned_at, last_observed_at, created_at, updated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)",
                        (
                            is_demo_int,
                            item.platform,
                            item.platform_id,
                            item.name.strip() or item.platform_id,
                            item.avatar_url.strip(),
                            item.profile_url.strip(),
                            eff_f,
                            c_tier,
                            1 if item.is_active else 0,
                            item.notes,
                            init_obs,
                            now_iso,
                            now_iso,
                        ),
                    )
                    cid = int(cur.lastrowid)
                    if init_obs is not None:
                        snap_date = shanghai_date_from_iso(init_obs)
                        conn.execute(
                            "INSERT INTO creator_snapshots(creator_id, snapshot_date, followers, tier, observed_at, created_at, updated_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?) "
                            "ON CONFLICT(creator_id, snapshot_date) DO UPDATE SET "
                            "    followers = excluded.followers, tier = excluded.tier, "
                            "    observed_at = excluded.observed_at, updated_at = excluded.updated_at "
                            "WHERE creator_snapshots.observed_at IS NULL OR excluded.observed_at > creator_snapshots.observed_at",
                            (cid, snap_date, eff_f, c_tier, init_obs, now_iso, now_iso),
                        )
                    created += 1
                else:
                    cid = int(existing["id"])
                    prev_obs = existing["last_observed_at"]
                    is_stale_obs = bool(
                        explicit_obs is not None and prev_obs is not None and str(explicit_obs) <= str(prev_obs)
                    )
                    if is_stale_obs:
                        continue
                    eff_f = int(item.followers) if item.followers is not None else int(existing["followers"])
                    c_tier, _ = tier_of(eff_f, tiers_cfg)
                    next_obs = explicit_obs if (explicit_obs is not None and item.followers is not None) else prev_obs
                    conn.execute(
                        "UPDATE creators SET "
                        "    name = COALESCE(NULLIF(?, ''), name), "
                        "    avatar_url = COALESCE(NULLIF(?, ''), avatar_url), "
                        "    profile_url = COALESCE(NULLIF(?, ''), profile_url), "
                        "    followers = ?, "
                        "    tier = ?, "
                        "    is_active = ?, "
                        "    notes = CASE WHEN ? != '' THEN ? ELSE notes END, "
                        "    last_observed_at = ?, "
                        "    updated_at = ? "
                        "WHERE id = ?",
                        (
                            item.name.strip(),
                            item.avatar_url.strip(),
                            item.profile_url.strip(),
                            eff_f,
                            c_tier,
                            1 if item.is_active else 0,
                            item.notes,
                            item.notes,
                            next_obs,
                            now_iso,
                            cid,
                        ),
                    )
                    if explicit_obs is not None and item.followers is not None:
                        snap_date = shanghai_date_from_iso(explicit_obs)
                        conn.execute(
                            "INSERT INTO creator_snapshots(creator_id, snapshot_date, followers, tier, observed_at, created_at, updated_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?) "
                            "ON CONFLICT(creator_id, snapshot_date) DO UPDATE SET "
                            "    followers = excluded.followers, tier = excluded.tier, "
                            "    observed_at = excluded.observed_at, updated_at = excluded.updated_at "
                            "WHERE creator_snapshots.observed_at IS NULL OR excluded.observed_at > creator_snapshots.observed_at",
                            (cid, snap_date, eff_f, c_tier, explicit_obs, now_iso, now_iso),
                        )
                    updated += 1
    except Exception as exc:
        error_count = 1
        errors.append({"error": f"{type(exc).__name__}:{exc}"})
        raise
    finally:
        if scan_id is not None:
            container.ingestion_service.finalize_batch_scan_log(
                scan_id=scan_id,
                total_items=len(payload.items),
                success_count=created + updated,
                error_count=error_count,
                works_upserted=0,
                booms_found=0,
                errors=errors,
                redactor=container.redactor,
            )

    out: dict[str, Any] = {
        "created": created,
        "updated": updated,
        "total": len(payload.items),
    }
    if scan_id is not None:
        out["scan_id"] = scan_id
        out["batch_id"] = payload.batch_id
        out["deduplicated_batch"] = False
    return out


def _get_creator_detail_sync(container, creator_id: int) -> dict[str, Any]:
    with container.db.read_connection() as conn:
        crow = conn.execute("SELECT * FROM creators WHERE id = ?", (creator_id,)).fetchone()
        if not crow:
            raise HTTPException(status_code=404, detail="creator_not_found")
        creator = _format_creator(crow)
        sys_cfg = load_system_config_in_conn(conn)
        yt_metric = sys_cfg["scoring"]["youtube_core_metric"]
        window = int(sys_cfg["scoring"]["baseline_window"])

        metric_name = resolve_metric_name(creator["platform"], youtube_core_metric=yt_metric)
        works_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT w.*, COALESCE(a2.life, a1.life) AS life "
                "FROM works w "
                "LEFT JOIN analyses a1 ON a1.work_id = w.id AND a1.level = 'L1' "
                "LEFT JOIN analyses a2 ON a2.work_id = w.id AND a2.level = 'L2' "
                "WHERE w.creator_id = ? AND w.is_demo = ? "
                "ORDER BY w.create_time DESC, w.platform_work_id DESC",
                (creator_id, 1 if creator["is_demo"] else 0),
            ).fetchall()
        ]
        baseline_info = compute_window_baseline(works_rows, metric_name, window=window)

        for w in works_rows:
            w["is_demo"] = bool(w["is_demo"])
            w["is_protected_asset"] = bool(w["is_protected_asset"])
            w["is_frozen"] = bool(w["is_frozen"])
            w["cold_start"] = bool(w["cold_start"])
            w["work_url_safe"] = is_valid_platform_work_url(str(w["platform"]), str(w.get("work_url") or ""))
            w["cover_proxy_url"] = f"/api/v1/media/covers/{w['id']}"

        snapshots = [
            dict(r)
            for r in conn.execute(
                "SELECT id, snapshot_date, followers, tier, observed_at "
                "FROM creator_snapshots WHERE creator_id = ? ORDER BY snapshot_date DESC LIMIT 60",
                (creator_id,),
            ).fetchall()
        ]

        return {
            "creator": creator,
            "current_baseline": {
                "metric_name": metric_name,
                "baseline": baseline_info.baseline,
                "cold_start": baseline_info.cold_start,
                "sample_count": len(baseline_info.samples),
                "window": window,
            },
            "snapshots": snapshots,
            "works": works_rows,
        }


def _update_creator_sync(container, creator_id: int, payload: CreatorUpdatePayload) -> dict[str, Any]:
    now_iso = container.clock.now_shanghai_iso()
    with container.db.write_transaction() as conn:
        crow = conn.execute("SELECT * FROM creators WHERE id = ?", (creator_id,)).fetchone()
        if not crow:
            raise HTTPException(status_code=404, detail="creator_not_found")
        d = dict(crow)
        sys_cfg = load_system_config_in_conn(conn)

        new_name = payload.name if payload.name is not None else d["name"]
        new_avatar = payload.avatar_url if payload.avatar_url is not None else d["avatar_url"]
        new_profile = payload.profile_url if payload.profile_url is not None else d["profile_url"]
        new_followers = int(payload.followers) if payload.followers is not None else int(d["followers"])
        new_tier, _ = tier_of(new_followers, sys_cfg["scoring"]["tiers"])
        new_active = (1 if payload.is_active else 0) if payload.is_active is not None else int(d["is_active"])
        new_notes = payload.notes if payload.notes is not None else d["notes"]

        conn.execute(
            "UPDATE creators SET name = ?, avatar_url = ?, profile_url = ?, followers = ?, "
            "tier = ?, is_active = ?, notes = ?, updated_at = ? WHERE id = ?",
            (new_name, new_avatar, new_profile, new_followers, new_tier, new_active, new_notes, now_iso, creator_id),
        )
        updated = conn.execute("SELECT * FROM creators WHERE id = ?", (creator_id,)).fetchone()
        return _format_creator(updated)


def _compute_creator_protected_work_ids(conn: sqlite3.Connection, creator_id: int) -> tuple[list[int], list[int]]:
    """Classify a creator's works into (protected_work_ids_to_preserve, ordinary_work_ids_to_delete).
    Works are preserved if they have `is_protected_asset = 1`, manual transcript, completed L2 analysis,
    or are referenced by any SOP pattern (`primary_work_id` or `source_works_json`).
    """
    works = conn.execute("SELECT id, is_protected_asset FROM works WHERE creator_id = ?", (creator_id,)).fetchall()
    if not works:
        return [], []

    sop_rows = conn.execute("SELECT primary_work_id, source_works_json FROM sop_patterns").fetchall()
    sop_ref_wids: set[int] = set()
    for sr in sop_rows:
        if sr["primary_work_id"] is not None:
            sop_ref_wids.add(int(sr["primary_work_id"]))
        try:
            for item in json.loads(sr["source_works_json"] or "[]"):
                if isinstance(item, dict) and item.get("work_id") is not None:
                    sop_ref_wids.add(int(item["work_id"]))
        except Exception:
            pass

    protected_ids: list[int] = []
    ordinary_ids: list[int] = []
    for w in works:
        wid = int(w["id"])
        has_manual_tr = bool(
            conn.execute("SELECT 1 FROM transcripts WHERE work_id = ? AND source = 'manual'", (wid,)).fetchone()
        )
        has_l2 = bool(
            conn.execute("SELECT 1 FROM analyses WHERE work_id = ? AND level = 'L2'", (wid,)).fetchone()
        )
        if int(w["is_protected_asset"]) == 1 or has_manual_tr or has_l2 or (wid in sop_ref_wids):
            protected_ids.append(wid)
        else:
            ordinary_ids.append(wid)
    return protected_ids, ordinary_ids


import json


def _delete_preview_sync(container, creator_id: int) -> dict[str, Any]:
    with container.db.read_connection() as conn:
        crow = conn.execute("SELECT * FROM creators WHERE id = ?", (creator_id,)).fetchone()
        if not crow:
            raise HTTPException(status_code=404, detail="creator_not_found")
        protected_ids, ordinary_ids = _compute_creator_protected_work_ids(conn, creator_id)
        return {
            "creator_id": creator_id,
            "creator_name": crow["name"],
            "platform": crow["platform"],
            "ordinary_works_to_delete": len(ordinary_ids),
            "protected_works_to_preserve": len(protected_ids),
            "sops_deleted": 0,
        }


def _delete_creator_sync(container, creator_id: int) -> dict[str, Any]:
    now_iso = container.clock.now_shanghai_iso()
    ordinary_ids: list[int] = []
    with container.db.write_transaction() as conn:
        crow = conn.execute("SELECT * FROM creators WHERE id = ?", (creator_id,)).fetchone()
        if not crow:
            raise HTTPException(status_code=404, detail="creator_not_found")
        protected_ids, ordinary_ids = _compute_creator_protected_work_ids(conn, creator_id)

        # Preserve research assets: detach creator_id = NULL & mark is_protected_asset = 1
        for pid in protected_ids:
            conn.execute(
                "UPDATE works SET creator_id = NULL, is_protected_asset = 1, updated_at = ? WHERE id = ?",
                (now_iso, pid),
            )

        # Delete ordinary works (cascades snapshots/queue/L1)
        for oid in ordinary_ids:
            conn.execute("DELETE FROM works WHERE id = ?", (oid,))

        conn.execute("DELETE FROM creators WHERE id = ?", (creator_id,))

    cleanup_work_cover_files(container.config.covers_dir, ordinary_ids)
    return {
        "deleted_creator_id": creator_id,
        "deleted_ordinary_works": len(ordinary_ids),
        "preserved_protected_works": len(protected_ids),
    }


@router.get("/creators")
async def list_creators(
    request: Request,
    platform: str | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    include_demo: bool = Query(default=True),
    q: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _list_creators_sync,
        request.app.state.container,
        platform=platform,
        is_active=is_active,
        include_demo=include_demo,
        q=q,
        page=page,
        page_size=page_size,
    )


@router.post("/creators", status_code=status.HTTP_201_CREATED)
async def create_creator(request: Request, payload: CreatorCreatePayload) -> dict[str, Any]:
    return await asyncio.to_thread(_create_creator_sync, request.app.state.container, payload)


@router.post("/creators/import")
async def import_creators(request: Request, payload: CreatorsImportPayload) -> dict[str, Any]:
    return await asyncio.to_thread(_import_creators_sync, request.app.state.container, payload)


@router.get("/creators/{creator_id}")
async def get_creator_detail(request: Request, creator_id: int = Path(..., ge=1)) -> dict[str, Any]:
    return await asyncio.to_thread(_get_creator_detail_sync, request.app.state.container, creator_id)


@router.patch("/creators/{creator_id}")
async def update_creator(
    request: Request,
    payload: CreatorUpdatePayload,
    creator_id: int = Path(..., ge=1),
) -> dict[str, Any]:
    return await asyncio.to_thread(_update_creator_sync, request.app.state.container, creator_id, payload)


@router.get("/creators/{creator_id}/delete-preview")
async def get_creator_delete_preview(request: Request, creator_id: int = Path(..., ge=1)) -> dict[str, Any]:
    return await asyncio.to_thread(_delete_preview_sync, request.app.state.container, creator_id)


@router.delete("/creators/{creator_id}")
async def delete_creator(
    request: Request,
    creator_id: int = Path(..., ge=1),
    confirm: bool = Query(default=False),
) -> dict[str, Any]:
    if not confirm:
        raise HTTPException(status_code=400, detail="confirm_query_param_required")
    return await asyncio.to_thread(_delete_creator_sync, request.app.state.container, creator_id)
