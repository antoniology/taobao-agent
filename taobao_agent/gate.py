#!/usr/bin/env python3
"""Global outbound-request gate.

Taobao risk control is triggered by bursts, not by total volume alone.  This
module enforces hard limits across **all** agent actions and across processes
(MCP server + CLI) via a small state file + ``fcntl`` lock:

* one action at a time (in-process asyncio lock + cross-process flock);
* randomized minimum intervals per action kind (navigate, mtop, chat_open,
  chat_send, chat_file, ui, cart);
* a per-minute cap and a short burst cap;
* chat-open and chat-send caps with cooldowns;
* a circuit breaker: any CAPTCHA/RGV587 blocks all non-login actions for 15
  minutes instead of hammering the server.

Tool calls that would wait longer than ``max_wait`` receive a ``RATE_LIMITED``
error with ``retry_after_seconds`` rather than hanging.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import fcntl
except Exception:  # pragma: no cover - non-POSIX fallback
    fcntl = None

from .errors import RateLimited

DEFAULT_INTERVALS: dict[str, tuple[float, float]] = {
    "default": (2.0, 3.5),
    "navigate": (5.0, 8.0),
    "mtop": (2.5, 4.0),
    "ui": (2.0, 4.0),
    "chat_open": (20.0, 30.0),
    "chat_send": (5.0, 8.0),
    "chat_file": (6.0, 9.0),
    "cart": (4.0, 7.0),
    "login": (5.0, 8.0),
}

CHAT_SEND_KINDS = ("chat_send", "chat_file")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _fresh_state() -> dict:
    return {
        "version": 1,
        "last": {},
        "events": [],
        "blocked_until": 0.0,
        "reason": None,
    }


class RateGate:
    """Hard, cross-process request limiter."""

    def __init__(
        self,
        state_path: str | os.PathLike,
        *,
        intervals: dict[str, tuple[float, float]] | None = None,
        max_per_minute: int | None = None,
        max_burst: int | None = None,
        burst_window: float = 10.0,
        max_wait: float | None = None,
        risk_block_seconds: float | None = None,
        chat_open_limit: int | None = None,
        chat_open_window: float = 600.0,
        chat_open_cooldown: float = 120.0,
        chat_send_limit: int | None = None,
        chat_send_window: float = 600.0,
        chat_send_cooldown: float = 60.0,
    ):
        self.state_path = Path(state_path)
        self.intervals = {**DEFAULT_INTERVALS, **(intervals or {})}
        self.max_per_minute = max_per_minute or _env_int("TAOBAO_GATE_MAX_PER_MIN", 12)
        self.max_burst = max_burst or _env_int("TAOBAO_GATE_MAX_BURST", 4)
        self.burst_window = burst_window
        self.max_wait = (
            _env_float("TAOBAO_GATE_MAX_WAIT", 30.0)
            if max_wait is None
            else max_wait
        )
        self.risk_block_seconds = (
            _env_float("TAOBAO_GATE_RISK_BLOCK", 900.0)
            if risk_block_seconds is None
            else risk_block_seconds
        )
        self.chat_open_limit = (
            _env_int("TAOBAO_GATE_CHAT_OPENS", 3)
            if chat_open_limit is None
            else chat_open_limit
        )
        self.chat_open_window = chat_open_window
        self.chat_open_cooldown = chat_open_cooldown
        self.chat_send_limit = (
            _env_int("TAOBAO_GATE_CHAT_SENDS", 8)
            if chat_send_limit is None
            else chat_send_limit
        )
        self.chat_send_window = chat_send_window
        self.chat_send_cooldown = chat_send_cooldown

        self._async_lock = asyncio.Lock()
        self._thread_lock = threading.Lock()
        self._fallback = _fresh_state()

    # ------------------------------------------------------------------ state
    def _decide(
        self, state: dict, kind: str, now: float, bypass_block: bool = False
    ) -> tuple[dict, dict]:
        blocked_until = float(state.get("blocked_until") or 0)
        if blocked_until > now and not bypass_block:
            return state, {
                "ok": False,
                "blocked": True,
                "wait": blocked_until - now,
                "reason": state.get("reason") or "risk_control",
            }

        events = [
            event for event in state.get("events") or []
            if isinstance(event, dict) and now - float(event.get("t", 0)) < 600
        ]
        state["events"] = events[-500:]

        last_by_kind = state.setdefault("last", {})
        low, high = self.intervals.get(kind, self.intervals["default"])
        interval = random.uniform(low, high)
        last = float(last_by_kind.get(kind) or 0)
        wait = max(0.0, last + interval - now)

        minute_events = [e for e in events if now - float(e.get("t", 0)) < 60]
        if len(minute_events) >= self.max_per_minute:
            oldest = float(minute_events[0].get("t", now))
            wait = max(wait, 60.0 - (now - oldest) + 0.2)

        burst_events = [
            e for e in events if now - float(e.get("t", 0)) < self.burst_window
        ]
        if len(burst_events) >= self.max_burst:
            oldest = float(burst_events[0].get("t", now))
            wait = max(wait, self.burst_window - (now - oldest) + 0.2)

        if kind == "chat_open":
            opens = [
                e for e in events
                if e.get("kind") == "chat_open"
                and now - float(e.get("t", 0)) < self.chat_open_window
            ]
            if len(opens) >= self.chat_open_limit:
                state["blocked_until"] = now + self.chat_open_cooldown
                state["reason"] = (
                    f"chat-open cap reached ({self.chat_open_limit} per "
                    f"{int(self.chat_open_window / 60)} min)"
                )
                return state, {
                    "ok": False,
                    "blocked": True,
                    "wait": self.chat_open_cooldown,
                    "reason": state["reason"],
                }

        if kind in CHAT_SEND_KINDS:
            sends = [
                e for e in events
                if e.get("kind") in CHAT_SEND_KINDS
                and now - float(e.get("t", 0)) < self.chat_send_window
            ]
            if len(sends) >= self.chat_send_limit:
                state["blocked_until"] = now + self.chat_send_cooldown
                state["reason"] = (
                    f"chat-send cap reached ({self.chat_send_limit} per "
                    f"{int(self.chat_send_window / 60)} min)"
                )
                return state, {
                    "ok": False,
                    "blocked": True,
                    "wait": self.chat_send_cooldown,
                    "reason": state["reason"],
                }

        if wait > 0:
            return state, {"ok": False, "wait": wait}

        last_by_kind[kind] = now
        events.append({"t": now, "kind": kind})
        state["events"] = events[-500:]
        return state, {"ok": True, "wait": 0.0}

    def _reserve(self, kind: str, bypass_block: bool = False) -> dict:
        now = time.time()
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(self.state_path, "a+", encoding="utf-8") as handle:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    handle.seek(0)
                    raw = handle.read()
                    state = json.loads(raw) if raw.strip() else _fresh_state()
                except Exception:
                    state = _fresh_state()
                state, decision = self._decide(state, kind, now, bypass_block)
                try:
                    handle.seek(0)
                    handle.truncate()
                    json.dump(state, handle, ensure_ascii=False)
                    handle.flush()
                    os.fsync(handle.fileno())
                finally:
                    if fcntl is not None:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return decision
        except Exception:
            with self._thread_lock:
                self._fallback, decision = self._decide(
                    self._fallback, kind, now, bypass_block
                )
                return decision

    # ------------------------------------------------------------------- wait
    async def wait(self, kind: str = "default", *, bypass_block: bool = False) -> None:
        async with self._async_lock:
            deadline = time.monotonic() + self.max_wait
            while True:
                decision = await asyncio.to_thread(
                    self._reserve, kind, bypass_block
                )
                if decision.get("ok"):
                    return
                wait = float(decision.get("wait") or 0.0)
                reason = decision.get("reason")
                if decision.get("blocked") and not bypass_block:
                    raise RateLimited(
                        f"Taobao rate gate is blocking {kind}: {reason}. "
                        f"Wait {wait:.0f}s or call taobao_resume after a human "
                        "solves the verification.",
                        retry_after=wait,
                        reason=reason,
                    )
                if wait <= 0:
                    wait = 0.5
                if wait > self.max_wait or time.monotonic() + wait > deadline:
                    raise RateLimited(
                        f"Rate limit for {kind}: retry in {wait:.0f}s.",
                        retry_after=wait,
                        reason=reason or "pacing",
                    )
                await asyncio.sleep(max(0.2, min(wait, 5.0)))

    # --------------------------------------------------------------- blocking
    def block(self, seconds: float, reason: str) -> dict:
        now = time.time()
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(self.state_path, "a+", encoding="utf-8") as handle:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    handle.seek(0)
                    raw = handle.read()
                    state = json.loads(raw) if raw.strip() else _fresh_state()
                except Exception:
                    state = _fresh_state()
                state["blocked_until"] = max(
                    float(state.get("blocked_until") or 0), now + float(seconds)
                )
                state["reason"] = reason
                handle.seek(0)
                handle.truncate()
                json.dump(state, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except Exception:
            with self._thread_lock:
                self._fallback["blocked_until"] = max(
                    float(self._fallback.get("blocked_until") or 0),
                    now + float(seconds),
                )
                self._fallback["reason"] = reason
        return self.status()

    def clear_block(self) -> dict:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(self.state_path, "a+", encoding="utf-8") as handle:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    handle.seek(0)
                    raw = handle.read()
                    state = json.loads(raw) if raw.strip() else _fresh_state()
                except Exception:
                    state = _fresh_state()
                state["blocked_until"] = 0.0
                state["reason"] = None
                handle.seek(0)
                handle.truncate()
                json.dump(state, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except Exception:
            with self._thread_lock:
                self._fallback["blocked_until"] = 0.0
                self._fallback["reason"] = None
        return self.status()

    # ----------------------------------------------------------------- status
    def status(self) -> dict[str, Any]:
        now = time.time()
        try:
            with open(self.state_path, "a+", encoding="utf-8") as handle:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
                try:
                    handle.seek(0)
                    raw = handle.read()
                    state = json.loads(raw) if raw.strip() else _fresh_state()
                except Exception:
                    state = dict(self._fallback)
                finally:
                    if fcntl is not None:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except Exception:
            with self._thread_lock:
                state = dict(self._fallback)

        blocked_until = float(state.get("blocked_until") or 0)
        retry_after = max(0.0, blocked_until - now)
        events = [
            e for e in state.get("events") or []
            if isinstance(e, dict) and now - float(e.get("t", 0)) < 600
        ]
        last = {}
        for kind, ts in (state.get("last") or {}).items():
            try:
                last[kind] = datetime.fromtimestamp(float(ts)).isoformat(
                    timespec="seconds"
                )
            except Exception:
                last[kind] = ts
        return {
            "blocked": retry_after > 0,
            "retry_after_seconds": round(retry_after, 1),
            "reason": state.get("reason"),
            "events_last_minute": sum(
                1 for e in events if now - float(e.get("t", 0)) < 60
            ),
            "chat_opens_last_10min": sum(
                1 for e in events
                if e.get("kind") == "chat_open"
                and now - float(e.get("t", 0)) < self.chat_open_window
            ),
            "chat_sends_last_10min": sum(
                1 for e in events
                if e.get("kind") in CHAT_SEND_KINDS
                and now - float(e.get("t", 0)) < self.chat_send_window
            ),
            "last": last,
            "limits": {
                "max_per_minute": self.max_per_minute,
                "max_burst": self.max_burst,
                "burst_window_seconds": self.burst_window,
                "max_wait_seconds": self.max_wait,
                "chat_open_limit": self.chat_open_limit,
                "chat_open_window_seconds": self.chat_open_window,
                "chat_send_limit": self.chat_send_limit,
                "chat_send_window_seconds": self.chat_send_window,
                "risk_block_seconds": self.risk_block_seconds,
                "intervals": {
                    kind: [round(low, 1), round(high, 1)]
                    for kind, (low, high) in self.intervals.items()
                },
            },
        }
