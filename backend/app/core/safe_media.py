from __future__ import annotations

import hashlib
import io
import ipaddress
import os
import socket
import ssl
import threading
import time
import typing
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpcore
from PIL import Image, ImageDraw
import pillow_heif

pillow_heif.register_heif_opener()

MAX_COVER_BYTES = 10 * 1024 * 1024  # 10 MiB
MAX_MEDIA_STREAM_BYTES = 80 * 1024 * 1024  # 80 MiB for temporary audio/video stream
MAX_TRANSCRIPT_RESULT_BYTES = 5 * 1024 * 1024  # 5 MiB cap for vendor ASR JSON result ([P1-05])
MAX_VENDOR_UPLOAD_RESP_BYTES = 64 * 1024  # 64 KiB cap for vendor OSS upload response ([P1-05])
MAX_IMAGE_PIXELS = 25_000_000
MAX_IMAGE_DIMENSION = 12_000
MAX_COVER_LONG_EDGE = 960
MAX_REDIRECT_HOPS = 3

# Global short lock coordinating final DB identity check + os.replace vs work deletion cover cleanup
cover_publish_lock = threading.Lock()


class SafeMediaError(Exception):
    """Base error for outbound media safety gateway."""


class SSRFBlockedError(SafeMediaError):
    """Raised when URL scheme, hostname, or resolved IP violates strict public egress rules."""


class MediaTimeoutError(SafeMediaError):
    """Raised when DNS, connect, TLS, or streaming read exceeds monotonic deadline."""


class MediaTooLargeError(SafeMediaError):
    """Raised when response body or image dimensions exceed safety limits."""


class InvalidPlatformUrlError(SafeMediaError):
    """Raised when work_url does not match the platform's public domain whitelist."""


PLATFORM_DOMAIN_SUFFIXES: dict[str, tuple[str, ...]] = {
    "douyin": ("douyin.com", "iesdouyin.com"),
    "xhs": ("xiaohongshu.com", "xhscdn.com", "xhslink.com"),
    "youtube": ("youtube.com", "youtu.be"),
}


def validate_platform_work_url(platform: str, url: str) -> str:
    """Validate that a work_url belongs to the expected platform's public HTTPS/HTTP domain whitelist."""
    if not url or not isinstance(url, str):
        raise InvalidPlatformUrlError("empty_work_url")
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in ("http", "https"):
        raise InvalidPlatformUrlError(f"disallowed_scheme:{parsed.scheme}")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or host == "localhost":
        raise InvalidPlatformUrlError(f"disallowed_host:{host}")
    # Reject bare IP literals for platform work URLs
    try:
        ipaddress.ip_address(host)
        raise InvalidPlatformUrlError(f"ip_literal_not_allowed:{host}")
    except ValueError:
        pass

    allowed = PLATFORM_DOMAIN_SUFFIXES.get(platform)
    if not allowed:
        raise InvalidPlatformUrlError(f"unknown_platform:{platform}")
    matched = any(host == dom or host.endswith("." + dom) for dom in allowed)
    if not matched:
        raise InvalidPlatformUrlError(f"invalid_platform_url:{platform}:{host}")
    return url.strip()


_FAKE_IP_PROXY_V4_NET = ipaddress.ip_network("198.18.0.0/15")


def is_fake_ip_proxy_addr(raw_ip: str) -> bool:
    """Return True if raw_ip falls inside RFC 2544 198.18.0.0/15 commonly used by local TUN Fake-IP proxies."""
    try:
        ip = ipaddress.ip_address(raw_ip.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return isinstance(ip, ipaddress.IPv4Address) and ip in _FAKE_IP_PROXY_V4_NET


def is_strictly_public_ip(raw_ip: str) -> bool:
    """Strict public unicast IP allowlist.
    Requires ip.is_global == True and excludes private, loopback, link-local, metadata,
    CGNAT (100.64.0.0/10), benchmarking, and non-public IPv6 transition tunnels.
    """
    try:
        ip = ipaddress.ip_address(raw_ip.split("%")[0])
    except ValueError:
        return False

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    if not ip.is_global:
        return False

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return False

    if isinstance(ip, ipaddress.IPv6Address):
        if ip.sixtofour is not None and not is_strictly_public_ip(str(ip.sixtofour)):
            return False
        if ip.teredo is not None:
            s_ip, c_ip = ip.teredo
            if not (is_strictly_public_ip(str(s_ip)) and is_strictly_public_ip(str(c_ip))):
                return False
    return True


def default_dns_resolver(hostname: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        addr = info[4][0]
        if addr not in ips:
            ips.append(addr)
    return ips


def default_tcp_dialer(ip: str, port: int, timeout: float) -> httpcore.NetworkStream:
    backend = httpcore.SyncBackend()
    return backend.connect_tcp(ip, port, timeout=timeout)


class DeadlineBoundStream(httpcore.NetworkStream):
    """Enforces a shared monotonic total deadline across TCP read, write, and TLS handshake."""

    def __init__(self, raw_stream: httpcore.NetworkStream, deadline: float) -> None:
        self._stream = raw_stream
        self._deadline = deadline

    def _remaining(self) -> float:
        rem = self._deadline - time.monotonic()
        if rem <= 0:
            raise MediaTimeoutError("total_deadline_exceeded")
        return rem

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        rem = self._remaining()
        try:
            return self._stream.read(max_bytes, timeout=rem if timeout is None else min(timeout, rem))
        except MediaTimeoutError:
            raise
        except Exception as exc:
            if time.monotonic() >= self._deadline or "timed out" in str(exc).lower() or "timeout" in type(exc).__name__.lower():
                raise MediaTimeoutError("stream_read_timeout") from exc
            raise

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        rem = self._remaining()
        self._stream.write(buffer, timeout=rem if timeout is None else min(timeout, rem))

    def close(self) -> None:
        self._stream.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        rem = self._remaining()
        tls_stream = self._stream.start_tls(
            ssl_context=ssl_context,
            server_hostname=server_hostname,
            timeout=rem if timeout is None else min(timeout, rem),
        )
        return DeadlineBoundStream(tls_stream, self._deadline)

    def get_extra_info(self, info: str) -> typing.Any:
        return self._stream.get_extra_info(info)


class HopPinnedNetworkBackend(httpcore.NetworkBackend):
    """Immutable per-hop network backend that pins TCP dialing exclusively to pre-approved public IPs
    while preserving original Host header and TLS SNI / certificate hostname verification.
    """

    def __init__(
        self,
        expected_host: str,
        expected_port: int,
        approved_ips: tuple[str, ...],
        deadline: float,
        dialer: typing.Callable[[str, int, float], httpcore.NetworkStream],
    ) -> None:
        self._expected_host = expected_host.lower().rstrip(".")
        self._expected_port = expected_port
        self._approved_ips = approved_ips
        self._deadline = deadline
        self._dialer = dialer

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[tuple[int, int, int | bytes]] | None = None,
    ) -> httpcore.NetworkStream:
        norm_host = host.strip("[]").lower().rstrip(".")
        if norm_host != self._expected_host or port != self._expected_port:
            raise SSRFBlockedError(f"unexpected_host_port:{host}:{port}")
        last_err: Exception | None = None
        for ip in self._approved_ips:
            rem = self._deadline - time.monotonic()
            if rem <= 0:
                raise MediaTimeoutError("total_deadline_exceeded")
            eff_timeout = rem if timeout is None else min(timeout, rem)
            try:
                return DeadlineBoundStream(self._dialer(ip, port, eff_timeout), self._deadline)
            except MediaTimeoutError:
                raise
            except Exception as exc:
                last_err = exc
        raise last_err or SSRFBlockedError("connect_failed")


class SafeMediaFetcher:
    """Unified outbound media safety gateway for cover images and temporary audio/video downloads."""

    def __init__(
        self,
        dns_resolver: typing.Callable[[str, int], list[str]] | None = None,
        dialer: typing.Callable[[str, int, float], httpcore.NetworkStream] | None = None,
        ssl_context: ssl.SSLContext | None = None,
        allow_fake_ip_proxy: bool = False,
    ) -> None:
        self._dns_resolver = dns_resolver or default_dns_resolver
        self._dialer = dialer or default_tcp_dialer
        self._ssl_context = ssl_context or ssl.create_default_context()
        self._allow_fake_ip_proxy = bool(allow_fake_ip_proxy)
        self._dns_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="safe-dns")

    def _resolve_and_approve_hop(self, url: str, deadline: float) -> tuple[str, str, int, tuple[str, ...]]:
        parsed = urlparse(url.strip())
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            raise SSRFBlockedError(f"disallowed_scheme:{scheme}")
        hostname = (parsed.hostname or "").strip("[]").lower().rstrip(".")
        if not hostname or hostname == "localhost" or hostname.endswith(".localhost"):
            raise SSRFBlockedError(f"disallowed_hostname:{hostname}")
        if parsed.username or parsed.password:
            raise SSRFBlockedError("credentials_in_url_forbidden")
        try:
            port = parsed.port or (443 if scheme == "https" else 80)
        except ValueError as exc:
            raise SSRFBlockedError("invalid_port") from exc

        # If hostname is an IP literal, validate directly without DNS
        try:
            ip_obj = ipaddress.ip_address(hostname)
            ip_str = str(ip_obj)
            if not is_strictly_public_ip(ip_str):
                raise SSRFBlockedError(f"blocked_non_public_ip_literal:{ip_str}")
            return scheme, hostname, port, (ip_str,)
        except ValueError:
            pass

        rem = deadline - time.monotonic()
        if rem <= 0:
            raise MediaTimeoutError("dns_deadline_exceeded")

        fut = self._dns_executor.submit(self._dns_resolver, hostname, port)
        try:
            resolved_ips = fut.result(timeout=rem)
        except FuturesTimeoutError as exc:
            raise MediaTimeoutError("dns_resolution_timeout") from exc
        except Exception as exc:
            raise SSRFBlockedError(f"dns_resolution_failed:{hostname}") from exc

        if not resolved_ips:
            raise SSRFBlockedError(f"dns_empty_result:{hostname}")

        # Reject the entire hop if ANY candidate IP (A or AAAA) is non-public
        # (Optional opt-in: allow RFC 2544 198.18.0.0/15 TUN Fake-IP ONLY for resolved non-local hostnames)
        approved: list[str] = []
        for raw_ip in resolved_ips:
            if is_strictly_public_ip(raw_ip):
                approved.append(raw_ip)
            elif self._allow_fake_ip_proxy and not hostname.endswith(".local") and is_fake_ip_proxy_addr(raw_ip):
                approved.append(raw_ip)
            else:
                raise SSRFBlockedError(f"blocked_non_public_resolved_ip:{hostname}->{raw_ip}")

        return scheme, hostname, port, tuple(approved)

    def fetch_bytes(
        self,
        url: str,
        *,
        max_bytes: int = MAX_COVER_BYTES,
        total_deadline_sec: float = 8.0,
        headers: dict[str, str] | None = None,
    ) -> tuple[bytes, str]:
        """Stream-download outbound URL through per-hop HopPinnedNetworkBackend with zero proxy/keepalive."""
        if not url or not isinstance(url, str):
            raise SSRFBlockedError("empty_url")

        deadline = time.monotonic() + float(total_deadline_sec)
        current_url = url.strip()
        req_headers = [
            (b"User-Agent", b"ViralRadarMediaGateway/1.0"),
            (b"Accept", b"*/*"),
            (b"Connection", b"close"),
        ]
        if headers:
            for hk, hv in headers.items():
                if hk.lower() not in ("host", "connection", "user-agent"):
                    req_headers.append((hk.encode("latin-1"), hv.encode("latin-1")))

        for _hop in range(MAX_REDIRECT_HOPS + 1):
            scheme, hostname, port, approved_ips = self._resolve_and_approve_hop(current_url, deadline)
            hop_backend = HopPinnedNetworkBackend(
                expected_host=hostname,
                expected_port=port,
                approved_ips=approved_ips,
                deadline=deadline,
                dialer=self._dialer,
            )
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise MediaTimeoutError("total_deadline_exceeded")

            with httpcore.ConnectionPool(
                ssl_context=self._ssl_context,
                network_backend=hop_backend,
                max_connections=1,
                max_keepalive_connections=0,
            ) as pool:
                with pool.stream(
                    "GET",
                    current_url,
                    headers=req_headers,
                    extensions={"timeout": {"connect": rem, "read": rem, "write": rem, "pool": rem}},
                ) as resp:
                    status = resp.status
                    resp_headers = {
                        k.decode("latin-1").lower(): v.decode("latin-1", errors="replace")
                        for k, v in resp.headers
                    }
                    if status in (301, 302, 303, 307, 308):
                        location = resp_headers.get("location", "").strip()
                        if not location:
                            raise SafeMediaError("redirect_missing_location")
                        current_url = urljoin(current_url, location)
                        continue

                    if status != 200:
                        raise SafeMediaError(f"upstream_http_status:{status}")

                    cl_raw = resp_headers.get("content-length")
                    if cl_raw and cl_raw.isdigit() and int(cl_raw) > max_bytes:
                        raise MediaTooLargeError(f"content_length_exceeded:{cl_raw}>{max_bytes}")

                    buf = bytearray()
                    for chunk in resp.iter_stream():
                        if time.monotonic() > deadline:
                            raise MediaTimeoutError("stream_deadline_exceeded")
                        if not chunk:
                            continue
                        if len(buf) + len(chunk) > max_bytes:
                            raise MediaTooLargeError(f"stream_bytes_exceeded:{max_bytes}")
                        buf.extend(chunk)

                    content_type = resp_headers.get("content-type", "application/octet-stream")
                    return bytes(buf), content_type

        raise SafeMediaError("too_many_redirects")

    def validate_vendor_https_target(
        self,
        url: str,
        *,
        allowed_domain_suffixes: tuple[str, ...],
        deadline: float,
    ) -> tuple[str, int, tuple[str, ...]]:
        """[P1-05] Validate a vendor-returned URL (such as DashScope OSS upload_host or transcription_url):
        1. Strictly require `https://` and forbid embedded credentials;
        2. Forbid bare IP literals and require hostname to match `allowed_domain_suffixes`;
        3. Resolve DNS within deadline and require EVERY candidate IP to pass `is_strictly_public_ip`.
        """
        if not url or not isinstance(url, str):
            raise SSRFBlockedError("empty_vendor_url")
        clean_url = url.strip()
        parsed = urlparse(clean_url)
        if parsed.scheme.lower() != "https":
            raise SSRFBlockedError(f"vendor_https_required:{parsed.scheme}")
        host = (parsed.hostname or "").strip("[]").lower().rstrip(".")
        if not host or host == "localhost" or host.endswith(".localhost"):
            raise SSRFBlockedError(f"disallowed_vendor_host:{host}")
        if parsed.username or parsed.password:
            raise SSRFBlockedError("credentials_in_vendor_url_forbidden")
        try:
            ipaddress.ip_address(host)
            raise SSRFBlockedError(f"vendor_ip_literal_forbidden:{host}")
        except ValueError:
            pass

        norm_suffixes = tuple(s.lower().strip(".") for s in allowed_domain_suffixes if s and s.strip("."))
        if not norm_suffixes or not any(host == suf or host.endswith("." + suf) for suf in norm_suffixes):
            raise SSRFBlockedError(f"vendor_domain_not_allowed:{host}")

        _scheme, hostname, port, approved_ips = self._resolve_and_approve_hop(clean_url, deadline)
        return hostname, port, approved_ips

    def request_vendor_https(
        self,
        method: str,
        url: str,
        *,
        allowed_domain_suffixes: tuple[str, ...],
        headers: list[tuple[bytes, bytes]] | None = None,
        content: bytes | None = None,
        max_response_bytes: int = MAX_TRANSCRIPT_RESULT_BYTES,
        total_deadline_sec: float = 20.0,
        accepted_statuses: tuple[int, ...] = (200,),
    ) -> tuple[int, bytes, str]:
        """[P1-05] Execute a single-hop (zero-redirect) HTTPS request over HopPinnedNetworkBackend
        with total monotonic deadline and streaming response byte limit.
        """
        deadline = time.monotonic() + float(total_deadline_sec)
        clean_url = (url or "").strip()
        hostname, port, approved_ips = self.validate_vendor_https_target(
            clean_url,
            allowed_domain_suffixes=allowed_domain_suffixes,
            deadline=deadline,
        )
        hop_backend = HopPinnedNetworkBackend(
            expected_host=hostname,
            expected_port=port,
            approved_ips=approved_ips,
            deadline=deadline,
            dialer=self._dialer,
        )
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise MediaTimeoutError("total_deadline_exceeded")

        req_headers: list[tuple[bytes, bytes]] = [
            (b"User-Agent", b"ViralRadarMediaGateway/1.0"),
            (b"Connection", b"close"),
        ]
        if headers:
            for hk, hv in headers:
                if hk.lower() not in (b"host", b"connection", b"user-agent"):
                    req_headers.append((hk, hv))

        with httpcore.ConnectionPool(
            ssl_context=self._ssl_context,
            network_backend=hop_backend,
            max_connections=1,
            max_keepalive_connections=0,
        ) as pool:
            with pool.stream(
                method.upper(),
                clean_url,
                headers=req_headers,
                content=content,
                extensions={"timeout": {"connect": rem, "read": rem, "write": rem, "pool": rem}},
            ) as resp:
                status = resp.status
                resp_headers = {
                    k.decode("latin-1").lower(): v.decode("latin-1", errors="replace")
                    for k, v in resp.headers
                }
                if status in (301, 302, 303, 307, 308):
                    raise SSRFBlockedError(f"vendor_redirect_forbidden:{status}")
                if status not in accepted_statuses:
                    raise SafeMediaError(f"vendor_http_status:{status}")

                cl_raw = resp_headers.get("content-length")
                if cl_raw and cl_raw.isdigit() and int(cl_raw) > max_response_bytes:
                    raise MediaTooLargeError(f"content_length_exceeded:{cl_raw}>{max_response_bytes}")

                buf = bytearray()
                for chunk in resp.iter_stream():
                    if time.monotonic() > deadline:
                        raise MediaTimeoutError("stream_deadline_exceeded")
                    if not chunk:
                        continue
                    if len(buf) + len(chunk) > max_response_bytes:
                        raise MediaTooLargeError(f"stream_bytes_exceeded:{max_response_bytes}")
                    buf.extend(chunk)

                content_type = resp_headers.get("content-type", "application/octet-stream")
                return status, bytes(buf), content_type


def transcode_image_bytes_to_webp(raw_bytes: bytes, max_long_edge: int = MAX_COVER_LONG_EDGE) -> bytes:
    """Safely decode HEIC/JPEG/PNG/GIF/WebP bytes with pixel bomb limits and transcode frame 0 to WebP."""
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    with Image.open(io.BytesIO(raw_bytes)) as img:
        w, h = img.size
        if w <= 0 or h <= 0 or w > MAX_IMAGE_DIMENSION or h > MAX_IMAGE_DIMENSION or (w * h) > MAX_IMAGE_PIXELS:
            raise MediaTooLargeError(f"image_dimensions_exceeded:{w}x{h}")
        try:
            img.seek(0)
        except Exception:
            pass
        frame = img.convert("RGB") if img.mode not in ("RGB", "RGBA") else img.copy()
        frame.thumbnail((max_long_edge, max_long_edge), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        frame.save(out, format="WEBP", quality=82, method=4)
        return out.getvalue()


def cover_cache_filename(work_id: int, created_at: str, cover_url: str) -> str:
    digest = hashlib.sha256(f"{work_id}:{created_at}:{cover_url}".encode("utf-8")).hexdigest()[:16]
    return f"{work_id}_{digest}.webp"


def cleanup_work_cover_files(covers_dir: Path, work_ids: typing.Iterable[int]) -> int:
    """Delete cached cover WebP files for removed works under cover_publish_lock."""
    removed = 0
    if not covers_dir.exists():
        return 0
    with cover_publish_lock:
        for wid in work_ids:
            for p in covers_dir.glob(f"{int(wid)}_*.webp"):
                try:
                    p.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
    return removed


def _build_placeholder_webp() -> bytes:
    img = Image.new("RGB", (360, 480), color=(244, 244, 245))
    draw = ImageDraw.Draw(img)
    draw.rectangle([(24, 24), (336, 456)], outline=(228, 228, 231), width=2)
    draw.line([(130, 210), (230, 270)], fill=(212, 212, 216), width=3)
    draw.line([(230, 210), (130, 270)], fill=(212, 212, 216), width=3)
    buf = io.BytesIO()
    img.save(buf, format="WEBP", quality=80)
    return buf.getvalue()


PLACEHOLDER_WEBP_BYTES: bytes = _build_placeholder_webp()
PLACEHOLDER_WEBP_SHA256: str = hashlib.sha256(PLACEHOLDER_WEBP_BYTES).hexdigest()
