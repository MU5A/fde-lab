"""Time every API request, after it has been answered.

A plain ASGI wrapper. The row is written in a worker thread once the response has been sent, so a
slow disk delays the next measurement and not the caller, and never blocks the event loop.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

from starlette.concurrency import run_in_threadpool

from .telemetry import Telemetry


class HttpTelemetry:
    def __init__(self, app, telemetry: Telemetry):
        self.app = app
        self.telemetry = telemetry

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        status = 500  # what the caller gets if the app raises before it answers

        async def watched(message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        begin = time.perf_counter()
        try:
            await self.app(scope, receive, watched)
        finally:
            seconds = time.perf_counter() - begin
            # The template, never the path: paths carry request ids, and a scanner's made-up
            # paths would each become a new series.
            route = getattr(scope.get("route"), "path", "unmatched")
            tenant = scope.get("state", {}).get("tenant")
            await run_in_threadpool(
                self.telemetry.record_http,
                datetime.now(UTC),
                tenant,
                scope["method"],
                route,
                status,
                seconds,
            )
