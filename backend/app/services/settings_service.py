from __future__ import annotations

import copy
from decimal import Decimal, InvalidOperation
import json
import shutil
import sqlite3
from typing import Any

from app.core.clock import Clock
from app.core.config import AppConfig
from app.core.redaction import SecretRedactor
from app.core.url_safety import (
    endpoint_target_fingerprint,
    sanitize_endpoint_url_for_display,
)
from app.db.sqlite import SQLiteCoordinator
from app.schemas.api import (
    L1_APPROVED_MAX_OUTPUT_TOKENS,
    L1ConfirmPricingPayload,
    MAX_COMPUTABLE_PRICE_USD,
    SettingsUpdatePayload,
)

_DEFAULT_DEEPSEEK_URL = "https://api.deepseek.com/v1"
_DEFAULT_DEEPSEEK_FP = endpoint_target_fingerprint(_DEFAULT_DEEPSEEK_URL)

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
        "base_url": _DEFAULT_DEEPSEEK_URL,
        "model": "deepseek-flash",
        "pricing_mode": "token",
        "price_in_per_1m": "0.30",
        "price_out_per_1m": "1.20",
        "fixed_call_cost_usd": None,
        "max_output_tokens": 512,
        "pricing_confirmed_for": {
            "base_url": _DEFAULT_DEEPSEEK_URL,
            "model": "deepseek-flash",
            "pricing_mode": "token",
            "target_fingerprint": _DEFAULT_DEEPSEEK_FP,
        },
    },
    "l2": {
        "auto_enqueue_min_grade": "T2",
        "daily_max_count": 5,
        "lease_minutes": 30,
    },
}


def normalize_l1_target(raw_base_url: str, model: str) -> tuple[str, str, str, str]:
    """Normalize runtime L1 target into:
    (connection_base_url, public_display_base_url, target_fingerprint, effective_model).
    Never exposes credentials embedded in connection_base_url ([P0-11]).
    """
    conn_url = (raw_base_url or "").strip().rstrip("/")
    disp_url = sanitize_endpoint_url_for_display(conn_url)
    fp = endpoint_target_fingerprint(conn_url)
    clean_model = (model or "").strip()
    if "api.deepseek.com" in disp_url.lower() and clean_model == "deepseek-chat":
        clean_model = "deepseek-flash"
    return conn_url, disp_url, fp, clean_model


def _deep_merge_defaults(defaults: dict[str, Any], loaded: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(defaults)
    for k, v in loaded.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_defaults(out[k], v)
        else:
            out[k] = v
    return out


def _sanitize_stored_config_for_public(cfg: dict[str, Any]) -> dict[str, Any]:
    """Return a deep copy of system_config with all URL fields stripped of any credentials/queries ([P0-11])."""
    safe = copy.deepcopy(cfg)
    l1 = safe.get("l1")
    if isinstance(l1, dict):
        l1["base_url"] = sanitize_endpoint_url_for_display(str(l1.get("base_url") or ""))
        confirmed = l1.get("pricing_confirmed_for")
        if isinstance(confirmed, dict):
            l1["pricing_confirmed_for"] = {
                "base_url": sanitize_endpoint_url_for_display(str(confirmed.get("base_url") or "")),
                "model": str(confirmed.get("model") or ""),
                "pricing_mode": confirmed.get("pricing_mode"),
            }
    return safe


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
    # Ensure credentials never get persisted into app_settings('system_config')
    to_store = copy.deepcopy(cfg)
    if isinstance(to_store.get("l1"), dict):
        to_store["l1"]["base_url"] = sanitize_endpoint_url_for_display(str(to_store["l1"].get("base_url") or ""))
        c_for = to_store["l1"].get("pricing_confirmed_for")
        if isinstance(c_for, dict):
            c_for["base_url"] = sanitize_endpoint_url_for_display(str(c_for.get("base_url") or ""))

    conn.execute(
        "INSERT INTO app_settings(key, value_json, updated_at) VALUES ('system_config', ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
        (json.dumps(to_store, ensure_ascii=False), now_iso),
    )


class SettingsService:
    def __init__(
        self,
        db: SQLiteCoordinator,
        config: AppConfig,
        clock: Clock,
        redactor: SecretRedactor | None = None,
    ) -> None:
        self._db = db
        self._config = config
        self._clock = clock
        self._redactor = redactor
        self.ensure_initialized()

    def ensure_initialized(self) -> None:
        with self._db.write_transaction() as conn:
            row = conn.execute("SELECT 1 FROM app_settings WHERE key = 'system_config'").fetchone()
            if not row:
                save_system_config_in_conn(conn, copy.deepcopy(DEFAULT_SYSTEM_CONFIG), self._clock.now_shanghai_iso())

    def get_system_config(self) -> dict[str, Any]:
        with self._db.read_connection() as conn:
            return load_system_config_in_conn(conn)

    def resolve_effective_l1_connection_url(self, sys_cfg: dict[str, Any] | None = None) -> str:
        """Internal-only connection URL for OpenAICompatibleL1Client (never exposed in API responses or DB)."""
        cfg = sys_cfg or self.get_system_config()
        l1_cfg = cfg.get("l1") or {}
        raw_base = self._config.l1_base_url_env or l1_cfg.get("base_url") or _DEFAULT_DEEPSEEK_URL
        raw_model = self._config.l1_model_env or l1_cfg.get("model") or "deepseek-flash"
        conn_url, _, _, _ = normalize_l1_target(str(raw_base), str(raw_model))
        return conn_url

    def resolve_effective_l1_pricing_snapshot(self, sys_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        """Resolve credential-free L1 pricing snapshot used by ledger & target confirmation checks."""
        cfg = sys_cfg or self.get_system_config()
        l1_cfg = cfg.get("l1") or {}
        raw_base = self._config.l1_base_url_env or l1_cfg.get("base_url") or _DEFAULT_DEEPSEEK_URL
        raw_model = self._config.l1_model_env or l1_cfg.get("model") or "deepseek-flash"
        _conn_url, disp_base, target_fp, eff_model = normalize_l1_target(str(raw_base), str(raw_model))

        confirmed_raw = l1_cfg.get("pricing_confirmed_for")
        norm_confirmed = None
        if isinstance(confirmed_raw, dict):
            _, c_disp_base, c_default_fp, c_model = normalize_l1_target(
                str(confirmed_raw.get("base_url") or ""),
                str(confirmed_raw.get("model") or ""),
            )
            norm_confirmed = {
                "base_url": c_disp_base,
                "model": c_model,
                "pricing_mode": confirmed_raw.get("pricing_mode"),
                "target_fingerprint": confirmed_raw.get("target_fingerprint") or c_default_fp,
            }

        raw_max_out = l1_cfg.get("max_output_tokens")
        max_out = int(raw_max_out) if isinstance(raw_max_out, int) and not isinstance(raw_max_out, bool) else 512

        return {
            "pricing_mode": l1_cfg.get("pricing_mode", "token"),
            "base_url": disp_base,
            "target_fingerprint": target_fp,
            "model": eff_model,
            "max_output_tokens": max_out,
            "price_in_per_1m": l1_cfg.get("price_in_per_1m"),
            "price_out_per_1m": l1_cfg.get("price_out_per_1m"),
            "fixed_call_cost_usd": l1_cfg.get("fixed_call_cost_usd"),
            "pricing_confirmed_for": norm_confirmed,
        }

    def is_snapshot_confirmed(self, pricing_snap: dict[str, Any]) -> bool:
        confirmed = pricing_snap.get("pricing_confirmed_for") or {}
        if not (
            bool(pricing_snap.get("base_url"))
            and bool(pricing_snap.get("model"))
            and confirmed.get("base_url") == pricing_snap.get("base_url")
            and confirmed.get("target_fingerprint") == pricing_snap.get("target_fingerprint")
            and confirmed.get("model") == pricing_snap.get("model")
            and confirmed.get("pricing_mode") == pricing_snap.get("pricing_mode")
        ):
            return False

        # Also ensure the active mode's prices are finite positive numbers within bounds ([P1-03])
        max_out = pricing_snap.get("max_output_tokens")
        if not isinstance(max_out, int) or max_out < 1 or max_out > L1_APPROVED_MAX_OUTPUT_TOKENS:
            return False

        mode = pricing_snap.get("pricing_mode")
        try:
            if mode == "fixed":
                fv = pricing_snap.get("fixed_call_cost_usd")
                if fv is None or str(fv).strip() == "":
                    return False
                d = Decimal(str(fv))
                return d.is_finite() and Decimal("0") < d <= MAX_COMPUTABLE_PRICE_USD
            if mode == "token":
                pi = pricing_snap.get("price_in_per_1m")
                po = pricing_snap.get("price_out_per_1m")
                if pi is None or po is None or str(pi).strip() == "" or str(po).strip() == "":
                    return False
                di, do = Decimal(str(pi)), Decimal(str(po))
                return (
                    di.is_finite()
                    and do.is_finite()
                    and Decimal("0") < di <= MAX_COMPUTABLE_PRICE_USD
                    and Decimal("0") < do <= MAX_COMPUTABLE_PRICE_USD
                )
        except (InvalidOperation, ValueError):
            return False
        return False

    def get_public_settings_view(
        self,
        l1_ledger_summary: dict[str, Any],
        next_runs: dict[str, str | None] | None = None,
    ) -> dict[str, Any]:
        """Return explicit safe public settings & boolean credential status with ZERO plaintext secrets ([P0-11])."""
        sys_cfg = self.get_system_config()
        pricing_snap = self.resolve_effective_l1_pricing_snapshot(sys_cfg)
        is_confirmed = self.is_snapshot_confirmed(pricing_snap)
        public_cfg = _sanitize_stored_config_for_public(sys_cfg)

        has_ytdlp = bool(shutil.which(self._config.ytdlp_bin))
        has_whisper = bool(self._config.whisper_api_key) or (
            bool(self._config.whisper_cli_bin) and bool(shutil.which(self._config.whisper_cli_bin))
        )
        douyin_xhs_ready, _missing = self._config.check_douyin_xhs_asr_readiness()

        payload = {
            "config": public_cfg,
            "effective_l1_target": {
                "base_url": pricing_snap["base_url"],
                "base_url_overridden_by_env": bool(self._config.l1_base_url_env),
                "model": pricing_snap["model"],
                "model_overridden_by_env": bool(self._config.l1_model_env),
                "pricing_mode": pricing_snap["pricing_mode"],
                "price_in_per_1m": pricing_snap["price_in_per_1m"],
                "price_out_per_1m": pricing_snap["price_out_per_1m"],
                "fixed_call_cost_usd": pricing_snap["fixed_call_cost_usd"],
                "max_output_tokens": pricing_snap["max_output_tokens"],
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
                "qushuiyin_url_configured": self._config.is_qushuiyin_url_ready(),
                "dashscope_configured": bool(self._config.dashscope_api_key),
                "douyin_xhs_asr_ready": douyin_xhs_ready,
                "ytdlp_available": has_ytdlp,
                "whisper_configured": has_whisper,
                "youtube_asr_ready": bool(has_ytdlp and has_whisper),
                "worker_token_configured": bool(self._config.worker_api_token),
            },
            "next_scheduled_runs": next_runs or {},
        }
        if self._redactor is not None:
            return self._redactor.redact_obj(payload)
        return payload

    def update_settings(self, payload: SettingsUpdatePayload) -> dict[str, Any]:
        """Update system settings.
        [P0-01] Ordinary settings saves (`confirm_active_pricing == False`) NEVER confirm or transfer pricing
        onto an unconfirmed target, while preserving an already-valid server-side target confirmation when
        unrelated fields (like `scan_schedule`) are saved.
        """
        with self._db.write_transaction() as conn:
            cfg = load_system_config_in_conn(conn)
            now_iso = self._clock.now_shanghai_iso()

            if payload.scan_schedule is not None:
                cfg["scan_schedule"] = payload.scan_schedule.model_dump()

            if payload.scoring is not None:
                cfg["scoring"] = payload.scoring.model_dump()

            if payload.l1 is not None:
                prev_l1 = cfg.get("l1") or {}
                prev_confirmed = prev_l1.get("pricing_confirmed_for")
                l1_dump = payload.l1.model_dump(exclude={"confirm_active_pricing", "pricing_confirmed_for"})

                _, clean_cfg_base, _, clean_cfg_model = normalize_l1_target(
                    l1_dump["base_url"], l1_dump["model"]
                )
                l1_dump["base_url"] = clean_cfg_base
                l1_dump["model"] = clean_cfg_model

                _, eff_disp_base, eff_fp, eff_model = normalize_l1_target(
                    self._config.l1_base_url_env or clean_cfg_base,
                    self._config.l1_model_env or clean_cfg_model,
                )

                if payload.l1.confirm_active_pricing:
                    # Explicit confirmation requested (e.g. from test fixture or programmatic setup)
                    l1_dump["pricing_confirmed_for"] = {
                        "base_url": eff_disp_base,
                        "model": eff_model,
                        "pricing_mode": l1_dump["pricing_mode"],
                        "target_fingerprint": eff_fp,
                    }
                else:
                    # Ordinary save: NEVER upgrade confirmation to a new target!
                    # Furthermore, if rates changed on an already-confirmed target without re-confirming, invalidate confirmation!
                    rates_changed = (
                        str(prev_l1.get("pricing_mode")) != str(l1_dump.get("pricing_mode"))
                        or str(prev_l1.get("price_in_per_1m")) != str(l1_dump.get("price_in_per_1m"))
                        or str(prev_l1.get("price_out_per_1m")) != str(l1_dump.get("price_out_per_1m"))
                        or str(prev_l1.get("fixed_call_cost_usd")) != str(l1_dump.get("fixed_call_cost_usd"))
                    )
                    l1_dump["pricing_confirmed_for"] = None if rates_changed else prev_confirmed

                cfg["l1"] = l1_dump

                conn.execute(
                    "UPDATE analysis_queue SET blocked_reason = NULL, blocked_date = NULL, updated_at = ? "
                    "WHERE task_type = 'L1' AND status = 'pending' AND blocked_reason IN ('l1_pricing_unconfigured', 'l1_quota_exhausted')",
                    (now_iso,),
                )

            if payload.l2 is not None:
                cfg["l2"] = payload.l2.model_dump()

            save_system_config_in_conn(conn, cfg, now_iso)
            return cfg

    def confirm_active_l1_pricing(self, payload: L1ConfirmPricingPayload) -> dict[str, Any]:
        """[P0-01] Dedicated explicit confirmation endpoint:
        Verifies that the displayed target (`base_url`, `model`, `pricing_mode`) and positive rates submitted
        by the operator match the currently active effective target, then binds `pricing_confirmed_for`.
        """
        with self._db.write_transaction() as conn:
            cfg = load_system_config_in_conn(conn)
            now_iso = self._clock.now_shanghai_iso()
            l1_cfg = cfg.get("l1") or {}

            raw_base = self._config.l1_base_url_env or payload.base_url
            raw_model = self._config.l1_model_env or payload.model
            _, eff_disp_base, eff_fp, eff_model = normalize_l1_target(str(raw_base), str(raw_model))
            _, req_disp_base, _, req_model = normalize_l1_target(payload.base_url, payload.model)

            if req_disp_base != eff_disp_base or req_model != eff_model:
                raise ValueError(
                    f"active_target_mismatch:expected=({eff_disp_base},{eff_model}),got=({req_disp_base},{req_model})"
                )

            if payload.pricing_mode == "token":
                if not payload.price_in_per_1m or not payload.price_out_per_1m:
                    raise ValueError("token_pricing_requires_positive_in_and_out_prices")
                l1_cfg["price_in_per_1m"] = payload.price_in_per_1m
                l1_cfg["price_out_per_1m"] = payload.price_out_per_1m
            else:
                if not payload.fixed_call_cost_usd:
                    raise ValueError("fixed_pricing_requires_positive_fixed_call_cost_usd")
                l1_cfg["fixed_call_cost_usd"] = payload.fixed_call_cost_usd

            if not self._config.l1_base_url_env:
                l1_cfg["base_url"] = req_disp_base
            if not self._config.l1_model_env:
                l1_cfg["model"] = req_model
            l1_cfg["pricing_mode"] = payload.pricing_mode
            l1_cfg["pricing_confirmed_for"] = {
                "base_url": eff_disp_base,
                "model": eff_model,
                "pricing_mode": payload.pricing_mode,
                "target_fingerprint": eff_fp,
            }
            cfg["l1"] = l1_cfg

            conn.execute(
                "UPDATE analysis_queue SET blocked_reason = NULL, blocked_date = NULL, updated_at = ? "
                "WHERE task_type = 'L1' AND status = 'pending' AND blocked_reason = 'l1_pricing_unconfigured'",
                (now_iso,),
            )
            save_system_config_in_conn(conn, cfg, now_iso)
            return cfg
