#!/usr/bin/env python3
"""Parsing helpers and browser-side extractors.

Two input shapes are supported:

* MTOP JSON (``data.itemsArray`` and friends) -- authoritative prices;
* rendered DOM cards -- resilient fallback when an API shape changes.

All normalisers emit the same item dictionary so callers never branch on
source.  Prices are additionally returned as ``price_value`` floats for
filtering; the display string is left untouched.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

# --------------------------------------------------------------------------
# URL / image helpers
# --------------------------------------------------------------------------

_TRACKING_IMAGE = re.compile(
    r"(spaceball|tps-2-2|pixel\.gif|blank\.gif|transparent\.gif|1x1\.gif)", re.I
)


def clean_image_url(url: str | None) -> str | None:
    """Normalise Alibaba CDN URLs to a full-size, extension-preserving form."""
    if not url or not isinstance(url, str):
        return None
    url = url.strip()
    if not url or url.startswith("data:"):
        return None
    if url.startswith("//"):
        url = "https:" + url
    if not url.startswith("http"):
        return None
    url = url.split("#")[0].split("?")[0]

    # Specific "resized" forms before the generic .jpg_.webp form, otherwise
    # the generic rule eats the tail and leaves a poisoned filename behind.
    url = re.sub(r"\.jpg_\d+x\d+q?\d*\.jpg_\.webp$", ".jpg", url, flags=re.I)
    url = re.sub(r"_\d+x\d+q?\d*\.jpg_\.webp$", ".jpg", url, flags=re.I)
    url = re.sub(r"\.jpg_q\d+\.jpg_\.webp$", ".jpg", url, flags=re.I)
    url = re.sub(r"_q\d+\.jpg_\.webp$", ".jpg", url, flags=re.I)
    url = re.sub(r"\.(jpg|png)_\.webp$", r".\1", url, flags=re.I)
    url = re.sub(r"\.jpgq\d+$", ".jpg", url, flags=re.I)
    url = re.sub(r"_\d+x\d+\.jpg$", ".jpg", url, flags=re.I)
    url = re.sub(r"_(?:50|60|80|90)x(?:50|60|80|90)(?:q\d+)?", "", url, flags=re.I)
    url = url.replace("_sum", "")
    url = re.sub(r"\.(jpg|png)\.\1$", r".\1", url, flags=re.I)

    if _TRACKING_IMAGE.search(url):
        return None
    return url


def dedupe(items: Iterable[dict], key: str = "url") -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for item in items:
        value = item.get(key)
        if not value or value in seen:
            continue
        seen.add(value)
        out.append(item)
    return out


# --------------------------------------------------------------------------
# MTOP JSON normalisation
# --------------------------------------------------------------------------

_ID_KEYS = ("item_id", "itemId", "itemIdStr", "nid", "auctionId", "id")
_TITLE_KEYS = ("title", "raw_title", "rawTitle", "itemTitle", "titleShow", "name")
_PRICE_KEYS = ("price", "priceShow", "viewPrice", "zkFinalPrice", "salePrice", "priceMoney")
_ORIGIN_KEYS = ("originPrice", "reservePrice", "originalPrice", "oldPrice")
_SALES_KEYS = ("realSales", "sold", "sales", "monthSales", "tradeNum", "volume")
_SHOP_NAME_KEYS = ("title", "nick", "shopName", "name")
_LOCATION_KEYS = ("itemLoc", "area", "location", "procity", "city", "provcity")


def dig(obj: Any, *path: str, default: Any = None) -> Any:
    cur = obj
    for key in path:
        if isinstance(cur, dict):
            cur = cur.get(key)
        else:
            return default
        if cur is None:
            return default
    return cur


def _first(raw: dict, keys: Iterable[str]) -> Any:
    for key in keys:
        value = raw.get(key)
        if value not in (None, "", [], {}):
            return value
    return None


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value.strip() or None
    return None


def _price_from(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, dict):
        for key in ("price", "priceText", "value", "priceMoney", "priceShow"):
            found = _price_from(value.get(key))
            if found:
                return found
        return None
    if isinstance(value, (int, float)):
        return f"{float(value):.2f}".rstrip("0").rstrip(".")
    text = str(value).strip()
    match = re.search(r"(\d{1,7}(?:,\d{3})*(?:\.\d{1,2})?)", text)
    return match.group(1).replace(",", "") if match else None


def price_value(price: str | float | None) -> float | None:
    if price is None:
        return None
    if isinstance(price, (int, float)):
        return float(price)
    match = re.search(r"(\d+(?:\.\d+)?)", str(price).replace(",", ""))
    return float(match.group(1)) if match else None


_SALES_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(万|w)?\+?\s*(?:人付款|人收货|人已买|已售|销量)?", re.I)


def sales_value(sales: str | None) -> int | None:
    if not sales:
        return None
    match = _SALES_RE.search(str(sales))
    if not match:
        return None
    number = float(match.group(1))
    if match.group(2):
        number *= 10000
    return int(number)


def _item_image(raw: dict) -> str | None:
    candidates = []
    image_info = raw.get("imageInfo")
    if isinstance(image_info, list) and image_info and isinstance(image_info[0], dict):
        candidates.append(image_info[0].get("imageUrl"))
    candidates.extend(
        [
            raw.get("picUrl"),
            raw.get("pic_url"),
            raw.get("pic_path"),
            raw.get("image"),
            raw.get("imgUrl"),
            raw.get("pic"),
            dig(raw, "picShow", "picUrl"),
            dig(raw, "itemPic", "picUrl"),
        ]
    )
    for candidate in candidates:
        cleaned = clean_image_url(candidate)
        if cleaned:
            return cleaned
    return None


def _shop_fields(
    raw: dict,
) -> tuple[str | None, str | None, str | None, str | None]:
    shop = raw.get("shopInfo") or raw.get("shop") or {}
    if isinstance(shop, list):
        shop = shop[0] if shop and isinstance(shop[0], dict) else {}
    name = None
    # appsearch: shopInfo.shopInfoList = ["店铺名", "进店"]
    if isinstance(shop, dict):
        shop_list = shop.get("shopInfoList")
        if isinstance(shop_list, list) and shop_list:
            for entry in shop_list:
                text = _as_text(entry)
                if text and text not in ("进店", "进入店铺", "店铺"):
                    name = text
                    break
        structured = shop.get("structuredShopInfo")
        if not name and isinstance(structured, dict):
            for entry in structured.get("infoList") or []:
                if isinstance(entry, dict) and entry.get("sourceType") == "shop_name":
                    name = _as_text(entry.get("text"))
                    if name:
                        break
    for key in _SHOP_NAME_KEYS:
        if name:
            break
        if isinstance(shop, dict):
            name = _as_text(shop.get(key))
            if name:
                break
    if not name:
        name = _as_text(_first(raw, ("shopName", "nick", "sellerNick")))
    shop_id = _as_text(
        dig(shop, "shopId") or raw.get("shopId") or raw.get("shop_id")
    )
    seller_id = _as_text(
        dig(shop, "sellerId")
        or dig(shop, "userId")
        or raw.get("sellerId")
        or raw.get("seller_id")
        or raw.get("userId")
    )
    nick = _as_text(
        dig(shop, "nick")
        or raw.get("sellerNick")
        or raw.get("shopNick")
        or raw.get("nick")
    )
    return name, shop_id, seller_id, nick


def normalise_item(raw: dict, *, position: int | None = None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    item_id = _as_text(_first(raw, _ID_KEYS))
    title = _as_text(_first(raw, _TITLE_KEYS))
    if not item_id or not title:
        return None
    # Reject obvious non-items (recommendation cards, shop rows).
    if not re.fullmatch(r"\d{6,20}", item_id):
        return None

    price_raw = _first(raw, _PRICE_KEYS)
    if isinstance(raw.get("priceShowWithIcon"), dict):
        price_raw = raw["priceShowWithIcon"].get("price") or price_raw
    price = _price_from(price_raw)

    origin_raw = _first(raw, _ORIGIN_KEYS)
    if isinstance(raw.get("priceShowWithIcon"), dict):
        origin_raw = raw["priceShowWithIcon"].get("originPrice") or origin_raw
    original_price = _price_from(origin_raw)

    sales = _as_text(_first(raw, _SALES_KEYS))
    shop, shop_id, seller_id, seller_nick = _shop_fields(raw)
    location = _as_text(
        _first(raw, _LOCATION_KEYS) or dig(raw, "utLogMap", "provcity")
    )
    image = _item_image(raw)

    url = f"https://item.taobao.com/item.htm?id={item_id}"
    shop_type = (
        raw.get("shopType")
        or dig(raw, "shopInfo", "shopType")
        or dig(raw, "shop", "shopType")
    )
    is_tmall = bool(
        raw.get("isTmall")
        or raw.get("tmall")
        or raw.get("is_tmall")
        or dig(raw, "shopInfo", "isTmall")
        or str(raw.get("isB2c") or "") in ("1", "true", "True")
        or "tmall" in str(raw.get("itemUrl") or raw.get("url") or "")
        or str(shop_type or "").lower() == "b"
    )
    if is_tmall:
        url = f"https://detail.tmall.com/item.htm?id={item_id}"

    tags: list[str] = []
    for key in ("iconTags", "tags", "tag", "serviceTags"):
        value = raw.get(key)
        if isinstance(value, list):
            for entry in value:
                text = entry if isinstance(entry, str) else dig(entry, "text") or dig(entry, "name")
                if text:
                    tags.append(str(text))
        elif isinstance(value, str) and value:
            tags.append(value)

    structured = dig(raw, "shopInfo", "structuredShopInfo")
    if isinstance(structured, dict):
        for entry in structured.get("infoList") or []:
            if not isinstance(entry, dict):
                continue
            text = _as_text(entry.get("text"))
            if text and text not in ("进店", shop) and text not in tags:
                tags.append(text)

    return {
        "position": position,
        "item_id": item_id,
        "title": title,
        "price": price,
        "price_value": price_value(price),
        "original_price": original_price,
        "sales": sales,
        "sales_value": sales_value(sales),
        "shop": shop,
        "shop_id": shop_id,
        "seller_id": seller_id,
        "seller_nick": seller_nick,
        "location": location,
        "image": image,
        "url": url,
        "is_tmall": is_tmall,
        "free_shipping": _free_shipping(raw, tags),
        "tags": tags,
    }


def _free_shipping(raw: dict, tags: list[str]) -> bool | None:
    joined = " ".join(tags)
    if "包邮" in joined or "freeship" in joined.lower():
        return True
    for key in ("isFreeShipping", "freeShipping", "freightFree", "postFree"):
        value = raw.get(key)
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value == 1
        if isinstance(value, str) and value.lower() in ("true", "1", "y", "yes"):
            return True
    for key in ("postFee", "post_fee", "freight"):
        value = raw.get(key)
        if isinstance(value, (int, float)):
            return float(value) == 0
        if isinstance(value, str) and re.fullmatch(r"0(?:\.0+)?", value.strip()):
            return True
    return None


def find_item_list(data: Any, depth: int = 0) -> list[dict]:
    """Find the richest list of item-shaped dicts anywhere in an MTOP payload."""
    if depth > 6:
        return []
    if isinstance(data, dict):
        # Preferred containers first.
        for key in ("itemsArray", "itemList", "items", "resultList", "auctions", "list"):
            value = data.get(key)
            if isinstance(value, list) and value and isinstance(value[0], dict):
                if _looks_like_items(value):
                    return value
        best: list[dict] = []
        for value in data.values():
            candidate = find_item_list(value, depth + 1)
            if len(candidate) > len(best):
                best = candidate
        return best
    if isinstance(data, list):
        if _looks_like_items(data):
            return data
        best = []
        for entry in data[:50]:
            candidate = find_item_list(entry, depth + 1)
            if len(candidate) > len(best):
                best = candidate
        return best
    return []


def _looks_like_items(value: list) -> bool:
    sample = [v for v in value[:5] if isinstance(v, dict)]
    if not sample:
        return False
    hits = 0
    for entry in sample:
        has_id = any(isinstance(entry.get(k), (str, int)) for k in _ID_KEYS)
        has_title = any(entry.get(k) for k in _TITLE_KEYS)
        has_price = any(entry.get(k) for k in _PRICE_KEYS) or isinstance(
            entry.get("priceShowWithIcon"), dict
        )
        if has_id and has_title and has_price:
            hits += 1
    return hits >= max(1, len(sample) // 2)


def normalise_items(raw_items: Iterable[dict], limit: int | None = None) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for raw in raw_items:
        item = normalise_item(raw, position=len(out) + 1)
        if not item or item["item_id"] in seen:
            continue
        seen.add(item["item_id"])
        out.append(item)
        if limit and len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------
# DOM card post-processing
# --------------------------------------------------------------------------

_PRICE_TEXT_RE = re.compile(r"[¥￥]\s*(\d{1,7}(?:,\d{3})*(?:\.\d{1,2})?)")
_PRICE_FALLBACK_RE = re.compile(r"(\d{1,7}(?:,\d{3})*(?:\.\d{1,2})?)\s*元")
_CARD_SALES_RE = re.compile(
    r"(\d+(?:\.\d+)?\s*万?\+?)\s*(?:人付款|人收货|人已买|已售|销量)", re.I
)
_MONTH_SALES_RE = re.compile(r"月销\s*(\d+(?:\.\d+)?\s*万?)", re.I)
_CITY_RE = re.compile(r"(北京|上海|天津|重庆|浙江|江苏|广东|福建|山东|河南|河北|四川|湖北|湖南|安徽|江西|辽宁|吉林|黑龙江|山西|陕西|云南|贵州|广西|海南|甘肃|青海|宁夏|新疆|西藏|内蒙古|香港|澳门|台湾)")


def parse_dom_cards(cards: list[dict], limit: int | None = None) -> list[dict]:
    """Turn raw card dictionaries from ``JS_SEARCH_CARDS`` into items."""
    out: list[dict] = []
    seen: set[str] = set()
    for card in cards:
        item_id = str(card.get("item_id") or "").strip()
        if not item_id or item_id in seen or not re.fullmatch(r"\d{6,20}", item_id):
            continue
        seen.add(item_id)

        text = (card.get("text") or "").replace("\n", " ").strip()
        title = (card.get("title") or "").strip()
        if not title or len(title) > 160:
            # JS already tries alt/title.  Fall back to the text before the
            # first price marker, which is where card titles live.
            head = re.split(r"[¥￥]|\d+(?:\.\d+)?\s*元", text, maxsplit=1)[0]
            title = head.strip() or text
        if not title:
            continue
        title = title[:160]

        price_match = _PRICE_TEXT_RE.search(text) or _PRICE_FALLBACK_RE.search(text)
        price = price_match.group(1).replace(",", "") if price_match else None

        sales_match = _CARD_SALES_RE.search(text) or _MONTH_SALES_RE.search(text)
        sales = sales_match.group(1).strip() if sales_match else None

        location_match = _CITY_RE.search(text)
        location = location_match.group(1) if location_match else None

        is_tmall = "tmall.com" in (card.get("url") or "") or "天猫" in text
        url = card.get("url") or f"https://item.taobao.com/item.htm?id={item_id}"

        title = re.sub(r"\s+", " ", title).strip()
        out.append(
            {
                "position": len(out) + 1,
                "item_id": item_id,
                "title": title,
                "price": price,
                "price_value": price_value(price),
                "original_price": None,
                "sales": sales,
                "sales_value": sales_value(sales),
                "shop": (card.get("shop") or "").strip() or None,
                "shop_id": None,
                "seller_id": None,
                "seller_nick": None,
                "location": location,
                "image": clean_image_url(card.get("image")),
                "url": url,
                "is_tmall": is_tmall,
                "free_shipping": (
                    True if "包邮" in text
                    else (False if (card.get("tags") or []) else None)
                ),
                "tags": [t for t in (card.get("tags") or []) if t][:6],
            }
        )
        if limit and len(out) >= limit:
            break
    return out


_NAV_SHOP_HOSTS = (
    "i.taobao.com", "member1.taobao.com", "buyertrade.taobao.com",
    "cart.taobao.com", "market.m.taobao.com", "uland.taobao.com",
    "amos.alicdn.com", "h5api.m.taobao.com", "consumerservice.taobao.com",
    "helpcenter.taobao.com", "qianniu.taobao.com", "alimarket.taobao.com",
    "zhaoshang.tmall.com", "pages-fast.m.taobao.com",
)
_NAV_SHOP_PREFIXES = (
    "i.", "member1.", "buyertrade.", "cart.", "market.", "uland.",
    "amos.", "h5api.", "consumerservice.", "helpcenter.", "qianniu.",
    "alimarket.", "zhaoshang.", "pages-fast.", "myseller.", "qn.",
    "sell.", "ishop.", "fuwu.", "daxue.", "healthcenter.", "www.",
    "login.", "s.",
)


def parse_shop_cards(cards: list[dict], limit: int | None = None) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for card in cards:
        url = (card.get("url") or "").strip()
        name = (card.get("name") or "").strip()
        if not url or not name:
            continue
        key = re.sub(r"^https?://", "", url).split("/")[0].lower()
        if key in seen or key in _NAV_SHOP_HOSTS or key.startswith(_NAV_SHOP_PREFIXES):
            continue
        seen.add(key)
        shop_id = None
        match = re.search(r"shop(\d+)\.", url)
        if match:
            shop_id = match.group(1)
        out.append(
            {
                "name": re.sub(r"\s+", " ", name)[:120],
                "url": url,
                "domain": key,
                "shop_id": shop_id,
                "is_tmall": "tmall.com" in url,
                "text": (card.get("text") or "")[:240],
            }
        )
        if limit and len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------
# Browser-side extractors (strings passed to page.evaluate)
# --------------------------------------------------------------------------

JS_SEARCH_CARDS = r"""
() => {
  const cards = [];
  const seen = new Set();
  const anchors = Array.from(document.querySelectorAll(
    'a[href*="item.htm"],a[href*="detail.tmall.com/item"],a[href*="detail.m.tmall.com/item"]'
  ));
  for (const anchor of anchors) {
    const href = anchor.href || '';
    const match = href.match(/[?&]id=(\d+)/);
    if (!match) continue;
    const id = match[1];
    if (seen.has(id)) continue;

    // Climb until the ancestor carries a price marker; that is the card.
    let card = anchor;
    for (let i = 0; i < 8 && card.parentElement; i++) {
      const text = card.innerText || '';
      if (text.includes('¥') || text.includes('￥')) break;
      card = card.parentElement;
    }
    const text = (card.innerText || '').replace(/\s+/g, ' ').trim();

    const img = card.querySelector('img');
    let image = null;
    if (img) {
      image = img.getAttribute('data-ks-lazyload')
        || img.getAttribute('data-src')
        || img.getAttribute('data-lazyload')
        || img.currentSrc || img.src || null;
    }

    const title = (anchor.getAttribute('title') || (img && img.getAttribute('alt')) || '').trim();
    const shopEl = card.querySelector('[class*="shop"],[class*="Shop"],[class*="nick"],[class*="Nick"],[class*="seller"]');
    const tags = Array.from(card.querySelectorAll('[class*="tag"],[class*="Tag"],[class*="icon"],[class*="Icon"]'))
      .map((el) => (el.innerText || '').trim())
      .filter((t) => t && t.length < 12)
      .slice(0, 6);

    seen.add(id);
    cards.push({
      item_id: id,
      title,
      url: href,
      image,
      shop: shopEl ? (shopEl.innerText || '').trim() : '',
      tags,
      text: text.slice(0, 500),
    });
  }
  return cards;
}
"""

JS_SHOP_INFO = r"""
() => {
  const text = (el) => (el && el.innerText ? el.innerText.replace(/\s+/g, ' ').trim() : '');
  const html = document.documentElement.innerHTML;
  const find = (re) => { const m = html.match(re); return m ? m[1] : null; };
  const url = location.href;

  const name = text(document.querySelector(
    '[class*="shopName"],[class*="ShopName"],[class*="shop-name"],h1'
  )) || document.title;

  let shopId = find(/(?:shopId|shop_id)["']?\s*[:=]\s*["']?(\d+)/i);
  if (!shopId) {
    const m = url.match(/shop(\d+)\./);
    if (m) shopId = m[1];
  }
  const sellerId = find(/(?:sellerId|seller_id|userId|user_id)["']?\s*[:=]\s*["']?(\d+)/i);
  const nick = find(/(?:sellerNick|nick)["']?\s*[:=]\s*["']([A-Za-z0-9_\-]+)/i);

  return {
    url,
    name: name ? name.slice(0, 120) : null,
    shop_id: shopId,
    seller_id: sellerId,
    nick,
    is_tmall: url.includes('tmall.com'),
    has_login_wall: /login\.(taobao|tmall)\.com/.test(url),
  };
}
"""

JS_SHOP_CARDS = r"""
() => {
  const cards = [];
  const seen = new Set();
  const anchors = Array.from(document.querySelectorAll('a[href*=".taobao.com"],a[href*=".tmall.com"]'));
  const NAV_TMALL = /^(detail|list|www|login|s|cart|market|uland|amos|h5api|consumerservice|helpcenter|qianniu|alimarket|zhaoshang|dpool|sf|fuwu|daxue|healthcenter|myseller|qn|sell|ishop|buyertrade|member1|i|pages-fast|web|m)\./;
  for (const anchor of anchors) {
    const href = anchor.href || '';
    const host = href.replace(/^https?:\/\//, '').split('/')[0].toLowerCase();
    const isTaobaoShop = /^shop\d+\.taobao\.com$/.test(host);
    const isTmallShop = /^[a-z0-9][a-z0-9\-]*\.tmall\.com$/.test(host) && !NAV_TMALL.test(host);
    if (!isTaobaoShop && !isTmallShop) continue;
    if (seen.has(host)) continue;

    let card = anchor;
    for (let i = 0; i < 7 && card.parentElement; i++) {
      if ((card.innerText || '').length > 20) break;
      card = card.parentElement;
    }
    const text = (card.innerText || '').replace(/\s+/g, ' ').trim();
    // A shop card carries a shop signal; site-nav links do not.
    if (!/进入店铺|进店|粉丝|好评|掌柜|店铺/.test(text)) continue;
    const img = card.querySelector('img');
    const name = (anchor.getAttribute('title') || (img && img.getAttribute('alt'))
                  || text.split(/\s+/)[0] || '').trim();
    if (!name) continue;
    seen.add(host);
    cards.push({ url: 'https://' + host, domain: host, name, text: text.slice(0, 300) });
  }
  return cards;
}
"""

JS_PRODUCT_SKU_OPTIONS = r"""
() => {
  const txt = (el) => (el && el.innerText ? el.innerText.replace(/\s+/g, ' ').trim() : '');
  const groups = [];
  for (const item of document.querySelectorAll('[class*="skuItem--"],[class*="SkuItem--"]')) {
    const label = txt(item.querySelector('[class*="ItemLabel"],[class*="label"]'));
    const values = [];
    const seen = new Set();
    for (const value of item.querySelectorAll('[data-vid]')) {
      if (!/valueItem/i.test(String(value.className || ''))) continue;
      const vid = value.getAttribute('data-vid');
      if (!vid || seen.has(vid)) continue;
      seen.add(vid);
      values.push({
        vid: vid,
        text: txt(value),
        disabled: value.getAttribute('data-disabled') === 'true',
        selected: /isSelected|selected/i.test(String(value.className || '')),
      });
    }
    if (values.length) groups.push({label: label || '', values});
  }
  return {url: location.href, groups};
}
"""

JS_PRODUCT_HEADER = r"""
() => {
  const txt = (el) => (el && el.innerText ? el.innerText.replace(/\s+/g, ' ').trim() : '');
  const firstLine = (el) => {
    if (!el) return '';
    const lines = (el.innerText || '').split('\n').map((s) => s.trim()).filter(Boolean);
    return lines[0] || '';
  };
  const cleanDocTitle = () => (document.title || '')
    .replace(/[-_—|]\s*(tmall\.com|天猫|淘宝网|淘宝).*$/i, '')
    .trim();

  const titleEls = Array.from(document.querySelectorAll(
    '[class*="mainTitle"],[class*="MainTitle"]'
  ));
  const titleEl = titleEls.find((el) => el.getAttribute('title')) || titleEls[0] || null;
  let title = titleEl ? (titleEl.getAttribute('title') || txt(titleEl)) : '';
  if (!title || /用户评价|参数信息|图文详情|问大家|本店推荐/.test(title)) {
    title = cleanDocTitle();
  }

  const shopEls = Array.from(document.querySelectorAll(
    '[class*="shopName"],[class*="ShopName"],[class*="sellerName"],[class*="SellerName"]'
  ));
  let shop = '';
  for (const el of shopEls) {
    const text = (el.getAttribute('title') || firstLine(el)).trim();
    if (text && (!shop || text.length < shop.length)) shop = text;
  }

  const bodyText = (document.body ? document.body.innerText : '').slice(0, 1800);
  const num = (re) => {
    const match = bodyText.match(re);
    return match ? match[1] : null;
  };
  const shopMetrics = {
    dispatch_hours: num(/平均(\d+(?:\.\d+)?)小时发货/)
      || num(/(\d+(?:\.\d+)?)小时发货/)
      || num(/(\d+)小时内发货/),
    good_rate: num(/(\d+(?:\.\d+)?)%好评/),
    fans: num(/(\d+)粉丝/),
    service_seconds: num(/客服平均(\d+)秒回复/),
    rating: num(/(\d\.\d)\s*88VIP/) || num(/(\d\.\d)\s*\d+粉丝/),
  };

  return {
    title,
    shop,
    doc_title: document.title,
    url: location.href,
    shop_metrics: shopMetrics,
    shop_text: bodyText.slice(0, 500),
  };
}
"""

JS_PRODUCT = r"""
() => {
  const txt = (el) => (el && el.innerText ? el.innerText.replace(/\s+/g, ' ').trim() : '');
  const firstLine = (el) => {
    if (!el) return '';
    const lines = (el.innerText || '').split('\n').map((s) => s.trim()).filter(Boolean);
    return lines[0] || '';
  };
  const cleanDocTitle = () => (document.title || '')
    .replace(/[-_—|]\s*(tmall\.com|天猫|淘宝网|淘宝).*$/i, '')
    .trim();
  const full = (u) => {
    if (!u) return null;
    u = u.trim();
    if (u.startsWith('//')) u = 'https:' + u;
    return /^https?:/.test(u) ? u : null;
  };
  const clean = (u) => {
    if (!u) return null;
    u = u.split('#')[0].split('?')[0];
    u = u.replace(/\.jpg_\d+x\d+q?\d*\.jpg_\.webp$/i, '.jpg')
         .replace(/_\d+x\d+q?\d*\.jpg_\.webp$/i, '.jpg')
         .replace(/\.jpg_q\d+\.jpg_\.webp$/i, '.jpg')
         .replace(/_q\d+\.jpg_\.webp$/i, '.jpg')
         .replace(/\.(jpg|png)_\.webp$/i, '.$1')
         .replace(/\.jpgq\d+$/i, '.jpg')
         .replace(/_\d+x\d+\.jpg$/i, '.jpg')
         .replace(/_(50|60|80|90)x(50|60|80|90)(q\d+)?/gi, '')
         .replace(/_sum$/i, '')
         .replace(/\.(jpg|png)\.\1$/i, '.$1');
    return full(u);
  };
  const imgUrl = (img) => clean(
    img.getAttribute('data-ks-lazyload')
    || img.getAttribute('data-src')
    || img.getAttribute('data-lazyload')
    || img.currentSrc || img.src
  );
  const collect = (selectors, type) => {
    const out = []; const seen = new Set();
    for (const selector of selectors) {
      for (const img of document.querySelectorAll(selector)) {
        if (img.naturalWidth > 0 && img.naturalWidth < 50) continue;
        const url = imgUrl(img);
        if (!url || seen.has(url)) continue;
        if (/spaceball|tps-2-2|pixel\.gif|blank\.gif/i.test(url)) continue;
        seen.add(url);
        out.push({url, type});
      }
    }
    return out;
  };

  const gallery = collect([
    '#picGalleryEle img', '[class*="thumbnailPic"] img', '[class*="mainPic"] img',
    '[class*="picGallery"] img', '[class*="gallery"] img'
  ], 'gallery');
  const detail = collect([
    '#description img', '.desc-root img', '[class*="desc-root"] img',
    '[class*="detailContent"] img', '[class*="itemDesc"] img', '#J_DivItemDesc img',
    '[class*="ItemDesc"] img', '[class*="detail"] img'
  ], 'detail');
  const sku = collect([
    '[class*="valueItemImgWrap"] img', '[class*="sku"] img', '[class*="Sku"] img'
  ], 'sku');
  const review = collect([
    '[class*="Comment"] img', '[class*="review"] img', '[class*="rate"] img'
  ], 'review');

  const params = [];
  const paramSeen = new Set();
  const pushParam = (name, value) => {
    name = (name || '').trim();
    value = (value || '').trim();
    if (!name || !value || name.length > 40 || value.length > 200) return;
    const key = name + '|' + value;
    if (paramSeen.has(key)) return;
    paramSeen.add(key);
    params.push({name, value});
  };

  // Emphasis params put the label in SubTitle and the value in Title.
  for (const item of Array.from(
    document.querySelectorAll('[class*="emphasisParamsInfoItem"]')
  ).slice(0, 40)) {
    pushParam(
      txt(item.querySelector('[class*="emphasisParamsInfoItemSubTitle"]')),
      txt(item.querySelector('[class*="emphasisParamsInfoItemTitle"]'))
    );
  }
  // General params are the other way round.
  for (const item of Array.from(
    document.querySelectorAll('[class*="generalParamsInfoItem"]')
  ).slice(0, 80)) {
    pushParam(
      txt(item.querySelector('[class*="generalParamsInfoItemTitle"]')),
      txt(item.querySelector('[class*="generalParamsInfoItemSubTitle"]'))
    );
  }
  // Fallback for layouts without the Alibaba param classes.
  if (!params.length) {
    for (const node of Array.from(document.querySelectorAll('table tr,dl')).slice(0, 80)) {
      pushParam(
        txt(node.querySelector('th,dt,[class*="label"],[class*="Label"]')),
        txt(node.querySelector('td,dd,[class*="value"],[class*="Value"]'))
      );
    }
  }

  const specifications = {};
  for (const item of document.querySelectorAll('[class*="skuItem"],[class*="SkuItem"]')) {
    const label = txt(item.querySelector('[class*="ItemLabel"],[class*="label"],[class*="Label"]'));
    const values = Array.from(new Set(
      Array.from(item.querySelectorAll('[class*="valueItem"],[class*="ValueItem"]'))
        .map(txt)
        .filter((v) => v && !v.startsWith('----') && !v.includes('以下为'))
    ));
    if (label && values.length) specifications[label] = values;
  }

  const reviews = [];
  const reviewNodes = document.querySelectorAll(
    '[class*="Comment--"],[class*="reviewItem"],[class*="ReviewItem"],[class*="rateItem"]'
  );
  for (const node of Array.from(reviewNodes).slice(0, 30)) {
    const content = txt(node.querySelector('[class*="content"],[class*="Content"],[class*="text"]'));
    const user = txt(node.querySelector('[class*="userName"],[class*="UserName"],[class*="user"]'));
    if (!content) continue;
    reviews.push({user: user || null, text: content.slice(0, 500)});
    if (reviews.length >= 10) break;
  }

  const priceCandidates = Array.from(document.querySelectorAll('[class*="price"],[class*="Price"]'))
    .map(txt).filter((t) => t && t.length < 120).slice(0, 12);

  const titleEls = Array.from(document.querySelectorAll(
    '[class*="mainTitle"],[class*="MainTitle"]'
  ));
  let titleEl = titleEls.find((el) => el.getAttribute('title')) || titleEls[0] || null;
  let title = titleEl ? (titleEl.getAttribute('title') || txt(titleEl)) : '';
  if (!title || /用户评价|参数信息|图文详情|问大家|本店推荐/.test(title)) {
    title = cleanDocTitle();
  }

  // The wrapper contains rating/speed text; the shortest shopName is the name.
  const shopEls = Array.from(document.querySelectorAll(
    '[class*="shopName"],[class*="ShopName"],[class*="sellerName"],[class*="SellerName"]'
  ));
  let shop = '';
  for (const el of shopEls) {
    const text = (el.getAttribute('title') || firstLine(el)).trim();
    if (text && (!shop || text.length < shop.length)) shop = text;
  }

  const descEl = document.querySelector(
    '#description,.desc-root,[class*="desc-root"],[class*="detailContent"],[class*="itemDesc"],#J_DivItemDesc'
  );
  const html = document.documentElement.innerHTML;
  const find = (re) => { const m = html.match(re); return m ? m[1] : null; };

  return {
    url: location.href,
    title: (title || '').slice(0, 300),
    title_attr: titleEl ? (titleEl.getAttribute('title') || '') : '',
    doc_title: document.title,
    price_candidates: priceCandidates,
    shop,
    shop_id: find(/(?:shopId|shop_id)["']?\s*[:=]\s*["']?(\d+)/i),
    seller_id: find(/(?:sellerId|seller_id|userId|user_id)["']?\s*[:=]\s*["']?(\d+)/i),
    seller_nick: find(/(?:sellerNick|shopNick)["']?\s*[:=]\s*["']([A-Za-z0-9_\-]+)/i),
    images: {gallery, detail, sku, review},
    parameters: params,
    specifications,
    reviews,
    description_text: descEl ? txt(descEl).slice(0, 20000) : '',
    body_text: (document.body ? document.body.innerText : '').slice(0, 400),
    has_login_wall: /login\.(taobao|tmall)\.com/.test(location.href),
    has_captcha: !!document.querySelector('#nc_1_wrapper,.nc-container,#nocaptcha'),
  };
}
"""

JS_CHAT_MESSAGES = r"""
() => {
  const nodes = Array.from(document.querySelectorAll('.message-item'));
  const out = [];
  for (let i = 0; i < nodes.length; i++) {
    const el = nodes[i];
    const cls = String(el.className || '');
    if (/system|notice|tip|divider|time-line|unread/i.test(cls)) continue;
    const self = el.classList.contains('self') || !!el.querySelector('.item.self');
    const nickEl = el.querySelector('.nick');
    const timeEl = el.querySelector('.time');
    const contentEl = el.querySelector('.content');
    if (!contentEl && !nickEl) continue;
    let text = contentEl ? (contentEl.innerText || '') : (el.innerText || '');
    text = text.replace(/\s+/g, ' ').trim();
    text = text.replace(/\s*(已读|未读|送达|发送中)\s*$/, '').trim();
    const hasImage = !!(contentEl && contentEl.querySelector('img'));
    if (!text && hasImage) text = '[图片]';
    if (!text) continue;
    const images = contentEl
      ? Array.from(contentEl.querySelectorAll('img'))
          .map((img) => img.currentSrc || img.src || img.getAttribute('data-src') || '')
          .filter(Boolean)
      : [];
    const nick = nickEl ? (nickEl.innerText || '').trim() : null;
    const time = timeEl ? (timeEl.innerText || '').trim() : '';
    out.push({
      index: i,
      self: self,
      nick: nick,
      time: time,
      text: text.slice(0, 2000),
      has_image: hasImage,
      images: images.slice(0, 4),
      key: (time || '') + '|' + (self ? 'me' : 'seller') + '|' + text.slice(0, 160),
    });
  }
  return out;
}
"""

JS_CLICK_DETAIL_TAB = r"""
() => {
  const candidates = Array.from(document.querySelectorAll('a,button,div,li,span'))
    .filter((el) => {
      const text = (el.innerText || '').trim();
      return (text === '详情' || text === '商品详情' || text === '宝贝详情'
              || text === '商品描述' || text === '详情描述');
    });
  if (!candidates.length) return false;
  // Prefer a tab control so we do not navigate away through a nav link.
  const tab = candidates.find((el) => el.closest('[class*="tab"],[class*="Tab"],[role="tab"]'));
  const el = tab || candidates[0];
  try { el.click(); return true; } catch (e) { return false; }
}
"""
