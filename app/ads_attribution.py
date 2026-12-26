# SPDX-License-Identifier: AGPL-3.0-or-later
"""Campaign attribution for ads.tg11.org, without tracking anyone.

OFF unless FLOWBOARD_ADS_URL and FLOWBOARD_ADS_TOKEN are set, so a self-hosted
copy of Flowboard never reports anything to anyone.

  landing  : a visit carrying ?ads_c=<campaign id> sets a first-party cookie on this
             origin holding ONLY that number (30 days). No user id, no device id.
  signup   : when a brand-new account is created, the campaign id from that cookie is
             reported server to server as one conversion. Nothing about the person is sent.

Reporting never blocks or fails a signup: short timeout, background thread, errors swallowed.
"""
import json
import logging
import os
import re
import threading
import urllib.parse
import urllib.request

COOKIE = "ads_c"
MAX_AGE = 30 * 24 * 3600
_ID = re.compile(r"^[0-9]{1,9}$")
log = logging.getLogger("flowboard.ads")


def _cfg():
    return os.environ.get("FLOWBOARD_ADS_URL", "").strip(), os.environ.get("FLOWBOARD_ADS_TOKEN", "").strip()


def enabled() -> bool:
    url, token = _cfg()
    return bool(url and token)


def _campaign_from_query(query_string: bytes) -> str:
    vals = urllib.parse.parse_qs(query_string.decode("latin-1")).get(COOKIE, [""])
    return vals[0] if _ID.match(vals[0]) else ""


class AdsCampaignCookie:
    """Pure ASGI middleware: remember the campaign id from ?ads_c= in a first-party cookie."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        cid = ""
        if scope["type"] == "http" and scope["method"] in ("GET", "HEAD"):
            cid = _campaign_from_query(scope.get("query_string", b""))
        if not cid:
            return await self.app(scope, receive, send)

        async def send_with_cookie(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"set-cookie",
                                f"{COOKIE}={cid}; Max-Age={MAX_AGE}; Path=/; Secure; HttpOnly; SameSite=Lax".encode()))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_cookie)


def install(app) -> None:
    if enabled():
        app.add_middleware(AdsCampaignCookie)


def _post(url: str, token: str, body: bytes) -> None:
    try:
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=3).read()
    except Exception as exc:  # never let attribution break anything
        log.info("ads conversion not reported (%s)", type(exc).__name__)


def report_signup(request, kind: str = "signup", value: float = 0.0) -> None:
    """Call right after a NEW account is created. Safe to call anywhere; never raises."""
    try:
        url, token = _cfg()
        cid = request.cookies.get(COOKIE, "")
        if not (url and token and _ID.match(cid)):
            return
        body = json.dumps({"campaign_id": int(cid), "kind": kind, "value": value}).encode()
        threading.Thread(target=_post, args=(url, token, body), daemon=True).start()
    except Exception:
        pass
