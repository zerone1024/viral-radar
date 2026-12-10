from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from app.core.safe_media import (
    MAX_MEDIA_STREAM_BYTES,
    MAX_TRANSCRIPT_RESULT_BYTES,
    MAX_VENDOR_UPLOAD_RESP_BYTES,
    MediaTimeoutError,
    MediaTooLargeError,
    SSRFBlockedError,
    SafeMediaError,
    SafeMediaFetcher,
    validate_platform_work_url,
)
from app.transcripts.base import TranscriptExtractionError, TranscriptExtractionResult
from app.transcripts.tikhub_local_whisper import (
    _build_subprocess_env,
    _collect_douyin_media_urls,
    _collect_xhs_media_urls,
    _extract_douyin_aweme_id,
)

DEFAULT_DASHSCOPE_VENDOR_SUFFIXES: tuple[str, ...] = ("aliyuncs.com",)


class TikHubDashScopeExtractor:
    """Commercial-grade cloud ASR extractor for Douyin / XHS using:
    1. TikHub API to fetch real no-watermark video/audio stream URL (no separate watermark API required);
    2. SafeMediaFetcher to download media (optional local ffmpeg transcode to compact 16kHz mono MP3);
    3. Alibaba Cloud Bailian (DashScope) temporary OSS upload (`/uploads` + `X-DashScope-OssResourceResolve: enable`);
    4. Async transcription via `qwen3-asr-flash-filetrans` (default flagship LLM-ASR) or `paraformer-v2`.
    """

    def __init__(
        self,
        *,
        tikhub_api_key: str,
        dashscope_api_key: str,
        tikhub_base_url: str = "https://api.tikhub.io",
        dashscope_base_url: str = "https://dashscope.aliyuncs.com/api/v1",
        dashscope_asr_model: str = "qwen3-asr-flash-filetrans",
        ffmpeg_bin: str = "ffmpeg",
        media_fetcher: SafeMediaFetcher | None = None,
        http_transport: httpx.BaseTransport | None = None,
        poll_interval_sec: float = 1.5,
        max_polls: int = 90,
        sleep_fn: Callable[[float], None] = time.sleep,
        allowed_vendor_domain_suffixes: tuple[str, ...] | None = None,
        max_transcript_result_bytes: int = MAX_TRANSCRIPT_RESULT_BYTES,
        vendor_deadline_sec: float = 45.0,
    ) -> None:
        self._tikhub_key = (tikhub_api_key or "").strip()
        self._tikhub_base = (tikhub_base_url or "https://api.tikhub.io").rstrip("/")
        self._ds_key = (dashscope_api_key or "").strip()
        self._ds_base = (dashscope_base_url or "https://dashscope.aliyuncs.com/api/v1").rstrip("/")
        self._ds_model = (dashscope_asr_model or "qwen3-asr-flash-filetrans").strip()
        self._ffmpeg_bin = (ffmpeg_bin or "ffmpeg").strip()
        self._media_fetcher = media_fetcher or SafeMediaFetcher()
        self._transport = http_transport
        self._poll_interval = poll_interval_sec
        self._max_polls = max_polls
        self._sleep = sleep_fn
        self._max_result_bytes = max(1024, int(max_transcript_result_bytes))
        self._vendor_deadline_sec = max(0.5, float(vendor_deadline_sec))

        if allowed_vendor_domain_suffixes is not None:
            self._vendor_suffixes = tuple(allowed_vendor_domain_suffixes)
        else:
            suffixes = list(DEFAULT_DASHSCOPE_VENDOR_SUFFIXES)
            ds_host = (urlparse(self._ds_base).hostname or "").lower().rstrip(".")
            if ds_host and ds_host != "localhost" and not ds_host.endswith(".localhost"):
                if not any(ds_host == s or ds_host.endswith("." + s) for s in suffixes):
                    suffixes.append(ds_host)
            self._vendor_suffixes = tuple(suffixes)

    def _stream_via_injected_transport(
        self,
        client: httpx.Client,
        method: str,
        url: str,
        *,
        max_bytes: int,
        deadline: float,
        accepted_statuses: tuple[int, ...],
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
    ) -> bytes:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise MediaTimeoutError("total_deadline_exceeded")
        with client.stream(
            method,
            url,
            data=data,
            files=files,
            follow_redirects=False,
            timeout=rem,
        ) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                raise SSRFBlockedError(f"vendor_redirect_forbidden:{resp.status_code}")
            if resp.status_code not in accepted_statuses:
                raise SafeMediaError(f"vendor_http_status:{resp.status_code}")
            cl_raw = resp.headers.get("content-length")
            if cl_raw and cl_raw.isdigit() and int(cl_raw) > max_bytes:
                raise MediaTooLargeError(f"content_length_exceeded:{cl_raw}>{max_bytes}")
            buf = bytearray()
            for chunk in resp.iter_bytes(chunk_size=16384):
                if time.monotonic() > deadline:
                    raise MediaTimeoutError("stream_deadline_exceeded")
                if not chunk:
                    continue
                if len(buf) + len(chunk) > max_bytes:
                    raise MediaTooLargeError(f"stream_bytes_exceeded:{max_bytes}")
                buf.extend(chunk)
            return bytes(buf)

    def _resolve_media_urls(
        self,
        client: httpx.Client,
        platform: str,
        platform_work_id: str,
        clean_work_url: str,
    ) -> tuple[list[str], float | None]:
        headers = {
            "Authorization": f"Bearer {self._tikhub_key}",
            "Accept": "application/json",
        }
        if platform == "douyin":
            aweme_id = _extract_douyin_aweme_id(platform_work_id, clean_work_url)
            if not aweme_id:
                raise TranscriptExtractionError("douyin_missing_aweme_id")
            resp = client.get(
                f"{self._tikhub_base}/api/v1/douyin/app/v3/fetch_one_video",
                params={"aweme_id": aweme_id},
                headers=headers,
            )
            if resp.status_code != 200:
                raise TranscriptExtractionError(f"tikhub_douyin_video_http_{resp.status_code}")
            detail = ((resp.json().get("data")) or {}).get("aweme_detail") or {}
            urls, dur = _collect_douyin_media_urls(detail)
            if not urls:
                raise TranscriptExtractionError("douyin_no_media_play_url")
            return urls, dur

        if platform == "xhs":
            note_id = (platform_work_id or "").strip()
            if not note_id:
                raise TranscriptExtractionError("xhs_missing_note_id")
            resp = client.get(
                f"{self._tikhub_base}/api/v1/xiaohongshu/app_v2/get_note_info",
                params={"note_id": note_id},
                headers=headers,
            )
            if resp.status_code != 200:
                raise TranscriptExtractionError(f"tikhub_xhs_note_http_{resp.status_code}")
            data = (resp.json().get("data")) or {}
            note = data.get("note") if isinstance(data.get("note"), dict) else data
            urls, dur = _collect_xhs_media_urls(note if isinstance(note, dict) else {})
            if not urls:
                raise TranscriptExtractionError("xhs_no_video_stream_url")
            return urls, dur

        raise TranscriptExtractionError(f"unsupported_platform:{platform}")

    def _maybe_extract_compact_audio(self, media_bytes: bytes, content_type: str) -> tuple[bytes, str, str]:
        """Use local ffmpeg (if installed) to extract compact 16kHz mono MP3 so OSS upload is tiny and fast.
        Falls back gracefully to original MP4 bytes when ffmpeg is unavailable (e.g. minimal Docker container).
        """
        env = _build_subprocess_env()
        ffmpeg_exe = shutil.which(self._ffmpeg_bin, path=env.get("PATH"))
        if not ffmpeg_exe:
            return media_bytes, "media.mp4", content_type or "video/mp4"

        try:
            with tempfile.TemporaryDirectory(prefix="viral_radar_ds_") as tmp_dir:
                tmp_path = Path(tmp_dir)
                src = tmp_path / "input.mp4"
                dst = tmp_path / "audio.mp3"
                src.write_bytes(media_bytes)
                res = subprocess.run(
                    [
                        ffmpeg_exe,
                        "-y",
                        "-i",
                        str(src),
                        "-vn",
                        "-ac",
                        "1",
                        "-ar",
                        "16000",
                        "-b:a",
                        "64k",
                        str(dst),
                    ],
                    shell=False,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                if res.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
                    return dst.read_bytes(), "audio.mp3", "audio/mpeg"
        except Exception:
            pass
        return media_bytes, "media.mp4", content_type or "video/mp4"

    def extract(
        self,
        platform: str,
        work_url: str,
        title: str = "",
        platform_work_id: str = "",
    ) -> TranscriptExtractionResult:
        clean_work_url = validate_platform_work_url(platform, work_url)
        if not self._tikhub_key or not self._ds_key:
            raise TranscriptExtractionError("tikhub_or_dashscope_key_unconfigured")

        with httpx.Client(transport=self._transport, timeout=30.0) as client:
            # Step 1: Fetch real no-watermark video stream URLs via TikHub
            media_urls, duration_sec = self._resolve_media_urls(client, platform, platform_work_id, clean_work_url)

            # Step 2: Download media bytes safely via SafeMediaFetcher
            media_bytes: bytes | None = None
            content_type = "video/mp4"
            last_err: Exception | None = None
            for cand_url in media_urls:
                try:
                    raw, ct = self._media_fetcher.fetch_bytes(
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
                        content_type = ct or "video/mp4"
                        break
                except Exception as exc:
                    last_err = exc
            if not media_bytes:
                raise TranscriptExtractionError(f"media_download_failed:{type(last_err).__name__ if last_err else 'empty'}")

            upload_bytes, filename, upload_mime = self._maybe_extract_compact_audio(media_bytes, content_type)

            # Step 3: Request DashScope temporary OSS upload policy (/uploads)
            ds_headers = {"Authorization": f"Bearer {self._ds_key}"}
            policy_resp = client.get(
                f"{self._ds_base}/uploads",
                params={"action": "getPolicy", "model": self._ds_model},
                headers=ds_headers,
            )
            if policy_resp.status_code != 200 and self._ds_model != "paraformer-v2":
                policy_resp = client.get(
                    f"{self._ds_base}/uploads",
                    params={"action": "getPolicy", "model": "paraformer-v2"},
                    headers=ds_headers,
                )
            if policy_resp.status_code != 200:
                raise TranscriptExtractionError(f"dashscope_upload_policy_http_{policy_resp.status_code}")

            pdata = (policy_resp.json().get("data")) or {}
            upload_host = str(pdata.get("upload_host") or "").strip()
            upload_dir = str(pdata.get("upload_dir") or "tmp").strip("/")
            oss_key = f"{upload_dir}/{filename}"
            if not upload_host:
                raise TranscriptExtractionError("dashscope_missing_upload_host")

            form_fields = {
                "OSSAccessKeyId": str(pdata.get("oss_access_key_id") or ""),
                "Signature": str(pdata.get("signature") or ""),
                "policy": str(pdata.get("policy") or ""),
                "x-oss-object-acl": str(pdata.get("x_oss_object_acl") or "private"),
                "x-oss-forbid-overwrite": str(pdata.get("x_oss_forbid_overwrite") or "true"),
                "key": oss_key,
                "success_action_status": "200",
            }
            files_payload = {"file": (filename, upload_bytes, upload_mime)}

            try:
                up_deadline = time.monotonic() + self._vendor_deadline_sec
                if self._transport is None:
                    encoded_req = httpx.Request("POST", upload_host, data=form_fields, files=files_payload)
                    body_bytes = encoded_req.read()
                    self._media_fetcher.request_vendor_https(
                        "POST",
                        upload_host,
                        allowed_domain_suffixes=self._vendor_suffixes,
                        headers=list(encoded_req.headers.raw),
                        content=body_bytes,
                        max_response_bytes=MAX_VENDOR_UPLOAD_RESP_BYTES,
                        total_deadline_sec=self._vendor_deadline_sec,
                        accepted_statuses=(200, 201, 204),
                    )
                else:
                    self._media_fetcher.validate_vendor_https_target(
                        upload_host,
                        allowed_domain_suffixes=self._vendor_suffixes,
                        deadline=up_deadline,
                    )
                    self._stream_via_injected_transport(
                        client,
                        "POST",
                        upload_host,
                        max_bytes=MAX_VENDOR_UPLOAD_RESP_BYTES,
                        deadline=up_deadline,
                        accepted_statuses=(200, 201, 204),
                        data=form_fields,
                        files=files_payload,
                    )
            except SafeMediaError as exc:
                raise TranscriptExtractionError(f"dashscope_oss_upload_blocked:{exc}") from exc

            oss_url = f"oss://{oss_key}"

            # Step 4: Submit async transcription task (Qwen3-ASR-Flash vs Paraformer-v2 schema)
            is_qwen_model = self._ds_model.lower().startswith("qwen")
            if is_qwen_model:
                submit_body: dict[str, Any] = {
                    "model": self._ds_model,
                    "input": {"file_url": oss_url},
                    "parameters": {"enable_itn": True, "enable_words": False},
                }
            else:
                submit_body = {
                    "model": self._ds_model,
                    "input": {"file_urls": [oss_url]},
                    "parameters": {"language_hints": ["zh", "en"]},
                }

            submit_resp = client.post(
                f"{self._ds_base}/services/audio/asr/transcription",
                headers={
                    **ds_headers,
                    "X-DashScope-Async": "enable",
                    "X-DashScope-OssResourceResolve": "enable",
                    "Content-Type": "application/json",
                },
                json=submit_body,
            )
            if submit_resp.status_code != 200:
                detail_snip = (submit_resp.text or "")[:200]
                raise TranscriptExtractionError(f"dashscope_submit_http_{submit_resp.status_code}:{detail_snip}")
            task_id = str(((submit_resp.json().get("output")) or {}).get("task_id") or "").strip()
            if not task_id:
                raise TranscriptExtractionError("dashscope_missing_task_id")

            # Step 5: Poll task until SUCCEEDED or FAILED
            transcription_url = ""
            direct_text = ""
            for _ in range(self._max_polls):
                poll_resp = client.get(f"{self._ds_base}/tasks/{task_id}", headers=ds_headers)
                if poll_resp.status_code != 200:
                    raise TranscriptExtractionError(f"dashscope_poll_http_{poll_resp.status_code}")
                output = (poll_resp.json().get("output")) or {}
                status = str(output.get("task_status") or "").upper()
                if status == "SUCCEEDED":
                    # Qwen3-ASR-Flash returns singular `output.result`; Paraformer-v2 returns list `output.results`
                    res_obj = output.get("result")
                    if isinstance(res_obj, dict):
                        transcription_url = str(res_obj.get("transcription_url") or "")
                        direct_text = str(res_obj.get("text") or "")
                    if not transcription_url and not direct_text:
                        results = output.get("results") or []
                        if results and isinstance(results[0], dict):
                            transcription_url = str(results[0].get("transcription_url") or "")
                            direct_text = str(results[0].get("text") or "")
                    break
                if status in ("FAILED", "CANCELED"):
                    err_code = str(output.get("code") or output.get("message") or "").strip()
                    raise TranscriptExtractionError(f"dashscope_task_{status.lower()}:{err_code}" if err_code else f"dashscope_task_{status.lower()}")
                self._sleep(self._poll_interval)
            else:
                raise TranscriptExtractionError("dashscope_poll_timeout")

            if direct_text.strip():
                return TranscriptExtractionResult(
                    content=direct_text.strip(),
                    source="paraformer",
                    language="zh",
                    duration_sec=duration_sec,
                )

            if not transcription_url:
                raise TranscriptExtractionError("dashscope_empty_transcription_url")

            # DashScope real OSS result links often return `http://*.aliyuncs.com/...`;
            # upgrade to `https://` strictly when host matches allowed vendor suffixes so TLS & SSRF checks stay strict.
            parsed_tr = urlparse(transcription_url)
            tr_host = (parsed_tr.hostname or "").lower().rstrip(".")
            if parsed_tr.scheme.lower() == "http" and any(
                tr_host == s or tr_host.endswith("." + s) for s in self._vendor_suffixes
            ):
                transcription_url = "https://" + transcription_url[len("http://") :]

            # Step 6: Fetch transcription_url JSON safely via SafeMediaFetcher
            try:
                res_deadline = time.monotonic() + self._vendor_deadline_sec
                if self._transport is None:
                    _st, tr_raw_bytes, _ct = self._media_fetcher.request_vendor_https(
                        "GET",
                        transcription_url,
                        allowed_domain_suffixes=self._vendor_suffixes,
                        headers=[(b"Accept", b"application/json")],
                        max_response_bytes=self._max_result_bytes,
                        total_deadline_sec=self._vendor_deadline_sec,
                        accepted_statuses=(200,),
                    )
                else:
                    self._media_fetcher.validate_vendor_https_target(
                        transcription_url,
                        allowed_domain_suffixes=self._vendor_suffixes,
                        deadline=res_deadline,
                    )
                    tr_raw_bytes = self._stream_via_injected_transport(
                        client,
                        "GET",
                        transcription_url,
                        max_bytes=self._max_result_bytes,
                        deadline=res_deadline,
                        accepted_statuses=(200,),
                    )
            except SafeMediaError as exc:
                raise TranscriptExtractionError(f"dashscope_result_url_blocked:{exc}") from exc

            try:
                tr_json: dict[str, Any] = json.loads(tr_raw_bytes.decode("utf-8"))
            except Exception as exc:
                raise TranscriptExtractionError("dashscope_result_invalid_json") from exc

            transcripts_arr = tr_json.get("transcripts") or []
            segments: list[str] = []
            for tr in transcripts_arr:
                if isinstance(tr, dict):
                    if isinstance(tr.get("sentences"), list) and tr["sentences"]:
                        # Join sentences into clean readable paragraphs (every ~4 sentences or ~180 chars)
                        para_buf: list[str] = []
                        para_len = 0
                        for sent in tr["sentences"]:
                            if not isinstance(sent, dict):
                                continue
                            s_txt = str(sent.get("text") or "").strip()
                            if not s_txt:
                                continue
                            para_buf.append(s_txt)
                            para_len += len(s_txt)
                            if para_len >= 160:
                                segments.append("".join(para_buf))
                                para_buf = []
                                para_len = 0
                        if para_buf:
                            segments.append("".join(para_buf))
                    elif tr.get("text"):
                        segments.append(str(tr["text"]).strip())

            props = tr_json.get("properties") or {}
            if props.get("original_duration_in_milliseconds"):
                duration_sec = round(float(props["original_duration_in_milliseconds"]) / 1000.0, 2)
            elif tr_json.get("audio_info") and isinstance(tr_json["audio_info"], dict):
                dur_ms = tr_json["audio_info"].get("duration")
                if isinstance(dur_ms, (int, float)) and dur_ms > 0:
                    duration_sec = round(float(dur_ms) / 1000.0, 2) if dur_ms > 3600 else round(float(dur_ms), 2)

            final_text = "\n".join(s for s in segments if s).strip()
            if not final_text:
                raise TranscriptExtractionError("dashscope_empty_transcript_text")

            return TranscriptExtractionResult(
                content=final_text,
                source="paraformer",
                language="zh",
                duration_sec=duration_sec,
            )
