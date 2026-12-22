"""FastAPI / Starlette 미들웨어 (보안 헤더·선택 Bearer 인증)."""

from __future__ import annotations

import os

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from memory_api import identity


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """브라우저·프록시 기본 보안 헤더."""

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=()")
        return response


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Bind every private route to a server-selected vault."""

    PUBLIC_PATHS = frozenset(
        {
            "/",
            "/health",
            "/ready",
            "/docs",
            "/redoc",
            "/openapi.json",
        }
    )

    def __init__(self, app, bearer_token: str | None):
        super().__init__(app)
        self._token = bearer_token

    async def dispatch(self, request: Request, call_next):
        if request.url.path not in self.PUBLIC_PATHS:
            try:
                request.state.vault, request.state.review, request.state.policy = identity(request, self._token)
            except HTTPException as exc:
                return JSONResponse(
                    status_code=exc.status_code, content={"error": {"code": "access_denied", "message": exc.detail}}
                )
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response


class UploadLimit:
    """Limit incoming multipart bodies before the framework spools their contents."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            return await self.app(scope, receive, send)
        if not scope["path"].rstrip("/").endswith("/v1/upload"):
            return await self.app(scope, receive, send)
        remaining = int(os.getenv("AGENT_UPLOAD_MAX_BYTES", str(25 * 1024 * 1024))) + 65536

        async def limited():
            nonlocal remaining
            message = await receive()
            remaining -= len(message.get("body", b""))
            if remaining < 0:
                raise HTTPException(413, "Upload too large.")
            return message

        await self.app(scope, limited, send)
