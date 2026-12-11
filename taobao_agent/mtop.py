#!/usr/bin/env python3
"""In-page signed MTOP client.

Taobao's H5 APIs are much less brittle than hash-suffixed CSS selectors, but
they must be called the way the page calls them:

* sign = md5(token & t & appKey & data), where ``token`` is the part of the
  ``_m_h5_tk`` cookie before the first underscore;
* the request must originate **inside** a taobao.com page so it carries the
  browser fingerprint and cookies (host HTTP clients get RGV587 quickly);
* the first call may return TOKEN_EMPTY and rotate ``_m_h5_tk`` -- retry once.

Transport order: same-origin-ish ``fetch`` first, JSONP second.  Both are
issued through ``page.evaluate``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import time
from typing import Any
from urllib.parse import quote, urlencode

from .errors import MtopError, NeedsHumanVerification, NeedsLogin

APP_KEY = "12574478"
H5API = "https://h5api.m.taobao.com/h5/{api}/{ver}/"
H5API_TMALL = "https://h5api.m.tmall.com/h5/{api}/{ver}/"
JSV = "2.7.4"

# ret fragments that mean "token is stale; rotate and retry"
_TOKEN_RET = ("TOKEN_EMPTY", "TOKEN_EXOIRED", "TOKEN_EXPIRED", "令牌为空", "令牌过期")
# ret fragments that mean "sign/token mismatch; retry once with a fresh token"
_ILLEGAL_RET = ("ILLEGAL_ACCESS", "非法请求")
# ret fragments that mean "risk control -- human needed"
_RISK_RET = (
    "RGV587",
    "USER_VALIDATE",
    "哎哟喂",
    "被挤爆",
    "PUNISH",
    "x5sec",
    "FAIL_SYS_USER_VALIDATE",
)
_LOGIN_RET = ("SESSION_EXPIRED", "AUTH_REQUIRED", "SID_INVALID", "请登录")


def compact_json(value: Any) -> str:
    """MTOP signs the exact serialized string, so keep it deterministic."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def sign_request(token: str, timestamp: str, data_json: str, app_key: str = APP_KEY) -> str:
    raw = f"{token}&{timestamp}&{app_key}&{data_json}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


class MtopClient:
    """Signed MTOP caller bound to a live Playwright page/context."""

    def __init__(self, context, page, pace=None, on_risk=None):
        self.context = context
        self.page = page
        self.pace = pace
        self.on_risk = on_risk

    # ------------------------------------------------------------------ token
    async def token(self, cookie_url: str = "https://h5api.m.taobao.com/") -> str:
        try:
            cookies = await self.context.cookies([cookie_url])
        except Exception:
            cookies = []
        if not cookies:
            try:
                cookies = await self.context.cookies()
            except Exception:
                cookies = []
        candidates = [
            c for c in cookies
            if c.get("name") == "_m_h5_tk" and c.get("value")
        ]
        if candidates:
            preferred = ".tmall.com" if "tmall" in cookie_url else ".taobao.com"
            preferred_api = (
                "h5api.m.tmall.com" if "tmall" in cookie_url else "h5api.m.taobao.com"
            )

            def rank(cookie):
                domain = str(cookie.get("domain", "")).lower()
                if domain == preferred_api:
                    return 0
                if domain == preferred:
                    return 1
                if domain.lstrip(".") == preferred.lstrip("."):
                    return 2
                return 3

            candidates.sort(key=rank)
            return candidates[0]["value"].split("_", 1)[0]
        return ""

    async def _drop_stale_token(self) -> None:
        """Let the server rotate the token; do not delete cookies blindly."""
        # Touching the jar is enough for some Playwright versions to refresh
        # the in-memory view; the actual rotation happens on the retry call.
        await self.token()

    # -------------------------------------------------------------- transport
    async def _request(
        self, api: str, ver: str, data_json: str, host: str | None = None
    ) -> dict | None:
        """Send one signed call.  Returns parsed JSON or None on transport error."""
        if self.pace is not None:
            await self.pace("mtop")
        base = H5API_TMALL if host == "tmall" else H5API
        cookie_url = (
            "https://h5api.m.tmall.com/" if host == "tmall"
            else "https://h5api.m.taobao.com/"
        )
        token = await self.token(cookie_url)
        timestamp = str(int(time.time() * 1000))
        signature = sign_request(token, timestamp, data_json)

        params = {
            "jsv": JSV,
            "appKey": APP_KEY,
            "t": timestamp,
            "sign": signature,
            "api": api,
            "v": ver,
            "type": "originaljson",
            "dataType": "json",
            "H5Request": "true",
            "AntiCreep": "true",
            "AntiFlood": "true",
            "data": data_json,
        }
        fetch_url = base.format(api=api.lower(), ver=ver) + "?" + urlencode(
            params, quote_via=quote
        )

        # --- attempt 1: fetch from inside the page (carries fingerprint) ---
        try:
            result = await self.page.evaluate(
                """
                async (url) => {
                  try {
                    const response = await fetch(url, {
                      credentials: 'include',
                      headers: {'Accept': 'application/json, text/plain, */*'},
                    });
                    const text = await response.text();
                    try {
                      return {ok: true, status: response.status, json: JSON.parse(text)};
                    } catch (e) {
                      return {ok: false, status: response.status, text: text.slice(0, 1500)};
                    }
                  } catch (e) {
                    return {ok: false, error: String(e)};
                  }
                }
                """,
                fetch_url,
            )
        except Exception:
            result = None

        parsed = self._coerce_result(result)
        if parsed is not None:
            return parsed

        # --- attempt 2: JSONP (works cross-origin even when CORS is closed) ---
        params.update({"type": "jsonp", "dataType": "jsonp"})
        callback = f"__tb_mtop_{int(time.time() * 1000)}_{random.randint(1000, 9999)}"
        jsonp_url = base.format(api=api.lower(), ver=ver) + "?" + urlencode(
            params, quote_via=quote
        )
        try:
            result = await self.page.evaluate(
                """
                async ({url, callback}) => {
                  return await new Promise((resolve) => {
                    const script = document.createElement('script');
                    const cleanup = () => {
                      try { delete window[callback]; } catch (e) {}
                      try { script.remove(); } catch (e) {}
                    };
                    window[callback] = (payload) => { cleanup(); resolve({ok: true, json: payload}); };
                    script.onerror = () => { cleanup(); resolve({ok: false, error: 'jsonp script error'}); };
                    script.src = url + '&callback=' + encodeURIComponent(callback);
                    document.head.appendChild(script);
                    setTimeout(() => { cleanup(); resolve({ok: false, error: 'jsonp timeout'}); }, 20000);
                  });
                }
                """,
                {"url": jsonp_url, "callback": callback},
            )
        except Exception:
            result = None
        return self._coerce_result(result)

    @staticmethod
    def _coerce_result(result: Any) -> dict | None:
        if not isinstance(result, dict) or not result.get("ok"):
            return None
        payload = result.get("json")
        if isinstance(payload, dict):
            return payload
        text = result.get("text") or ""
        if isinstance(text, str) and text.strip():
            stripped = text.strip()
            # strip a JSONP wrapper if the gateway ignored type=originaljson
            if stripped.startswith("mtopjsonp"):
                first = stripped.find("(")
                last = stripped.rfind(")")
                if first != -1 and last > first:
                    stripped = stripped[first + 1:last]
            try:
                return json.loads(stripped)
            except Exception:
                return None
        return None

    # ------------------------------------------------------------------- call
    async def call(
        self,
        api: str,
        ver: str,
        data: dict,
        *,
        attempts: int = 3,
        risk_backoff: float = 4.0,
        host: str | None = None,
    ) -> dict:
        """Call an MTOP API and return its ``data`` object.

        Raises NeedsLogin / NeedsHumanVerification / MtopError.
        """
        data_json = compact_json(data)
        last_ret = ""
        last_transport_error: Exception | None = None

        for attempt in range(attempts):
            payload = await self._request(api, ver, data_json, host=host)
            if payload is None:
                last_transport_error = MtopError(
                    f"MTOP transport failed for {api} (no response)"
                )
                await asyncio.sleep(0.8 + random.random() * 0.7)
                continue

            ret_value = payload.get("ret")
            if isinstance(ret_value, list):
                ret = str(ret_value[0]) if ret_value else ""
            elif isinstance(ret_value, str):
                ret = ret_value
            else:
                ret = ""
            last_ret = ret
            ret_upper = ret.upper()

            if ret_upper.startswith("SUCCESS"):
                data = payload.get("data") or {}
                if isinstance(data, str):
                    try:
                        data = json.loads(data)
                    except Exception:
                        data = {}
                return data

            if any(fragment in ret for fragment in _LOGIN_RET):
                raise NeedsLogin(
                    "Taobao session is not logged in or has expired.",
                    detail=ret,
                )

            if any(fragment in ret for fragment in _RISK_RET):
                if attempt + 1 < attempts:
                    await asyncio.sleep(risk_backoff + random.random() * 2.0)
                    continue
                if self.on_risk is not None:
                    self.on_risk(ret)
                raise NeedsHumanVerification(
                    "Taobao risk control blocked the API call. Open the browser "
                    "and complete the slider/login, then retry.",
                    detail=ret,
                )

            if any(fragment in ret for fragment in _TOKEN_RET):
                await self._drop_stale_token()
                await asyncio.sleep(0.4)
                continue

            if any(fragment in ret for fragment in _ILLEGAL_RET):
                await self._drop_stale_token()
                await asyncio.sleep(0.4)
                continue

            # Unknown non-success: one retry, then surface it.
            if attempt + 1 < attempts:
                await asyncio.sleep(1.0)
                continue
            raise MtopError(f"{api} failed: {ret}", ret=ret)

        if last_transport_error is not None:
            raise MtopError(str(last_transport_error))
        raise MtopError(f"{api} failed after {attempts} attempts: {last_ret}", ret=last_ret)
