from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from app.core.url_safety import extract_secrets_from_url, is_real_configured_endpoint_url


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

URL_ENV_KEYS: tuple[str, ...] = (
    "TIKHUB_BASE_URL",
    "L1_BASE_URL",
    "QUSHUIYIN_API_URL",
    "DASHSCOPE_BASE_URL",
    "WHISPER_BASE_URL",
    "L2_LLM_BASE_URL",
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

    # Transcript channel (auto | mock | live) — [P1-09] qushuiyin_api_url defaults to "" (never placeholder .example!)
    transcript_mode: str = "auto"
    qushuiyin_api_key: str = ""
    qushuiyin_api_url: str = ""
    dashscope_api_key: str = ""
    dashscope_base_url: str = "https://dashscope.aliyuncs.com/api/v1"
    dashscope_asr_model: str = "qwen3-asr-flash-filetrans"
    ytdlp_bin: str = "yt-dlp"
    whisper_api_key: str = ""
    whisper_base_url: str = "https://api.openai.com/v1"
    whisper_model: str = "whisper-1"
    whisper_cli_bin: str = ""
    whisper_cli_model: str = "turbo"
    mlx_whisper_bin: str = ""
    mlx_whisper_model: str = "mlx-community/whisper-large-v3-turbo"
    sensevoice_model_dir: str = ""
    silero_vad_model: str = ""
    ffmpeg_bin: str = "ffmpeg"
    transcript_llm_proofread: bool = False

    # L2 external / optional inline runner env
    l2_inline_auto_run: bool = False
    l2_llm_api_key: str = ""
    l2_llm_base_url: str = "https://api.deepseek.com/v1"
    l2_llm_model: str = "deepseek-v4-pro"
    openai_api_key: str = ""

    # Runtime worker switches (useful for controlled unit tests)
    enable_background_workers: bool = True
    enable_scheduler: bool = True
    enable_lease_reaper: bool = True
    # Local desktop TUN Fake-IP proxy compatibility (default False for strict public-only production SSRF guard)
    allow_fake_ip_proxy: bool = False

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
            qushuiyin_api_url=(e.get("QUSHUIYIN_API_URL", "") or "").strip(),
            dashscope_api_key=(e.get("DASHSCOPE_API_KEY", "") or "").strip(),
            dashscope_base_url=(e.get("DASHSCOPE_BASE_URL", "https://dashscope.aliyuncs.com/api/v1") or "https://dashscope.aliyuncs.com/api/v1").strip().rstrip("/"),
            dashscope_asr_model=(e.get("DASHSCOPE_ASR_MODEL", "qwen3-asr-flash-filetrans") or "qwen3-asr-flash-filetrans").strip(),
            ytdlp_bin=(e.get("YTDLP_BIN", "yt-dlp") or "yt-dlp").strip(),
            whisper_api_key=(e.get("WHISPER_API_KEY", "") or "").strip(),
            whisper_base_url=(e.get("WHISPER_BASE_URL", "https://api.openai.com/v1") or "https://api.openai.com/v1").strip().rstrip("/"),
            whisper_model=(e.get("WHISPER_MODEL", "whisper-1") or "whisper-1").strip(),
            whisper_cli_bin=(e.get("WHISPER_CLI_BIN", "") or "").strip(),
            whisper_cli_model=(e.get("WHISPER_CLI_MODEL", "turbo") or "turbo").strip(),
            mlx_whisper_bin=(e.get("MLX_WHISPER_BIN", "") or "").strip(),
            mlx_whisper_model=(
                e.get("MLX_WHISPER_MODEL", "mlx-community/whisper-large-v3-turbo")
                or "mlx-community/whisper-large-v3-turbo"
            ).strip(),
            sensevoice_model_dir=(e.get("SENSEVOICE_MODEL_DIR", "") or "").strip(),
            silero_vad_model=(e.get("SILERO_VAD_MODEL", "") or "").strip(),
            ffmpeg_bin=(e.get("FFMPEG_BIN", "ffmpeg") or "ffmpeg").strip(),
            transcript_llm_proofread=_parse_bool(e.get("TRANSCRIPT_LLM_PROOFREAD"), False),
            l2_inline_auto_run=_parse_bool(e.get("L2_INLINE_AUTO_RUN"), False),
            l2_llm_api_key=(e.get("L2_LLM_API_KEY", "") or "").strip(),
            l2_llm_base_url=(e.get("L2_LLM_BASE_URL", "https://api.deepseek.com/v1") or "https://api.deepseek.com/v1").strip().rstrip("/"),
            l2_llm_model=(e.get("L2_LLM_MODEL", "deepseek-v4-pro") or "deepseek-v4-pro").strip(),
            openai_api_key=(e.get("OPENAI_API_KEY", "") or "").strip(),
            enable_background_workers=_parse_bool(e.get("ENABLE_BACKGROUND_WORKERS"), True),
            enable_scheduler=_parse_bool(e.get("ENABLE_SCHEDULER"), True),
            enable_lease_reaper=_parse_bool(e.get("ENABLE_LEASE_REAPER"), True),
            allow_fake_ip_proxy=_parse_bool(e.get("ALLOW_FAKE_IP_PROXY"), False),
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

    @property
    def effective_l2_api_key(self) -> str:
        return self.l2_llm_api_key or self.deepseek_api_key or self.llm_api_key or self.openai_api_key

    def is_qushuiyin_url_ready(self) -> bool:
        return is_real_configured_endpoint_url(self.qushuiyin_api_url)

    def is_tikhub_dashscope_ready(self) -> bool:
        """Commercial-grade cloud ASR readiness: TikHub no-watermark direct URL + Alibaba Bailian DashScope
        (`qwen3-asr-flash-filetrans` / `paraformer-v2`), requiring zero separate watermark service or local GPU.
        """
        return bool(self.tikhub_api_key) and bool(self.dashscope_api_key)

    def resolve_sensevoice_paths(self) -> tuple[str, str, str]:
        """Return (model_onnx_path, tokens_txt_path, silero_vad_onnx_path_or_empty) when SENSEVOICE_MODEL_DIR is valid."""
        raw_dir = (self.sensevoice_model_dir or "").strip()
        if not raw_dir:
            return "", "", ""
        model_dir = Path(raw_dir).expanduser()
        if not model_dir.is_dir():
            return "", "", ""
        model_file = ""
        for cand in ("model.int8.onnx", "model.onnx"):
            p = model_dir / cand
            if p.is_file():
                model_file = str(p)
                break
        tokens_file = model_dir / "tokens.txt"
        if not model_file or not tokens_file.is_file():
            return "", "", ""

        vad_file = ""
        vad_candidates: list[Path] = []
        if self.silero_vad_model:
            vad_candidates.append(Path(self.silero_vad_model).expanduser())
        vad_candidates.extend([model_dir / "silero_vad.onnx", model_dir.parent / "silero_vad.onnx"])
        for vp in vad_candidates:
            if vp.is_file():
                vad_file = str(vp)
                break
        return model_file, str(tokens_file), vad_file

    def is_sensevoice_ready(self) -> bool:
        model_file, tokens_file, _vad = self.resolve_sensevoice_paths()
        if not model_file or not tokens_file:
            return False
        try:
            import sherpa_onnx  # noqa: F401
        except Exception:
            return False
        extra_path = os.pathsep.join(
            [str(Path.home() / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin", os.environ.get("PATH", "")]
        )
        return bool(shutil.which(self.ffmpeg_bin, path=extra_path))

    def is_tikhub_local_whisper_ready(self) -> bool:
        """Cross-platform TikHub direct URL + ASR readiness:
        Requires TIKHUB_API_KEY plus any explicitly configured local/cloud ASR backend:
        - Recommended Cross-platform Local Chinese/Multi-lang: SENSEVOICE_MODEL_DIR (sherpa-onnx SenseVoice + Silero VAD) + ffmpeg
        - macOS Apple Silicon CLI: MLX_WHISPER_BIN + ffmpeg
        - Windows/Linux/macOS CLI: WHISPER_CLI_BIN + ffmpeg
        - Cross-platform / Docker Cloud API: WHISPER_API_KEY (SiliconFlow SenseVoice / OpenAI / Groq compatible)
        """
        if not self.tikhub_api_key:
            return False
        if self.is_sensevoice_ready():
            return True
        extra_path = os.pathsep.join(
            [str(Path.home() / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin", os.environ.get("PATH", "")]
        )
        has_ffmpeg = bool(shutil.which(self.ffmpeg_bin, path=extra_path))
        if self.mlx_whisper_bin and shutil.which(self.mlx_whisper_bin, path=extra_path) and has_ffmpeg:
            return True
        if self.whisper_cli_bin and shutil.which(self.whisper_cli_bin, path=extra_path) and has_ffmpeg:
            return True
        if self.whisper_api_key:
            return True
        return False

    def check_douyin_xhs_asr_readiness(self) -> tuple[bool, list[str]]:
        """[P1-09] Require non-placeholder QUSHUIYIN_API_URL + QUSHUIYIN_API_KEY + DASHSCOPE_API_KEY."""
        missing: list[str] = []
        if not self.qushuiyin_api_key:
            missing.append("QUSHUIYIN_API_KEY")
        if not self.is_qushuiyin_url_ready():
            missing.append("QUSHUIYIN_API_URL")
        if not self.dashscope_api_key:
            missing.append("DASHSCOPE_API_KEY")
        return len(missing) == 0, missing

    def check_youtube_asr_readiness(self) -> tuple[bool, str]:
        has_ytdlp = bool(shutil.which(self.ytdlp_bin))
        has_whisper = bool(self.whisper_api_key) or (
            bool(self.whisper_cli_bin) and bool(shutil.which(self.whisper_cli_bin))
        )
        if not has_ytdlp and not has_whisper:
            return False, "missing_ytdlp_and_whisper"
        if not has_ytdlp:
            return False, "missing_ytdlp"
        if not has_whisper:
            return False, "missing_whisper_api_key_or_cli"
        return True, ""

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
        # Extract any credentials embedded in URL fields or URL env vars ([P0-11])
        for url_val in (
            self.tikhub_base_url,
            self.l1_base_url_env,
            self.qushuiyin_api_url,
            self.dashscope_base_url,
            self.whisper_base_url,
        ):
            candidates.extend(extract_secrets_from_url(url_val))

        for k in SENSITIVE_ENV_KEYS:
            v = os.environ.get(k, "").strip()
            if v:
                candidates.append(v)
        for uk in URL_ENV_KEYS:
            uv = os.environ.get(uk, "").strip()
            if uv:
                candidates.extend(extract_secrets_from_url(uv))

        uniq = sorted({v for v in candidates if v and len(v) >= 4}, key=len, reverse=True)
        return uniq
