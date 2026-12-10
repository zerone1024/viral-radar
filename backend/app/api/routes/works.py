from __future__ import annotations

import asyncio
from datetime import datetime
import json
from typing import Any

from fastapi import APIRouter, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse

from app.collectors.base import StandardizedAccount, StandardizedPost
from app.core.clock import normalize_observed_at
from app.core.url_safety import is_valid_platform_work_url
from app.schemas.api import ManualTranscriptPayload, TranscriptExtractPayload, WorksImportPayload
from app.services.sop_service import format_sop_row

router = APIRouter(tags=["Works"])


def _list_works_sync(
    container,
    *,
    platform: str | None,
    grade: str | None,
    booms_only: bool,
    life: str | None,
    creator_id: int | None,
    include_demo: bool,
    q: str | None,
    sort_by: str,
    sort_order: str,
    page: int,
    page_size: int,
) -> dict[str, Any]:
    with container.db.read_connection() as conn:
        clauses: list[str] = []
        params: list[Any] = []

        if not include_demo:
            clauses.append("(w.is_demo = 0 OR w.is_protected_asset = 1)")
        if platform in ("douyin", "xhs", "youtube"):
            clauses.append("w.platform = ?")
            params.append(platform)
        if grade:
            grades = [g.strip() for g in grade.split(",") if g.strip() in ("T3", "T2", "T1", "low_quality", "ordinary")]
            if grades:
                placeholders = ",".join("?" for _ in grades)
                clauses.append(f"w.grade IN ({placeholders})")
                params.extend(grades)
        elif booms_only:
            clauses.append("w.grade IN ('T3', 'T2', 'T1')")

        if creator_id is not None:
            clauses.append("w.creator_id = ?")
            params.append(creator_id)

        if life in ("长青", "时效"):
            clauses.append("COALESCE(a2.life, a1.life) = ?")
            params.append(life)

        if q and q.strip():
            kw = f"%{q.strip()}%"
            clauses.append("(w.title LIKE ? OR w.author_name_snapshot LIKE ? OR w.platform_work_id LIKE ?)")
            params.extend([kw, kw, kw])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        join_sql = (
            "LEFT JOIN analyses a1 ON a1.work_id = w.id AND a1.level = 'L1' "
            "LEFT JOIN analyses a2 ON a2.work_id = w.id AND a2.level = 'L2' "
        )

        total = int(
            conn.execute(
                f"SELECT COUNT(*) AS cnt FROM works w {join_sql} {where_sql}",
                tuple(params),
            ).fetchone()["cnt"]
        )

        sort_col_map = {
            "create_time": "w.create_time",
            "r_value": "w.r_value",
            "m_value": "w.m_value",
            "likes": "w.likes",
        }
        order_col = sort_col_map.get(sort_by, "w.create_time")
        direction = "ASC" if sort_order.lower() == "asc" else "DESC"
        offset = (page - 1) * page_size

        rows = conn.execute(
            f"SELECT w.*, "
            f"COALESCE(a2.life, a1.life) AS life, "
            f"(a1.id IS NOT NULL) AS has_l1, "
            f"(a2.id IS NOT NULL) AS has_l2 "
            f"FROM works w {join_sql} {where_sql} "
            f"ORDER BY {order_col} {direction}, w.id DESC LIMIT ? OFFSET ?",
            (*params, page_size, offset),
        ).fetchall()

        items = []
        for r in rows:
            d = dict(r)
            d["is_demo"] = bool(d["is_demo"])
            d["is_protected_asset"] = bool(d["is_protected_asset"])
            d["is_frozen"] = bool(d["is_frozen"])
            d["cold_start"] = bool(d["cold_start"])
            d["has_l1"] = bool(d["has_l1"])
            d["has_l2"] = bool(d["has_l2"])
            d["work_url_safe"] = is_valid_platform_work_url(str(d["platform"]), str(d.get("work_url") or ""))
            d["cover_proxy_url"] = f"/api/v1/media/covers/{d['id']}"
            items.append(d)

        return {
            "total": total,
            "page": page,
            "page_size": page_size,
            "items": items,
        }


def execute_batch_works_import_sync(
    container,
    payload: WorksImportPayload,
    *,
    trigger_type: str = "import",
    scope: str = "import",
) -> dict[str, Any]:
    """Shared batch work import handler for `/works/import`, `/sync/works`, and `/sync/import`
    ([R2-P0-02], [R2-P0-03], [R2-P0-04], [R3-P0-02]).
    """
    is_demo_int = 1 if payload.is_demo else 0

    unique_creator_keys: list[tuple[str, str]] = []
    seen_creator_keys: set[tuple[str, str]] = set()
    for c in payload.creators:
        ck = (c.platform, c.platform_id)
        if ck not in seen_creator_keys:
            seen_creator_keys.add(ck)
            unique_creator_keys.append(ck)
    for it in payload.items:
        ck = (it.platform, it.platform_id)
        if ck not in seen_creator_keys:
            seen_creator_keys.add(ck)
            unique_creator_keys.append(ck)

    claim = container.ingestion_service.claim_batch_in_tx(
        is_demo=is_demo_int,
        scope=scope,
        trigger_type=trigger_type,
        collector_mode=container.config.collector_mode,
        batch_id=payload.batch_id,
        total_creators=len(unique_creator_keys),
        requested_observed_at=payload.observed_at,
    )
    if not claim["claimed"]:
        return {
            "scan_id": claim["scan_id"],
            "batch_id": payload.batch_id,
            "status": claim["status"],
            "in_progress": bool(claim.get("in_progress")),
            "deduplicated_batch": True,
            "creators_processed": 0,
            "error_count": 0,
            "works_upserted": 0,
            "booms_found": 0,
        }

    scan_id = int(claim["scan_id"])
    batch_obs = str(claim["effective_observed_at"])
    already_succeeded_keys: set[str] = set(claim.get("succeeded_keys") or set())
    meta_key: str | None = claim.get("meta_key")
    clean_batch_id = payload.batch_id.strip() if (payload.batch_id and payload.batch_id.strip()) else None

    # [R3-P0-02]: Resolve each work's effective `observed_at` (post.observed_at -> parent creator.observed_at -> batch_obs)
    # BEFORE merging same-creator groups, selecting the newest observation per business key and per creator profile!
    creator_accum: dict[tuple[str, str], dict[str, Any]] = {
        ck: {"account_cands": [], "posts_by_id": {}} for ck in unique_creator_keys
    }
    seq_counter = 0

    def _record_work_candidate(
        acc_bucket: dict[str, Any],
        *,
        post_obj: StandardizedPost,
        eff_post_obs: str,
        transcript_text: str | None,
    ) -> None:
        nonlocal seq_counter
        seq_counter += 1
        eff_dt = datetime.fromisoformat(eff_post_obs)
        clean_tr = transcript_text if transcript_text else None
        posts_by_id: dict[str, dict[str, Any]] = acc_bucket["posts_by_id"]
        prev = posts_by_id.get(post_obj.id)
        if prev is None:
            posts_by_id[post_obj.id] = {
                "first_seq": seq_counter,
                "win_seq": seq_counter,
                "dt": eff_dt,
                "obs_iso": eff_post_obs,
                "post": post_obj,
                "transcript": clean_tr,
            }
            return
        if (eff_dt, seq_counter) > (prev["dt"], prev["win_seq"]):
            prev["win_seq"] = seq_counter
            prev["dt"] = eff_dt
            prev["obs_iso"] = eff_post_obs
            prev["post"] = post_obj
            prev["transcript"] = clean_tr or prev["transcript"]
        else:
            if not prev["transcript"] and clean_tr:
                prev["transcript"] = clean_tr

    for c in payload.creators:
        seq_counter += 1
        ck = (c.platform, c.platform_id)
        bucket = creator_accum[ck]
        parent_obs = normalize_observed_at(c.observed_at, batch_obs)
        parent_dt = datetime.fromisoformat(parent_obs)
        bucket["account_cands"].append(
            (
                parent_dt,
                seq_counter,
                parent_obs,
                StandardizedAccount(
                    name=c.name,
                    followers=c.followers,
                    avatar_url=c.avatar_url,
                    profile_url=c.profile_url,
                ),
            )
        )
        for p in c.posts:
            eff_p_obs = normalize_observed_at(p.observed_at, parent_obs)
            _record_work_candidate(
                bucket,
                post_obj=StandardizedPost(
                    id=p.id,
                    title=p.title,
                    create_time=p.create_time,
                    likes=p.likes,
                    comments=p.comments,
                    collects=p.collects,
                    shares=p.shares,
                    views=p.views,
                    content_type=p.content_type,
                    cover_url=p.cover_url,
                    work_url=p.work_url,
                ),
                eff_post_obs=eff_p_obs,
                transcript_text=p.transcript,
            )

    if payload.items:
        for it in payload.items:
            seq_counter += 1
            ck = (it.platform, it.platform_id)
            bucket = creator_accum[ck]
            eff_it_obs = normalize_observed_at(it.observed_at, batch_obs)
            eff_it_dt = datetime.fromisoformat(eff_it_obs)
            bucket["account_cands"].append(
                (
                    eff_it_dt,
                    seq_counter,
                    eff_it_obs,
                    StandardizedAccount(
                        name=it.author_name,
                        followers=it.followers,
                    ),
                )
            )
            _record_work_candidate(
                bucket,
                post_obj=StandardizedPost(
                    id=it.id,
                    title=it.title,
                    create_time=it.create_time,
                    likes=it.likes,
                    comments=it.comments,
                    collects=it.collects,
                    shares=it.shares,
                    views=it.views,
                    content_type=it.content_type,
                    cover_url=it.cover_url,
                    work_url=it.work_url,
                ),
                eff_post_obs=eff_it_obs,
                transcript_text=it.transcript,
            )

    grouped: list[dict[str, Any]] = []
    for plat, pid in unique_creator_keys:
        bucket = creator_accum[(plat, pid)]
        sorted_cands = sorted(bucket["account_cands"], key=lambda x: (x[0], x[1]), reverse=True)
        win_name = next((acc.name for _, _, _, acc in sorted_cands if acc.name), "")
        win_avatar = next((acc.avatar_url for _, _, _, acc in sorted_cands if acc.avatar_url), "")
        win_profile = next((acc.profile_url for _, _, _, acc in sorted_cands if acc.profile_url), "")
        follower_cand = next(((obs_iso, acc.followers) for _, _, obs_iso, acc in sorted_cands if acc.followers is not None), None)
        if follower_cand is not None:
            creator_obs_iso, win_followers = follower_cand
        else:
            creator_obs_iso = sorted_cands[0][2] if sorted_cands else batch_obs
            win_followers = None

        ordered_posts = sorted(bucket["posts_by_id"].values(), key=lambda e: e["first_seq"])
        grouped.append(
            {
                "platform": plat,
                "platform_id": pid,
                "account": StandardizedAccount(
                    name=win_name,
                    followers=win_followers,
                    avatar_url=win_avatar,
                    profile_url=win_profile,
                ),
                "creator_observed_at": creator_obs_iso,
                "posts": [e["post"] for e in ordered_posts],
                "post_obs": {e["post"].id: e["obs_iso"] for e in ordered_posts},
                "post_trs": {e["post"].id: e["transcript"] for e in ordered_posts if e["transcript"]},
            }
        )

    success_count = 0
    skipped_already_succeeded = 0
    error_count = 0
    works_upserted = 0
    booms_found = 0
    errors: list[dict[str, Any]] = []
    newly_succeeded_keys: list[str] = []
    final_status = "failed"

    try:
        for g in grouped:
            item_key = f"{g['platform']}:{g['platform_id']}"
            if item_key in already_succeeded_keys:
                skipped_already_succeeded += 1
                continue
            try:
                res = container.ingestion_service.ingest_creator_batch(
                    is_demo=is_demo_int,
                    platform=g["platform"],
                    platform_id=g["platform_id"],
                    account=g["account"],
                    posts=g["posts"],
                    batch_observed_at=g["creator_observed_at"],
                    batch_id=clean_batch_id,
                    post_observed_overrides=g["post_obs"],
                    post_transcripts=g["post_trs"],
                )
                success_count += 1
                newly_succeeded_keys.append(item_key)
                works_upserted += int(res["works_upserted"])
                booms_found += int(res["booms_found"])
            except Exception as exc:
                error_count += 1
                errors.append(
                    {
                        "platform": g["platform"],
                        "platform_id": g["platform_id"],
                        "error": f"{type(exc).__name__}:{exc}",
                    }
                )
    finally:
        final_status = container.ingestion_service.finalize_batch_scan_log(
            scan_id=scan_id,
            total_items=len(grouped),
            success_count=success_count + skipped_already_succeeded,
            error_count=error_count,
            works_upserted=works_upserted,
            booms_found=booms_found,
            errors=errors,
            redactor=container.redactor,
            meta_key=meta_key,
            newly_succeeded_keys=newly_succeeded_keys,
        )

    container.wake_workers()
    safe_errors = container.redactor.redact_obj(errors)
    return {
        "scan_id": scan_id,
        "batch_id": payload.batch_id,
        "status": final_status,
        "in_progress": False,
        "deduplicated_batch": False,
        "creators_processed": success_count,
        "creators_skipped_already_succeeded": skipped_already_succeeded,
        "error_count": error_count,
        "errors": safe_errors,
        "works_upserted": works_upserted,
        "booms_found": booms_found,
    }


def _describe_l1_status_text(work: dict[str, Any], l1_analysis: Any, l1_q: dict[str, Any] | None, ledger: dict[str, Any]) -> tuple[str, str]:
    if l1_analysis is not None:
        return "completed", "L1 快评已生成"
    if not work["is_frozen"] or work["grade"] not in ("T3", "T2", "T1"):
        return "below_threshold", "未达爆款门槛"
    if l1_q is None:
        return "none", "未入队（可手动触发）"
    st = str(l1_q["status"])
    br = l1_q.get("blocked_reason")
    if st == "pending":
        if br == "l1_ledger_corrupted" or ledger.get("ledger_corrupted"):
            return "ledger_corrupted", "今日 L1 财务账本校验异常：已自动熔断暂停付费调用并保留现场"
        if br == "l1_restore_hold" or ledger.get("reconciliation_hold"):
            return "restore_hold", "历史备份恢复保护中：今日付费 L1 已冻结，次日 00:00 自动恢复"
        if br == "l1_pricing_unconfigured":
            return "pricing_unconfigured", "L1 单价未配置或新端点费率未确认（已暂停付费调用）"
        if br == "l1_config_invalid":
            return "config_invalid", "L1 费率或最大输出 Token 配置超出安全范围（已暂停付费调用）"
        if br == "l1_quota_exhausted":
            return "quota_exhausted", "今日 L1 预算/条数已达上限，次日 00:00 自动恢复"
        return "pending", "队列排队中"
    if st == "processing":
        return "processing", "L1 正在分析中"
    if st == "failed":
        return "failed", f"L1 分析失败（{l1_q.get('last_error') or '可手动重试'}）"
    return st, st


def _describe_l2_status_text(work: dict[str, Any], l2_analysis: Any, l2_q: dict[str, Any] | None, tr: dict[str, Any] | None) -> tuple[str, str]:
    if l2_analysis is not None:
        return "completed", "L2 深度拆解已完成"
    if l2_q is None:
        if work["grade"] not in ("T3", "T2"):
            return "below_threshold", "未达自动深度拆解门槛（支持手动入队）"
        return "none", "尚未入队"
    st = str(l2_q["status"])
    if st == "pending":
        if tr and tr.get("status") in ("pending", "processing"):
            return "waiting_convergence", "等待前置证据收敛（逐字稿处理中）"
        return "waiting_worker", "等待外部 L2 Worker 认领"
    if st == "processing":
        return "processing", f"L2 Worker 拆解中（租约至 {l2_q.get('lease_expires_at')}）"
    if st == "failed":
        return "failed", f"L2 拆解失败（{l2_q.get('last_error') or '已达重试上限'}）"
    return st, st


def _describe_transcript_status_text(work: dict[str, Any], tr: dict[str, Any] | None) -> tuple[str, str]:
    if tr is None:
        if work["grade"] not in ("T3", "T2", "T1"):
            return "below_threshold", "未达自动提取门槛（可手动粘贴或触发提取）"
        return "none", "暂无逐字稿（可手动粘贴）"
    st = str(tr["status"])
    if st == "completed":
        return "completed", "人工录入逐字稿" if tr.get("source") == "manual" else f"已提取（来源: {tr.get('source')}）"
    if st == "not_applicable":
        return "not_applicable", "纯图文无音轨（不适用 ASR，可手动补充笔记）"
    if st == "skipped_unconfigured":
        return "skipped_unconfigured", "未配置 ASR 凭证（可手动粘贴逐字稿）"
    if st == "pending":
        return "pending", "队列排队中"
    if st == "processing":
        return "processing", "逐字稿提取中"
    if st == "failed":
        return "failed", f"提取失败（{tr.get('error_message') or '可手动粘贴或重试'}）"
    return st, st


def _get_work_detail_sync(container, work_id: int) -> dict[str, Any]:
    l1_ledger = container.l1_service.get_today_ledger_summary()
    with container.db.read_connection() as conn:
        wrow = conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
        if not wrow:
            raise HTTPException(status_code=404, detail="work_not_found")
        work = dict(wrow)
        work["is_demo"] = bool(work["is_demo"])
        work["is_protected_asset"] = bool(work["is_protected_asset"])
        work["is_frozen"] = bool(work["is_frozen"])
        work["cold_start"] = bool(work["cold_start"])
        work["metric_missing_warning"] = bool(work["metric_missing_warning"])
        work["work_url_safe"] = is_valid_platform_work_url(str(work["platform"]), str(work.get("work_url") or ""))
        work["cover_proxy_url"] = f"/api/v1/media/covers/{work_id}"

        frozen_sample = None
        if work.get("frozen_sample_json"):
            try:
                frozen_sample = json.loads(work["frozen_sample_json"])
            except Exception:
                frozen_sample = None

        analyses_rows = conn.execute("SELECT * FROM analyses WHERE work_id = ?", (work_id,)).fetchall()
        l1_analysis = None
        l2_analysis = None
        for ar in analyses_rows:
            ad = dict(ar)
            try:
                ad["result"] = json.loads(ad["result_json"])
            except Exception:
                ad["result"] = {}
            if ad["level"] == "L1":
                l1_analysis = ad
            elif ad["level"] == "L2":
                l2_analysis = ad

        tr_row = conn.execute("SELECT * FROM transcripts WHERE work_id = ?", (work_id,)).fetchone()
        transcript = dict(tr_row) if tr_row else None

        q_rows = conn.execute(
            "SELECT id, task_type, enqueue_source, status, priority_grade, attempts, max_attempts, "
            "blocked_reason, blocked_date, claimed_by, lease_expires_at, last_error, updated_at "
            "FROM analysis_queue WHERE work_id = ? ORDER BY id DESC",
            (work_id,),
        ).fetchall()
        latest_queues: dict[str, dict[str, Any]] = {}
        for qr in q_rows:
            tt = str(qr["task_type"])
            if tt not in latest_queues:
                latest_queues[tt] = dict(qr)

        l1_code, l1_msg = _describe_l1_status_text(work, l1_analysis, latest_queues.get("L1"), l1_ledger)
        l2_code, l2_msg = _describe_l2_status_text(work, l2_analysis, latest_queues.get("L2"), transcript)
        tr_code, tr_msg = _describe_transcript_status_text(work, transcript)

        snapshots = [
            dict(sr)
            for sr in conn.execute(
                "SELECT snapshot_date, likes, comments, collects, shares, views, r_value, m_value, grade, observed_at "
                "FROM work_snapshots WHERE work_id = ? ORDER BY snapshot_date ASC",
                (work_id,),
            ).fetchall()
        ]

        sop_rows = conn.execute(
            "SELECT * FROM sop_patterns WHERE primary_work_id = ? ORDER BY id DESC",
            (work_id,),
        ).fetchall()
        linked_sops = [format_sop_row(conn, sr) for sr in sop_rows]

        eff_life = (
            (l2_analysis and l2_analysis.get("life"))
            or (l1_analysis and l1_analysis.get("life"))
            or None
        )

        metric_unit_labels = {
            "likes": "点赞",
            "likes_plus_collects": "点赞 + 收藏",
            "views": "播放量",
        }
        eff_metric = work.get("frozen_metric_name") or work.get("metric_name")

        return {
            "work": {**work, "life": eff_life},
            "metric_unit_label": metric_unit_labels.get(str(eff_metric), str(eff_metric or "")),
            "frozen_snapshot": {
                "is_frozen": work["is_frozen"],
                "frozen_metric_name": work["frozen_metric_name"],
                "frozen_metric_label": metric_unit_labels.get(str(work["frozen_metric_name"]), str(work["frozen_metric_name"] or "")),
                "frozen_baseline": work["frozen_baseline"],
                "frozen_followers": work["frozen_followers"],
                "frozen_tier": work["frozen_tier"],
                "frozen_m_base": work["frozen_m_base"],
                "scored_at": work["scored_at"],
                "life": eff_life,
                "sample": frozen_sample,
            },
            "l1_analysis": l1_analysis,
            "l1_state": {"code": l1_code, "message": l1_msg, "queue": latest_queues.get("L1")},
            "l2_analysis": l2_analysis,
            "l2_state": {"code": l2_code, "message": l2_msg, "queue": latest_queues.get("L2")},
            "transcript": transcript,
            "transcript_state": {"code": tr_code, "message": tr_msg, "queue": latest_queues.get("transcript")},
            "snapshots": snapshots,
            "linked_sops": linked_sops,
        }


@router.get("/works")
async def list_works(
    request: Request,
    platform: str | None = Query(default=None),
    grade: str | None = Query(default=None),
    booms_only: bool = Query(default=False),
    life: str | None = Query(default=None),
    creator_id: int | None = Query(default=None),
    include_demo: bool = Query(default=True),
    q: str | None = Query(default=None),
    sort_by: str = Query(default="create_time"),
    sort_order: str = Query(default="desc"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _list_works_sync,
        request.app.state.container,
        platform=platform,
        grade=grade,
        booms_only=booms_only,
        life=life,
        creator_id=creator_id,
        include_demo=include_demo,
        q=q,
        sort_by=sort_by,
        sort_order=sort_order,
        page=page,
        page_size=page_size,
    )


@router.post("/works/import")
async def import_works(request: Request, payload: WorksImportPayload) -> dict[str, Any]:
    return await asyncio.to_thread(
        execute_batch_works_import_sync,
        request.app.state.container,
        payload,
        trigger_type="import",
    )


@router.get("/works/{work_id}")
async def get_work_detail(request: Request, work_id: int = Path(..., ge=1)) -> dict[str, Any]:
    return await asyncio.to_thread(_get_work_detail_sync, request.app.state.container, work_id)


@router.post("/works/{work_id}/regrade")
async def regrade_work(request: Request, work_id: int = Path(..., ge=1)) -> dict[str, Any]:
    container = request.app.state.container
    updated = await asyncio.to_thread(container.ingestion_service.regrade_frozen_work, work_id)
    if updated is None:
        raise HTTPException(status_code=404, detail="work_not_found")
    container.wake_workers()
    return await asyncio.to_thread(_get_work_detail_sync, container, work_id)


@router.post("/works/{work_id}/analyze/l1")
async def trigger_work_l1(request: Request, work_id: int = Path(..., ge=1)):
    container = request.app.state.container
    try:
        res = await asyncio.to_thread(container.l1_service.trigger_manual_l1, work_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="work_not_found") from exc

    http_st = int(res.pop("http_status", 200))
    if http_st != 200:
        return JSONResponse(status_code=http_st, content={"detail": res.get("blocked"), **res})
    container.wake_workers()
    return res


@router.post("/works/{work_id}/analyze/l2")
async def trigger_work_l2(request: Request, work_id: int = Path(..., ge=1)) -> dict[str, Any]:
    container = request.app.state.container

    def _enqueue_l2_with_auto_transcript() -> dict[str, Any]:
        res = container.l2_service.enqueue_manual_l2(work_id)
        auto_tr = False
        with container.db.read_connection() as conn:
            wrow = conn.execute(
                "SELECT id, is_demo, platform, content_type FROM works WHERE id = ?",
                (work_id,),
            ).fetchone()
            tr_row = conn.execute(
                "SELECT status, source, content FROM transcripts WHERE work_id = ?",
                (work_id,),
            ).fetchone()
            active_tr_q = conn.execute(
                "SELECT id FROM analysis_queue "
                "WHERE work_id = ? AND task_type = 'transcript' AND status IN ('pending', 'processing') LIMIT 1",
                (work_id,),
            ).fetchone()
        if wrow is not None:
            from app.transcripts.base import is_image_only_content_type

            is_video = not is_image_only_content_type(str(wrow["content_type"] or ""))
            has_tr_content = tr_row is not None and tr_row["status"] == "completed" and bool(str(tr_row["content"] or "").strip())
            is_manual_tr = tr_row is not None and tr_row["source"] == "manual" and bool(str(tr_row["content"] or "").strip())
            asr_ready = container.transcript_service.is_platform_asr_ready(
                str(wrow["platform"]),
                is_demo=bool(wrow["is_demo"]),
            )
            if is_video and not has_tr_content and not is_manual_tr and active_tr_q is None and asr_ready:
                container.transcript_service.trigger_manual_extract(work_id, force_overwrite_manual=False)
                auto_tr = True
        return {**res, "transcript_auto_triggered": auto_tr}

    try:
        res = await asyncio.to_thread(_enqueue_l2_with_auto_transcript)
        container.wake_workers()
        return res
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="work_not_found") from exc


@router.put("/works/{work_id}/transcript")
async def save_manual_transcript(
    request: Request,
    payload: ManualTranscriptPayload,
    work_id: int = Path(..., ge=1),
) -> dict[str, Any]:
    container = request.app.state.container
    try:
        return await asyncio.to_thread(
            container.transcript_service.save_manual_transcript,
            work_id,
            payload.content,
            payload.language,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="work_not_found") from exc


@router.post("/works/{work_id}/transcript/extract")
async def extract_work_transcript(
    request: Request,
    payload: TranscriptExtractPayload | None = None,
    work_id: int = Path(..., ge=1),
) -> dict[str, Any]:
    container = request.app.state.container
    force = bool(payload.force_overwrite_manual) if payload else False
    try:
        res = await asyncio.to_thread(container.transcript_service.trigger_manual_extract, work_id, force)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="work_not_found") from exc
    container.wake_workers()
    return res
