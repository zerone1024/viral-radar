from __future__ import annotations

from typing import Any

import httpx

from app.analyzers.l1_mock import L1RawCallResponse


class L1UpstreamError(RuntimeError):
    """Raised when OpenAI-compatible L1 endpoint fails HTTP or payload parsing."""


class OpenAICompatibleL1Client:
    """Real OpenAI-compatible L1 client (DeepSeek / custom LLM endpoint).
    Strictly locks max_tokens and max_completion_tokens, stream=False, and disables DeepSeek thinking tokens.
    Never silently falls back to Mock on error.
    """

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.deepseek.com/v1",
        transport: httpx.BaseTransport | None = None,
        timeout_sec: float = 30.0,
    ) -> None:
        self._api_key = (api_key or "").strip()
        self._base_url = (base_url or "https://api.deepseek.com/v1").rstrip("/")
        self._transport = transport
        self._timeout_sec = timeout_sec

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        model: str,
        max_output_tokens: int = 512,
    ) -> L1RawCallResponse:
        if not self._api_key:
            raise L1UpstreamError("l1_api_key_unconfigured")
        max_tok = int(max_output_tokens)
        if max_tok < 1 or max_tok > 512:
            raise L1UpstreamError(f"l1_max_output_tokens_out_of_approved_bounds:{max_output_tokens}")

        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": max_tok,
            "max_completion_tokens": max_tok,
            "stream": False,
            "response_format": {"type": "json_object"},
        }
        if "deepseek" in self._base_url.lower() or "deepseek" in model.lower():
            body["thinking"] = {"type": "disabled"}

        with httpx.Client(
            base_url=self._base_url,
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            },
            transport=self._transport,
            timeout=self._timeout_sec,
        ) as client:
            resp = client.post("/chat/completions", json=body)
            if resp.status_code != 200:
                raise L1UpstreamError(f"l1_http_{resp.status_code}:{resp.text[:300]}")
            payload = resp.json()

        choices = payload.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise L1UpstreamError("l1_missing_choices")
        message = choices[0].get("message") or {}
        content = message.get("content")
        if not isinstance(content, str):
            content = "" if content is None else str(content)

        usage = payload.get("usage")
        prompt_tokens: int | None = None
        completion_tokens: int | None = None
        reasoning_tokens: int = 0
        has_valid_usage = False

        if isinstance(usage, dict):
            pt = usage.get("prompt_tokens")
            ct = usage.get("completion_tokens")
            if isinstance(pt, int) and not isinstance(pt, bool) and pt >= 0 and isinstance(ct, int) and not isinstance(ct, bool) and ct >= 0:
                prompt_tokens = pt
                completion_tokens = ct
                details = usage.get("completion_tokens_details") or {}
                rt = details.get("reasoning_tokens", 0) if isinstance(details, dict) else 0
                if isinstance(rt, int) and not isinstance(rt, bool) and rt > 0:
                    # Some gateways exclude reasoning_tokens from completion_tokens; only add if total_tokens exceeds pt+ct
                    total_tok = usage.get("total_tokens")
                    if isinstance(total_tok, int) and total_tok > (pt + ct):
                        reasoning_tokens = rt
                has_valid_usage = True

        return L1RawCallResponse(
            raw_content=content,
            model_name=str(payload.get("model") or model),
            source="live",
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            reasoning_tokens=reasoning_tokens,
            has_valid_usage=has_valid_usage,
        )
