from __future__ import annotations

import base64
import logging
import re
from typing import Any
from urllib.parse import quote

from app.core.config import AppConfig

_AUTH_BEARER_RE = re.compile(r"(Authorization\s*[:=]\s*Bearer\s+)([^\s\"',;]+)", re.IGNORECASE)
_AUTH_BASIC_RE = re.compile(r"(Authorization\s*[:=]\s*Basic\s+)([^\s\"',;]+)", re.IGNORECASE)
_URL_USERINFO_RE = re.compile(r"(https?://)([^/\s@]+@)", re.IGNORECASE)
_URL_SENSITIVE_QS_RE = re.compile(
    r"([?&](?:api_key|apikey|key|token|access_token|secret|password|auth|sig|signature)=)([^&\s\"'#]+)",
    re.IGNORECASE,
)


class SecretRedactor:
    """Scrubs sensitive credentials from logs, API responses, and DB error columns ([P0-11])."""

    def __init__(self, config: AppConfig | None = None) -> None:
        self._config = config
        self._extra_secrets: set[str] = set()

    def register_secret(self, value: str) -> None:
        if value and len(value.strip()) >= 4:
            self._extra_secrets.add(value.strip())

    def _tokens_to_scrub(self) -> list[str]:
        raw: set[str] = set(self._extra_secrets)
        if self._config is not None:
            raw.update(self._config.secret_values())
            if self._config.basic_auth_pass:
                pair = f"{self._config.basic_auth_user}:{self._config.basic_auth_pass}".encode("utf-8")
                raw.add(base64.b64encode(pair).decode("ascii"))
        expanded: set[str] = set()
        for item in raw:
            expanded.add(item)
            url_enc = quote(item, safe="")
            if len(url_enc) >= 4:
                expanded.add(url_enc)
        return sorted(expanded, key=len, reverse=True)

    def redact_text(self, text: str | None) -> str:
        if not text:
            return ""
        out = str(text)
        out = _AUTH_BEARER_RE.sub(r"\1[REDACTED]", out)
        out = _AUTH_BASIC_RE.sub(r"\1[REDACTED]", out)
        out = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", out)
        out = _URL_SENSITIVE_QS_RE.sub(r"\1[REDACTED]", out)
        for secret in self._tokens_to_scrub():
            if secret in out:
                out = out.replace(secret, "[REDACTED]")
        return out

    def redact_obj(self, obj: Any) -> Any:
        if obj is None:
            return None
        if isinstance(obj, str):
            return self.redact_text(obj)
        if isinstance(obj, bytes):
            return self.redact_text(obj.decode("utf-8", errors="replace"))
        if isinstance(obj, dict):
            return {self.redact_obj(k): self.redact_obj(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.redact_obj(v) for v in obj]
        if isinstance(obj, tuple):
            return tuple(self.redact_obj(v) for v in obj)
        if isinstance(obj, (int, float, bool)):
            return obj
        return self.redact_text(str(obj))


class RedactingFormatter(logging.Formatter):
    """Wraps any logging.Formatter to redact secrets from formatted message & traceback."""

    def __init__(self, inner: logging.Formatter, redactor: SecretRedactor) -> None:
        super().__init__()
        self._inner = inner
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        rendered = self._inner.format(record)
        return self._redactor.redact_text(rendered)

    def formatException(self, ei: Any) -> str:
        rendered = self._inner.formatException(ei)
        return self._redactor.redact_text(rendered)


def install_logging_redaction(redactor: SecretRedactor, level: str = "INFO") -> None:
    """Install RedactingFormatter across root and known logger handlers."""
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        root.addHandler(handler)
    root.setLevel(getattr(logging, level, logging.INFO))

    seen_handlers: set[int] = set()
    loggers = [root] + [
        logging.getLogger(name)
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "fastapi", "httpx", "httpcore", "apscheduler")
    ]
    for lg in loggers:
        for h in lg.handlers:
            if id(h) in seen_handlers:
                continue
            seen_handlers.add(id(h))
            fmt = h.formatter or logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
            if not isinstance(fmt, RedactingFormatter):
                h.setFormatter(RedactingFormatter(fmt, redactor))
            else:
                fmt._redactor = redactor
