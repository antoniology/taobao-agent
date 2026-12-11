#!/usr/bin/env python3
"""Command-line interface for non-MCP callers.

Examples
--------
    python -m taobao_agent login
    python -m taobao_agent search "机械键盘" --sort sales --price-max 400 --json
    python -m taobao_agent shop-search "https://shop123.taobao.com" "键帽" --json
    python -m taobao_agent product 881280651752 --image-limit 6 --download-to ./out
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
from pathlib import Path
from typing import Any

from .agent import TaobaoAgent
from .errors import TaobaoError


def _strip_blobs(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_blobs(v) for k, v in value.items() if k != "_image_blobs"}
    if isinstance(value, list):
        return [_strip_blobs(v) for v in value]
    return value


def _emit(value: Any, as_json: bool) -> None:
    value = _strip_blobs(value)
    if as_json:
        print(json.dumps(value, ensure_ascii=False, indent=2))
        return
    if isinstance(value, dict) and value.get("items") is not None:
        print(f"# {value.get('query') or value.get('shop', {}).get('name') or ''}"
              f"  ({value.get('count')} items, source={value.get('source')})")
        for item in value["items"]:
            price = item.get("price") or "?"
            sales = item.get("sales") or ""
            shop = item.get("shop") or ""
            print(f"{item.get('position', '-'):>2}. [{price:>8}] {item.get('title')}")
            print(f"    id={item.get('item_id')} {sales} {shop}".rstrip())
        return
    if isinstance(value, dict) and "orders" in value and "refundable_count" in value:
        print(
            f"# Bought orders: {value.get('count')} "
            f"({value.get('refundable_count')} refundable)"
        )
        for order in value.get("orders") or []:
            print(
                f"{order.get('order_id')}  {order.get('status') or '?'}  "
                f"{order.get('shop') or '?'}  refundable={order.get('refundable')}"
            )
            for item in order.get("items") or []:
                print(
                    f"  {item.get('title')}  x{item.get('quantity')}  "
                    f"{item.get('sku') or ''}"
                )
            if order.get("refund_url"):
                print(f"  refund: {order['refund_url']}")
        return

    if (
        isinstance(value, dict)
        and "submitted" in value
        and "service_type" in value
        and "order" in value
    ):
        print(f"status: {value.get('status')}  submitted={value.get('submitted')}")
        print(f"order: {(value.get('order') or {}).get('order_id')}")
        print(f"apply: {value.get('apply_url')}")
        if value.get("qr_image_path"):
            print(f"QR: {value['qr_image_path']}")
        if value.get("message"):
            print(value["message"])
        return

    if isinstance(value, dict) and "groups" in value and "group_by" in value:
        print(
            f"# Cart by {value.get('group_by')}  "
            f"({value.get('count')} lines, qty {value.get('total_quantity')}, "
            f"subtotal ¥{value.get('subtotal')})"
        )
        for group in value.get("groups") or []:
            print(
                f"{group.get('name')}: {group.get('item_count')} lines, "
                f"qty {group.get('quantity')}, ¥{group.get('subtotal')}"
            )
            for item in group.get("items") or []:
                print(
                    f"  [{item.get('cart_id')}] ¥{item.get('price')} × "
                    f"{item.get('quantity')}  {item.get('title')}  "
                    f"({item.get('sku_text') or ''})"
                )
        return

    if isinstance(value, dict) and "files_sent" in value:
        print("# Chat files")
        print(f"files_sent={value.get('files_sent')} message_sent={value.get('message_sent')}")
        for entry in value.get("files") or []:
            print(
                f"  {entry.get('name')} sent={entry.get('sent')} "
                f"{entry.get('error') or ''}"
            )
        if value.get("monitor_id"):
            print(f"monitor: {value['monitor_id']}")
        return

    if isinstance(value, dict) and "added" in value and "sku" in value:
        print("# Cart add")
        print(
            f"added={value.get('added')} dry_run={value.get('dry_run')} "
            f"sku_id={value.get('sku_id')} title={value.get('title')}"
        )
        if value.get("message"):
            print(f"message: {value['message']}")
        if value.get("cart_verification"):
            print(f"cart: {value['cart_verification']}")
        return

    if isinstance(value, dict) and (
        "chat_opened" in value or "sent" in value
    ) and "target" in value:
        target = value.get("target") or {}
        print("# 客服 chat")
        print(f"target: {target.get('shop') or target.get('seller_nick') or target.get('target')}")
        print(
            f"opened={value.get('chat_opened')} sent={value.get('sent')} "
            f"needs_human={value.get('needs_human')} "
            f"source={value.get('source')}"
        )
        if value.get("surface_url"):
            print(f"surface: {value['surface_url']}")
        if value.get("launcher_url"):
            print(f"launcher: {value['launcher_url']}")
        if value.get("hint"):
            print(f"hint: {value['hint']}")
        replies = value.get("replies") or []
        if replies:
            print("replies:")
            for line in replies:
                print(f"  {line}")
        return

    if isinstance(value, dict) and value.get("title"):
        print(f"# {value['title']}")
        print(f"price: {value.get('price')}  shop: {value.get('shop')}")
        print(f"id: {value.get('product_id')}  url: {value.get('url')}")
        if value.get("description_text"):
            print("\n## description\n" + value["description_text"][:2000])
        images = value.get("images") or {}
        print(f"\nimages: total={images.get('total')} returned={len(images.get('returned') or [])}")
        for image in images.get("returned") or []:
            print(f"  [{image['type']}] {image['url']}")
        return
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _download(blobs: list[dict], directory: str) -> list[str]:
    out_dir = Path(directory)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for index, blob in enumerate(blobs, 1):
        ext = "png" if blob.get("mime") == "image/png" else "jpg"
        if blob.get("mime") == "image/webp":
            ext = "webp"
        path = out_dir / f"{index:02d}_{blob.get('type', 'image')}.{ext}"
        path.write_bytes(base64.b64decode(blob["data"]))
        paths.append(str(path))
    return paths


async def _run(args: argparse.Namespace) -> int:
    agent = TaobaoAgent(headless=False if getattr(args, "headful", False) else None)
    try:
        if args.command == "login":
            result = await agent.login(
                wait_seconds=args.wait, force=args.force
            )
            _emit(result, args.json)
            return 0 if result.get("ok") else 2

        if args.command == "status":
            _emit(await agent.status(), args.json)
            return 0

        if args.command == "resume":
            _emit(await agent.resume(), args.json)
            return 0

        if args.command == "verify":
            _emit(await agent.verify(args.url, args.wait), args.json)
            return 0

        if args.command == "search":
            result = await agent.search(
                args.query,
                sort=args.sort,
                price_min=args.price_min,
                price_max=args.price_max,
                tmall_only=args.tmall,
                free_shipping=args.free_shipping,
                location=args.location,
                page=args.page,
                limit=args.limit,
            )
            _emit(result, args.json)
            return 0

        if args.command == "find-shop":
            result = await agent.find_shop(args.keyword, limit=args.limit)
            _emit({"shops": result}, args.json)
            return 0

        if args.command == "shop-search":
            result = await agent.search_shop(
                args.shop,
                args.query or "",
                sort=args.sort,
                price_min=args.price_min,
                price_max=args.price_max,
                page=args.page,
                limit=args.limit,
            )
            _emit(result, args.json)
            return 0

        if args.command == "send-file":
            result = await agent.send_chat_file(
                args.target,
                args.files,
                message=args.message,
                monitor=args.monitor,
                monitor_interval=args.interval,
                callback_url=args.callback_url,
                wait_reply_seconds=args.wait_reply,
            )
            _emit(result, args.json)
            return 0

        if args.command == "cart-list":
            _emit(
                await agent.cart_list(
                    args.group_by, include_items=not args.no_items
                ),
                args.json,
            )
            return 0

        if args.command == "cart-group-create":
            _emit(agent.cart_group_create(args.name), args.json)
            return 0

        if args.command == "cart-group-assign":
            _emit(
                await agent.cart_group_assign(args.group, args.items),
                args.json,
            )
            return 0

        if args.command == "cart-group-remove":
            _emit(
                await agent.cart_group_remove(args.group, args.items or None),
                args.json,
            )
            return 0

        if args.command == "cart-group-delete":
            _emit(agent.cart_group_delete(args.group), args.json)
            return 0

        if args.command == "cart-remove":
            _emit(
                await agent.cart_remove(args.items, dry_run=args.dry_run),
                args.json,
            )
            return 0

        if args.command == "cart-history":
            actions = agent.cart_history(args.limit)
            _emit({"count": len(actions), "actions": actions}, args.json)
            return 0

        if args.command == "cart-undo":
            _emit(
                await agent.cart_undo(args.action_id, dry_run=args.dry_run),
                args.json,
            )
            return 0

        if args.command == "orders":
            _emit(await agent.orders(), args.json)
            return 0

        if args.command == "refund-apply":
            _emit(
                await agent.refund_apply(
                    order_id=args.order_id,
                    item=args.item,
                    service_type=args.service_type,
                    reason=args.reason,
                    amount=args.amount,
                    description=args.description,
                    include_qr=not args.no_qr,
                ),
                args.json,
            )
            return 0

        if args.command == "refund-history":
            actions = agent.refund_history(args.limit)
            _emit({"count": len(actions), "actions": actions}, args.json)
            return 0

        if args.command == "cart-add":
            result = await agent.add_to_cart(
                args.product,
                sku=args.sku,
                quantity=args.quantity,
                verify=args.verify,
                dry_run=args.dry_run,
            )
            _emit(result, args.json)
            return 0

        if args.command == "chat":
            result = await agent.contact_service(
                args.target,
                message=args.message,
                auto_send=not args.no_send,
                chat_mode=args.chat_mode,
                include_screenshot=args.screenshot,
            )
            screenshot = result.pop("_screenshot", None)
            if args.download_to and screenshot:
                result["downloaded_screenshot"] = _download(
                    [screenshot], args.download_to
                )
            _emit(result, args.json)
            return 0

        if args.command == "monitor":
            started = await agent.chat_monitor_start(
                args.target,
                interval_seconds=args.interval,
                callback_url=args.callback_url,
            )
            _emit(started, args.json)
            if args.once:
                _emit(
                    await agent.chat_messages(include_self=args.include_self),
                    args.json,
                )
                return 0
            last_id = 0
            try:
                while True:
                    batch = await agent.chat_messages(
                        since_id=last_id,
                        wait_seconds=args.wait,
                        include_self=args.include_self,
                    )
                    for message in batch.get("messages") or []:
                        last_id = max(last_id, message["id"])
                        if args.json:
                            print(json.dumps(message, ensure_ascii=False))
                        else:
                            print(
                                f"[{message.get('time') or ''}] "
                                f"{message.get('nick') or 'seller'}: "
                                f"{message.get('text')}"
                            )
            except KeyboardInterrupt:
                return 130

        if args.command == "product":
            result = await agent.get_product(
                args.product,
                include_images=not args.no_images,
                image_types=[
                    part.strip()
                    for part in (args.image_types or "gallery,detail").split(",")
                    if part.strip()
                ],
                image_offset=args.image_offset,
                image_limit=args.image_limit,
                include_reviews=not args.no_reviews,
                include_screenshot=args.screenshot,
            )
            blobs = result.pop("_image_blobs", [])
            if args.download_to and blobs:
                paths = _download(blobs, args.download_to)
                result["downloaded_images"] = paths
            _emit(result, args.json)
            return 0

        raise SystemExit(f"unknown command {args.command}")
    finally:
        await agent.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="taobao-agent")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    sub = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    common.add_argument(
        "--headful", action="store_true",
        help="show the browser window (debugging; default is headless)",
    )

    login = sub.add_parser("login", help="open browser and wait for QR login", parents=[common])
    login.add_argument("--wait", type=int, default=120, help="seconds to wait for scan")
    login.add_argument("--force", action="store_true", help="re-open login even if logged in")

    sub.add_parser("status", parents=[common], help="show browser/login/rate-limit status")
    sub.add_parser(
        "resume", parents=[common],
        help="clear the local rate-limit circuit breaker and return to headless",
    )
    verify = sub.add_parser(
        "verify", parents=[common],
        help="open a visible browser for a slider/CAPTCHA",
    )
    verify.add_argument("--url", help="product/shop URL to open")
    verify.add_argument("--wait", type=int, default=180)

    search = sub.add_parser("search", parents=[common], help="search all of Taobao")
    search.add_argument("query")
    search.add_argument("--sort", default="default",
                        choices=["default", "sales", "price_asc", "price_desc", "rating"])
    search.add_argument("--price-min", type=float)
    search.add_argument("--price-max", type=float)
    search.add_argument("--tmall", action="store_true", help="Tmall only")
    search.add_argument("--free-shipping", action="store_true")
    search.add_argument("--location")
    search.add_argument("--page", type=int, default=1)
    search.add_argument("--limit", type=int, default=20)

    find_shop = sub.add_parser("find-shop", parents=[common], help="resolve a shop name to shop URLs")
    find_shop.add_argument("keyword")
    find_shop.add_argument("--limit", type=int, default=10)

    shop_search = sub.add_parser("shop-search", parents=[common], help="search inside one shop")
    shop_search.add_argument("shop", help="shop URL, shop id, or seller nick")
    shop_search.add_argument("query", nargs="?", default="")
    shop_search.add_argument("--sort", default="default",
                             choices=["default", "sales", "price_asc", "price_desc"])
    shop_search.add_argument("--price-min", type=float)
    shop_search.add_argument("--price-max", type=float)
    shop_search.add_argument("--page", type=int, default=1)
    shop_search.add_argument("--limit", type=int, default=20)

    send_file = sub.add_parser(
        "send-file",
        parents=[common],
        help="send local files (DXF/PDF/ZIP/images) in a shop chat",
    )
    send_file.add_argument("target", help="product URL/id or shop URL/id/name")
    send_file.add_argument("files", nargs="+", help="local file path(s)")
    send_file.add_argument("-m", "--message", help="optional text after files")
    send_file.add_argument("--monitor", action="store_true",
                           help="start a background reply monitor")
    send_file.add_argument("--wait-reply", type=int, default=0,
                           help="legacy: start a background monitor")
    send_file.add_argument("--interval", type=int, default=8)
    send_file.add_argument("--callback-url", help="optional localhost callback")

    cart_list = sub.add_parser(
        "cart-list", parents=[common],
        help="list cart items grouped by shop, native group, or local group",
    )
    cart_list.add_argument(
        "--group-by", choices=["shop", "native_group", "local_group"],
        default="shop",
    )
    cart_list.add_argument("--no-items", action="store_true")

    cart_group_create = sub.add_parser(
        "cart-group-create", parents=[common], help="create an agent-side cart group"
    )
    cart_group_create.add_argument("name")

    cart_group_assign = sub.add_parser(
        "cart-group-assign", parents=[common], help="assign cart items to a group"
    )
    cart_group_assign.add_argument("group")
    cart_group_assign.add_argument("items", nargs="+",
                                   help="cart id, item id, SKU id, or title substring")

    cart_group_remove = sub.add_parser(
        "cart-group-remove", parents=[common], help="remove items from a group (empty clears)"
    )
    cart_group_remove.add_argument("group")
    cart_group_remove.add_argument("items", nargs="*")

    cart_group_delete = sub.add_parser(
        "cart-group-delete", parents=[common], help="delete an agent-side group"
    )
    cart_group_delete.add_argument("group")

    cart_remove = sub.add_parser(
        "cart-remove", parents=[common],
        help="remove cart items (Taobao moves them to 收藏)",
    )
    cart_remove.add_argument("items", nargs="+",
                             help="cart id, item id, SKU id, or title substring")
    cart_remove.add_argument("--dry-run", action="store_true")

    cart_history = sub.add_parser(
        "cart-history", parents=[common], help="show recent cart actions"
    )
    cart_history.add_argument("--limit", type=int, default=20)

    cart_undo = sub.add_parser(
        "cart-undo", parents=[common], help="re-add items from a logged removal"
    )
    cart_undo.add_argument("action_id")
    cart_undo.add_argument("--dry-run", action="store_true")

    orders = sub.add_parser(
        "orders", parents=[common], help="list bought orders and refund/return entry URLs"
    )

    refund_apply = sub.add_parser(
        "refund-apply", parents=[common],
        help="prepare a refund/return; returns the mobile-app QR (never submits)",
    )
    refund_apply.add_argument("--order-id", default=None)
    refund_apply.add_argument("--item", default=None,
                              help="item id or title substring")
    refund_apply.add_argument(
        "--service-type", choices=["refund", "return_refund", "after_sale"],
        default="refund",
    )
    refund_apply.add_argument("--reason", default=None)
    refund_apply.add_argument("--amount", type=float, default=None)
    refund_apply.add_argument("--description", default=None)
    refund_apply.add_argument("--no-qr", action="store_true")

    refund_history = sub.add_parser(
        "refund-history", parents=[common], help="show recent refund preparations"
    )
    refund_history.add_argument("--limit", type=int, default=20)

    cart_add = sub.add_parser(
        "cart-add",
        parents=[common],
        help="add a product/SKU to your cart (does not check out)",
    )
    cart_add.add_argument("product", help="product URL/id or share text")
    cart_add.add_argument("--sku", help="SKU value id or text; optional")
    cart_add.add_argument("--quantity", type=int, default=1)
    cart_add.add_argument("--verify", action="store_true",
                          help="open the cart page and confirm the item")
    cart_add.add_argument("--dry-run", action="store_true",
                          help="select SKU/verify button without adding")

    chat = sub.add_parser(
        "chat",
        parents=[common],
        help="open the shop's 客服 chat and optionally send one message",
    )
    chat.add_argument("target", help="product URL/id, shop URL/id/name, or seller nick")
    chat.add_argument("-m", "--message", help="message to send; omit to only open")
    chat.add_argument("--no-send", action="store_true",
                      help="prefill the message but do not send")
    chat.add_argument("--chat-mode", choices=["auto", "web", "launcher", "desktop"],
                      default="auto")
    chat.add_argument("--screenshot", action="store_true",
                      help="capture the chat window as an image")
    chat.add_argument("--download-to", help="directory for the chat screenshot")

    monitor = sub.add_parser(
        "monitor",
        parents=[common],
        help="background-monitor a chat and print new seller replies",
    )
    monitor.add_argument("target", help="product URL/id, shop URL/id/name, or seller nick")
    monitor.add_argument("--interval", type=int, default=8,
                         help="DOM poll interval in seconds (3-60)")
    monitor.add_argument("--wait", type=int, default=30,
                         help="event wait per loop; returns early on a message")
    monitor.add_argument("--callback-url", help="optional localhost HTTP callback")
    monitor.add_argument("--include-self", action="store_true",
                         help="also print messages you sent")
    monitor.add_argument("--once", action="store_true",
                         help="start and dump the current queue, then exit")

    product = sub.add_parser("product", parents=[common], help="get product details, description, images")
    product.add_argument("product", help="item URL, share text, or item id")
    product.add_argument("--no-images", action="store_true", help="skip image bytes")
    product.add_argument("--image-types", default="gallery,detail")
    product.add_argument("--image-offset", type=int, default=0)
    product.add_argument("--image-limit", type=int, default=8)
    product.add_argument("--no-reviews", action="store_true")
    product.add_argument("--screenshot", action="store_true",
                         help="also return a screenshot of the description block")
    product.add_argument("--download-to", help="write returned image bytes to this directory")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except TaobaoError as exc:
        payload = {"ok": False, "error": exc.to_dict()}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"error [{exc.code}]: {exc.message}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
