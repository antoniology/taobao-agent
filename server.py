#!/usr/bin/env python3
"""Taobao MCP server.

A calling agent gets fifteen composable tools (plus two compatibility aliases):

  taobao_login        open the real-Chrome persistent profile and scan a QR
  taobao_status       diagnose browser/login/rate-limit state
  taobao_resume       clear the local circuit breaker after human verification
  taobao_verify       open a visible browser for a slider/CAPTCHA
  taobao_search       keyword search with sort/price/tmall/location filters
  taobao_find_shop    resolve a shop name to shop URLs + ids
  taobao_search_shop  search inside one shop (shop URL / id / nick / name)
  taobao_get_product  full description: params, specs, reviews, detail images
  taobao_add_to_cart  add one product/SKU to the cart (no checkout)
  taobao_contact_service       open a shop's 客服 chat, send one message
  taobao_chat_send_file        upload local files (DXF/PDF/ZIP/images) in chat
  taobao_chat_monitor_start    start a background chat monitor
  taobao_chat_messages         fetch queued seller messages (event-wait)
  taobao_chat_monitor_status   monitor liveness/last poll
  taobao_chat_monitor_stop     stop the monitor
  aliases             taobao_initialize_login, taobao_fetch_product

All tool results are JSON envelopes: ``{"ok": true, "tool": ..., "data": ...}``
or ``{"ok": false, "error": {"code", "message", "action"}}``.  Product tools
additionally return MCP ImageContent so the caller can *see* the description.

The session layer lives in ``taobao_agent``: a persistent real Chrome profile,
browser-compatibility shims, in-page signed MTOP calls, conservative pacing,
DOM fallbacks, and explicit human-in-the-loop errors for slider challenges.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Optional

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import ImageContent, TextContent, Tool

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from taobao_agent import TaobaoAgent  # noqa: E402
from taobao_agent.errors import (  # noqa: E402
    BadInput,
    NeedsHumanVerification,
    NeedsLogin,
    TaobaoError,
)

# ==========================================================================
# Globals
# ==========================================================================

agent: Optional[TaobaoAgent] = None
mcp_server = Server("taobao-agent")


def get_agent() -> TaobaoAgent:
    global agent
    if agent is None:
        agent = TaobaoAgent()
    return agent


# ==========================================================================
# Tool schema
# ==========================================================================

SORT_ENUM = ["default", "sales", "price_asc", "price_desc", "rating"]
IMAGE_TYPE_ENUM = ["gallery", "detail", "sku", "review"]

_PRODUCT_TOOL_PROPS = {
    "product": {
        "type": "string",
        "description": (
            "Taobao/Tmall item URL, share text, or numeric item id "
            "(e.g. 881280651752)."
        ),
    },
    "include_images": {
        "type": "boolean",
        "default": True,
        "description": "Return image bytes (MCP ImageContent) so you can see them.",
    },
    "image_types": {
        "type": "array",
        "items": {"type": "string", "enum": IMAGE_TYPE_ENUM},
        "default": ["gallery", "detail"],
        "description": (
            "Which image groups to return. 'detail' is the product description "
            "itself - use it when asked what the description says/shows."
        ),
    },
    "image_offset": {"type": "integer", "minimum": 0, "default": 0},
    "image_limit": {
        "type": "integer",
        "minimum": 1,
        "maximum": 20,
        "default": 8,
        "description": "Images per call. Use next_offset to page.",
    },
    "include_reviews": {"type": "boolean", "default": True},
    "include_screenshot": {
        "type": "boolean",
        "default": False,
        "description": (
            "Also screenshot the rendered description block. Useful when the "
            "description mixes text and images."
        ),
    },
}

_SEARCH_PROPS = {
    "query": {"type": "string", "description": "Chinese or English search keyword."},
    "sort": {
        "type": "string",
        "enum": SORT_ENUM,
        "default": "default",
        "description": "default/relevance, sales, price_asc, price_desc, rating.",
    },
    "price_min": {"type": "number", "minimum": 0},
    "price_max": {"type": "number", "minimum": 0},
    "tmall_only": {"type": "boolean", "default": False},
    "free_shipping": {"type": "boolean", "default": False},
    "location": {
        "type": "string",
        "description": "Seller location filter, e.g. '浙江' or '杭州'.",
    },
    "page": {"type": "integer", "minimum": 1, "default": 1},
    "limit": {"type": "integer", "minimum": 1, "maximum": 60, "default": 20},
}


@mcp_server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="taobao_login",
            description=(
                "REQUIRED FIRST STEP. Opens the persistent real-Chrome Taobao "
                "profile (headed). If the session is logged out, a QR login page "
                "is shown and this call waits up to wait_seconds for you to scan. "
                "The browser stays open between calls. Call taobao_status to check."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "wait_seconds": {
                        "type": "integer",
                        "minimum": 15,
                        "maximum": 600,
                        "default": 120,
                    },
                    "force": {
                        "type": "boolean",
                        "default": False,
                        "description": "Re-open the login page even if cookies look valid.",
                    },
                },
                "required": [],
            },
        ),
        Tool(
            name="taobao_status",
            description=(
                "Report browser liveness, login state, username, profile path, "
                "auth cookies, and the current rate-limit/circuit-breaker state."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        Tool(
            name="taobao_resume",
            description=(
                "Clear the local RATE_LIMITED circuit breaker after a human has "
                "solved Taobao's slider/login, and return to headless mode. Does "
                "not bypass Taobao itself; it only resets the agent's own "
                "15-minute cooldown."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        Tool(
            name="taobao_verify",
            description=(
                "Open a VISIBLE browser at a product/shop URL and wait for a human "
                "to solve Taobao's slider/CAPTCHA. This is the only tool that "
                "intentionally shows a window. On success it clears the local "
                "breaker and returns to headless."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "wait_seconds": {
                        "type": "integer",
                        "minimum": 15,
                        "maximum": 300,
                        "default": 180,
                    },
                },
                "required": [],
            },
        ),
        Tool(
            name="taobao_search",
            description=(
                "Search all of Taobao with filters. Returns JSON: query metadata + "
                "items[] with item_id, title, price, original_price, sales, shop, "
                "shop_id, seller_id, location, image URL, url, is_tmall, tags. "
                "Structured MTOP prices are authoritative; DOM fallback is used if "
                "the API shape changes. Call taobao_get_product(item_id) to read a "
                "description or see its images. If you get NEEDS_LOGIN, call "
                "taobao_login first."
            ),
            inputSchema={
                "type": "object",
                "properties": _SEARCH_PROPS,
                "required": ["query"],
            },
        ),
        Tool(
            name="taobao_find_shop",
            description=(
                "Resolve a shop name (e.g. '三只松鼠') to shop home URLs, shop ids, "
                "and Tmall/Taobao flags. Use the returned 'url' with "
                "taobao_search_shop."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "keyword": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 10},
                },
                "required": ["keyword"],
            },
        ),
        Tool(
            name="taobao_search_shop",
            description=(
                "Search INSIDE one specific shop. 'shop' accepts a shop URL "
                "(https://shop123.taobao.com or https://brand.tmall.com), a numeric "
                "shop id, a seller nick, or a shop name (resolved automatically). "
                "'query' may be empty to list the shop catalog. Same JSON item shape "
                "as taobao_search. Shop-scoped results come from the signed MTOP "
                "shopitemsearch API, with a shop-page DOM fallback."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "shop": {"type": "string"},
                    "query": {"type": "string", "default": ""},
                    "sort": {"type": "string", "enum": SORT_ENUM, "default": "default"},
                    "price_min": {"type": "number", "minimum": 0},
                    "price_max": {"type": "number", "minimum": 0},
                    "page": {"type": "integer", "minimum": 1, "default": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 60, "default": 20},
                },
                "required": ["shop"],
            },
        ),
        Tool(
            name="taobao_get_product",
            description=(
                "Fetch a product's full detail: title, price, shop, parameters, "
                "SKU specs, reviews, description text, and DESCRIPTION IMAGES. "
                "Image bytes are returned as MCP images (gallery + detail by "
                "default), so you can visually inspect the description instead of "
                "only reading text. Images are paginated: the JSON includes "
                "images.has_more and images.next_offset. Set include_images=false "
                "for text only, or image_types=['detail'] when the question is "
                "specifically about the description."
            ),
            inputSchema={
                "type": "object",
                "properties": _PRODUCT_TOOL_PROPS,
                "required": ["product"],
            },
        ),
        Tool(
            name="taobao_add_to_cart",
            description=(
                "WRITE ACTION: add one product/SKU to the logged-in Taobao cart. "
                "Does NOT checkout or pay. If 'sku' is omitted it selects the "
                "first available option in each SKU group. 'sku' accepts a SKU "
                "value id or text (e.g. '白色无光'). Returns sku_id, the MTOP "
                "ret, and optionally verifies the cart page. Use dry_run=true to "
                "select the SKU and verify the button without adding."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "product": {
                        "type": "string",
                        "description": "Product URL, share text, or item id.",
                    },
                    "sku": {
                        "type": "string",
                        "description": "SKU value id or text; optional.",
                    },
                    "quantity": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10,
                        "default": 1,
                    },
                    "verify": {
                        "type": "boolean",
                        "default": False,
                        "description": "Open the cart page and confirm the item.",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "default": False,
                        "description": "Select SKU/verify button without adding.",
                    },
                },
                "required": ["product"],
            },
        ),
        Tool(
            name="taobao_contact_service",
            description=(
                "Open the shop's 客服 (customer service / Wangwang) chat for a "
                "product, shop, or seller nick, and optionally send ONE message. "
                "If 'message' is omitted the chat is only opened, and nothing is "
                "sent. Preferred transport: the Taobao Desktop client's local MCP "
                "server (127.0.0.1:3654) if running; otherwise the in-page "
                "'联系卖家/联系客服' UI is driven. Taobao sometimes only offers an "
                "aliim: desktop-client launcher: then the result sets "
                "needs_desktop_client=true and leaves the chat URL for a human. "
                "Set wait_reply_seconds to collect visible seller replies. Keep "
                "volume low and messages human-written; do not spam sellers."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": (
                            "Product URL/id, shop URL/id/name, or seller nick."
                        ),
                    },
                    "message": {
                        "type": "string",
                        "description": (
                            "Message to send. Omit to only open the chat. "
                            "Do not send marketing/spam content."
                        ),
                    },
                    "wait_reply_seconds": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 180,
                        "default": 0,
                        "description": (
                            "Legacy: if >0, starts a background monitor and "
                            "returns immediately. Prefer monitor=true."
                        ),
                    },
                    "monitor": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Start a background chat monitor and return at once. "
                            "Fetch seller replies with taobao_chat_messages; this "
                            "call never sleeps waiting for them."
                        ),
                    },
                    "monitor_interval": {
                        "type": "integer",
                        "minimum": 3,
                        "maximum": 60,
                        "default": 8,
                    },
                    "callback_url": {
                        "type": "string",
                        "description": (
                            "Optional localhost HTTP endpoint. Each new seller "
                            "message is POSTed as JSON. Remote hosts require "
                            "TAOBAO_CHAT_ALLOW_REMOTE_CALLBACK=1."
                        ),
                    },
                    "auto_send": {
                        "type": "boolean",
                        "default": True,
                        "description": (
                            "If false, prefill the message but leave sending to a human."
                        ),
                    },
                    "chat_mode": {
                        "type": "string",
                        "enum": ["auto", "web", "launcher", "desktop"],
                        "default": "auto",
                        "description": (
                            "auto = desktop MCP if present else web; launcher = open "
                            "the aliim/webww launcher; desktop = require desktop MCP."
                        ),
                    },
                    "include_screenshot": {
                        "type": "boolean",
                        "default": False,
                        "description": "Return a screenshot of the chat window.",
                    },
                },
                "required": ["target"],
            },
        ),
        Tool(
            name="taobao_chat_send_file",
            description=(
                "Upload local files into a shop chat: DXF, DWG, STEP, PDF, ZIP, "
                "Gerber, images, spreadsheets, etc. The chat's generic file input "
                "uploads to Taobao OSS and sends immediately. This is "
                "OUTWARD-FACING: the seller can download the file. Requires a "
                "product/shop target (not a bare nick). No checkout. Executables "
                "are blocked unless TAOBAO_CHAT_ALLOW_ANY_FILE=1; max size 50 MB "
                "(TAOBAO_CHAT_MAX_FILE_MB). Optionally sends a text message and "
                "starts a background reply monitor."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "target": {"type": "string"},
                    "files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Local file paths to send.",
                    },
                    "message": {
                        "type": "string",
                        "description": "Optional text message after the files.",
                    },
                    "monitor": {
                        "type": "boolean",
                        "default": False,
                        "description": "Start a background reply monitor.",
                    },
                    "monitor_interval": {
                        "type": "integer",
                        "minimum": 3,
                        "maximum": 60,
                        "default": 8,
                    },
                    "wait_reply_seconds": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 180,
                        "default": 0,
                        "description": "Legacy: starts a background monitor.",
                    },
                    "callback_url": {"type": "string"},
                },
                "required": ["target", "files"],
            },
        ),
        Tool(
            name="taobao_chat_monitor_start",
            description=(
                "Open a shop chat if needed and start a BACKGROUND monitor. "
                "Returns immediately with monitor_id + seller. The monitor polls "
                "the open chat tab, queues seller messages, sends MCP log "
                "notifications, and can POST to a localhost callback_url. Fetch "
                "with taobao_chat_messages. One monitor per server; starting a "
                "different target stops the previous monitor. Keep the browser "
                "open (the MCP server does)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "target": {"type": "string"},
                    "interval_seconds": {
                        "type": "integer",
                        "minimum": 3,
                        "maximum": 60,
                        "default": 8,
                    },
                    "callback_url": {"type": "string"},
                },
                "required": ["target"],
            },
        ),
        Tool(
            name="taobao_chat_messages",
            description=(
                "Return queued seller messages from the active chat monitor. "
                "since_id advances; include_self=false returns only seller "
                "messages. wait_seconds>0 waits on an event until a message "
                "arrives (no busy loop) and returns immediately on arrival or "
                "timeout. Use this instead of blocking inside contact_service."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "monitor_id": {"type": "string"},
                    "since_id": {"type": "integer", "minimum": 0, "default": 0},
                    "wait_seconds": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 120,
                        "default": 0,
                    },
                    "include_self": {"type": "boolean", "default": False},
                },
                "required": [],
            },
        ),
        Tool(
            name="taobao_chat_monitor_status",
            description=(
                "Show monitor liveness, seller, interval, message counts, last "
                "poll time, latest id, and last error."
            ),
            inputSchema={
                "type": "object",
                "properties": {"monitor_id": {"type": "string"}},
                "required": [],
            },
        ),
        Tool(
            name="taobao_chat_monitor_stop",
            description="Stop the background chat monitor and return its messages.",
            inputSchema={
                "type": "object",
                "properties": {"monitor_id": {"type": "string"}},
                "required": [],
            },
        ),
        # Backwards-compatible aliases for the original two-tool API.
        Tool(
            name="taobao_initialize_login",
            description="Alias of taobao_login (kept for older callers).",
            inputSchema={
                "type": "object",
                "properties": {
                    "wait_seconds": {"type": "integer", "default": 120},
                    "force": {"type": "boolean", "default": False},
                },
                "required": [],
            },
        ),
        Tool(
            name="taobao_fetch_product",
            description=(
                "Alias of taobao_get_product with offset/limit paging for images "
                "(kept for older callers)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "product_url_or_id": {"type": "string"},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 10},
                },
                "required": ["product_url_or_id"],
            },
        ),
    ]


# ==========================================================================
# Envelopes
# ==========================================================================

_ACTION = {
    "NEEDS_LOGIN": "Call taobao_login, scan the QR code in the browser, then retry.",
    "NEEDS_HUMAN_VERIFICATION": (
        "Open the Taobao browser window and complete the slider/captcha, then retry."
    ),
    "BROWSER_CLOSED": "Call taobao_login to relaunch the browser.",
    "NEEDS_DESKTOP_CLIENT": (
        "Install the Taobao Desktop client and enable its MCP service, or open "
        "the returned launcher URL and send the message manually."
    ),
    "BAD_INPUT": "Check the item id / shop URL / query and retry.",
    "NOT_FOUND": "Verify the shop or item still exists, then retry.",
    "NO_MONITOR": (
        "Call taobao_chat_monitor_start (or taobao_contact_service with "
        "monitor=true) first."
    ),
    "MTOP_ERROR": "Retry once; if it persists, call taobao_login.",
    "RATE_LIMITED": (
        "Wait data.retry_after_seconds, then retry. If a human solved a "
        "verification, call taobao_resume to clear the local circuit breaker."
    ),
}


def _current_session():
    """Capture the live MCP session for background chat notifications."""
    try:
        context = mcp_server.request_context
    except Exception:
        return None
    return getattr(context, "session", None) if context else None


def _ok(tool: str, data: dict, extra_hint: str | None = None) -> list[TextContent]:
    envelope: dict = {"ok": True, "tool": tool, "data": data}
    if extra_hint:
        envelope["hint"] = extra_hint
    return [TextContent(type="text", text=json.dumps(envelope, ensure_ascii=False, indent=2))]


def _err(tool: str, exc: Exception) -> list[TextContent]:
    if isinstance(exc, TaobaoError):
        error = exc.to_dict()
        code = exc.code
    else:
        error = {"code": "INTERNAL_ERROR", "message": str(exc)}
        code = "INTERNAL_ERROR"
    action = _ACTION.get(code) or _ACTION.get(error.get("code", ""))
    if action:
        error["action"] = action
    return [
        TextContent(
            type="text",
            text=json.dumps(
                {"ok": False, "tool": tool, "error": error},
                ensure_ascii=False,
                indent=2,
            ),
        )
    ]


# ==========================================================================
# Handlers
# ==========================================================================


async def handle_login(tool: str, args: dict) -> list[TextContent]:
    result = await get_agent().login(
        wait_seconds=int(args.get("wait_seconds", 120)),
        force=bool(args.get("force", False)),
    )
    if not result.get("ok"):
        return _err(
            tool,
            NeedsLogin(
                result.get("message", "Login was not completed."),
                detail=json.dumps(result, ensure_ascii=False),
            ),
        )
    hint = "Session ready. You can now call taobao_search / taobao_search_shop."
    return _ok(tool, result, hint)


async def handle_status(tool: str) -> list[TextContent]:
    return _ok(tool, await get_agent().status())


async def handle_resume(tool: str) -> list[TextContent]:
    result = await get_agent().resume()
    return _ok(
        tool,
        result,
        "Local rate block cleared and headless mode restored. Taobao's own "
        "risk state may still need time.",
    )


async def handle_verify(tool: str, args: dict) -> list[TextContent]:
    result = await get_agent().verify(
        args.get("url"),
        int(args.get("wait_seconds", 180) or 180),
    )
    return _ok(tool, result)


async def handle_search(tool: str, args: dict) -> list[TextContent]:
    result = await get_agent().search(
        str(args.get("query", "")),
        sort=str(args.get("sort", "default")),
        price_min=args.get("price_min"),
        price_max=args.get("price_max"),
        tmall_only=bool(args.get("tmall_only", False)),
        free_shipping=bool(args.get("free_shipping", False)),
        location=args.get("location"),
        page=int(args.get("page", 1)),
        limit=int(args.get("limit", 20)),
    )
    hint = (
        "Use taobao_get_product with an item_id (or url) to read the full "
        "description and see detail images."
    )
    return _ok(tool, result, hint)


async def handle_find_shop(tool: str, args: dict) -> list[TextContent]:
    shops = await get_agent().find_shop(
        str(args.get("keyword", "")), limit=int(args.get("limit", 10))
    )
    return _ok(
        tool,
        {"count": len(shops), "shops": shops},
        "Pass a returned shop url (or shop_id) to taobao_search_shop.",
    )


async def handle_search_shop(tool: str, args: dict) -> list[TextContent]:
    result = await get_agent().search_shop(
        str(args.get("shop", "")),
        str(args.get("query", "") or ""),
        sort=str(args.get("sort", "default")),
        price_min=args.get("price_min"),
        price_max=args.get("price_max"),
        page=int(args.get("page", 1)),
        limit=int(args.get("limit", 20)),
    )
    return _ok(
        tool,
        result,
        "Use taobao_get_product with an item_id to read a description.",
    )


async def handle_get_product(
    tool: str, args: dict, *, product_key: str = "product"
) -> list[TextContent | ImageContent]:
    product = args.get(product_key) or args.get("product_url_or_id") or ""
    result = await get_agent().get_product(
        str(product),
        include_images=bool(args.get("include_images", True)),
        image_types=args.get("image_types")
        or (["gallery", "detail"] if "image_types" not in args else []),
        image_offset=int(args.get("image_offset", args.get("offset", 0)) or 0),
        image_limit=int(args.get("image_limit", args.get("limit", 8)) or 8),
        include_reviews=bool(args.get("include_reviews", True)),
        include_screenshot=bool(args.get("include_screenshot", False)),
    )
    blobs = result.pop("_image_blobs", [])

    hint = None
    images_meta = result.get("images") or {}
    if images_meta.get("has_more"):
        hint = (
            f"More images available: call again with "
            f"image_offset={images_meta.get('next_offset')} to see the rest."
        )
    elif not blobs and images_meta.get("total"):
        hint = (
            "Image downloads failed (CDN/anti-hotlink). Retry, or use the image "
            "URLs in data.images.returned."
        )

    envelope: dict = {"ok": True, "tool": tool, "data": result}
    if hint:
        envelope["hint"] = hint
    content: list[TextContent | ImageContent] = [
        TextContent(type="text", text=json.dumps(envelope, ensure_ascii=False, indent=2))
    ]

    total = len(blobs)
    for index, blob in enumerate(blobs, 1):
        content.append(
            TextContent(
                type="text",
                text=(
                    f"### Image {index}/{total} [{blob['type']}]\n"
                    f"{blob.get('url', '')}\n"
                ),
            )
        )
        content.append(
            ImageContent(
                type="image", data=blob["data"], mimeType=blob["mime"]
            )
        )
    return content


async def handle_add_to_cart(tool: str, args: dict) -> list[TextContent]:
    result = await get_agent().add_to_cart(
        str(args.get("product", "")),
        sku=args.get("sku"),
        quantity=int(args.get("quantity", 1) or 1),
        verify=bool(args.get("verify", False)),
        dry_run=bool(args.get("dry_run", False)),
    )
    if result.get("dry_run"):
        hint = (
            "Dry run only. Pass dry_run=false to actually add it; the cart is "
            "unchanged."
        )
    elif result.get("added"):
        hint = (
            "Added to cart. Use taobao_get_product / taobao_chat_monitor_* as "
            "needed; this tool never checks out or pays."
        )
    else:
        hint = (
            "Not added. Check data.message / data.sku; retry with an explicit "
            "sku=value unless the item is out of stock."
        )
    return _ok(tool, result, hint)


async def handle_contact_service(
    tool: str, args: dict
) -> list[TextContent | ImageContent]:
    wait_reply_seconds = int(args.get("wait_reply_seconds", 0) or 0)
    result = await get_agent().contact_service(
        str(args.get("target", "")),
        message=args.get("message"),
        wait_reply_seconds=wait_reply_seconds,
        auto_send=bool(args.get("auto_send", True)),
        chat_mode=str(args.get("chat_mode", "auto")),
        include_screenshot=bool(args.get("include_screenshot", False)),
        monitor=bool(args.get("monitor", False)) or wait_reply_seconds > 0,
        monitor_interval=int(args.get("monitor_interval", 8) or 8),
        callback_url=args.get("callback_url"),
        mcp_session=_current_session(),
    )
    screenshot = result.pop("_screenshot", None)

    if result.get("needs_desktop_client"):
        hint = (
            "Taobao requires the Ali Wangwang/Qianniu desktop client for this "
            "chat. The launcher URL is in data.launcher_url; a human can open it."
        )
    elif result.get("monitor_id"):
        hint = (
            f"Background monitor {result['monitor_id']} is running. Call "
            "taobao_chat_messages(since_id=0, wait_seconds=30) to fetch seller "
            "replies; it returns as soon as one arrives."
        )
    elif result.get("sent"):
        hint = (
            "Message sent. Use wait_reply_seconds on a follow-up call, or read "
            "data.replies, to collect seller replies."
        )
    elif result.get("prefilled"):
        hint = "Message prefilled in the chat box; a human must press send."
    elif result.get("needs_human"):
        hint = (
            "Chat window is open but the message could not be sent "
            "automatically. A human should complete it in the browser."
        )
    elif result.get("chat_opened"):
        hint = "Chat opened. Pass a 'message' to send one, or type manually."
    else:
        hint = None

    envelope: dict = {"ok": True, "tool": tool, "data": result}
    if hint:
        envelope["hint"] = hint

    content: list[TextContent | ImageContent] = [
        TextContent(type="text", text=json.dumps(envelope, ensure_ascii=False, indent=2))
    ]
    if screenshot:
        content.append(
            TextContent(
                type="text",
                text=f"### Chat screenshot\n{screenshot.get('url', '')}\n",
            )
        )
        content.append(
            ImageContent(
                type="image",
                data=screenshot["data"],
                mimeType=screenshot.get("mime", "image/png"),
            )
        )
    return content


async def handle_chat_send_file(tool: str, args: dict) -> list[TextContent]:
    wait_reply_seconds = int(args.get("wait_reply_seconds", 0) or 0)
    result = await get_agent().send_chat_file(
        str(args.get("target", "")),
        [str(path) for path in (args.get("files") or [])],
        message=args.get("message"),
        monitor=bool(args.get("monitor", False)) or wait_reply_seconds > 0,
        monitor_interval=int(args.get("monitor_interval", 8) or 8),
        callback_url=args.get("callback_url"),
        mcp_session=_current_session(),
        wait_reply_seconds=wait_reply_seconds,
    )
    if result.get("files_sent"):
        hint = "Files sent and downloadable by the seller."
    else:
        hint = "One or more files failed; inspect data.files[].error / sent."
    if result.get("monitor_id"):
        hint += (
            f" Background monitor {result['monitor_id']} is running; use "
            "taobao_chat_messages to fetch replies."
        )
    return _ok(tool, result, hint)


async def handle_chat_monitor_start(tool: str, args: dict) -> list[TextContent]:
    result = await get_agent().chat_monitor_start(
        str(args.get("target", "")),
        interval_seconds=int(args.get("interval_seconds", 8) or 8),
        callback_url=args.get("callback_url"),
        session=_current_session(),
    )
    return _ok(
        tool,
        result,
        "Monitor running in the background. Call taobao_chat_messages("
        "since_id=0, wait_seconds=30) to fetch seller replies.",
    )


async def handle_chat_messages(tool: str, args: dict) -> list[TextContent]:
    result = await get_agent().chat_messages(
        args.get("monitor_id"),
        since_id=int(args.get("since_id", 0) or 0),
        wait_seconds=int(args.get("wait_seconds", 0) or 0),
        include_self=bool(args.get("include_self", False)),
    )
    return _ok(tool, result)


async def handle_chat_monitor_status(tool: str, args: dict) -> list[TextContent]:
    result = await get_agent().chat_monitor_status(args.get("monitor_id"))
    return _ok(tool, result)


async def handle_chat_monitor_stop(tool: str, args: dict) -> list[TextContent]:
    result = await get_agent().chat_monitor_stop(args.get("monitor_id"))
    return _ok(tool, result)


# ==========================================================================
# Dispatch
# ==========================================================================


@mcp_server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent | ImageContent]:
    args = arguments or {}
    try:
        if name in ("taobao_login", "taobao_initialize_login"):
            return await handle_login(name, args)
        if name == "taobao_status":
            return await handle_status(name)
        if name == "taobao_resume":
            return await handle_resume(name)
        if name == "taobao_verify":
            return await handle_verify(name, args)
        if name == "taobao_search":
            return await handle_search(name, args)
        if name == "taobao_find_shop":
            return await handle_find_shop(name, args)
        if name == "taobao_search_shop":
            return await handle_search_shop(name, args)
        if name == "taobao_get_product":
            return await handle_get_product(name, args)
        if name == "taobao_add_to_cart":
            return await handle_add_to_cart(name, args)
        if name == "taobao_contact_service":
            return await handle_contact_service(name, args)
        if name == "taobao_chat_send_file":
            return await handle_chat_send_file(name, args)
        if name == "taobao_chat_monitor_start":
            return await handle_chat_monitor_start(name, args)
        if name == "taobao_chat_messages":
            return await handle_chat_messages(name, args)
        if name == "taobao_chat_monitor_status":
            return await handle_chat_monitor_status(name, args)
        if name == "taobao_chat_monitor_stop":
            return await handle_chat_monitor_stop(name, args)
        if name == "taobao_fetch_product":
            return await handle_get_product(name, args, product_key="product_url_or_id")
        return _err(name, BadInput(f"Unknown tool: {name}"))
    except Exception as exc:  # noqa: BLE001 - every tool returns an envelope
        return _err(name, exc)


# ==========================================================================
# Main
# ==========================================================================


async def main() -> None:
    try:
        async with stdio_server() as (read_stream, write_stream):
            await mcp_server.run(
                read_stream, write_stream, mcp_server.create_initialization_options()
            )
    finally:
        await cleanup()


async def cleanup() -> None:
    global agent
    if agent is not None:
        try:
            await agent.close()
        finally:
            agent = None


def run() -> None:
    """Synchronous entry point for the ``taobao-mcp`` console script."""
    asyncio.run(main())


if __name__ == "__main__":
    run()
