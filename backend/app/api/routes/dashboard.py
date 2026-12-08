from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Query, Request

router = APIRouter(tags=["Dashboard"])


def _query_dashboard_sync(container, include_demo: bool) -> dict[str, Any]:
    now_dt = container.clock.now_shanghai()
    week_ago_epoch = int((now_dt - timedelta(days=7)).timestamp())
    l1_ledger = container.l1_service.get_today_ledger_summary()

    with container.db.read_connection() as conn:
        creator_domain_clause = "" if include_demo else "WHERE is_demo = 0"
        work_domain_clause = "" if include_demo else "WHERE (is_demo = 0 OR is_protected_asset = 1)"
        work_and_prefix = "WHERE" if include_demo else "AND"
        sop_domain_clause = "" if include_demo else "WHERE is_demo = 0"

        # 1. Per-platform creator counts
        plat_stats: dict[str, dict[str, Any]] = {
            p: {
                "platform": p,
                "active_creators": 0,
                "total_creators": 0,
                "total_works": 0,
                "total_booms": 0,
                "last_scanned_at": None,
            }
            for p in ("douyin", "xhs", "youtube")
        }

        c_rows = conn.execute(
            f"SELECT platform, COUNT(*) AS total_cnt, "
            f"SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active_cnt, "
            f"MAX(last_scanned_at) AS last_scan "
            f"FROM creators {creator_domain_clause} GROUP BY platform"
        ).fetchall()
        for r in c_rows:
            p = str(r["platform"])
            if p in plat_stats:
                plat_stats[p]["total_creators"] = int(r["total_cnt"] or 0)
                plat_stats[p]["active_creators"] = int(r["active_cnt"] or 0)
                plat_stats[p]["last_scanned_at"] = r["last_scan"]

        # 2. Per-platform work & boom counts in one indexed pass
        w_rows = conn.execute(
            f"SELECT platform, COUNT(*) AS total_works, "
            f"SUM(CASE WHEN grade IN ('T3', 'T2', 'T1') THEN 1 ELSE 0 END) AS total_booms, "
            f"SUM(CASE WHEN grade IN ('T3', 'T2', 'T1') AND create_time >= ? THEN 1 ELSE 0 END) AS week_booms "
            f"FROM works {work_domain_clause} GROUP BY platform",
            (week_ago_epoch,),
        ).fetchall()

        booms_this_week = 0
        for r in w_rows:
            p = str(r["platform"])
            if p in plat_stats:
                plat_stats[p]["total_works"] = int(r["total_works"] or 0)
                plat_stats[p]["total_booms"] = int(r["total_booms"] or 0)
                booms_this_week += int(r["week_booms"] or 0)

        total_sops = int(
            conn.execute(f"SELECT COUNT(*) AS cnt FROM sop_patterns {sop_domain_clause}").fetchone()["cnt"]
        )

        # 3. Latest scan health capsule
        latest_scan_row = conn.execute(
            "SELECT id, scope, trigger_type, status, total_creators, success_count, error_count, "
            "works_upserted, booms_found, started_at, finished_at, created_at "
            "FROM scan_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
        latest_scan = dict(latest_scan_row) if latest_scan_row else None

        health_status = "healthy"
        health_message = "运行正常"
        if l1_ledger.get("ledger_corrupted"):
            health_status = "error"
            health_message = "今日 L1 财务账本校验异常：已自动熔断暂停付费调用并保留现场"
        elif latest_scan:
            st = latest_scan["status"]
            if st in ("failed", "completed_with_errors"):
                health_status = "error" if st == "failed" else "warning"
                health_message = "最近扫描存在错误" if st == "completed_with_errors" else "最近扫描失败"
            elif st == "running":
                health_status = "running"
                health_message = "扫描进行中"

        l1_quota_exhausted = (
            float(l1_ledger["total_committed_usd"]) >= float(l1_ledger["daily_budget_usd"])
            and float(l1_ledger["daily_budget_usd"]) > 0
        ) or (int(l1_ledger["completed_count"]) >= int(l1_ledger["daily_max_count"]))

        # 4. Recent 15 booms
        recent_rows = conn.execute(
            f"SELECT w.id, w.is_demo, w.is_protected_asset, w.creator_id, w.platform, w.platform_work_id, "
            f"w.author_name_snapshot, w.title, w.content_type, w.create_time, w.work_url, "
            f"w.likes, w.comments, w.collects, w.shares, w.views, w.metric_name, "
            f"w.r_value, w.m_value, w.tier, w.grade, "
            f"COALESCE(a2.life, a1.life) AS life "
            f"FROM works w "
            f"LEFT JOIN analyses a1 ON a1.work_id = w.id AND a1.level = 'L1' "
            f"LEFT JOIN analyses a2 ON a2.work_id = w.id AND a2.level = 'L2' "
            f"{work_domain_clause.replace('is_demo', 'w.is_demo').replace('is_protected_asset', 'w.is_protected_asset')} "
            f"{work_and_prefix} w.grade IN ('T3', 'T2', 'T1') "
            f"ORDER BY w.create_time DESC, w.id DESC LIMIT 15"
        ).fetchall()

        recent_booms = []
        for r in recent_rows:
            d = dict(r)
            d["is_demo"] = bool(d["is_demo"])
            d["is_protected_asset"] = bool(d["is_protected_asset"])
            d["cover_proxy_url"] = f"/api/v1/media/covers/{d['id']}"
            recent_booms.append(d)

        total_creators = sum(v["total_creators"] for v in plat_stats.values())
        total_works = sum(v["total_works"] for v in plat_stats.values())
        total_booms = sum(v["total_booms"] for v in plat_stats.values())

        return {
            "health": {
                "status": health_status,
                "message": health_message,
                "latest_scan": latest_scan,
                "l1_quota_exhausted": l1_quota_exhausted,
                "l1_restore_hold": bool(l1_ledger["reconciliation_hold"]),
                "l1_ledger_corrupted": bool(l1_ledger.get("ledger_corrupted")),
                "l1_today_committed_usd": l1_ledger["total_committed_usd"],
                "l1_daily_budget_usd": l1_ledger["daily_budget_usd"],
            },
            "platforms": [plat_stats["douyin"], plat_stats["xhs"], plat_stats["youtube"]],
            "summary": {
                "total_creators": total_creators,
                "total_works": total_works,
                "total_booms": total_booms,
                "total_sops": total_sops,
                "booms_this_week": booms_this_week,
            },
            "recent_booms": recent_booms,
        }


@router.get("/dashboard")
async def get_dashboard(
    request: Request,
    include_demo: bool = Query(default=True),
) -> dict[str, Any]:
    container = request.app.state.container
    return await asyncio.to_thread(_query_dashboard_sync, container, include_demo)
