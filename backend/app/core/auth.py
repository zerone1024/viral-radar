from __future__ import annotations

import base64
import secrets
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.core.config import AppConfig


class FourChannelAuthMiddleware(BaseHTTPMiddleware):
    """Implements the 4-channel authentication matrix:
    1. GET /api/v1/health -> Public (no auth)
    2. /api/v1/worker/* and /api/v1/sync/* -> Machine Bearer Token (503 if unset, 401 if missing/invalid)
    3. Everything else -> Management channel (Caddy Basic Auth in prod; optional BACKEND_BASIC_AUTH_ENABLED locally)
    """

    def __init__(self, app, config: AppConfig) -> None:
        super().__init__(app)
        self._config = config

    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path

        # Channel 1: Minimal Liveness Probe
        if path == "/api/v1/health":
            return await call_next(request)

        # Channel 2 & 3: Machine Worker & Sync APIs
        if path.startswith("/api/v1/worker/") or path == "/api/v1/worker" or path.startswith("/api/v1/sync/") or path == "/api/v1/sync":
            expected_token = self._config.worker_api_token
            if not expected_token:
                return JSONResponse(
                    status_code=503,
                    content={"detail": "worker_api_token_unconfigured"},
                )
            auth_header = request.headers.get("authorization", "")
            scheme, _, credentials = auth_header.partition(" ")
            if scheme.lower() != "bearer" or not credentials:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "missing_or_invalid_bearer_token"},
                    headers={"WWW-Authenticate": "Bearer"},
                )
            if not secrets.compare_digest(credentials.strip().encode("utf-8"), expected_token.encode("utf-8")):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "invalid_bearer_token"},
                    headers={"WWW-Authenticate": "Bearer"},
                )
            return await call_next(request)

        # Channel 4: Browser Management API & Docs
        if self._config.backend_basic_auth_enabled:
            expected_user = self._config.basic_auth_user
            expected_pass = self._config.basic_auth_pass
            if not expected_pass:
                return JSONResponse(
                    status_code=503,
                    content={"detail": "backend_basic_auth_password_unconfigured"},
                )
            auth_header = request.headers.get("authorization", "")
            scheme, _, encoded = auth_header.partition(" ")
            if scheme.lower() != "basic" or not encoded:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "basic_auth_required"},
                    headers={"WWW-Authenticate": 'Basic realm="ViralRadar"'},
                )
            try:
                decoded = base64.b64decode(encoded.strip()).decode("utf-8")
                username, sep, password = decoded.partition(":")
                if not sep:
                    raise ValueError("malformed_basic_credentials")
            except Exception:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "malformed_basic_auth"},
                    headers={"WWW-Authenticate": 'Basic realm="ViralRadar"'},
                )
            user_ok = secrets.compare_digest(username.encode("utf-8"), expected_user.encode("utf-8"))
            pass_ok = secrets.compare_digest(password.encode("utf-8"), expected_pass.encode("utf-8"))
            if not (user_ok and pass_ok):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "invalid_basic_auth"},
                    headers={"WWW-Authenticate": 'Basic realm="ViralRadar"'},
                )

        return await call_next(request)
