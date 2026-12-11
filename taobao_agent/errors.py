#!/usr/bin/env python3
"""Typed errors for the Taobao agent.

Every error carries a stable ``code`` so a calling agent can branch on it
instead of parsing prose.
"""

from __future__ import annotations


class TaobaoError(Exception):
    """Base class for all agent errors."""

    code = "TAOBAO_ERROR"

    def __init__(self, message: str = "", *, detail: str | None = None):
        super().__init__(message or self.code)
        self.message = message or self.code
        self.detail = detail

    def to_dict(self) -> dict:
        data = {"code": self.code, "message": self.message}
        if self.detail:
            data["detail"] = self.detail
        return data


class NeedsLogin(TaobaoError):
    """No usable logged-in Taobao session. A human must scan the QR code."""

    code = "NEEDS_LOGIN"


class NeedsHumanVerification(TaobaoError):
    """Taobao risk control (slider / x5sec / RGV587) needs a human in the browser."""

    code = "NEEDS_HUMAN_VERIFICATION"


class RateLimited(TaobaoError):
    """The agent is being throttled locally or remotely."""

    code = "RATE_LIMITED"

    def __init__(
        self,
        message: str = "",
        *,
        retry_after: float | None = None,
        reason: str | None = None,
    ):
        super().__init__(message)
        self.retry_after = retry_after
        self.reason = reason

    def to_dict(self) -> dict:
        data = super().to_dict()
        if self.retry_after is not None:
            data["retry_after_seconds"] = round(float(self.retry_after), 1)
        if self.reason:
            data["reason"] = self.reason
        return data


class NotFound(TaobaoError):
    """The requested product or shop could not be found."""

    code = "NOT_FOUND"


class MtopError(TaobaoError):
    """An MTOP API call returned a non-success, non-auth response."""

    code = "MTOP_ERROR"

    def __init__(self, message: str = "", *, ret: str | None = None):
        super().__init__(message)
        self.ret = ret


class NeedsDesktopClient(TaobaoError):
    """Shop chat is only reachable through the Ali Wangwang/Qianniu client.

    Taobao removed the buyer-facing web chat in many flows; the ``aliim:``
    protocol launches the desktop client.  Install the Taobao Desktop client
    (and enable its MCP service) or type the message manually in the opened
    client.
    """

    code = "NEEDS_DESKTOP_CLIENT"


class NoMonitor(TaobaoError):
    """No background chat monitor is running (or the id is stale)."""

    code = "NO_MONITOR"


class BrowserClosed(TaobaoError):
    """The persistent browser was closed externally or crashed."""

    code = "BROWSER_CLOSED"


class BadInput(TaobaoError):
    """Caller supplied an unparseable product/shop/query value."""

    code = "BAD_INPUT"
