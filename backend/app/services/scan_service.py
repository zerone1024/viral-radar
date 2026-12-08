from __future__ import annotations

import json
from typing import Any, Callable

from app.collectors.base import CollectorProtocol
from app.collectors.mock import MockCollector
from app.collectors.tikhub import TikHubCollector
from app.core.clock import Clock
from app.core.config import AppConfig
from app.core.redaction import SecretRedactor
from app.db.sqlite import SQLiteCoordinator
from app.services.ingestion_service import IngestionService


class ScanService:
    """Single-consumer scan queue manager with active-scope deduplication and domain isolation."""

    def __init__(
        self,
        db: SQLiteCoordinator,
        config: AppConfig,
        clock: Clock,
        ingestion_service: IngestionService,
        redactor: SecretRedactor,
        collector_factory: Callable[[str], CollectorProtocol] | None = None,
    ) -> None:
        self._db = db
        self._config = config
        self._clock = clock
        self._ingestion = ingestion_service
        self._redactor = redactor
        self._collector_factory = collector_factory or self._default_collector_factory

    def _default_collector_factory(self, driver: str) -> CollectorProtocol:
        if driver == "mock":
            return MockCollector(clock=self._clock)
        return TikHubCollector(
            api_key=self._config.tikhub_api_key,
            base_url=self._config.tikhub_base_url,
            clock=self._clock,
        )

    def enqueue_scan(self, scope: str = "all", trigger_type: str = "manual") -> dict[str, Any]:
        """Enqueue a scan task or deduplicate against an active (`pending` | `running`) scan of the same scope."""
        now_iso = self._clock.now_shanghai_iso()
        driver = self._config.effective_collector_driver()
        target_demo = 1 if driver == "mock" else 0

        with self._db.write_transaction() as conn:
            active = conn.execute(
                "SELECT * FROM scan_log WHERE scope = ? AND status IN ('pending', 'running') ORDER BY id DESC LIMIT 1",
                (scope,),
            ).fetchone()
            if active:
                return {
                    "scan_id": int(active["id"]),
                    "scope": scope,
                    "status": str(active["status"]),
                    "deduplicated": True,
                }

            cur = conn.execute(
                "INSERT INTO scan_log("
                "scope, trigger_type, collector_mode, is_demo_domain, status, created_at"
                ") VALUES (?, ?, ?, ?, 'pending', ?)",
                (scope, trigger_type, self._config.collector_mode, target_demo, now_iso),
            )
            return {
                "scan_id": int(cur.lastrowid),
                "scope": scope,
                "status": "pending",
                "deduplicated": False,
            }

    def list_scans(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM scan_log ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                try:
                    d["error_details"] = json.loads(d.pop("error_details_json", "[]") or "[]")
                except Exception:
                    d["error_details"] = []
                out.append(d)
            return out

    def get_scan(self, scan_id: int) -> dict[str, Any] | None:
        with self._db.read_connection() as conn:
            row = conn.execute("SELECT * FROM scan_log WHERE id = ?", (scan_id,)).fetchone()
            if not row:
                return None
            d = dict(row)
            try:
                d["error_details"] = json.loads(d.pop("error_details_json", "[]") or "[]")
            except Exception:
                d["error_details"] = []
            return d

    def process_one_pending_scan(self, target_scan_id: int | None = None) -> dict[str, Any] | None:
        """Single-consumer execution of one pending scan_log task."""
        now_iso = self._clock.now_shanghai_iso()
        driver = self._config.effective_collector_driver()
        collector = self._collector_factory(driver)
        target_demo = int(collector.is_demo_target)

        with self._db.write_transaction() as conn:
            if target_scan_id is not None:
                srow = conn.execute(
                    "SELECT * FROM scan_log WHERE id = ? AND status = 'pending'",
                    (target_scan_id,),
                ).fetchone()
            else:
                srow = conn.execute(
                    "SELECT * FROM scan_log WHERE status = 'pending' ORDER BY id ASC LIMIT 1"
                ).fetchone()
            if not srow:
                return None

            scan_id = int(srow["id"])
            scope = str(srow["scope"])

            # Select active creators strictly within the collector's target domain (`is_demo == target_demo`)!
            query = "SELECT * FROM creators WHERE is_demo = ? AND is_active = 1"
            params: list[Any] = [target_demo]
            if scope.startswith("platform:"):
                plat = scope.split(":", 1)[1]
                query += " AND platform = ?"
                params.append(plat)
            elif scope.startswith("creator:"):
                cid = int(scope.split(":", 1)[1])
                query += " AND id = ?"
                params.append(cid)
            query += " ORDER BY id ASC"

            creators = [dict(r) for r in conn.execute(query, tuple(params)).fetchall()]

            conn.execute(
                "UPDATE scan_log SET status = 'running', is_demo_domain = ?, "
                "total_creators = ?, started_at = ? WHERE id = ?",
                (target_demo, len(creators), now_iso, scan_id),
            )

        # In live mode with missing TIKHUB_API_KEY and zero matching creators or before loop, verify live preconditions
        if self._config.collector_mode == "live" and not self._config.tikhub_api_key:
            err_msg = self._redactor.redact_text("tikhub_api_key_unconfigured_in_live_mode")
            fin_iso = self._clock.now_shanghai_iso()
            with self._db.write_transaction() as conn:
                conn.execute(
                    "UPDATE scan_log SET status = 'failed', error_count = ?, "
                    "error_details_json = ?, finished_at = ? WHERE id = ?",
                    (
                        max(1, len(creators)),
                        json.dumps([{"error": err_msg}], ensure_ascii=False),
                        fin_iso,
                        scan_id,
                    ),
                )
            return self.get_scan(scan_id)

        success_count = 0
        error_count = 0
        works_upserted = 0
        booms_found = 0
        errors: list[dict[str, Any]] = []

        for creator in creators:
            try:
                fetched = collector.fetch_creator_posts(
                    platform=str(creator["platform"]),
                    platform_id=str(creator["platform_id"]),
                    max_pages=3,
                    existing_name=str(creator["name"] or ""),
                    existing_followers=int(creator["followers"] or 0),
                )
                ing = self._ingestion.ingest_creator_batch(
                    is_demo=target_demo,
                    platform=str(creator["platform"]),
                    platform_id=str(creator["platform_id"]),
                    account=fetched.account,
                    posts=fetched.posts,
                    batch_observed_at=fetched.observed_at,
                    expected_creator_id=int(creator["id"]),
                    expected_creator_created_at=str(creator.get("created_at") or ""),
                    require_creator_active=True,
                )
                partial_errs = list(getattr(fetched, "partial_errors", None) or [])
                if ing.get("skipped_deleted_or_inactive"):
                    # [P0-08]: Creator was deleted, disabled, or demo-cleared while scan was in flight.
                    # Zero writes occurred; skip cleanly without reviving deleted state.
                    continue
                if partial_errs:
                    error_count += 1
                    for pe in partial_errs:
                        errors.append(
                            {
                                "creator_id": creator["id"],
                                "platform": creator["platform"],
                                "platform_id": creator["platform_id"],
                                **(pe if isinstance(pe, dict) else {"error": str(pe)}),
                            }
                        )
                if len(fetched.posts) > 0 or not partial_errs:
                    success_count += 1
                works_upserted += int(ing["works_upserted"])
                booms_found += int(ing["booms_found"])
            except Exception as exc:
                error_count += 1
                errors.append(
                    {
                        "creator_id": creator["id"],
                        "platform": creator["platform"],
                        "platform_id": creator["platform_id"],
                        "error": f"{type(exc).__name__}:{exc}",
                    }
                )

        if len(creators) == 0:
            final_status = "completed"
        elif error_count == 0:
            final_status = "completed"
        elif success_count > 0:
            final_status = "completed_with_errors"
        else:
            final_status = "failed"

        safe_errors = self._redactor.redact_obj(errors)
        fin_iso = self._clock.now_shanghai_iso()
        with self._db.write_transaction() as conn:
            conn.execute(
                "UPDATE scan_log SET status = ?, success_count = ?, error_count = ?, "
                "works_upserted = ?, booms_found = ?, error_details_json = ?, finished_at = ? WHERE id = ?",
                (
                    final_status,
                    success_count,
                    error_count,
                    works_upserted,
                    booms_found,
                    json.dumps(safe_errors, ensure_ascii=False),
                    fin_iso,
                    scan_id,
                ),
            )
        return self.get_scan(scan_id)
