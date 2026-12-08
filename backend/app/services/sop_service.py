from __future__ import annotations

import json
import sqlite3
from typing import Any

from app.core.clock import Clock
from app.db.sqlite import SQLiteCoordinator
from app.schemas.api import SopCreatePayload, SopUpdatePayload, SuggestedSopPayload


def _build_source_work_entry(wrow: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    return {
        "work_id": int(wrow["id"]),
        "title_snapshot": str(wrow["title"] or ""),
        "author_snapshot": str(wrow["author_name_snapshot"] or ""),
        "platform": str(wrow["platform"]),
        "work_url": str(wrow["work_url"] or ""),
    }


def create_sop_in_tx(
    conn: sqlite3.Connection,
    now_iso: str,
    *,
    is_demo: int,
    title: str,
    category: str,
    platforms: list[str],
    life: str,
    hook_formula: str,
    structure_template: str,
    triggers: list[str],
    checklist: list[str],
    anti_patterns: str,
    notes: str,
    primary_work_id: int | None = None,
    source_analysis_id: int | None = None,
    mark_work_protected: bool = False,
) -> dict[str, Any]:
    """Create a SOP pattern inside an active transaction, enforcing unique source_analysis_id."""
    if source_analysis_id is not None:
        existing = conn.execute(
            "SELECT * FROM sop_patterns WHERE source_analysis_id = ?",
            (source_analysis_id,),
        ).fetchone()
        if existing:
            return dict(existing)

    source_works: list[dict[str, Any]] = []
    eff_platforms = list(platforms)
    if primary_work_id is not None:
        wrow = conn.execute("SELECT * FROM works WHERE id = ?", (primary_work_id,)).fetchone()
        if wrow:
            source_works.append(_build_source_work_entry(wrow))
            if not eff_platforms:
                eff_platforms = [str(wrow["platform"])]
            if mark_work_protected:
                conn.execute(
                    "UPDATE works SET is_protected_asset = 1, updated_at = ? WHERE id = ?",
                    (now_iso, primary_work_id),
                )

    cur = conn.execute(
        "INSERT INTO sop_patterns("
        "is_demo, source_analysis_id, primary_work_id, title, category, platforms_json, life, "
        "hook_formula, structure_template, triggers_json, checklist_json, anti_patterns, notes, "
        "source_works_json, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            int(is_demo),
            source_analysis_id,
            primary_work_id,
            title.strip(),
            category or "通用",
            json.dumps(eff_platforms, ensure_ascii=False),
            life if life in ("时效", "长青") else "长青",
            hook_formula or "",
            structure_template or "",
            json.dumps(triggers, ensure_ascii=False),
            json.dumps(checklist, ensure_ascii=False),
            anti_patterns or "",
            notes or "",
            json.dumps(source_works, ensure_ascii=False),
            now_iso,
            now_iso,
        ),
    )
    sop_id = int(cur.lastrowid)
    return dict(conn.execute("SELECT * FROM sop_patterns WHERE id = ?", (sop_id,)).fetchone())


def format_sop_row(conn: sqlite3.Connection, row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    platforms = json.loads(d.pop("platforms_json", "[]") or "[]")
    triggers = json.loads(d.pop("triggers_json", "[]") or "[]")
    checklist = json.loads(d.pop("checklist_json", "[]") or "[]")
    raw_sources = json.loads(d.pop("source_works_json", "[]") or "[]")

    enriched_sources: list[dict[str, Any]] = []
    for sw in raw_sources:
        wid = sw.get("work_id")
        exists = False
        if wid is not None:
            exists = bool(conn.execute("SELECT 1 FROM works WHERE id = ?", (int(wid),)).fetchone())
        enriched_sources.append({**sw, "work_available": exists})

    d["platforms"] = platforms
    d["triggers"] = triggers
    d["checklist"] = checklist
    d["source_works"] = enriched_sources
    d["is_demo"] = bool(d["is_demo"])
    return d


class SopService:
    def __init__(self, db: SQLiteCoordinator, clock: Clock) -> None:
        self._db = db
        self._clock = clock

    def list_sops(
        self,
        *,
        life: str | None = None,
        platform: str | None = None,
        category: str | None = None,
        q: str | None = None,
        include_demo: bool = True,
        evergreen_first: bool = True,
    ) -> list[dict[str, Any]]:
        with self._db.read_connection() as conn:
            clauses: list[str] = []
            params: list[Any] = []
            if not include_demo:
                clauses.append("is_demo = 0")
            if life in ("长青", "时效"):
                clauses.append("life = ?")
                params.append(life)
            if category:
                clauses.append("category = ?")
                params.append(category.strip())
            if q:
                kw = f"%{q.strip()}%"
                clauses.append("(title LIKE ? OR hook_formula LIKE ? OR structure_template LIKE ? OR notes LIKE ?)")
                params.extend([kw, kw, kw, kw])

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            order_sql = (
                "ORDER BY CASE WHEN life = '长青' THEN 0 ELSE 1 END ASC, updated_at DESC, id DESC"
                if evergreen_first
                else "ORDER BY updated_at DESC, id DESC"
            )
            rows = conn.execute(f"SELECT * FROM sop_patterns {where_sql} {order_sql}", tuple(params)).fetchall()
            items = [format_sop_row(conn, r) for r in rows]
            if platform:
                items = [it for it in items if platform in it["platforms"]]
            return items

    def get_sop(self, sop_id: int) -> dict[str, Any] | None:
        with self._db.read_connection() as conn:
            row = conn.execute("SELECT * FROM sop_patterns WHERE id = ?", (sop_id,)).fetchone()
            return format_sop_row(conn, row) if row else None

    def create_manual_sop(self, payload: SopCreatePayload) -> dict[str, Any]:
        """Manual creation always creates a real user asset (`is_demo = 0`) and protects any linked work."""
        now_iso = self._clock.now_shanghai_iso()
        with self._db.write_transaction() as conn:
            if payload.source_analysis_id is not None:
                dup = conn.execute(
                    "SELECT id FROM sop_patterns WHERE source_analysis_id = ?",
                    (payload.source_analysis_id,),
                ).fetchone()
                if dup:
                    raise ValueError("sop_already_exists_for_analysis")

            raw = create_sop_in_tx(
                conn,
                now_iso,
                is_demo=0,
                title=payload.title,
                category=payload.category,
                platforms=list(payload.platforms),
                life=payload.life,
                hook_formula=payload.hook_formula,
                structure_template=payload.structure_template,
                triggers=payload.triggers,
                checklist=payload.checklist,
                anti_patterns=payload.anti_patterns,
                notes=payload.notes,
                primary_work_id=payload.primary_work_id,
                source_analysis_id=payload.source_analysis_id,
                mark_work_protected=True,
            )
            return format_sop_row(conn, raw)

    def update_sop(self, sop_id: int, payload: SopUpdatePayload) -> dict[str, Any] | None:
        """Editing any SOP (even a demo SOP) promotes it to a real user SOP (`is_demo = 0`) and protects its primary work."""
        now_iso = self._clock.now_shanghai_iso()
        with self._db.write_transaction() as conn:
            row = conn.execute("SELECT * FROM sop_patterns WHERE id = ?", (sop_id,)).fetchone()
            if not row:
                return None

            d = dict(row)
            new_title = payload.title.strip() if payload.title is not None else d["title"]
            new_cat = payload.category if payload.category is not None else d["category"]
            new_platforms = (
                json.dumps(payload.platforms, ensure_ascii=False)
                if payload.platforms is not None
                else d["platforms_json"]
            )
            new_life = payload.life if payload.life is not None else d["life"]
            new_hook = payload.hook_formula if payload.hook_formula is not None else d["hook_formula"]
            new_struct = (
                payload.structure_template if payload.structure_template is not None else d["structure_template"]
            )
            new_triggers = (
                json.dumps(payload.triggers, ensure_ascii=False)
                if payload.triggers is not None
                else d["triggers_json"]
            )
            new_checklist = (
                json.dumps(payload.checklist, ensure_ascii=False)
                if payload.checklist is not None
                else d["checklist_json"]
            )
            new_anti = payload.anti_patterns if payload.anti_patterns is not None else d["anti_patterns"]
            new_notes = payload.notes if payload.notes is not None else d["notes"]

            conn.execute(
                "UPDATE sop_patterns SET "
                "    is_demo = 0, title = ?, category = ?, platforms_json = ?, life = ?, "
                "    hook_formula = ?, structure_template = ?, triggers_json = ?, checklist_json = ?, "
                "    anti_patterns = ?, notes = ?, updated_at = ? "
                "WHERE id = ?",
                (
                    new_title,
                    new_cat,
                    new_platforms,
                    new_life,
                    new_hook,
                    new_struct,
                    new_triggers,
                    new_checklist,
                    new_anti,
                    new_notes,
                    now_iso,
                    sop_id,
                ),
            )
            if d.get("primary_work_id"):
                conn.execute(
                    "UPDATE works SET is_protected_asset = 1, updated_at = ? WHERE id = ?",
                    (now_iso, int(d["primary_work_id"])),
                )
            updated = conn.execute("SELECT * FROM sop_patterns WHERE id = ?", (sop_id,)).fetchone()
            return format_sop_row(conn, updated)

    def delete_sop(self, sop_id: int) -> bool:
        with self._db.write_transaction() as conn:
            cur = conn.execute("DELETE FROM sop_patterns WHERE id = ?", (sop_id,))
            return cur.rowcount > 0
