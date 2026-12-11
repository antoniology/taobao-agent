#!/usr/bin/env python3
"""Bought-order parsing and refund/return preparation.

Taobao's PC and mobile-web refund router refuses to submit buyer refunds:
``refund2.taobao.com/dispute/applyRouter.htm`` returns a Taobao-app QR code.
This module resolves the order and the exact official apply URL, then returns
that QR for a human to scan. It never claims a refund was submitted.
"""

from __future__ import annotations

import json
import os
import random
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _price(text: Any) -> float | None:
    if text is None:
        return None
    cleaned = str(text).replace("￥", "").replace("¥", "").replace(",", "").strip()
    match = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    if not match:
        return None
    try:
        return round(float(match.group(0)), 2)
    except ValueError:
        return None


def _https(url: Any) -> str | None:
    if not url or not isinstance(url, str):
        return None
    url = url.replace("&amp;", "&").strip()
    if url.startswith("//"):
        return "https:" + url
    return url


def _action_from_op(op: dict) -> dict | None:
    name = str(op.get("name") or "").strip()
    event = str(op.get("event") or "").strip()
    event_data = op.get("eventData") or {}
    params = event_data.get("params") or {}
    open_args = event_data.get("openUrlUtArgs") or {}
    url = _https(
        params.get("url")
        or open_args.get("url")
        or (event_data.get("openUrlUtArgs") or {}).get("url")
    )
    if not url and not any(k in name for k in ("退款", "退货", "售后")):
        return None
    if "退货" in name:
        action_type = "return_refund"
    elif "退款" in name:
        action_type = "refund"
    elif "售后" in name:
        action_type = "after_sale"
    else:
        action_type = "refund"
    return {
        "name": name,
        "event": event,
        "type": action_type,
        "url": url,
    }


def parse_orders_payload(payload: dict) -> dict:
    """Parse ``mtop.taobao.order.queryboughtlistv2`` into flat orders."""
    root = payload.get("data") if isinstance(payload, dict) else {}
    if not isinstance(root, dict):
        root = payload if isinstance(payload, dict) else {}
    data = root.get("data") if isinstance(root.get("data"), dict) else root

    shops: dict[str, dict] = {}
    for node in (data or {}).values():
        if not isinstance(node, dict):
            continue
        fields = node.get("fields") or {}
        order_id = fields.get("orderId")
        if order_id and (
            "shopName" in fields
            or "sellerName" in fields
            or "tradeTitle" in fields
        ):
            shops[str(order_id)] = fields

    orders: dict[str, dict] = {}

    def ensure(order_id: str) -> dict:
        return orders.setdefault(
            order_id,
            {
                "order_id": order_id,
                "status": None,
                "shop": None,
                "seller": None,
                "create_time": None,
                "order_url": (
                    "https://trade.taobao.com/trade/detail/"
                    f"trade_order_detail.htm?biz_order_id={order_id}"
                ),
                "items": [],
                "actions": [],
                "refund_url": None,
                "refundable": False,
            },
        )

    for key, node in (data or {}).items():
        if not isinstance(node, dict):
            continue
        fields = node.get("fields") or {}
        order_id = str(fields.get("orderId") or "")
        if not order_id:
            continue
        item = fields.get("item")
        if not isinstance(item, dict):
            continue

        order = ensure(order_id)
        item_id = str(item.get("itemId") or "")
        price_info = item.get("priceInfo") or {}
        order["items"].append(
            {
                "item_id": item_id,
                "title": item.get("title") or "",
                "sku": item.get("skuText")
                or "; ".join(
                    str(s.get("skuText") or "")
                    for s in (item.get("skuInfo") or [])
                    if isinstance(s, dict)
                ),
                "quantity": item.get("quantity"),
                "price": _price(price_info.get("actualTotalFee")),
                "image": _https(item.get("pic")),
                "item_url": _https(item.get("itemUrl")),
            }
        )

        for op in (fields.get("suborderop") or {}).get("values", []) or []:
            if isinstance(op, dict):
                action = _action_from_op(op)
                if action:
                    order["actions"].append(action)

    # Some layouts put order-level actions outside orderItemInfo.
    for node in (data or {}).values():
        if not isinstance(node, dict):
            continue
        fields = node.get("fields") or {}
        order_id = str(fields.get("orderId") or "")
        if not order_id or order_id not in orders:
            continue
        for op in (fields.get("suborderop") or {}).get("values", []) or []:
            if isinstance(op, dict):
                action = _action_from_op(op)
                if action:
                    orders[order_id]["actions"].append(action)

    for order_id, order in orders.items():
        shop = shops.get(order_id) or {}
        order["shop"] = shop.get("shopName") or shop.get("sellerName")
        order["seller"] = shop.get("sellerName")
        order["status"] = shop.get("tradeTitle")
        order["create_time"] = shop.get("createTime")
        if shop.get("orderDetailUrl"):
            order["order_url"] = _https(shop.get("orderDetailUrl"))

        seen: set[tuple[str, str]] = set()
        actions: list[dict] = []
        for action in order["actions"]:
            key = (action.get("name") or "", action.get("url") or "")
            if key in seen:
                continue
            seen.add(key)
            actions.append(action)
        order["actions"] = actions
        refund_actions = [a for a in actions if a.get("url")]
        order["refundable"] = bool(refund_actions)
        if refund_actions:
            preferred = next(
                (a for a in refund_actions if a.get("event") == "wirelessRefund"),
                refund_actions[0],
            )
            order["refund_url"] = preferred.get("url")
        order["paid"] = round(
            sum(
                (item.get("price") or 0) * int(item.get("quantity") or 1)
                for item in order["items"]
            ),
            2,
        )

    order_list = sorted(
        orders.values(),
        key=lambda o: (o.get("create_time") or "", o.get("order_id") or ""),
        reverse=True,
    )
    return {
        "orders": order_list,
        "count": len(order_list),
        "refundable_count": sum(1 for o in order_list if o["refundable"]),
    }


def choose_refund_action(order: dict, service_type: str = "refund") -> dict | None:
    actions = [a for a in order.get("actions") or [] if a.get("url")]
    if not actions:
        return None
    if service_type == "return_refund":
        preferred = [a for a in actions if "退货" in (a.get("name") or "")]
        return (preferred or actions)[0]
    if service_type == "after_sale":
        preferred = [a for a in actions if "售后" in (a.get("name") or "")]
        return (preferred or actions)[0]
    preferred = [
        a
        for a in actions
        if "退货" not in (a.get("name") or "")
        and ("退款" in (a.get("name") or "") or a.get("event") == "wirelessRefund")
    ]
    return (preferred or actions)[0]


def find_order(
    orders: Iterable[dict], order_id: str | None = None, item: str | None = None
) -> tuple[dict | None, dict | None]:
    candidates = list(orders or [])
    if order_id:
        order_id = str(order_id).strip()
        for order in candidates:
            if order.get("order_id") == order_id:
                return order, None
        return None, None

    if item:
        text = str(item).strip().lower()
        for order in candidates:
            for entry in order.get("items") or []:
                if (
                    text == str(entry.get("item_id"))
                    or text in (entry.get("title") or "").lower()
                ):
                    return order, entry
        return None, None

    refundable = [o for o in candidates if o.get("refundable")]
    if refundable:
        return refundable[0], None
    if candidates:
        return candidates[0], None
    return None, None


class RefundStore:
    """Append-only refund preparation log."""

    def __init__(self, base_dir: str | os.PathLike):
        self.base = Path(base_dir)
        self.base.mkdir(parents=True, exist_ok=True)
        self.path = self.base / "refund_actions.jsonl"
        self._lock = threading.Lock()

    def log(self, action: str, **meta) -> dict:
        entry = {
            "id": f"refund-{int(time.time() * 1000)}-{random.randint(1000, 9999)}",
            "ts": _now(),
            "action": action,
            **meta,
        }
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except Exception:
                    pass
            try:
                os.chmod(self.path, 0o600)
            except Exception:
                pass
        return entry

    def history(self, limit: int = 20) -> list[dict]:
        if not self.path.exists():
            return []
        entries: list[dict] = []
        for line in self.path.read_text(encoding="utf-8").splitlines()[-max(1, int(limit)):]:
            try:
                entry = json.loads(line)
            except Exception:
                continue
            if isinstance(entry, dict):
                entries.append(entry)
        return entries
