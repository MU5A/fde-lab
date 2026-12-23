"""The operations page: `GET /admin` asks for a token, `POST /admin` shows the deployment.

Read-only, and without a line of JavaScript. The page is plain HTML built here, so the content
policy can forbid every script, and a value that slipped past escaping would still not run.

The token is posted in the form body and is never put in a cookie, a URL or the page that comes
back. With no cookie there is nothing for another site to ride on, so a forged form is only an
unsigned request. The price is that a person pastes a token each time (see docs/handoff.md).

It cannot restart anything. The API process has no right to stop itself or its worker, and a page
that is served by the thing that broke is the wrong place for the repair: the runbook is.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from html import escape
from urllib.parse import parse_qs

from fastapi import FastAPI, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse

from ..deploy import process
from ..deploy.state import State
from .runbook import find

log = logging.getLogger(__name__)
MAX_BODY = 16_384
HISTORY = 10
# Outcomes that need nobody. Every other one links to the runbook.
FINE = frozenset({"deployed", "unchanged", "worker_restarted"})

STYLE = """
:root{color-scheme:light dark;--ok:#1a7f4b;--warn:#9a6700;--bad:#c0282d;--dim:#6b7280;--line:#8884}
body{font:15px/1.5 system-ui,sans-serif;max-width:62rem;margin:2rem auto;padding:0 1rem}
h1{font-size:1.4rem}h2{font-size:1.1rem;margin-top:2rem}
.wide{overflow-x:auto}table{border-collapse:collapse;width:100%}
th,td{text-align:left;padding:.35rem .8rem .35rem 0;border-bottom:1px solid var(--line)}
td{vertical-align:top}.s{font-weight:600;white-space:nowrap}
.ok{color:var(--ok)}.warn{color:var(--warn)}.critical{color:var(--bad)}.dim{color:var(--dim)}
pre{padding:.7rem;border:1px solid var(--line);border-radius:6px;white-space:pre-wrap}
input{width:100%;box-sizing:border-box;padding:.5rem;font:inherit}
button{margin-top:.8rem;padding:.5rem 1rem;font:inherit}
@media(prefers-color-scheme:dark){:root{--ok:#4cc38a;--warn:#e2b340;--bad:#ff7b80;--dim:#9ca3af}}
"""
_STYLE_HASH = base64.b64encode(hashlib.sha256(STYLE.encode()).digest()).decode()
HEADERS = {
    "Content-Security-Policy": (
        f"default-src 'none'; style-src 'sha256-{_STYLE_HASH}'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"
    ),
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
STATUS_TEXT = {
    "ok": "ok",
    "warn": "warning",
    "critical": "critical",
    "not_enough_data": "not enough data",
}


def deployment(state: State) -> dict:
    """What the state directory says runs, and the last deploys. No secret is read."""
    recent = []
    for entry in reversed(state.history()[-HISTORY:]):
        timings = entry.get("timings")
        recent.append(
            {
                "at": entry.get("at"),
                "release": entry.get("release"),
                "outcome": entry.get("outcome"),
                "serving": entry.get("serving"),
                "downtime_s": timings.get("downtime_s") if isinstance(timings, dict) else None,
            }
        )
    return {
        "current": (state.current() or {}).get("release"),
        "api": process.running_release(state, "api"),
        "worker": process.running_release(state, "worker"),
        "recent": recent,
    }


def _document(title: str, body: str, status: int) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width'>"
        f"<title>{escape(title)}</title><style>{STYLE}</style></head><body>{body}</body></html>",
        status_code=status,
        headers=HEADERS,
    )


def sign_in(message: str = "", status: int = 200) -> HTMLResponse:
    note = f"<p class='s critical'>{escape(message)}</p>" if message else ""
    return _document(
        "Operations: sign in",
        f"<h1>Operations</h1>{note}<form method='post' action='/admin'>"
        "<label for='token'>Access token of an administrator</label>"
        "<input id='token' name='token' type='password' autocomplete='off' required>"
        "<button>Show the deployment</button></form>"
        "<p class='dim'>The token is sent once and not kept. Reload the next page to refresh.</p>",
        status,
    )


def _status(value: str) -> str:
    known = value if value in ("ok", "warn", "critical") else "dim"
    return f"<span class='s {known}'>{escape(STATUS_TEXT.get(value, value))}</span>"


def _when(at: object) -> str:
    if not isinstance(at, int | float):
        return ""
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _cells(*cells: str) -> str:
    return "<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>"


def _table(head: tuple[str, ...], rows: list[str]) -> str:
    top = "".join(f"<th>{escape(h)}</th>" for h in head)
    return f"<div class='wide'><table><tr>{top}</tr>{''.join(rows)}</table></div>"


def _text(value: object) -> str:
    return "" if value is None else escape(str(value))


def _runbook(codes: list[str]) -> str:
    """The entries for these codes, once each, in the order given."""
    shown: dict[str, str] = {}
    for code in codes:
        entry = find(code)
        if entry is None:
            shown[code] = f"<h3>{escape(code)}</h3><p>The runbook has no entry for this code.</p>"
        elif entry.id not in shown:
            shown[entry.id] = f"<h3>{escape(entry.title)}</h3><pre>{escape(entry.text)}</pre>"
    return "".join(shown.values())


def render(report: dict | None, running: dict | None, now: datetime) -> HTMLResponse:
    """The page. Either half may be missing, and says so: the other is still worth having."""
    codes: list[str] = []
    parts: list[str] = []
    # An unreadable half must never leave the page looking healthy.
    overall = "critical" if report is None or running is None else report["status"]
    read_at = _text(_when(now.timestamp()))
    top = f"<h1>Operations</h1><p>Overall: {_status(overall)}. Read at {read_at}.</p>"

    parts.append("<h2>Release</h2>")
    if running is None:
        parts.append("<p class='s critical'>The state directory cannot be read.</p>")
    else:
        for service in ("api", "worker"):
            if running[service] is None:
                codes.append(f"{service}_null")
        parts.append(
            _table(
                ("Should serve", "API process", "Worker process"),
                [
                    _cells(
                        *(
                            _text(running[k]) or "<span class='s critical'>none</span>"
                            for k in ("current", "api", "worker")
                        )
                    )
                ],
            )
        )

    parts.append("<h2>Health</h2>")
    if report is None:
        codes.append("health_unavailable")
        parts.append("<p class='s critical'>The health records cannot be read.</p>")
    else:
        rows = []
        blocks = [("all regions", report["platform"])]
        blocks += [(t["tenant"], t) for t in report["tenants"]]
        for name, block in blocks:
            for s in block["signals"]:
                if s["status"] in ("warn", "critical"):
                    codes.append(s["name"])
                rows.append(
                    _cells(
                        _text(name),
                        f"<code>{_text(s['name'])}</code>",
                        _status(s["status"]),
                        _text(s["value"]),
                        _text(s["n"]),
                        _text(s["detail"]),
                    )
                )
        parts.append(_table(("Where", "Signal", "Status", "Value", "Based on", "Detail"), rows))

    if running is not None:
        parts.append(f"<h2>Last {HISTORY} deploys</h2>")
        rows = []
        for entry in running["recent"]:
            fine = entry["outcome"] in FINE
            rows.append(
                _cells(
                    _text(_when(entry["at"])),
                    _text(entry["release"]),
                    f"<span class='{'' if fine else 's warn'}'>{_text(entry['outcome'])}</span>",
                    _text(entry["serving"]) or "nothing",
                    _text(entry["downtime_s"]),
                )
            )
        parts.append(
            _table(("When", "Release", "Outcome", "Serving after", "Downtime, seconds"), rows)
        )
        # Only the latest: an old refusal that was put right needs nobody.
        if running["recent"] and running["recent"][0]["outcome"] not in FINE:
            codes.append(str(running["recent"][0]["outcome"]))

    # First on the page: below thirty rows of signals, nobody in a hurry would find it.
    if codes:
        top += f"<h2>What to do</h2>{_runbook(codes)}"
    return _document("Operations", top + "".join(parts), 200)


async def _posted_token(request: Request) -> str | None:
    """The form's token, or None for a body that is not the form or is too large to be one."""
    kind = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if kind != "application/x-www-form-urlencoded":
        return None
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            return None
    values = parse_qs(body.decode("latin-1")).get("token", [])
    return values[0].strip() if len(values) == 1 else None


def add_page(
    app: FastAPI,
    identify: Callable,
    health: Callable[[], dict],
    running: Callable[[], dict],
) -> None:
    def read(source: Callable[[], dict], what: str) -> dict | None:
        try:
            return source()
        except (sqlite3.Error, OSError, json.JSONDecodeError) as exc:
            log.error("the operations page could not read the %s: %s", what, type(exc).__name__)
            return None

    @app.get("/admin", include_in_schema=False)
    def ask() -> HTMLResponse:
        return sign_in()

    @app.post("/admin", include_in_schema=False)
    async def show(request: Request) -> HTMLResponse:
        token = await _posted_token(request)
        if not token:
            return sign_in("Paste a token.", 400)

        def answer() -> HTMLResponse:
            try:
                user = identify(request, token)
            except HTTPException as exc:
                return sign_in(f"Refused: {exc.detail}", exc.status_code)
            if user.role != "admin":
                return sign_in("Refused: this page is for administrators.", 403)
            return render(
                read(health, "health records"),
                read(running, "state directory"),
                datetime.now(UTC),
            )

        return await run_in_threadpool(answer)
