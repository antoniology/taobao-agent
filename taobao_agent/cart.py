#!/usr/bin/env python3
"""Cart reading, grouping, action log, and undo bookkeeping.

Taobao's PC cart exposes structured data through ``mtop.trade.query.bag``.
Custom group **creation** is app-only on the PC cart, so groups here are
agent-side (stored in ``user_data/cart_groups.json``); native custom groups
created in the Taobao app are surfaced when the API returns them.

Every cart mutation is appended to ``user_data/cart_actions.jsonl`` so the
agent can always answer "what did I remove?" and re-add it.
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _cents(value: Any) -> float | None:
    try:
        return round(float(value) / 100.0, 2)
    except (TypeError, ValueError):
        return None


def _price_from_text(text: Any) -> float | None:
    if not text:
        return None
    cleaned = str(text).replace("￥", "").replace("¥", "").replace(",", "").strip()
    try:
        return round(float(cleaned), 2)
    except ValueError:
        return None


def item_key(item: dict) -> str:
    """Stable key for groups: item + SKU survive cart-line re-adds."""
    item_id = str(item.get("item_id") or "").strip()
    sku_id = str(item.get("sku_id") or "").strip()
    if item_id:
        return f"{item_id}:{sku_id}"
    return str(item.get("cart_id") or "").strip()


def parse_cart_payload(payload: dict) -> dict:
    """Parse an ``mtop.trade.query.bag`` response into flat cart items."""
    root = payload.get("data") if isinstance(payload, dict) else {}
    if not isinstance(root, dict):
        root = payload if isinstance(payload, dict) else {}
    data = root.get("data") if isinstance(root.get("data"), dict) else root

    bundles: dict[str, dict] = {}
    for key, node in (data or {}).items():
        if not isinstance(node, dict):
            continue
        fields = node.get("fields") or {}
        bundle_id = fields.get("bundleId")
        if bundle_id and (
            str(key).startswith("bundleHeader_") or "isCustomBundle" in fields
        ):
            bundles[str(bundle_id)] = fields

    items: list[dict] = []
    for key, node in (data or {}).items():
        if not str(key).startswith("item_") or not isinstance(node, dict):
            continue
        fields = node.get("fields") or {}
        cart_id = fields.get("cartId")
        item_id = fields.get("itemId")
        if not cart_id or not item_id:
            continue

        bundle_id = str(fields.get("bundleId") or "")
        bundle = bundles.get(bundle_id) or {}
        sku = fields.get("sku") if isinstance(fields.get("sku"), dict) else {}
        pay = fields.get("pay") if isinstance(fields.get("pay"), dict) else {}
        quantity = int(fields.get("quantity") or 1)
        unit = _cents(pay.get("now"))
        if unit is None:
            unit = _price_from_text(pay.get("nowTitle"))
        total = _cents(pay.get("total"))
        if total is None and unit is not None:
            total = round(unit * quantity, 2)

        sku_map = sku.get("skuMap") if isinstance(sku.get("skuMap"), dict) else {}
        sku_text = sku.get("title") or "; ".join(
            f"{k}:{v}" for k, v in sku_map.items()
        )

        native_group = (
            bundle.get("title")
            if bundle.get("isCustomBundle")
            else None
        )

        items.append(
            {
                "cart_id": str(cart_id),
                "item_id": str(item_id),
                "sku_id": str(sku.get("skuId")) if sku.get("skuId") else None,
                "title": fields.get("title") or "",
                "sku_text": sku_text or None,
                "quantity": quantity,
                "price": unit,
                "subtotal": total,
                "shop": fields.get("shopTitle") or bundle.get("title"),
                "shop_id": str(fields.get("shopId")) if fields.get("shopId") else None,
                "bundle_id": bundle_id or None,
                "group_id": str(fields.get("groupId")) if fields.get("groupId") else None,
                "native_group": native_group,
                "is_checked": str(fields.get("isChecked")).lower() == "true",
                "is_invalid": bool(fields.get("isInvalid")),
                "image": _normalise_image(fields.get("pic")),
                "url": fields.get("outerUrl"),
                "key": str(cart_id),
            }
        )

    deduped: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if item["key"] in seen:
            continue
        seen.add(item["key"])
        deduped.append(item)

    return {
        "items": deduped,
        "bundles": list(bundles.values()),
        "count": len(deduped),
        "total_quantity": sum(item["quantity"] for item in deduped),
        "subtotal": round(
            sum(item.get("subtotal") or 0 for item in deduped), 2
        ),
    }


def _normalise_image(url: Any) -> str | None:
    if not url or not isinstance(url, str):
        return None
    if url.startswith("//"):
        return "https:" + url
    return url


def resolve_cart_items(items: Iterable[dict], selectors: Iterable[Any]) -> list[dict]:
    """Match cart items by cart id, item id, SKU id, or title substring."""
    if isinstance(selectors, (str, dict)):
        selectors = [selectors]
    matched: list[dict] = []
    seen: set[str] = set()
    for selector in selectors or []:
        if isinstance(selector, dict):
            s_cart = str(selector.get("cart_id") or "")
            s_item = str(selector.get("item_id") or "")
            s_sku = str(selector.get("sku_id") or "")
            s_title = str(selector.get("title") or "").lower()
            hits = [
                item
                for item in items
                if (not s_cart or item.get("cart_id") == s_cart)
                and (not s_item or item.get("item_id") == s_item)
                and (not s_sku or item.get("sku_id") == s_sku)
                and (not s_title or s_title in (item.get("title") or "").lower())
            ]
        else:
            text = str(selector).strip()
            if not text:
                continue
            low = text.lower()
            hits = [
                item
                for item in items
                if text in (item.get("cart_id"), item.get("item_id"), item.get("sku_id"))
                or low in (item.get("title") or "").lower()
            ]
        for item in hits:
            key = item_key(item)
            if key in seen:
                continue
            seen.add(key)
            matched.append(item)
    return matched


class CartStore:
    """Local groups and an append-only cart action log."""

    def __init__(self, base_dir: str | os.PathLike):
        self.base = Path(base_dir)
        self.base.mkdir(parents=True, exist_ok=True)
        self.groups_path = self.base / "cart_groups.json"
        self.actions_path = self.base / "cart_actions.jsonl"
        self._lock = threading.Lock()

    # ----------------------------------------------------------------- groups
    def _load_groups(self) -> dict:
        try:
            data = json.loads(self.groups_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return {"version": 1, "groups": {}}
            data.setdefault("groups", {})
            return data
        except Exception:
            return {"version": 1, "groups": {}}

    def _save_groups(self, data: dict) -> None:
        tmp = self.groups_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, self.groups_path)

    def group_create(self, name: str) -> dict:
        name = (name or "").strip()
        if not name:
            raise ValueError("Group name cannot be empty.")
        if len(name) > 60:
            raise ValueError("Group name is too long (max 60 characters).")
        with self._lock:
            data = self._load_groups()
            group = data["groups"].setdefault(
                name, {"created_at": _now(), "items": {}}
            )
            self._save_groups(data)
            return {"name": name, **group}

    def group_assign(self, name: str, items: list[dict]) -> dict:
        name = (name or "").strip()
        if not name:
            raise ValueError("Group name cannot be empty.")
        with self._lock:
            data = self._load_groups()
            group = data["groups"].setdefault(
                name, {"created_at": _now(), "items": {}}
            )
            for item in items:
                key = item_key(item)
                # one group per cart line
                for other_name, other in data["groups"].items():
                    other.get("items", {}).pop(key, None)
                group["items"][key] = item
            self._save_groups(data)
            return {"name": name, **group}

    def group_remove(self, name: str, items: list[dict] | None = None) -> dict:
        name = (name or "").strip()
        with self._lock:
            data = self._load_groups()
            group = data["groups"].get(name)
            if group is None:
                raise KeyError(f"Group '{name}' does not exist.")
            if items:
                for item in items:
                    group.get("items", {}).pop(item_key(item), None)
            else:
                group["items"] = {}
            self._save_groups(data)
            return {"name": name, **group}

    def group_delete(self, name: str) -> dict:
        name = (name or "").strip()
        with self._lock:
            data = self._load_groups()
            removed = data["groups"].pop(name, None)
            if removed is None:
                raise KeyError(f"Group '{name}' does not exist.")
            self._save_groups(data)
            return {"name": name, "removed": removed}

    def groups(self) -> list[dict]:
        with self._lock:
            data = self._load_groups()
        return [
            {"name": name, **group}
            for name, group in data["groups"].items()
        ]

    def group_for_items(self, items: Iterable[dict]) -> dict[str, str]:
        mapping: dict[str, str] = {}
        with self._lock:
            data = self._load_groups()
        for name, group in data["groups"].items():
            for key in (group.get("items") or {}):
                mapping[key] = name
        return mapping

    # ------------------------------------------------------------------- log
    def log_action(
        self, action: str, items: Iterable[dict] | None = None, **meta
    ) -> dict:
        entry = {
            "id": f"cart-{int(time.time() * 1000)}-{random.randint(1000, 9999)}",
            "ts": _now(),
            "action": action,
            "items": list(items or []),
        }
        entry.update(meta)
        with self._lock:
            with open(self.actions_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except Exception:
                    pass
            try:
                os.chmod(self.actions_path, 0o600)
            except Exception:
                pass
        return entry

    def history(self, limit: int = 20) -> list[dict]:
        if not self.actions_path.exists():
            return []
        lines = self.actions_path.read_text(encoding="utf-8").splitlines()
        entries: list[dict] = []
        for line in lines[-max(1, int(limit)):]:
            try:
                entry = json.loads(line)
                if isinstance(entry, dict):
                    entries.append(entry)
            except Exception:
                continue
        return entries

    def get_action(self, action_id: str) -> dict | None:
        if not self.actions_path.exists():
            return None
        for line in reversed(self.actions_path.read_text(encoding="utf-8").splitlines()):
            try:
                entry = json.loads(line)
            except Exception:
                continue
            if entry.get("id") == action_id:
                return entry
        return None
