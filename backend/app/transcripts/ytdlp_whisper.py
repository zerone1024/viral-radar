from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

import httpx

from app.core.safe_media import validate_platform_work_url
from app.transcripts.base import TranscriptExtractionError, TranscriptExtractionResult


class YtDlpWhisperExtractor:
    """Real YouTube transcript extractor:
    1. Validate work_url strictly against YouTube public domain whitelist;
    2. Invoke yt-dlp WITHOUT shell=True and with '--' argument separator into an isolated temp directory;
    3. Transcribe extracted audio via OpenAI Whisper-compatible API (or local whisper CLI);
    4. Always clean up temporary audio files in `finally`.
    """

    def __init__(
        self,
        ytdlp_bin: str = "yt-dlp",
        whisper_api_key: str = "",
        whisper_base_url: str = "https://api.openai.com/v1",
        whisper_model: str = "whisper-1",
        whisper_cli_bin: str = "",
        subprocess_runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        http_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._ytdlp_bin = (ytdlp_bin or "yt-dlp").strip()
        self._whisper_key = (whisper_api_key or "").strip()
        self._whisper_base = (whisper_base_url or "https://api.openai.com/v1").rstrip("/")
        self._whisper_model = (whisper_model or "whisper-1").strip()
        self._whisper_cli = (whisper_cli_bin or "").strip()
        self._run = subprocess_runner
        self._transport = http_transport

    def is_configured(self) -> tuple[bool, str]:
        has_ytdlp = bool(shutil.which(self._ytdlp_bin)) if self._run is subprocess.run else bool(self._ytdlp_bin)
        has_whisper = bool(self._whisper_key) or (
            bool(self._whisper_cli)
            and (bool(shutil.which(self._whisper_cli)) if self._run is subprocess.run else True)
        )
        if not has_ytdlp and not has_whisper:
            return False, "missing_ytdlp_and_whisper"
        if not has_ytdlp:
            return False, "missing_ytdlp"
        if not has_whisper:
            return False, "missing_whisper_api_key_or_cli"
        return True, ""

    def extract(self, platform: str, work_url: str, title: str = "") -> TranscriptExtractionResult:
        if platform != "youtube":
            raise TranscriptExtractionError(f"ytdlp_extractor_only_supports_youtube:{platform}")
        clean_url = validate_platform_work_url("youtube", work_url)

        ok, missing_reason = self.is_configured()
        if not ok:
            raise TranscriptExtractionError(f"youtube_asr_unconfigured:{missing_reason}")

        with tempfile.TemporaryDirectory(prefix="viral_radar_yt_") as tmp_dir:
            out_tpl = str(Path(tmp_dir) / "audio.%(ext)s")
            cmd = [
                self._ytdlp_bin,
                "--no-playlist",
                "--no-exec",
                "--max-filesize",
                "80M",
                "-f",
                "bestaudio/best",
                "-o",
                out_tpl,
                "--",
                clean_url,
            ]
            proc = self._run(
                cmd,
                shell=False,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if proc.returncode != 0:
                err_tail = (proc.stderr or proc.stdout or "")[-240:].strip()
                raise TranscriptExtractionError(f"ytdlp_exit_{proc.returncode}:{err_tail}")

            files = sorted(p for p in Path(tmp_dir).iterdir() if p.is_file())
            if not files:
                raise TranscriptExtractionError("ytdlp_produced_no_audio_file")
            audio_file = files[0]

            if self._whisper_key:
                with httpx.Client(
                    base_url=self._whisper_base,
                    headers={"Authorization": f"Bearer {self._whisper_key}"},
                    transport=self._transport,
                    timeout=90.0,
                ) as client:
                    with audio_file.open("rb") as fh:
                        resp = client.post(
                            "/audio/transcriptions",
                            data={"model": self._whisper_model, "response_format": "json"},
                            files={"file": (audio_file.name, fh, "audio/mpeg")},
                        )
                    if resp.status_code != 200:
                        raise TranscriptExtractionError(f"whisper_http_{resp.status_code}")
                    payload = resp.json()
                    text = str(payload.get("text") or "").strip()
                    if not text:
                        raise TranscriptExtractionError("whisper_empty_text")
                    return TranscriptExtractionResult(
                        content=text,
                        source="whisper",
                        language=str(payload.get("language") or "zh"),
                        duration_sec=float(payload["duration"]) if payload.get("duration") is not None else None,
                    )

            # Local whisper CLI fallback
            out_txt_dir = Path(tmp_dir) / "whisper_out"
            out_txt_dir.mkdir(parents=True, exist_ok=True)
            w_proc = self._run(
                [
                    self._whisper_cli,
                    "--output_format",
                    "txt",
                    "--output_dir",
                    str(out_txt_dir),
                    "--",
                    str(audio_file),
                ],
                shell=False,
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
            if w_proc.returncode != 0:
                raise TranscriptExtractionError(f"whisper_cli_exit_{w_proc.returncode}")
            txts = list(out_txt_dir.glob("*.txt"))
            if not txts:
                raise TranscriptExtractionError("whisper_cli_no_txt_output")
            text = txts[0].read_text(encoding="utf-8", errors="replace").strip()
            if not text:
                raise TranscriptExtractionError("whisper_cli_empty_text")
            return TranscriptExtractionResult(content=text, source="whisper", language="zh")
