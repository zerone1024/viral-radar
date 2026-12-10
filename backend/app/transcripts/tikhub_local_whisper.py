from __future__ import annotations

import array
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from typing import Any
import wave

import httpx

from app.core.safe_media import (
    MAX_MEDIA_STREAM_BYTES,
    SafeMediaFetcher,
    validate_platform_work_url,
)
from app.transcripts.base import TranscriptExtractionError, TranscriptExtractionResult

_SENSEVOICE_LOCK = threading.Lock()
_SENSEVOICE_RECOGNIZER_CACHE: dict[tuple[str, str, str], Any] = {}
_PUNCT_MODEL_CACHE: dict[str, Any] = {}
_ZH_PUNCT_PROMPT = "以下是普通话视频口播内容，请使用简体中文并正确添加中文标点符号。"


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


def _is_mlx_whisper_binary(exe_path: str) -> bool:
    name = Path(exe_path).name.lower()
    return "mlx_whisper" in name or "mlx-whisper" in name


def _clean_sensevoice_text(raw: str) -> str:
    # Strip any residual special SenseVoice rich-text markers like <|zh|>, <|NEUTRAL|>, <|Speech|>
    cleaned = re.sub(r"<\|[^|>]+\|>", "", raw or "")
    # Collapse spurious spaces between single uppercase ASCII letters (e.g. "A I" -> "AI", "G P T" -> "GPT")
    cleaned = re.sub(
        r"(?<![A-Za-z])([A-Z](?: [A-Z])+)(?![A-Za-z])",
        lambda m: m.group(1).replace(" ", ""),
        cleaned,
    )
    # Remove redundant spaces directly adjacent to CJK characters
    cleaned = re.sub(r"([\u4e00-\u9fff]) +([A-Za-z0-9])", r"\1\2", cleaned)
    cleaned = re.sub(r"([A-Za-z0-9]) +([\u4e00-\u9fff])", r"\1\2", cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned).strip()
    return cleaned


def _load_punct_model(punct_onnx_path: str) -> Any:
    import sherpa_onnx

    with _SENSEVOICE_LOCK:
        punct = _PUNCT_MODEL_CACHE.get(punct_onnx_path)
        if punct is None:
            cfg = sherpa_onnx.OfflinePunctuationConfig(
                model=sherpa_onnx.OfflinePunctuationModelConfig(
                    ct_transformer=punct_onnx_path,
                    num_threads=2,
                    provider="cpu",
                )
            )
            punct = sherpa_onnx.OfflinePunctuation(cfg)
            _PUNCT_MODEL_CACHE[punct_onnx_path] = punct
        return punct


def _discover_punct_model(model_dir: Path) -> str:
    candidates = [
        model_dir / "punct.int8.onnx",
        model_dir.parent / "sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12-int8" / "model.int8.onnx",
        model_dir.parent / "sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12" / "model.onnx",
    ]
    for p in candidates:
        if p.is_file():
            return str(p)
    return ""


def _load_sensevoice_recognizer(model_path: str, tokens_path: str, lang: str) -> Any:
    import sherpa_onnx

    cache_key = (model_path, tokens_path, lang)
    with _SENSEVOICE_LOCK:
        rec = _SENSEVOICE_RECOGNIZER_CACHE.get(cache_key)
        if rec is None:
            num_threads = max(1, min(4, os.cpu_count() or 2))
            rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=model_path,
                tokens=tokens_path,
                num_threads=num_threads,
                language=lang or "auto",
                use_itn=True,
                provider="cpu",
            )
            _SENSEVOICE_RECOGNIZER_CACHE[cache_key] = rec
        return rec


class TikHubLocalWhisperExtractor:
    """Cross-platform Douyin / XHS transcript extractor using TikHub no-watermark direct URL + ffmpeg
    paired with the best available local or cloud ASR backend (in priority order):
      1. Local `sherpa-onnx` SenseVoice + Silero VAD (RECOMMENDED: non-autoregressive, zero repetition
         hallucination, built-in Chinese punctuation & BGM resilience, cross-platform CPU on Win/Mac/Linux)
      2. Apple Silicon `mlx_whisper` CLI (with anti-hallucination flags)
      3. Generic cross-platform `whisper` CLI (with anti-hallucination flags)
      4. OpenAI / SiliconFlow (`FunAudioLLM/SenseVoiceSmall`) / Groq compatible `/audio/transcriptions` API

    Strictly preserves platform URL whitelist, SafeMediaFetcher SSRF & size caps, and `shell=False` subprocess calls.
    """

    def __init__(
        self,
        *,
        tikhub_api_key: str,
        tikhub_base_url: str = "https://api.tikhub.io",
        media_fetcher: SafeMediaFetcher | None = None,
        sensevoice_model_dir: str = "",
        silero_vad_model: str = "",
        mlx_whisper_bin: str = "",
        mlx_whisper_model: str = "mlx-community/whisper-large-v3-turbo",
        whisper_cli_bin: str = "",
        whisper_cli_model: str = "turbo",
        whisper_api_key: str = "",
        whisper_base_url: str = "https://api.openai.com/v1",
        whisper_model: str = "whisper-1",
        ffmpeg_bin: str = "ffmpeg",
        timeout_sec: float = 360.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._tikhub_api_key = (tikhub_api_key or "").strip()
        self._tikhub_base_url = (tikhub_base_url or "https://api.tikhub.io").rstrip("/")
        self._media_fetcher = media_fetcher or SafeMediaFetcher()
        self._sensevoice_model_dir = (sensevoice_model_dir or "").strip()
        self._silero_vad_model = (silero_vad_model or "").strip()
        self._mlx_whisper_bin = (mlx_whisper_bin or "").strip()
        self._mlx_whisper_model = (mlx_whisper_model or "mlx-community/whisper-large-v3-turbo").strip()
        self._whisper_cli_bin = (whisper_cli_bin or "").strip()
        self._whisper_cli_model = (whisper_cli_model or "turbo").strip()
        self._whisper_api_key = (whisper_api_key or "").strip()
        self._whisper_base_url = (whisper_base_url or "https://api.openai.com/v1").rstrip("/")
        self._whisper_model = (whisper_model or "whisper-1").strip()
        self._ffmpeg_bin = (ffmpeg_bin or "ffmpeg").strip()
        self._timeout_sec = timeout_sec
        self._transport = transport

    def _resolve_sensevoice_files(self) -> tuple[str, str, str]:
        if not self._sensevoice_model_dir:
            return "", "", ""
        model_dir = Path(self._sensevoice_model_dir).expanduser()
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
        if self._silero_vad_model:
            vad_candidates.append(Path(self._silero_vad_model).expanduser())
        vad_candidates.extend([model_dir / "silero_vad.onnx", model_dir.parent / "silero_vad.onnx"])
        for vp in vad_candidates:
            if vp.is_file():
                vad_file = str(vp)
                break
        return model_file, str(tokens_file), vad_file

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

    def _transcribe_via_sensevoice(
        self,
        model_path: str,
        tokens_path: str,
        vad_path: str,
        wav_audio: Path,
        lang: str,
    ) -> str:
        """Local cross-platform SenseVoice + Silero VAD via sherpa-onnx (non-autoregressive, zero repetition loop)."""
        try:
            import sherpa_onnx
        except Exception as exc:
            raise TranscriptExtractionError("sherpa_onnx_not_installed") from exc

        with wave.open(str(wav_audio), "rb") as wf:
            sample_rate = wf.getframerate()
            raw = array.array("h")
            raw.frombytes(wf.readframes(wf.getnframes()))
            pad = [0.0] * int(sample_rate * 0.3)
            samples = pad + [s / 32768.0 for s in raw] + pad

        sv_lang = lang if lang in ("zh", "en", "ja", "ko", "yue") else "auto"
        recognizer = _load_sensevoice_recognizer(model_path, tokens_path, sv_lang)

        segments_text: list[str] = []

        def _decode_chunk(chunk_samples: list[float]) -> None:
            if not chunk_samples:
                return
            stream = recognizer.create_stream()
            stream.accept_waveform(sample_rate, chunk_samples)
            recognizer.decode_stream(stream)
            txt = _clean_sensevoice_text(getattr(stream.result, "text", ""))
            if txt:
                segments_text.append(txt)

        if vad_path:
            vad_cfg = sherpa_onnx.VadModelConfig()
            vad_cfg.silero_vad.model = vad_path
            vad_cfg.silero_vad.threshold = 0.35
            vad_cfg.silero_vad.min_silence_duration = 0.45
            vad_cfg.silero_vad.min_speech_duration = 0.15
            vad_cfg.silero_vad.max_speech_duration = 25.0
            vad_cfg.sample_rate = sample_rate
            vad_cfg.num_threads = 1
            vad = sherpa_onnx.VoiceActivityDetector(vad_cfg, buffer_size_in_seconds=120)

            window_size = int(vad_cfg.silero_vad.window_size)
            for idx in range(0, len(samples), window_size):
                frame = samples[idx : idx + window_size]
                if len(frame) < window_size:
                    frame = frame + [0.0] * (window_size - len(frame))
                vad.accept_waveform(frame)
                while not vad.empty():
                    seg = vad.front
                    _decode_chunk(list(seg.samples))
                    vad.pop()
            vad.flush()
            while not vad.empty():
                seg = vad.front
                _decode_chunk(list(seg.samples))
                vad.pop()
        else:
            # Fixed 25-second non-overlapping windows when silero_vad.onnx is not present
            chunk_len = sample_rate * 25
            for idx in range(0, len(samples), chunk_len):
                _decode_chunk(samples[idx : idx + chunk_len])

        # Fallback: if VAD threshold filtered everything out on a quiet track, decode fixed windows directly
        if not segments_text and vad_path:
            chunk_len = sample_rate * 25
            for idx in range(0, len(samples), chunk_len):
                _decode_chunk(samples[idx : idx + chunk_len])

        punct_path = _discover_punct_model(Path(model_path).parent)
        if punct_path and segments_text:
            try:
                punct_engine = _load_punct_model(punct_path)
                punctuated: list[str] = []
                for seg_txt in segments_text:
                    # Feed segments in <= 300-char slices so CT-Transformer stays well within its max token window
                    if len(seg_txt) <= 300:
                        punctuated.append(punct_engine.add_punctuation(seg_txt).strip())
                    else:
                        pieces = [seg_txt[i : i + 260] for i in range(0, len(seg_txt), 260)]
                        punctuated.append("".join(punct_engine.add_punctuation(p).strip() for p in pieces))
                segments_text = [s for s in punctuated if s]
            except Exception:
                pass

        return "\n".join(segments_text).strip()

    def _transcribe_via_mlx_cli(self, whisper_exe: str, wav_audio: Path, tmp_path: Path, lang: str, env: dict[str, str]) -> str:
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
            "--condition-on-previous-text",
            "False",
            "--compression-ratio-threshold",
            "2.0",
            "--no-speech-threshold",
            "0.6",
            "--verbose",
            "False",
        ]
        if lang == "zh":
            cmd.extend(["--initial-prompt", _ZH_PUNCT_PROMPT])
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
        return out_txt.read_text(encoding="utf-8", errors="replace").strip()

    def _transcribe_via_generic_cli(self, whisper_exe: str, wav_audio: Path, tmp_path: Path, lang: str, env: dict[str, str]) -> str:
        """Cross-platform `openai-whisper` CLI (Windows / Linux / Intel macOS) with anti-hallucination flags."""
        cmd = [
            whisper_exe,
            str(wav_audio),
            "--model",
            self._whisper_cli_model,
            "--output_dir",
            str(tmp_path),
            "--output_format",
            "txt",
            "--language",
            lang,
            "--condition_on_previous_text",
            "False",
            "--compression_ratio_threshold",
            "2.0",
            "--no_speech_threshold",
            "0.6",
            "--verbose",
            "False",
        ]
        if lang == "zh":
            cmd.extend(["--initial_prompt", _ZH_PUNCT_PROMPT])
        ws_res = subprocess.run(
            cmd,
            shell=False,
            env=env,
            capture_output=True,
            text=True,
            timeout=int(self._timeout_sec),
        )
        if ws_res.returncode != 0:
            raise TranscriptExtractionError(f"whisper_cli_failed:{(ws_res.stderr or ws_res.stdout or '')[-300:]}")
        candidates = [tmp_path / f"{wav_audio.stem}.txt", tmp_path / "transcript.txt"] + sorted(tmp_path.glob("*.txt"))
        for cand in candidates:
            if cand.is_file():
                text = cand.read_text(encoding="utf-8", errors="replace").strip()
                if text:
                    return text
        raise TranscriptExtractionError("whisper_cli_missing_output_txt")

    def _transcribe_via_api(self, audio_path: Path, lang: str) -> str:
        """OpenAI / SiliconFlow (`FunAudioLLM/SenseVoiceSmall`) / Groq compatible `/audio/transcriptions` endpoint."""
        if not self._whisper_api_key:
            raise TranscriptExtractionError("whisper_api_key_unconfigured")
        endpoint = f"{self._whisper_base_url}/audio/transcriptions"
        mime = "audio/wav" if audio_path.suffix.lower() == ".wav" else "video/mp4"
        with httpx.Client(transport=self._transport, timeout=180.0) as client:
            with audio_path.open("rb") as fh:
                resp = client.post(
                    endpoint,
                    headers={"Authorization": f"Bearer {self._whisper_api_key}"},
                    data={"model": self._whisper_model, "language": lang},
                    files={"file": (audio_path.name, fh, mime)},
                )
        if resp.status_code != 200:
            raise TranscriptExtractionError(f"whisper_api_http_{resp.status_code}")
        ct = (resp.headers.get("content-type") or "").lower()
        if "json" in ct:
            data = resp.json()
            text = str(data.get("text") or "").strip() if isinstance(data, dict) else ""
        else:
            text = resp.text.strip()
        if not text:
            raise TranscriptExtractionError("whisper_api_empty_transcript")
        return text

    def _select_backend(self, env: dict[str, str]) -> tuple[str, Any]:
        model_file, tokens_file, vad_file = self._resolve_sensevoice_files()
        if model_file and tokens_file:
            try:
                import sherpa_onnx  # noqa: F401
                return "sensevoice", (model_file, tokens_file, vad_file)
            except Exception:
                pass
        path_env = env.get("PATH")
        if self._mlx_whisper_bin:
            mlx_exe = shutil.which(self._mlx_whisper_bin, path=path_env)
            if mlx_exe:
                return "mlx_cli", mlx_exe
        if self._whisper_cli_bin:
            cli_exe = shutil.which(self._whisper_cli_bin, path=path_env)
            if cli_exe:
                return ("mlx_cli" if _is_mlx_whisper_binary(cli_exe) else "generic_cli"), cli_exe
        if self._whisper_api_key:
            return "whisper_api", ""
        raise TranscriptExtractionError("whisper_backend_unconfigured")

    def extract(
        self,
        platform: str,
        work_url: str,
        title: str = "",
        platform_work_id: str = "",
    ) -> TranscriptExtractionResult:
        clean_url = validate_platform_work_url(platform, work_url)
        env = _build_subprocess_env()
        backend_kind, backend_target = self._select_backend(env)
        ffmpeg_exe = shutil.which(self._ffmpeg_bin, path=env.get("PATH"))
        if backend_kind in ("sensevoice", "mlx_cli", "generic_cli") and not ffmpeg_exe:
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

        lang = "zh" if platform in ("douyin", "xhs") else "en"
        with tempfile.TemporaryDirectory(prefix="viral_radar_asr_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            raw_media = tmp_path / "input.mp4"
            raw_media.write_bytes(media_bytes)

            audio_input = raw_media
            if ffmpeg_exe:
                wav_audio = tmp_path / "audio.wav"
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
                audio_input = wav_audio

            if backend_kind == "sensevoice":
                model_file, tokens_file, vad_file = backend_target
                content = self._transcribe_via_sensevoice(model_file, tokens_file, vad_file, audio_input, lang)
            elif backend_kind == "mlx_cli":
                content = self._transcribe_via_mlx_cli(str(backend_target), audio_input, tmp_path, lang, env)
            elif backend_kind == "generic_cli":
                content = self._transcribe_via_generic_cli(str(backend_target), audio_input, tmp_path, lang, env)
            else:
                content = self._transcribe_via_api(audio_input, lang)

            if not content:
                raise TranscriptExtractionError("whisper_empty_transcript")

            return TranscriptExtractionResult(
                content=content,
                source="whisper",
                language=lang,
                duration_sec=duration_sec,
            )
