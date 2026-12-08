from __future__ import annotations

import hashlib
import ipaddress
from urllib.parse import parse_qsl, urlparse, urlunparse


PLACEHOLDER_DOMAIN_SUFFIXES: tuple[str, ...] = (
    "example",
    "example.com",
    "example.org",
    "example.net",
    "invalid",
    "test",
)

PLATFORM_WORK_DOMAIN_SUFFIXES: dict[str, tuple[str, ...]] = {
    "douyin": ("douyin.com", "iesdouyin.com"),
    "xhs": ("xiaohongshu.com", "xhscdn.com", "xhslink.com"),
    "youtube": ("youtube.com", "youtu.be"),
}


def extract_secrets_from_url(raw_url: str) -> list[str]:
    """Extract any embedded userinfo credentials or query parameter values from an env URL
    so SecretRedactor scrubs them across all logs, DB columns, and responses ([P0-11]).
    """
    if not raw_url or not isinstance(raw_url, str):
        return []
    try:
        parsed = urlparse(raw_url.strip())
    except Exception:
        return []
    found: list[str] = []
    if parsed.username and len(parsed.username) >= 4:
        found.append(parsed.username)
    if parsed.password and len(parsed.password) >= 4:
        found.append(parsed.password)
    if parsed.query:
        for _k, v in parse_qsl(parsed.query, keep_blank_values=False):
            if v and len(v) >= 4:
                found.append(v)
    return found


def sanitize_endpoint_url_for_display(raw_url: str) -> str:
    """Strip userinfo, query parameters, and fragments from an endpoint URL for public settings display & storage ([P0-11])."""
    if not raw_url or not isinstance(raw_url, str):
        return ""
    s = raw_url.strip()
    if not s:
        return ""
    parsed = urlparse(s)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return ""
    host = (parsed.hostname or "").strip()
    if not host:
        return ""
    # Bracket IPv6 literal if needed
    netloc = f"[{host}]" if ":" in host and not host.startswith("[") else host
    try:
        if parsed.port:
            netloc = f"{netloc}:{parsed.port}"
    except ValueError:
        return ""
    clean_path = (parsed.path or "").rstrip("/")
    return urlunparse((scheme, netloc, clean_path, "", "", ""))


def endpoint_target_fingerprint(raw_url: str) -> str:
    """Compute non-reversible SHA-256 fingerprint of an effective runtime endpoint URL
    so server-side pricing confirmation tracks exact connection targets without storing credentials ([P0-11]).
    """
    norm = (raw_url or "").strip().rstrip("/")
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]


def validate_credential_free_endpoint_url(raw_url: str) -> str:
    """Validate that a user-submitted endpoint URL uses http/https and carries NO embedded credentials, query params, or fragments."""
    s = (raw_url or "").strip()
    if not s:
        raise ValueError("endpoint_url_empty")
    parsed = urlparse(s)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("endpoint_url_must_use_http_or_https")
    if not parsed.hostname:
        raise ValueError("endpoint_url_missing_hostname")
    if parsed.username or parsed.password:
        raise ValueError("endpoint_url_credentials_forbidden")
    if parsed.query or parsed.fragment:
        raise ValueError("endpoint_url_query_or_fragment_forbidden")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("endpoint_url_invalid_port") from exc
    return sanitize_endpoint_url_for_display(s)


def is_real_configured_endpoint_url(raw_url: str) -> bool:
    """Return True only when raw_url is a valid http(s) URL and NOT a reserved RFC 2606 `.example`/`.invalid`/`.test` placeholder ([P1-09])."""
    s = (raw_url or "").strip()
    if not s:
        return False
    try:
        parsed = urlparse(s)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower().rstrip(".")
        if not host:
            return False
        _ = parsed.port
    except Exception:
        return False
    for suffix in PLACEHOLDER_DOMAIN_SUFFIXES:
        if host == suffix or host.endswith("." + suffix):
            return False
    return True


def is_valid_platform_work_url(platform: str, raw_url: str | None) -> bool:
    """Check whether raw_url is a safe, credential-free HTTP(S) URL belonging to the platform's public domain allowlist ([P1-06])."""
    if not raw_url or not isinstance(raw_url, str):
        return False
    s = raw_url.strip()
    if not s:
        return False
    try:
        parsed = urlparse(s)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        if parsed.username or parsed.password:
            return False
        host = (parsed.hostname or "").lower().rstrip(".")
        if not host or host == "localhost":
            return False
        _ = parsed.port
    except Exception:
        return False

    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass

    allowed = PLATFORM_WORK_DOMAIN_SUFFIXES.get(platform)
    if not allowed:
        return False
    return any(host == dom or host.endswith("." + dom) for dom in allowed)
