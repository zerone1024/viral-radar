from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any

import httpx

from app.core.safe_media import (
    MAX_MEDIA_STREAM_BYTES,
    SafeMediaFetcher,
    validate_platform_work_url,
)
from app.transcripts.base import TranscriptExtractionError, TranscriptExtractionResult


def _extract_douyin_aweme_id(platform_work_id: str, work_url: str) -> str:
    raw = (platform_work_id or "").strip()
    if raw.isdigit():
        return raw
    m = re.search(r"/(?:video|note)/(\d+)", work_url or "")
    if m:
        return m.group(1)
    return raw


def _collect_douyin_media_urls(aweme_detail: dict[str, Any]) -> tuple[list[str], float | None]:
    video = aweme_detail.get("video") or {}
    duration_ms = video.get("duration")
    duration_sec = round(float(duration_ms) / 1000.0, 2) if isinstance(duration_ms, (int, float)) and duration_ms > 0 else None

    urls: list[str] = []
    for key in ("play_addr", "play_addr_h264", "play_addr_265", "download_addr"):
        addr = video.get(key) or {}
        for u in addr.get("url_list") or []:
            s = str(u or "").strip()
            if s and s.startswith(("http://", "https://")) and s not in urls:
                urls.append(s)

    # Fallback to music track only if no video stream URL exists
    if not urls:
        music_urls = ((aweme_detail.get("music") or {}).get("play_url") or {}).get("url_list") or []
        for u in music_urls:
            s = str(u or "").strip()
            if s and s.startswith(("http://", "https://")) and s not in urls:
                urls.append(s)
    return urls, duration_sec


def _collect_xhs_media_urls(note_data: dict[str, Any]) -> tuple[list[str], float | None]:
    video = note_data.get("video") or {}
    duration = video.get("duration") or (video.get("capa") or {}).get("duration")
    duration_sec = round(float(duration), 2) if isinstance(duration, (int, float)) and duration > 0 else None
    stream = (video.get("media") or {}).get("stream") or {}
    urls: list[str] = []
    for codec in ("h264", "h265", "av1"):
        for item in stream.get(codec) or []:
            if not isinstance(item, dict):
                continue
            for cand in [item.get("master_url"), *(item.get("backup_urls") or [])]:
                s = str(cand or "").strip()
                if s and s.startswith(("http://", "https://")) and s not in urls:
                    urls.append(s)
    return urls, duration_sec


def _build_subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    extra_dirs = [
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    current = env.get("PATH", "")
    parts = [d for d in extra_dirs if d and d not in current.split(os.pathsep)]
    if parts:
        env["PATH"] = os.pathsep.join(parts + ([current] if current else []))
    return env


class TikHubLocalWhisperExtractor:
    """Douyin / XHS transcript extractor using TikHub no-watermark direct URL + ffmpeg + local mlx_whisper.
    Strictly preserves platform URL whitelist, SafeMediaFetcher SSRF & size caps, and `shell=False` subprocess calls.
    """

    def __init__(
        self,
        *,
        tikhub_api_key: str,
        tikhub_base_url: str = "https://api.tikhub.io",
        media_fetcher: SafeMediaFetcher | None = None,
        mlx_whisper_bin: str = "mlx_whisper",
        mlx_whisper_model: str = "mlx-community/whisper-large-v3-turbo",
        ffmpeg_bin: str = "ffmpeg",
        timeout_sec: float = 360.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._tikhub_api_key = (tikhub_api_key or "").strip()
        self._tikhub_base_url = (tikhub_base_url or "https://api.tikhub.io").rstrip("/")
        self._media_fetcher = media_fetcher or SafeMediaFetcher()
        self._mlx_whisper_bin = (mlx_whisper_bin or "").strip()
        self._mlx_whisper_model = (mlx_whisper_model or "mlx-community/whisper-large-v3-turbo").strip()
        self._ffmpeg_bin = (ffmpeg_bin or "ffmpeg").strip()
        self._timeout_sec = timeout_sec
        self._transport = transport

    def _resolve_media_urls(self, platform: str, platform_work_id: str, work_url: str) -> tuple[list[str], float | None]:
        if not self._tikhub_api_key:
            raise TranscriptExtractionError("tikhub_api_key_unconfigured")

        headers = {
            "Authorization": f"Bearer {self._tikhub_api_key}",
            "Accept": "application/json",
        }
        with httpx.Client(base_url=self._tikhub_base_url, headers=headers, transport=self._transport, timeout=25.0) as client:
            if platform == "douyin":
                aweme_id = _extract_douyin_aweme_id(platform_work_id, work_url)
                if not aweme_id:
                    raise TranscriptExtractionError("douyin_missing_aweme_id")
                resp = client.get("/api/v1/douyin/app/v3/fetch_one_video", params={"aweme_id": aweme_id})
                if resp.status_code != 200:
                    raise TranscriptExtractionError(f"tikhub_douyin_video_http_{resp.status_code}")
                payload = resp.json()
                detail = (payload.get("data") or {}).get("aweme_detail") or {}
                urls, dur = _collect_douyin_media_urls(detail)
                if not urls:
                    raise TranscriptExtractionError("douyin_no_media_play_url")
                return urls, dur

            if platform == "xhs":
                note_id = (platform_work_id or "").strip()
                if not note_id:
                    raise TranscriptExtractionError("xhs_missing_note_id")
                resp = client.get("/api/v1/xiaohongshu/app_v2/get_note_info", params={"note_id": note_id})
                if resp.status_code != 200:
                    raise TranscriptExtractionError(f"tikhub_xhs_note_http_{resp.status_code}")
                payload = resp.json()
                data = payload.get("data") or {}
                note = data.get("note") if isinstance(data.get("note"), dict) else data
                urls, dur = _collect_xhs_media_urls(note if isinstance(note, dict) else {})
                if not urls:
                    raise TranscriptExtractionError("xhs_no_video_stream_url")
                return urls, dur

            raise TranscriptExtractionError(f"unsupported_platform:{platform}")

    def extract(
        self,
        platform: str,
        work_url: str,
        title: str = "",
        platform_work_id: str = "",
    ) -> TranscriptExtractionResult:
        clean_url = validate_platform_work_url(platform, work_url)
        env = _build_subprocess_env()
        whisper_exe = shutil.which(self._mlx_whisper_bin, path=env.get("PATH"))
        if not whisper_exe:
            raise TranscriptExtractionError("mlx_whisper_not_found")
        ffmpeg_exe = shutil.which(self._ffmpeg_bin, path=env.get("PATH"))
        if not ffmpeg_exe:
            raise TranscriptExtractionError("ffmpeg_not_found")

        media_urls, duration_sec = self._resolve_media_urls(platform, platform_work_id, clean_url)

        media_bytes: bytes | None = None
        last_err: Exception | None = None
        for cand_url in media_urls:
            try:
                raw, _ct = self._media_fetcher.fetch_bytes(
                    cand_url,
                    max_bytes=MAX_MEDIA_STREAM_BYTES,
                    total_deadline_sec=90.0,
                    headers={
                        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
                        "Referer": "https://www.douyin.com/" if platform == "douyin" else "https://www.xiaohongshu.com/",
                    },
                )
                if raw:
                    media_bytes = raw
                    break
            except Exception as exc:
                last_err = exc

        if not media_bytes:
            raise TranscriptExtractionError(f"media_download_failed:{type(last_err).__name__ if last_err else 'empty'}")

        with tempfile.TemporaryDirectory(prefix="viral_radar_mlx_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            raw_media = tmp_path / "input.mp4"
            wav_audio = tmp_path / "audio.wav"
            raw_media.write_bytes(media_bytes)

            ff_res = subprocess.run(
                [
                    ffmpeg_exe,
                    "-y",
                    "-i",
                    str(raw_media),
                    "-vn",
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    "-f",
                    "wav",
                    str(wav_audio),
                ],
                shell=False,
                env=env,
                capture_output=True,
                text=True,
                timeout=90,
            )
            if ff_res.returncode != 0 or not wav_audio.is_file() or wav_audio.stat().st_size == 0:
                raise TranscriptExtractionError(f"ffmpeg_extract_audio_failed:{(ff_res.stderr or '')[-240:]}")

            lang = "zh" if platform in ("douyin", "xhs") else "en"
            cmd = [
                whisper_exe,
                str(wav_audio),
                "--model",
                self._mlx_whisper_model,
                "--output-dir",
                str(tmp_path),
                "--output-name",
                "transcript",
                "--output-format",
                "txt",
                "--language",
                lang,
                "--verbose",
                "False",
            ]
            ws_res = subprocess.run(
                cmd,
                shell=False,
                env=env,
                capture_output=True,
                text=True,
                timeout=int(self._timeout_sec),
            )
            if ws_res.returncode != 0:
                raise TranscriptExtractionError(f"mlx_whisper_failed:{(ws_res.stderr or ws_res.stdout or '')[-300:]}")

            out_txt = tmp_path / "transcript.txt"
            if not out_txt.is_file():
                raise TranscriptExtractionError("mlx_whisper_missing_output_txt")
            content = out_txt.read_text(encoding="utf-8", errors="replace").strip()
            if not content:
                raise TranscriptExtractionError("mlx_whisper_empty_transcript")

            return TranscriptExtractionResult(
                content=content,
                source="whisper",
                language=lang,
                duration_sec=duration_sec,
            )
