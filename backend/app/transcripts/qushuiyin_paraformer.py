from __future__ import annotations

import json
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
from app.core.url_safety import is_real_configured_endpoint_url
from app.transcripts.base import TranscriptExtractionError, TranscriptExtractionResult

DEFAULT_DASHSCOPE_VENDOR_SUFFIXES: tuple[str, ...] = ("aliyuncs.com",)


class QushuiyinParaformerExtractor:
    """Real Douyin/XHS video transcript extractor:
    1. Validate work_url against platform public domain whitelist;
    2. Call configured Qushuiyin watermark-removal JSON API (`POST {url, platform}` -> `{data: {audio_url|video_url|media_url}}`);
    3. Download media stream safely via SafeMediaFetcher (per-hop SSRF IP verification + stream byte cap);
    4. Validate vendor-returned OSS `upload_host` and `transcription_url` via SafeMediaFetcher
       (`https://` + allowed vendor domain suffix + public IP pinning + total deadline + response byte caps) ([P1-05]).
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
        allowed_vendor_domain_suffixes: tuple[str, ...] | None = None,
        max_transcript_result_bytes: int = MAX_TRANSCRIPT_RESULT_BYTES,
        vendor_deadline_sec: float = 20.0,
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
        self._max_result_bytes = max(1024, int(max_transcript_result_bytes))
        self._vendor_deadline_sec = max(0.2, float(vendor_deadline_sec))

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

    def extract(self, platform: str, work_url: str, title: str = "") -> TranscriptExtractionResult:
        # Step 1: Strict platform domain whitelist gate BEFORE touching any upstream API
        clean_work_url = validate_platform_work_url(platform, work_url)

        if not self._qsy_key or not self._ds_key:
            raise TranscriptExtractionError("qushuiyin_or_dashscope_key_unconfigured")
        if not self._qsy_url or (self._transport is None and not is_real_configured_endpoint_url(self._qsy_url)):
            raise TranscriptExtractionError("qushuiyin_api_url_unconfigured")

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
            files_payload = {"file": ("media.mp4", media_bytes, content_type or "video/mp4")}

            # [P1-05]: Enforce HTTPS + vendor domain allowlist + public IP pinning + response byte cap on OSS upload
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

            # [P1-05]: Enforce HTTPS + vendor domain allowlist + public IP pinning + streaming byte cap on transcription_url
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
