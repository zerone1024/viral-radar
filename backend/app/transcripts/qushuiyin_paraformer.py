from __future__ import annotations

from typing import Any, Callable
import time

import httpx

from app.core.safe_media import MAX_MEDIA_STREAM_BYTES, SafeMediaError, SafeMediaFetcher, validate_platform_work_url
from app.transcripts.base import TranscriptExtractionError, TranscriptExtractionResult


class QushuiyinParaformerExtractor:
    """Real Douyin/XHS video transcript extractor:
    1. Validate work_url against platform public domain whitelist;
    2. Call Qushuiyin watermark-removal API to resolve media stream URL;
    3. Download media stream safely via SafeMediaFetcher (per-hop SSRF IP verification + stream byte cap);
    4. Upload temporary object via DashScope /uploads policy (or direct transcription task submission with
       X-DashScope-OssResourceResolve: enable) and poll Paraformer-v2 transcription result.
    """

    def __init__(
        self,
        qushuiyin_api_key: str,
        qushuiyin_api_url: str,
        dashscope_api_key: str,
        dashscope_base_url: str = "https://dashscope.aliyuncs.com/api/v1",
        media_fetcher: SafeMediaFetcher | None = None,
        http_transport: httpx.BaseTransport | None = None,
        poll_interval_sec: float = 1.0,
        max_polls: int = 30,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._qsy_key = (qushuiyin_api_key or "").strip()
        self._qsy_url = (qushuiyin_api_url or "").strip()
        self._ds_key = (dashscope_api_key or "").strip()
        self._ds_base = (dashscope_base_url or "https://dashscope.aliyuncs.com/api/v1").rstrip("/")
        self._media_fetcher = media_fetcher or SafeMediaFetcher()
        self._transport = http_transport
        self._poll_interval = poll_interval_sec
        self._max_polls = max_polls
        self._sleep = sleep_fn

    def extract(self, platform: str, work_url: str, title: str = "") -> TranscriptExtractionResult:
        # Step 1: Strict platform domain whitelist gate BEFORE touching any upstream API
        clean_work_url = validate_platform_work_url(platform, work_url)

        if not self._qsy_key or not self._ds_key:
            raise TranscriptExtractionError("qushuiyin_or_dashscope_key_unconfigured")

        with httpx.Client(transport=self._transport, timeout=25.0) as client:
            # Step 2: Resolve stream URL from Qushuiyin API
            qsy_resp = client.post(
                self._qsy_url,
                headers={"Authorization": f"Bearer {self._qsy_key}"},
                json={"url": clean_work_url, "platform": platform},
            )
            if qsy_resp.status_code != 200:
                raise TranscriptExtractionError(f"qushuiyin_http_{qsy_resp.status_code}")
            qsy_data = qsy_resp.json()
            inner = qsy_data.get("data") if isinstance(qsy_data.get("data"), dict) else qsy_data
            stream_url = str(
                inner.get("audio_url") or inner.get("video_url") or inner.get("media_url") or ""
            ).strip()
            if not stream_url:
                raise TranscriptExtractionError("qushuiyin_empty_media_url")

            # Step 3: Download stream bytes via SafeMediaFetcher (blocks private/loopback/metadata/CGNAT IPs!)
            try:
                media_bytes, content_type = self._media_fetcher.fetch_bytes(
                    stream_url,
                    max_bytes=MAX_MEDIA_STREAM_BYTES,
                    total_deadline_sec=30.0,
                )
            except SafeMediaError as exc:
                raise TranscriptExtractionError(f"media_stream_blocked:{exc}") from exc

            if not media_bytes:
                raise TranscriptExtractionError("empty_media_stream_bytes")

            # Step 4a: Request DashScope temporary OSS upload policy (/uploads)
            ds_headers = {"Authorization": f"Bearer {self._ds_key}"}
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
            oss_key = f"{upload_dir}/media.mp4"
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
            up_resp = client.post(
                upload_host,
                data=form_fields,
                files={"file": ("media.mp4", media_bytes, content_type or "video/mp4")},
            )
            if up_resp.status_code not in (200, 201, 204):
                raise TranscriptExtractionError(f"dashscope_oss_upload_http_{up_resp.status_code}")
            oss_url = f"oss://{oss_key}"

            # Step 4b: Submit async Paraformer-v2 task with X-DashScope-OssResourceResolve: enable
            submit_resp = client.post(
                f"{self._ds_base}/services/audio/asr/transcription",
                headers={
                    **ds_headers,
                    "X-DashScope-Async": "enable",
                    "X-DashScope-OssResourceResolve": "enable",
                    "Content-Type": "application/json",
                },
                json={
                    "model": "paraformer-v2",
                    "input": {"file_urls": [oss_url]},
                    "parameters": {"language_hints": ["zh", "en"]},
                },
            )
            if submit_resp.status_code != 200:
                raise TranscriptExtractionError(f"dashscope_submit_http_{submit_resp.status_code}")
            task_id = str(((submit_resp.json().get("output")) or {}).get("task_id") or "").strip()
            if not task_id:
                raise TranscriptExtractionError("dashscope_missing_task_id")

            # Step 4c: Poll task until SUCCEEDED or FAILED
            transcription_url = ""
            duration_sec: float | None = None
            direct_text = ""
            for _ in range(self._max_polls):
                poll_resp = client.get(f"{self._ds_base}/tasks/{task_id}", headers=ds_headers)
                if poll_resp.status_code != 200:
                    raise TranscriptExtractionError(f"dashscope_poll_http_{poll_resp.status_code}")
                output = (poll_resp.json().get("output")) or {}
                status = str(output.get("task_status") or "").upper()
                if status == "SUCCEEDED":
                    results = output.get("results") or []
                    if results and isinstance(results[0], dict):
                        transcription_url = str(results[0].get("transcription_url") or "")
                        direct_text = str(results[0].get("text") or "")
                    break
                if status in ("FAILED", "CANCELED"):
                    raise TranscriptExtractionError(f"dashscope_task_{status.lower()}")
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

            tr_resp = client.get(transcription_url)
            if tr_resp.status_code != 200:
                raise TranscriptExtractionError(f"dashscope_result_http_{tr_resp.status_code}")
            tr_json: dict[str, Any] = tr_resp.json()
            transcripts_arr = tr_json.get("transcripts") or []
            segments: list[str] = []
            for tr in transcripts_arr:
                if isinstance(tr, dict):
                    if tr.get("text"):
                        segments.append(str(tr["text"]).strip())
                    elif isinstance(tr.get("sentences"), list):
                        for sent in tr["sentences"]:
                            if isinstance(sent, dict) and sent.get("text"):
                                segments.append(str(sent["text"]).strip())
            props = tr_json.get("properties") or {}
            if props.get("original_duration_in_milliseconds"):
                duration_sec = round(float(props["original_duration_in_milliseconds"]) / 1000.0, 2)

            final_text = "\n".join(s for s in segments if s)
            if not final_text:
                raise TranscriptExtractionError("paraformer_empty_transcript_text")

            return TranscriptExtractionResult(
                content=final_text,
                source="paraformer",
                language="zh",
                duration_sec=duration_sec,
            )
