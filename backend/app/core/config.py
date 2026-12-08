from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping


SENSITIVE_ENV_KEYS: tuple[str, ...] = (
    "TIKHUB_API_KEY",
    "DEEPSEEK_API_KEY",
    "LLM_API_KEY",
    "L2_LLM_API_KEY",
    "WORKER_API_TOKEN",
    "QUSHUIYIN_API_KEY",
    "DASHSCOPE_API_KEY",
    "WHISPER_API_KEY",
    "OPENAI_API_KEY",
    "BASIC_AUTH_PASS",
    "BASIC_AUTH_HASH",
)


def _parse_bool(val: str | None, default: bool = False) -> bool:
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class AppConfig:
    data_dir: Path = field(default_factory=lambda: Path("./data"))
    log_level: str = "INFO"

    # Auth
    worker_api_token: str = ""
    backend_basic_auth_enabled: bool = False
    basic_auth_user: str = "admin"
    basic_auth_pass: str = ""
    basic_auth_hash: str = ""

    # Collector channel (auto | mock | live)
    collector_mode: str = "auto"
    tikhub_api_key: str = ""
    tikhub_base_url: str = "https://api.tikhub.io"

    # L1 channel (auto | mock | live)
    l1_mode: str = "auto"
    deepseek_api_key: str = ""
    llm_api_key: str = ""
    l1_base_url_env: str = ""
    l1_model_env: str = ""

    # Transcript channel (auto | mock | live)
    transcript_mode: str = "auto"
    qushuiyin_api_key: str = ""
    qushuiyin_api_url: str = "https://api.qushuiyin.example/v1/parse"
    dashscope_api_key: str = ""
    dashscope_base_url: str = "https://dashscope.aliyuncs.com/api/v1"
    ytdlp_bin: str = "yt-dlp"
    whisper_api_key: str = ""
    whisper_base_url: str = "https://api.openai.com/v1"
    whisper_model: str = "whisper-1"
    whisper_cli_bin: str = ""

    # L2 external reference env
    l2_llm_api_key: str = ""
    openai_api_key: str = ""

    # Runtime worker switches (useful for controlled unit tests)
    enable_background_workers: bool = True
    enable_scheduler: bool = True
    enable_lease_reaper: bool = True

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "AppConfig":
        e = os.environ if env is None else env
        data_dir = Path(e.get("DATA_DIR", "./data")).expanduser().resolve()
        collector_mode = (e.get("COLLECTOR_MODE", "auto") or "auto").strip().lower()
        if collector_mode not in ("auto", "mock", "live"):
            collector_mode = "auto"
        l1_mode = (e.get("L1_MODE", "auto") or "auto").strip().lower()
        if l1_mode not in ("auto", "mock", "live"):
            l1_mode = "auto"
        transcript_mode = (e.get("TRANSCRIPT_MODE", "auto") or "auto").strip().lower()
        if transcript_mode not in ("auto", "mock", "live"):
            transcript_mode = "auto"

        return cls(
            data_dir=data_dir,
            log_level=(e.get("LOG_LEVEL", "INFO") or "INFO").strip().upper(),
            worker_api_token=(e.get("WORKER_API_TOKEN", "") or "").strip(),
            backend_basic_auth_enabled=_parse_bool(e.get("BACKEND_BASIC_AUTH_ENABLED"), False),
            basic_auth_user=(e.get("BASIC_AUTH_USER", "admin") or "admin").strip(),
            basic_auth_pass=(e.get("BASIC_AUTH_PASS", "") or "").strip(),
            basic_auth_hash=(e.get("BASIC_AUTH_HASH", "") or "").strip(),
            collector_mode=collector_mode,
            tikhub_api_key=(e.get("TIKHUB_API_KEY", "") or "").strip(),
            tikhub_base_url=(e.get("TIKHUB_BASE_URL", "https://api.tikhub.io") or "https://api.tikhub.io").strip().rstrip("/"),
            l1_mode=l1_mode,
            deepseek_api_key=(e.get("DEEPSEEK_API_KEY", "") or "").strip(),
            llm_api_key=(e.get("LLM_API_KEY", "") or "").strip(),
            l1_base_url_env=(e.get("L1_BASE_URL", "") or "").strip().rstrip("/"),
            l1_model_env=(e.get("L1_MODEL", "") or "").strip(),
            transcript_mode=transcript_mode,
            qushuiyin_api_key=(e.get("QUSHUIYIN_API_KEY", "") or "").strip(),
            qushuiyin_api_url=(e.get("QUSHUIYIN_API_URL", "https://api.qushuiyin.example/v1/parse") or "").strip(),
            dashscope_api_key=(e.get("DASHSCOPE_API_KEY", "") or "").strip(),
            dashscope_base_url=(e.get("DASHSCOPE_BASE_URL", "https://dashscope.aliyuncs.com/api/v1") or "").strip().rstrip("/"),
            ytdlp_bin=(e.get("YTDLP_BIN", "yt-dlp") or "yt-dlp").strip(),
            whisper_api_key=(e.get("WHISPER_API_KEY", "") or "").strip(),
            whisper_base_url=(e.get("WHISPER_BASE_URL", "https://api.openai.com/v1") or "https://api.openai.com/v1").strip().rstrip("/"),
            whisper_model=(e.get("WHISPER_MODEL", "whisper-1") or "whisper-1").strip(),
            whisper_cli_bin=(e.get("WHISPER_CLI_BIN", "") or "").strip(),
            l2_llm_api_key=(e.get("L2_LLM_API_KEY", "") or "").strip(),
            openai_api_key=(e.get("OPENAI_API_KEY", "") or "").strip(),
            enable_background_workers=_parse_bool(e.get("ENABLE_BACKGROUND_WORKERS"), True),
            enable_scheduler=_parse_bool(e.get("ENABLE_SCHEDULER"), True),
            enable_lease_reaper=_parse_bool(e.get("ENABLE_LEASE_REAPER"), True),
        )

    @property
    def db_path(self) -> Path:
        return self.data_dir / "viral_radar.db"

    @property
    def covers_dir(self) -> Path:
        return self.data_dir / "covers"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def effective_l1_api_key(self) -> str:
        return self.deepseek_api_key or self.llm_api_key

    def effective_collector_driver(self) -> str:
        if self.collector_mode == "mock":
            return "mock"
        if self.collector_mode == "live":
            return "tikhub"
        return "tikhub" if bool(self.tikhub_api_key) else "mock"

    def effective_l1_driver(self) -> str:
        if self.l1_mode == "mock":
            return "mock"
        if self.l1_mode == "live":
            return "openai"
        return "openai" if bool(self.effective_l1_api_key) else "mock"

    def secret_values(self) -> list[str]:
        candidates = [
            self.tikhub_api_key,
            self.deepseek_api_key,
            self.llm_api_key,
            self.l2_llm_api_key,
            self.worker_api_token,
            self.qushuiyin_api_key,
            self.dashscope_api_key,
            self.whisper_api_key,
            self.openai_api_key,
            self.basic_auth_pass,
            self.basic_auth_hash,
        ]
        # Also pick up any current os.environ values for SENSITIVE_ENV_KEYS
        for k in SENSITIVE_ENV_KEYS:
            v = os.environ.get(k, "").strip()
            if v:
                candidates.append(v)
        # Sort longest first so partial substrings do not leave prefix/suffix leaks
        uniq = sorted({v for v in candidates if v and len(v) >= 4}, key=len, reverse=True)
        return uniq
