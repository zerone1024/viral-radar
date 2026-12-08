from __future__ import annotations

import copy
import json
import shutil
import sqlite3
from typing import Any

from app.core.clock import Clock
from app.core.config import AppConfig
from app.db.sqlite import SQLiteCoordinator
from app.schemas.api import SettingsUpdatePayload

DEFAULT_SYSTEM_CONFIG: dict[str, Any] = {
    "scan_schedule": {
        "douyin": "20:00",
        "xhs": "20:10",
        "youtube": "20:20",
        "enabled": True,
    },
    "scoring": {
        "youtube_core_metric": "views",
        "baseline_window": 20,
        "tiers": {
            "s_min_followers": 1_000_000,
            "s_m_base": 0.04,
            "a_min_followers": 100_000,
            "a_m_base": 0.08,
            "b_min_followers": 10_000,
            "b_m_base": 0.15,
            "c_m_base": 0.30,
        },
        "grade_ladder": {
            "t3_r": 8.0,
            "t3_m_mult": 3.0,
            "t2_r": 4.0,
            "t2_m_mult": 1.5,
            "t1_r": 2.0,
            "t1_m_mult": 1.0,
        },
    },
    "l1": {
        "daily_budget_usd": "0.50",
        "daily_max_count": 100,
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-flash",
        "pricing_mode": "token",
        "price_in_per_1m": "0.30",
        "price_out_per_1m": "1.20",
        "fixed_call_cost_usd": None,
        "max_output_tokens": 512,
        "pricing_confirmed_for": {
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-flash",
            "pricing_mode": "token",
        },
    },
    "l2": {
        "auto_enqueue_min_grade": "T2",
        "daily_max_count": 5,
        "lease_minutes": 30,
    },
}


def normalize_l1_target(base_url: str, model: str) -> tuple[str, str]:
    clean_url = (base_url or "").strip().rstrip("/")
    clean_model = (model or "").strip()
    if "api.deepseek.com" in clean_url.lower() and clean_model == "deepseek-chat":
        clean_model = "deepseek-flash"
    return clean_url, clean_model


def _deep_merge_defaults(defaults: dict[str, Any], loaded: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(defaults)
    for k, v in loaded.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_defaults(out[k], v)
        else:
            out[k] = v
    return out


def load_system_config_in_conn(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute("SELECT value_json FROM app_settings WHERE key = 'system_config'").fetchone()
    if not row:
        return copy.deepcopy(DEFAULT_SYSTEM_CONFIG)
    try:
        parsed = json.loads(row["value_json"])
        if isinstance(parsed, dict):
            return _deep_merge_defaults(DEFAULT_SYSTEM_CONFIG, parsed)
    except Exception:
        pass
    return copy.deepcopy(DEFAULT_SYSTEM_CONFIG)


def save_system_config_in_conn(conn: sqlite3.Connection, cfg: dict[str, Any], now_iso: str) -> None:
    conn.execute(
        "INSERT INTO app_settings(key, value_json, updated_at) VALUES ('system_config', ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
        (json.dumps(cfg, ensure_ascii=False), now_iso),
    )


class SettingsService:
    def __init__(self, db: SQLiteCoordinator, config: AppConfig, clock: Clock) -> None:
        self._db = db
        self._config = config
        self._clock = clock
        self.ensure_initialized()

    def ensure_initialized(self) -> None:
        with self._db.write_transaction() as conn:
            row = conn.execute("SELECT 1 FROM app_settings WHERE key = 'system_config'").fetchone()
            if not row:
                save_system_config_in_conn(conn, copy.deepcopy(DEFAULT_SYSTEM_CONFIG), self._clock.now_shanghai_iso())

    def get_system_config(self) -> dict[str, Any]:
        with self._db.read_connection() as conn:
            return load_system_config_in_conn(conn)

    def resolve_effective_l1_pricing_snapshot(self, sys_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = sys_cfg or self.get_system_config()
        l1_cfg = cfg.get("l1") or {}
        raw_base = self._config.l1_base_url_env or l1_cfg.get("base_url") or "https://api.deepseek.com/v1"
        raw_model = self._config.l1_model_env or l1_cfg.get("model") or "deepseek-flash"
        eff_base, eff_model = normalize_l1_target(str(raw_base), str(raw_model))

        confirmed_raw = l1_cfg.get("pricing_confirmed_for")
        norm_confirmed = None
        if isinstance(confirmed_raw, dict):
            c_base, c_model = normalize_l1_target(
                str(confirmed_raw.get("base_url") or ""),
                str(confirmed_raw.get("model") or ""),
            )
            norm_confirmed = {
                "base_url": c_base,
                "model": c_model,
                "pricing_mode": confirmed_raw.get("pricing_mode"),
            }

        return {
            "pricing_mode": l1_cfg.get("pricing_mode", "token"),
            "base_url": eff_base,
            "model": eff_model,
            "max_output_tokens": int(l1_cfg.get("max_output_tokens") or 512),
            "price_in_per_1m": l1_cfg.get("price_in_per_1m"),
            "price_out_per_1m": l1_cfg.get("price_out_per_1m"),
            "fixed_call_cost_usd": l1_cfg.get("fixed_call_cost_usd"),
            "pricing_confirmed_for": norm_confirmed,
        }

    def get_public_settings_view(self, l1_ledger_summary: dict[str, Any], next_runs: dict[str, str | None] | None = None) -> dict[str, Any]:
        """Return full settings & boolean credential status with ZERO plaintext secrets."""
        sys_cfg = self.get_system_config()
        pricing_snap = self.resolve_effective_l1_pricing_snapshot(sys_cfg)
        confirmed = pricing_snap.get("pricing_confirmed_for") or {}
        is_confirmed = (
            bool(pricing_snap["base_url"])
            and bool(pricing_snap["model"])
            and confirmed.get("base_url") == pricing_snap["base_url"]
            and confirmed.get("model") == pricing_snap["model"]
            and confirmed.get("pricing_mode") == pricing_snap["pricing_mode"]
        )

        has_ytdlp = bool(shutil.which(self._config.ytdlp_bin))
        has_whisper = bool(self._config.whisper_api_key) or (
            bool(self._config.whisper_cli_bin) and bool(shutil.which(self._config.whisper_cli_bin))
        )

        return {
            "config": sys_cfg,
            "effective_l1_target": {
                "base_url": pricing_snap["base_url"],
                "model": pricing_snap["model"],
                "pricing_mode": pricing_snap["pricing_mode"],
                "pricing_confirmed": is_confirmed,
            },
            "l1_today_ledger": l1_ledger_summary,
            "channels": {
                "collector_mode": self._config.collector_mode,
                "effective_collector_driver": self._config.effective_collector_driver(),
                "l1_mode": self._config.l1_mode,
                "effective_l1_driver": self._config.effective_l1_driver(),
                "transcript_mode": self._config.transcript_mode,
            },
            "credentials_ready": {
                "tikhub_configured": bool(self._config.tikhub_api_key),
                "l1_llm_configured": bool(self._config.effective_l1_api_key),
                "qushuiyin_configured": bool(self._config.qushuiyin_api_key),
                "dashscope_configured": bool(self._config.dashscope_api_key),
                "douyin_xhs_asr_ready": bool(self._config.qushuiyin_api_key and self._config.dashscope_api_key),
                "ytdlp_available": has_ytdlp,
                "whisper_configured": has_whisper,
                "youtube_asr_ready": bool(has_ytdlp and has_whisper),
                "worker_token_configured": bool(self._config.worker_api_token),
            },
            "next_scheduled_runs": next_runs or {},
        }

    def update_settings(self, payload: SettingsUpdatePayload) -> dict[str, Any]:
        with self._db.write_transaction() as conn:
            cfg = load_system_config_in_conn(conn)
            now_iso = self._clock.now_shanghai_iso()

            if payload.scan_schedule is not None:
                cfg["scan_schedule"] = payload.scan_schedule.model_dump()

            if payload.scoring is not None:
                cfg["scoring"] = payload.scoring.model_dump()

            if payload.l1 is not None:
                prev_confirmed = (cfg.get("l1") or {}).get("pricing_confirmed_for")
                l1_dump = payload.l1.model_dump(exclude={"confirm_active_pricing"})
                eff_base, eff_model = normalize_l1_target(
                    self._config.l1_base_url_env or l1_dump["base_url"],
                    self._config.l1_model_env or l1_dump["model"],
                )
                l1_dump["base_url"], l1_dump["model"] = normalize_l1_target(
                    l1_dump["base_url"], l1_dump["model"]
                )
                if payload.l1.confirm_active_pricing:
                    l1_dump["pricing_confirmed_for"] = {
                        "base_url": eff_base,
                        "model": eff_model,
                        "pricing_mode": l1_dump["pricing_mode"],
                    }
                elif payload.l1.pricing_confirmed_for is not None:
                    c_base, c_model = normalize_l1_target(
                        payload.l1.pricing_confirmed_for.base_url,
                        payload.l1.pricing_confirmed_for.model,
                    )
                    l1_dump["pricing_confirmed_for"] = {
                        "base_url": c_base,
                        "model": c_model,
                        "pricing_mode": payload.l1.pricing_confirmed_for.pricing_mode,
                    }
                else:
                    l1_dump["pricing_confirmed_for"] = prev_confirmed
                cfg["l1"] = l1_dump

                # Unblock pending L1 tasks if pricing/quota was reconfigured
                conn.execute(
                    "UPDATE analysis_queue SET blocked_reason = NULL, blocked_date = NULL, updated_at = ? "
                    "WHERE task_type = 'L1' AND status = 'pending' AND blocked_reason IN ('l1_pricing_unconfigured', 'l1_quota_exhausted')",
                    (now_iso,),
                )

            if payload.l2 is not None:
                cfg["l2"] = payload.l2.model_dump()

            save_system_config_in_conn(conn, cfg, now_iso)
            return cfg
