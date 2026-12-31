"""Bound request memory and admission before multipart parsing or image decoding."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from fastapi import Request
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from artsearch.api.config import SearchApiConfig


def boundary_error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message}},
        status_code=status,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            **({"Retry-After": "3"} if status == 503 else {}),
        },
    )


class RequestBudgetMiddleware:
    """Per-process admission holds a slot through parsing, decoding and response.

    Raw bytes are bounded in memory before any parser sees them. In particular,
    Content-Length is only an early hint, never the enforcement mechanism.
    """

    def __init__(self, app: ASGIApp, settings: SearchApiConfig) -> None:
        self.app = app
        self.settings = settings
        self.active = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        guarded = path in {
            "/api/search-by-image", "/api/result-feedback", "/api/site-visit",
            "/api/report-image",
        }
        if scope["type"] != "http" or scope.get("method") != "POST" or not guarded:
            await self.app(scope, receive, send)
            return
        if self.active >= self.settings.max_concurrent_uploads:
            await boundary_error(503, "request_busy", "Search is busy. Try again shortly.")(
                scope, receive, send
            )
            return
        self.active += 1
        try:
            cap = (
                self.settings.max_upload_bytes + self.settings.multipart_overhead_bytes
                if path == "/api/search-by-image" else 16_384
            )
            body = bytearray()
            try:
                async with asyncio.timeout(self.settings.upload_timeout_seconds):
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            return
                        chunk = message.get("body", b"")
                        if len(body) + len(chunk) > cap:
                            await boundary_error(
                                413, "upload_too_large", "The request exceeds the upload limit."
                            )(scope, receive, send)
                            return
                        body.extend(chunk)
                        if not message.get("more_body", False):
                            break
            except TimeoutError:
                await boundary_error(408, "upload_timeout", "The upload took too long.")(
                    scope, receive, send
                )
                return
            delivered = False

            async def bounded_receive() -> Message:
                nonlocal delivered
                if delivered:
                    return await receive()
                delivered = True
                payload = bytes(body)
                body.clear()
                return {"type": "http.request", "body": payload, "more_body": False}

            await self.app(scope, bounded_receive, send)
        finally:
            self.active -= 1


class StrictImageUploadRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()
        if self.path != "/api/search-by-image":
            return handler

        async def guarded(request: Request) -> Response:
            allowed = {
                "image", "session_key", "artist_id", "clip_first_half", "clip_second_half",
                "csd_first_half", "csd_second_half",
            }
            try:
                async with request.form(max_files=1, max_fields=6, max_part_size=1024) as form:
                    names = [key for key, _ in form.multi_items()]
                    if len(names) != len(set(names)) or not set(names) <= allowed:
                        return boundary_error(
                            400, "invalid_request", "Unexpected or duplicate upload fields."
                        )
                    return await handler(request)
            except HTTPException as exc:
                if exc.status_code != 400:
                    raise
                return boundary_error(400, "invalid_request", "Invalid image upload form.")

        return guarded
