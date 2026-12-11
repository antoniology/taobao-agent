#!/usr/bin/env python3
"""Customer-service chat bridge.

Taobao's buyer-side chat has two viable transports:

1. **Taobao Desktop client MCP** — the desktop app can expose an MCP server at
   ``http://127.0.0.1:3654/mcp`` with ``open_chat`` / ``send_chat_message``.
   This is the only fully headless way to send.  We connect over streamable
   HTTP and map our context onto whatever schema the app publishes.
2. **Browser UI** — the product/shop page "联系卖家/联系客服" button, driven by
   ``TaobaoAgent`` in ``agent.py``.  If Taobao only offers an ``aliim:``
   launcher, the caller gets ``NEEDS_DESKTOP_CLIENT`` and the browser is left
   open for a human.

Nothing here auto-replies to a seller or sends without an explicit message.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from .parsers import JS_CHAT_MESSAGES

try:  # pragma: no cover - import guard
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
except Exception:  # pragma: no cover
    ClientSession = None  # type: ignore
    streamablehttp_client = None  # type: ignore

DEFAULT_DESKTOP_URL = "http://127.0.0.1:3654/mcp"
DEFAULT_DESKTOP_PORT = 3654

_LOCAL_CALLBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def validate_callback_url(url: str | None) -> str | None:
    """Only local callbacks by default; remote requires an explicit opt-in."""
    if not url:
        return None
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("callback_url must be an http(s) URL")
    import os

    allow_remote = os.getenv("TAOBAO_CHAT_ALLOW_REMOTE_CALLBACK", "").lower() in (
        "1", "true", "yes", "on",
    )
    if parsed.hostname not in _LOCAL_CALLBACK_HOSTS and not allow_remote:
        raise ValueError(
            "callback_url must point at localhost unless "
            "TAOBAO_CHAT_ALLOW_REMOTE_CALLBACK=1"
        )
    return url


class ChatMonitor:
    """Poll an open chat frame in the background and queue new messages.

    The task never holds the agent lock while sleeping; each poll takes the
    lock briefly.  ``wait_for_new`` waits on an ``asyncio.Event`` instead of
    sleeping in a loop, so a caller can wait without burning time.
    """

    def __init__(
        self,
        agent,
        page,
        frame,
        context: dict,
        *,
        baseline: set[str] | None = None,
        interval: float = 8.0,
        callback_url: str | None = None,
        session=None,
    ):
        self.agent = agent
        self.page = page
        self.frame = frame
        self.context = context or {}
        self.interval = max(3.0, min(float(interval or 8.0), 60.0))
        self.callback_url = callback_url
        self.session = session
        self.id = f"chat-{int(time.time())}-{random.randint(1000, 9999)}"
        self.messages: list[dict] = []
        self._seen: set[str] = set(baseline or set())
        self._next_id = 1
        self._event = asyncio.Event()
        self._task: asyncio.Task | None = None
        self.running = False
        self.last_error: str | None = None
        self.last_poll: float | None = None
        self.started_at = time.time()
        self.seller = (
            self.context.get("shop")
            or self.context.get("seller_nick")
            or self.context.get("target")
        )
        self.surface_url = page.url if page is not None else None

    async def start(self) -> "ChatMonitor":
        self.running = True
        self._task = asyncio.create_task(
            self._run(), name=f"taobao-chat-monitor-{self.id}"
        )
        return self

    async def _run(self) -> None:
        try:
            while self.running:
                await asyncio.sleep(self.interval)
                if not self.running:
                    break
                try:
                    await self._poll()
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    self.running = False
                    break
        except asyncio.CancelledError:
            pass
        finally:
            self.running = False

    async def _poll(self) -> list[dict]:
        async with self.agent._lock:
            data = await self.frame.evaluate(JS_CHAT_MESSAGES)
        self.last_poll = time.time()

        new_messages: list[dict] = []
        for item in data or []:
            key = item.get("key")
            if not key or key in self._seen:
                continue
            self._seen.add(key)
            is_self = bool(item.get("self"))
            message = {
                "id": self._next_id,
                "self": is_self,
                "seller": not is_self,
                "nick": item.get("nick"),
                "time": item.get("time"),
                "text": item.get("text"),
                "has_image": bool(item.get("has_image")),
                "received_at": datetime.now().isoformat(timespec="seconds"),
            }
            self._next_id += 1
            self.messages.append(message)
            new_messages.append(message)

        for message in new_messages:
            if not message["self"]:
                await self._notify(message)

        if new_messages:
            self._event.set()
        return new_messages

    async def _notify(self, message: dict) -> None:
        payload = {
            "event": "taobao_chat_message",
            "monitor_id": self.id,
            "seller": self.seller,
            "conversation_url": self.surface_url,
            "message": message,
        }
        if self.session is not None:
            try:
                await self.session.send_log_message(
                    level="info", data=payload, logger="taobao-chat"
                )
            except Exception:
                pass
        if self.callback_url:
            try:
                import aiohttp

                timeout = aiohttp.ClientTimeout(total=5)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    await session.post(self.callback_url, json=payload)
            except Exception:
                pass

    def snapshot(self, since_id: int = 0, include_self: bool = False) -> list[dict]:
        return [
            message
            for message in self.messages
            if message["id"] > since_id
            and (include_self or not message["self"])
        ]

    async def wait_for_new(
        self,
        since_id: int = 0,
        timeout: float = 30.0,
        include_self: bool = False,
    ) -> list[dict]:
        current = self.snapshot(since_id, include_self)
        if current:
            return current
        try:
            await asyncio.wait_for(
                self._event.wait(), max(0.1, min(float(timeout or 0), 120.0))
            )
        except asyncio.TimeoutError:
            pass
        self._event.clear()
        return self.snapshot(since_id, include_self)

    async def stop(self) -> dict:
        self.running = False
        task = self._task
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None
        return self.status()

    def status(self) -> dict:
        last = self.messages[-1] if self.messages else None
        return {
            "monitor_id": self.id,
            "running": self.running,
            "seller": self.seller,
            "surface_url": self.surface_url,
            "interval_seconds": self.interval,
            "message_count": len(self.messages),
            "seller_message_count": sum(
                1 for message in self.messages if not message["self"]
            ),
            "latest_id": max(
                (message["id"] for message in self.messages), default=0
            ),
            "last_message": last,
            "last_poll": (
                datetime.fromtimestamp(self.last_poll).isoformat(timespec="seconds")
                if self.last_poll
                else None
            ),
            "last_error": self.last_error,
            "started_at": datetime.fromtimestamp(self.started_at).isoformat(
                timespec="seconds"
            ),
        }


def _pick_tool(tools: dict[str, Any], patterns: tuple[str, ...]):
    lowered = {name.lower(): tool for name, tool in tools.items()}
    for pattern in patterns:
        for name, tool in lowered.items():
            if pattern in name:
                return tool
    return None


def _has_message_prop(schema: dict) -> bool:
    props = (schema or {}).get("properties") or {}
    return any(
        any(k in name.lower() for k in ("message", "text", "content", "msg", "body"))
        for name in props
    )


def build_tool_args(
    schema: dict,
    context: dict,
    message: str | None = None,
) -> dict[str, Any]:
    """Map our chat context onto an unknown MCP tool schema.

    The desktop client's schema is not published in advance, so map by
    property-name heuristics and only send what the schema declares.
    """
    props = (schema or {}).get("properties") or {}
    args: dict[str, Any] = {}

    for name in props:
        lower = name.lower()
        value: Any = None

        if any(k in lower for k in ("message", "text", "content", "msg", "body")):
            value = message
        elif any(k in lower for k in ("product_id", "productid", "item_id", "itemid", "nid", "auction")):
            value = context.get("product_id") or context.get("product_url")
        elif "url" in lower:
            value = context.get("product_url") or context.get("shop_url")
        elif "shop_id" in lower or lower in ("shopid", "shop"):
            value = context.get("shop_id") or context.get("shop")
        elif "nick" in lower:
            value = context.get("seller_nick")
        elif any(
            k in lower
            for k in ("seller_id", "sellerid", "user_id", "userid", "uid", "toid", "to_user", "seller")
        ):
            value = context.get("seller_id") or context.get("seller_nick")
        elif any(k in lower for k in ("target", "query", "keyword")):
            value = context.get("target") or context.get("product_url")
        elif any(k in lower for k in ("conversation", "session", "chat")):
            value = context.get("chat_id")

        if value is not None and value != "":
            args[name] = value

    return args


def _result_text(result: Any) -> str:
    parts: list[str] = []
    for content in getattr(result, "content", []) or []:
        text = getattr(content, "text", None)
        if text:
            parts.append(str(text))
    return "\n".join(parts)


class DesktopChatBridge:
    """Talk to the Taobao Desktop client's local MCP server if it exists."""

    def __init__(self, url: str = DEFAULT_DESKTOP_URL):
        self.url = url

    async def available(self, timeout: float = 1.2) -> bool:
        if streamablehttp_client is None:
            return False
        host, _, port = self.url.split("://", 1)[1].partition(":")
        port = int(port.split("/")[0]) if port else DEFAULT_DESKTOP_PORT
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=timeout
            )
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return True
        except Exception:
            return False

    async def open_chat(
        self,
        context: dict,
        message: str | None = None,
        *,
        timeout: float = 25.0,
    ) -> dict:
        if ClientSession is None or streamablehttp_client is None:
            return {
                "ok": False,
                "source": "desktop_mcp",
                "error": "mcp streamable-http client unavailable",
            }
        if not await self.available():
            return {
                "ok": False,
                "source": "desktop_mcp",
                "error": "desktop MCP not listening",
            }

        async def run() -> dict:
            async with streamablehttp_client(self.url) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    tools = {tool.name: tool for tool in listed.tools}
                    open_tool = _pick_tool(
                        tools, ("open_chat", "openchat", "chat_open", "open_conversation")
                    )
                    send_tool = _pick_tool(
                        tools, ("send_chat_message", "sendchatmessage", "send_message", "sendchat")
                    )
                    if open_tool is None and send_tool is None:
                        return {
                            "ok": False,
                            "source": "desktop_mcp",
                            "error": "no open_chat/send_chat_message tool",
                            "tools": sorted(tools),
                        }

                    outputs: list[str] = []
                    errors: list[str] = []
                    sent = False
                    chat_opened = False

                    if open_tool is not None:
                        open_schema = open_tool.inputSchema or {}
                        open_message = message if _has_message_prop(open_schema) else None
                        args = build_tool_args(open_schema, context, open_message)
                        result = await session.call_tool(open_tool.name, args)
                        text = _result_text(result)
                        if text:
                            outputs.append(text)
                        if getattr(result, "isError", False):
                            errors.append(text or "open_chat failed")
                        else:
                            chat_opened = True
                            sent = sent or bool(open_message)

                    if message and not sent and send_tool is not None:
                        args = build_tool_args(send_tool.inputSchema or {}, context, message)
                        result = await session.call_tool(send_tool.name, args)
                        text = _result_text(result)
                        if text:
                            outputs.append(text)
                        if getattr(result, "isError", False):
                            errors.append(text or "send_chat_message failed")
                        else:
                            sent = True

                    return {
                        "ok": not errors,
                        "source": "desktop_mcp",
                        "chat_opened": chat_opened,
                        "sent": sent,
                        "result": "\n".join(outputs)[:4000],
                        "errors": errors,
                        "tools": sorted(tools),
                    }

        try:
            return await asyncio.wait_for(run(), timeout=timeout)
        except Exception as exc:
            return {
                "ok": False,
                "source": "desktop_mcp",
                "error": f"{type(exc).__name__}: {exc}",
            }
