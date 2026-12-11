#!/usr/bin/env python3
"""Taobao agent core.

Design constraints that drove this implementation:

1. Taobao's search and item pages are login-gated.  Anonymous Playwright gets a
   login modal and ``RGV587`` from every MTOP endpoint.  Therefore the session
   is a **persistent, real-Chrome, logged-in profile**.
2. Search results are fetched through the same signed in-page MTOP calls the
   page itself makes.  That is far more stable than hash-suffixed CSS classes
   and gives authoritative (non font-obfuscated) prices.
3. Every path has a DOM fallback, because API names/payloads drift.
4. All public calls are serialised and paced.  Request storms are the main
   trigger for Taobao's risk control.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import math
import os
import random
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlencode, urlparse

from playwright.async_api import async_playwright

from .cart import CartStore, item_key, parse_cart_payload, resolve_cart_items
from .chat import ChatMonitor, DesktopChatBridge, validate_callback_url
from .orders import (
    RefundStore,
    choose_refund_action,
    find_order,
    parse_orders_payload,
)
from .gate import RateGate
from .errors import (
    BadInput,
    BrowserClosed,
    MtopError,
    NeedsDesktopClient,
    NeedsHumanVerification,
    NeedsLogin,
    NoMonitor,
    NotFound,
    TaobaoError,
)
from .mtop import MtopClient
from .parsers import (
    JS_CHAT_MESSAGES,
    JS_CLICK_DETAIL_TAB,
    JS_PRODUCT,
    JS_PRODUCT_HEADER,
    JS_PRODUCT_SKU_OPTIONS,
    JS_SEARCH_CARDS,
    JS_SHOP_CARDS,
    JS_SHOP_INFO,
    clean_image_url,
    dedupe,
    find_item_list,
    normalise_items,
    parse_dom_cards,
    parse_shop_cards,
    price_value,
)
from .browser_compat import BROWSER_COMPAT_JS

# The flat repo layout means image_utils lives one level up.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

try:  # pragma: no cover - exercised live, not in unit tests
    from image_utils import fetch_image_as_base64
except Exception:  # pragma: no cover
    fetch_image_as_base64 = None  # type: ignore


# ==========================================================================
# Constants
# ==========================================================================

SORT_TO_MTOP = {
    "default": "_coefp",
    "relevance": "_coefp",
    "综合": "_coefp",
    "sales": "_sale",
    "sale": "_sale",
    "销量": "_sale",
    "price_asc": "price-asc",
    "price-asc": "price-asc",
    "价格升序": "price-asc",
    "price_desc": "price-desc",
    "price-desc": "price-desc",
    "价格降序": "price-desc",
    "rating": "_ratesum-desc",
    "信用": "_ratesum-desc",
}

MTOP_TO_DOM_SORT = {
    "_coefp": "",
    "_sale": "sale-desc",
    "price-asc": "price-asc",
    "price-desc": "price-desc",
    "_ratesum-desc": "_ratesum-desc",
}

ITEM_ID_RE = re.compile(r"(?:[?&]id=|/item/|/i)(\d{6,20})")
BARE_ID_RE = re.compile(r"\b(\d{9,20})\b")
LOGIN_URL_RE = re.compile(r"login\.(?:taobao|tmall)\.com")
CAPTCHA_SELECTOR = "#nc_1_wrapper,.nc-container,#nocaptcha,.nc_scale"
DETAIL_SELECTOR = (
    "#description,.desc-root,[class*='desc-root'],[class*='detailContent'],"
    "[class*='itemDesc'],#J_DivItemDesc"
)
PAGE_SIZE = 24

JS_REFUND_PAGE = r"""
() => {
  const vis = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const body = document.body ? document.body.innerText : '';
  const imgs = [...document.querySelectorAll('img')].filter(vis);
  const scan = imgs.find((img) => (img.alt || '') === 'Scan me!');
  const dataQr = imgs.find((img) => (img.src || '').startsWith('data:image'));
  const qr = scan || dataQr || null;
  const inputs = [...document.querySelectorAll('input,textarea,select')]
    .filter(vis)
    .map((e) => ({
      tag: e.tagName,
      type: e.type || '',
      name: e.name || '',
      placeholder: e.placeholder || '',
      value: e.value || '',
    }));
  return {
    url: location.href,
    title: document.title,
    mobile_only: /只能在手机端|扫描二维码|手机淘宝/.test(body),
    qr_src: qr ? qr.src : null,
    qr_alt: qr ? (qr.alt || '') : null,
    body_head: body.slice(0, 2500),
    inputs,
  };
}
"""

JS_CART_DESELECT_ALL = r"""
() => {
  const boxes = [...document.querySelectorAll('input.ant-checkbox-input')];
  if (!boxes.length) return {ok: false, reason: 'no checkboxes'};
  let changed = 0;
  if (boxes[0].checked) { boxes[0].click(); changed++; }
  for (const box of boxes) {
    if (box.checked) { box.click(); changed++; }
  }
  return {ok: true, changed};
}
"""

JS_CART_SELECT_ITEM = r"""
({itemId, skuId}) => {
  const anchors = [...document.querySelectorAll('a[href*="item.htm"]')];
  const anchor =
    anchors.find((a) => a.href.includes('id=' + itemId) && (!skuId || a.href.includes('skuId=' + skuId))) ||
    anchors.find((a) => a.href.includes('id=' + itemId));
  if (!anchor) return {ok: false, reason: 'item link not found'};
  let row = anchor;
  for (let i = 0; i < 12 && row.parentElement; i++) {
    const box = row.querySelector('input.ant-checkbox-input');
    if (box) {
      if (!box.checked) box.click();
      return {ok: true, checked: box.checked};
    }
    row = row.parentElement;
  }
  return {ok: false, reason: 'checkbox not found'};
}
"""

JS_CART_CHECKED_COUNT = r"""
() => {
  const boxes = [...document.querySelectorAll('input.ant-checkbox-input')];
  // Taobao renders a shop-level checkbox (cartShopInfoCheckbox) plus an item
  // checkbox (trade-cart-item-status). Count only the item-level boxes.
  const itemBoxes = boxes.filter((box) => {
    let node = box;
    for (let i = 0; i < 6 && node; i++) {
      const cls = String(node.className || '');
      if (cls.includes('cartShopInfoCheckbox')) return false;
      if (cls.includes('trade-cart-item-status') || cls.includes('trade-cart-item-info')) return true;
      node = node.parentElement;
    }
    return false;
  });
  return {
    checked: itemBoxes.filter((box) => box.checked).length,
    total: itemBoxes.length,
  };
}
"""

JS_CART_CLICK_DELETE = r"""
() => {
  const vis = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const buttons = [...document.querySelectorAll('button,a,div,span')]
    .filter((e) => vis(e) && (e.innerText || '').trim() === '删除');
  if (!buttons.length) return {ok: false, reason: 'delete button not found'};
  buttons.sort((a, b) => a.getBoundingClientRect().y - b.getBoundingClientRect().y);
  buttons[0].click();
  return {ok: true, y: Math.round(buttons[0].getBoundingClientRect().y)};
}
"""

JS_CART_CONFIRM_DELETE = r"""
() => {
  const vis = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const dialogs = [...document.querySelectorAll(
    '[role="dialog"],[class*="dialog"],[class*="Dialog"],[class*="modal"],[class*="Modal"]'
  )].filter(vis);
  const roots = dialogs.length ? dialogs : [document];
  for (const root of roots) {
    const button = [...root.querySelectorAll('button')]
      .find((b) => /^(删除|确定|确认)$/.test((b.innerText || '').trim()));
    if (button) { button.click(); return {ok: true, label: (button.innerText || '').trim()}; }
  }
  return {ok: false, reason: 'confirm button not found'};
}
"""

CHAT_ENTRY_TEXTS = (
    "联系卖家",
    "联系客服",
    "咨询客服",
    "和我联系",
    "在线客服",
    "立即咨询",
    "旺旺",
    "客服",
)

CHAT_INPUT_SELECTORS = (
    "textarea",
    "[contenteditable='true']",
    "[role='textbox']",
    "input[placeholder*='输入']",
    "input[placeholder*='消息']",
    "input[placeholder*='说']",
    "input[placeholder*='回复']",
    "[class*='chat'] textarea",
    "[class*='Chat'] textarea",
    "[class*='message'] textarea",
    "[class*='Message'] textarea",
    "[class*='editor'] [contenteditable='true']",
)

CHAT_SEND_SELECTORS = (
    "button:has-text('发送')",
    "a:has-text('发送')",
    "div:has-text('发送')",
    "[class*='send']",
    "[class*='Send']",
    "[title='发送']",
)

_DESKTOP_CHAT_MARKERS = (
    "安装阿里旺旺",
    "安装千牛",
    "千牛客户端",
    "阿里旺旺或千牛",
    "无法打开聊天窗口",
)

CHAT_NOISE = {
    "发送",
    "发送消息",
    "表情",
    "图片",
    "文件",
    "历史消息",
    "查看更多",
    "在线",
    "离线",
    "客服",
    "联系客服",
    "换一批",
    "请输入",
}


def _js_click_chat_entry() -> str:
    texts = json.dumps(list(CHAT_ENTRY_TEXTS), ensure_ascii=False)
    return f"""
    () => {{
      const texts = {texts};
      const visible = (el) => {{
        try {{
          const r = el.getBoundingClientRect();
          const s = getComputedStyle(el);
          return r.width > 0 && r.height > 0 && s.display !== 'none'
                 && s.visibility !== 'hidden' && s.opacity !== '0';
        }} catch (e) {{ return false; }}
      }};
      const all = Array.from(document.querySelectorAll(
        'a,button,div,span,li,input[type="button"]'
      ));
      const scored = [];
      for (const el of all) {{
        const t = ((el.innerText || el.value || '') + '').trim();
        if (!t || t.length > 20 || !visible(el)) continue;
        if (el.closest('header,.site-nav,#J_SiteNav,[class*="siteNav"],[class*="SiteNav"]')) continue;
        let score = 0;
        for (const x of texts) {{
          if (t === x) {{ score = 3; break; }}
          if (t.includes(x)) {{ score = Math.max(score, 2); }}
        }}
        if (score) scored.push([score, el]);
      }}
      scored.sort((a, b) => b[0] - a[0]);
      if (scored.length) {{
        try {{ scored[0][1].click(); return scored[0][1].innerText.trim(); }}
        catch (e) {{ return null; }}
      }}
      const alt = document.querySelector(
        'a[href*="aliim"],a[href*="wangwang"],[class*="contact"] button,'
        + '[class*="Contact"] button,[class*="service"] button'
      );
      if (alt && visible(alt)) {{ try {{ alt.click(); return 'fallback'; }} catch (e) {{}} }}
      return null;
    }}
    """


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _order_summary(order: dict, selected_item: dict | None = None) -> dict:
    items = order.get("items") or []
    return {
        "order_id": order.get("order_id"),
        "status": order.get("status"),
        "shop": order.get("shop"),
        "create_time": order.get("create_time"),
        "order_url": order.get("order_url"),
        "refundable": order.get("refundable"),
        "refund_url": order.get("refund_url"),
        "items": items,
        "selected_item": selected_item or (items[0] if items else None),
    }


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def extract_item_id(value: str) -> str | None:
    """Pull an item id out of a URL, share text, or a bare id."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    match = ITEM_ID_RE.search(text)
    if match:
        return match.group(1)
    match = BARE_ID_RE.search(text)
    return match.group(1) if match else None


def _looks_like_shop_host(host: str) -> bool:
    host = host.lower()
    return bool(
        re.match(r"^shop\d+\.taobao\.com$", host)
        or re.match(r"^[a-z0-9][a-z0-9\-]*\.tmall\.com$", host)
        and not host.startswith(("detail.", "list.", "www.", "login.", "s."))
    )


# ==========================================================================
# Agent
# ==========================================================================


class TaobaoAgent:
    def __init__(
        self,
        profile_dir: str | os.PathLike | None = None,
        *,
        headless: bool | None = None,
        channel: str | None = None,
        min_interval: float | None = None,
        cache_ttl: int = 300,
    ):
        self.profile_dir = Path(
            profile_dir
            or os.getenv("TAOBAO_PROFILE_DIR")
            or (_ROOT / "user_data" / "chrome_profile")
        )
        self._default_headless = (
            _env_bool("TAOBAO_HEADLESS", True) if headless is None else bool(headless)
        )
        self.headless = self._default_headless
        self.channel = channel or os.getenv("TAOBAO_CHANNEL", "chrome")
        self.min_interval = (
            _env_float("TAOBAO_MIN_INTERVAL", 2.5) if min_interval is None else min_interval
        )
        self.cache_ttl = cache_ttl

        self._playwright = None
        self._context = None
        self._page = None
        self._mtop: MtopClient | None = None
        self._lock = asyncio.Lock()
        self.gate = RateGate(self.profile_dir.parent / "rate_gate.json")
        self.cart_store = CartStore(self.profile_dir.parent)
        self.refund_store = RefundStore(self.profile_dir.parent)
        self._last_call = 0.0
        self._cache: dict[str, tuple[float, Any]] = {}
        self._shop_cache: dict[str, tuple[float, dict]] = {}
        self._chat_monitor: ChatMonitor | None = None
        # Some auth cookies (unb, _tb_token_) are session cookies.  Chrome's
        # persistent profile drops them on close, so keep a Playwright storage
        # state next to the profile and re-inject it on every launch.
        self.state_path = self.profile_dir.parent / "session_state.json"

    # ------------------------------------------------------------------ infra
    async def start(self) -> None:
        """Launch (or revive) the persistent browser and return a live page."""
        if self._page is not None:
            try:
                await self._page.evaluate("1 + 1")
                return
            except Exception:
                await self._teardown()

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        if self._playwright is None:
            self._playwright = await async_playwright().start()

        args = [
            "--disable-blink-features=AutomationControlled",
            "--no-proxy-server",  # Taobao is domestic; an overseas exit raises risk
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-dev-shm-usage",
        ]
        launch_kwargs = dict(
            user_data_dir=str(self.profile_dir),
            headless=self.headless,
            viewport={"width": 1440, "height": 900},
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            args=args,
            ignore_default_args=["--enable-automation"],
        )

        context = None
        errors: list[str] = []
        # Playwright adds --no-sandbox unless chromium_sandbox=True, which shows
        # an "unsupported flag" infobar and is an automation tell.  Prefer the
        # sandbox; fall back only if the environment cannot support it.
        for sandbox in (True, False):
            launch_kwargs["chromium_sandbox"] = sandbox
            if self.channel and self.channel.lower() not in ("chromium", "bundled"):
                try:
                    context = await self._playwright.chromium.launch_persistent_context(
                        channel=self.channel, **launch_kwargs
                    )
                except Exception as exc:  # real Chrome missing / busy
                    errors.append(f"channel={self.channel} sandbox={sandbox}: {exc}")
            if context is None:
                try:
                    context = await self._playwright.chromium.launch_persistent_context(
                        **launch_kwargs
                    )
                except Exception as exc:
                    errors.append(f"bundled chromium sandbox={sandbox}: {exc}")
            if context is not None:
                break

        if context is None:
            detail = "; ".join(errors)
            message = (
                "Could not launch a browser. Is Playwright installed? "
                "Run: .venv/bin/playwright install chromium"
            )
            if "ProcessSingleton" in detail or "SingletonLock" in detail:
                message = (
                    "The Taobao Chrome profile is already in use by another "
                    "process (MCP server or CLI). Close the other process or "
                    "set TAOBAO_PROFILE_DIR to a separate directory."
                )
            raise BrowserClosed(message, detail=detail)

        self._context = context
        if context.pages:
            self._page = context.pages[0]
        else:
            self._page = await context.new_page()

        await self._context.add_init_script(BROWSER_COMPAT_JS)
        try:
            await self._page.add_init_script(BROWSER_COMPAT_JS)
        except Exception:
            pass
        self._page.set_default_timeout(45000)
        self._page.set_default_navigation_timeout(60000)
        await self._load_state()
        self._mtop = MtopClient(
            self._context,
            self._page,
            pace=self._pace,
            on_risk=self._on_risk,
        )

    async def _save_state(self) -> None:
        """Persist cookies (including session cookies) for the next launch."""
        if self._context is None:
            return
        try:
            state = await self._context.storage_state()
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(
                json.dumps(state, ensure_ascii=False), encoding="utf-8"
            )
            try:
                os.chmod(self.state_path, 0o600)
            except Exception:
                pass
        except Exception:
            pass

    async def _load_state(self) -> None:
        if self._context is None or not self.state_path.exists():
            return
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:
            return
        now = time.time()
        cookies = []
        for cookie in state.get("cookies") or []:
            if not isinstance(cookie, dict) or not cookie.get("name"):
                continue
            expires = cookie.get("expires", -1)
            if expires not in (-1, None) and float(expires) < now:
                continue
            cleaned = {
                key: cookie.get(key)
                for key in (
                    "name", "value", "domain", "path", "expires",
                    "httpOnly", "secure", "sameSite",
                )
                if cookie.get(key) is not None
            }
            if cleaned.get("domain"):
                cleaned.setdefault("path", "/")
                cookies.append(cleaned)
        if cookies:
            try:
                await self._context.add_cookies(cookies)
            except Exception:
                pass

    async def _relaunch(self, headless: bool) -> None:
        """Restart the browser with a different visibility mode."""
        if self._page is not None:
            await self._teardown()
        self.headless = headless
        await self.start()

    async def close(self) -> None:
        if self._chat_monitor is not None:
            try:
                await self._chat_monitor.stop()
            except Exception:
                pass
            self._chat_monitor = None
        try:
            if self._context is not None:
                status = await self.login_status()
                if status.get("logged_in"):
                    await self._save_state()
        except Exception:
            pass
        await self._teardown()

    async def _teardown(self) -> None:
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
        self._context = None
        self._page = None
        self._mtop = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
        self._playwright = None

    async def _pace(self, kind: str = "default", *, bypass_block: bool = False) -> None:
        await self.gate.wait(kind, bypass_block=bypass_block)
        self._last_call = time.monotonic()

    async def _body_text(self, limit: int = 4000) -> str:
        if self._page is None:
            return ""
        try:
            return await self._page.evaluate(
                f"document.body ? document.body.innerText.slice(0,{int(limit)}) : ''"
            )
        except Exception:
            return ""

    async def _check_block(self) -> None:
        if self._page is None:
            raise BrowserClosed("Browser is not running.")
        url = self._page.url or ""
        if LOGIN_URL_RE.search(url):
            raise NeedsLogin(
                "Taobao redirected to the login page. Run taobao_login and scan "
                "the QR code, then retry."
            )
        try:
            captcha = await self._page.query_selector(CAPTCHA_SELECTOR)
        except Exception:
            captcha = None
        if captcha:
            self.gate.block(
                self.gate.risk_block_seconds, f"captcha: {url[:120]}"
            )
            raise NeedsHumanVerification(
                "Taobao is showing a slider/captcha. Complete it in the browser "
                "window, then call taobao_resume, then retry."
            )

    def _on_risk(self, ret: str) -> None:
        try:
            self.gate.block(
                self.gate.risk_block_seconds,
                f"risk_control: {str(ret)[:120]}",
            )
        except Exception:
            pass

    def clear_rate_block(self) -> dict:
        """Clear the local circuit breaker after a human solves verification."""
        return self.gate.clear_block()

    async def resume(self) -> dict:
        """Clear the breaker and return to headless if a visible window was used."""
        async with self._lock:
            status = self.gate.clear_block()
            if self._default_headless and not self.headless:
                try:
                    await self._relaunch(True)
                except Exception:
                    pass
            return {"rate_limit": status, "headless": self.headless}

    async def verify(
        self, url: str | None = None, wait_seconds: int = 180
    ) -> dict:
        """Open a visible browser for a human to solve a slider/CAPTCHA."""
        async with self._lock:
            restore_headless = self.headless
            if self.headless:
                await self._relaunch(False)
            cleared = False
            try:
                await self.start()
                target = url or "https://www.taobao.com/"
                try:
                    await self._goto(target, bypass_block=True)
                except (NeedsHumanVerification, NeedsLogin):
                    pass
                try:
                    await self._page.bring_to_front()
                except Exception:
                    pass
                deadline = time.monotonic() + max(
                    15, min(int(wait_seconds or 180), 300)
                )
                while time.monotonic() < deadline:
                    captcha = None
                    for page in self._live_surfaces():
                        try:
                            captcha = await page.query_selector(CAPTCHA_SELECTOR)
                        except Exception:
                            captcha = None
                        if captcha:
                            break
                    if captcha is None:
                        cleared = True
                        break
                    await asyncio.sleep(2)
                if cleared:
                    self.gate.clear_block()
                return {
                    "cleared": cleared,
                    "url": self._page.url if self._page else None,
                    "headless": self.headless,
                    "rate_limit": self.gate.status(),
                    "message": (
                        "Verification cleared; call taobao_resume to return "
                        "to headless."
                        if cleared and restore_headless
                        else "Solve the visible slider, then call taobao_resume."
                    ),
                }
            finally:
                if restore_headless and cleared:
                    try:
                        await self._relaunch(True)
                    except Exception:
                        pass

    async def _goto(
        self, url: str, *, wait: float | None = None, bypass_block: bool = False
    ) -> None:
        await self._pace("navigate", bypass_block=bypass_block)
        try:
            await self._page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            # Timeouts on Taobao usually still leave a usable DOM.
            pass
        await asyncio.sleep(wait if wait is not None else random.uniform(1.2, 2.4))
        await self._check_block()

    # ------------------------------------------------------------------ auth
    async def login_status(self) -> dict:
        if self._context is None:
            return {"logged_in": False, "username": None, "cookies": {}}
        try:
            cookies = await self._context.cookies()
        except Exception:
            cookies = []
        jar = {c.get("name"): c.get("value") for c in cookies if c.get("name")}
        unb = jar.get("unb")
        dnk = jar.get("dnk")
        tb_token = jar.get("_tb_token_")
        logged_in = bool(unb and unb != "0") and bool(dnk or tb_token)
        username = unquote(dnk) if dnk else None
        return {
            "logged_in": logged_in,
            "username": username,
            "cookies": {
                "unb": bool(unb),
                "dnk": bool(dnk),
                "_tb_token_": bool(tb_token),
                "_m_h5_tk": bool(jar.get("_m_h5_tk")),
                "cookie2": bool(jar.get("cookie2")),
            },
        }

    async def _click_quick_entry(self) -> bool:
        selectors = [
            "button:has-text('快速进入')",
            "button.fm-submit",
            "button[type='submit'].fm-button",
            "#login button[type='submit']",
        ]
        for selector in selectors:
            try:
                element = await self._page.query_selector(selector)
                if element:
                    text = await element.text_content() or ""
                    if "快速进入" in text or selector != "button.fm-submit":
                        await element.click()
                        await asyncio.sleep(2.5)
                        return True
            except Exception:
                continue
        return False

    async def _show_qr_tab(self) -> bool:
        """Switch the login card to the QR tab when it opened on password login."""
        if self._page is None:
            return False
        try:
            clicked = await self._page.evaluate(
                """
                () => {
                  const candidates = Array.from(document.querySelectorAll('a,div,span,button'))
                    .filter((el) => {
                      const text = (el.innerText || '').trim();
                      return text.includes('扫码登录') && text.length <= 20;
                    });
                  if (candidates.length) { candidates[0].click(); return true; }
                  const qr = document.querySelector(
                    '[class*="qrcode"],[class*="qrCode"],#J_QRCode,.qrcode-img'
                  );
                  if (qr) { qr.click(); return true; }
                  return false;
                }
                """
            )
            if clicked:
                await asyncio.sleep(1.5)
            return bool(clicked)
        except Exception:
            return False

    async def login(self, *, wait_seconds: int = 120, force: bool = False) -> dict:
        """Ensure a logged-in session.

        Normal tool traffic is headless.  A QR scan needs a visible window, so
        this method temporarily relaunches headful, then returns to headless
        after success (or timeout), leaving no browser window behind.
        """
        async with self._lock:
            await self.start()
            status = await self.login_status()
            if status["logged_in"] and not force:
                await self._save_state()
                return {
                    "ok": True,
                    "status": "already_logged_in",
                    "username": status.get("username"),
                    "profile_dir": str(self.profile_dir),
                    "headless": self.headless,
                    "message": "Session is already logged in.",
                }

            restore_headless = self.headless
            if self.headless:
                await self._relaunch(False)
            try:
                try:
                    await self._goto(
                        "https://www.taobao.com/", wait=2.0, bypass_block=True
                    )
                except (NeedsLogin, NeedsHumanVerification):
                    pass
                if LOGIN_URL_RE.search(self._page.url or ""):
                    await self._click_quick_entry()

                status = await self.login_status()
                if status["logged_in"] and not force:
                    await self._save_state()
                    return {
                        "ok": True,
                        "status": "logged_in",
                        "username": status.get("username"),
                        "profile_dir": str(self.profile_dir),
                        "headless": self.headless,
                    }

                # Park on the QR page and poll.
                try:
                    await self._goto(
                        "https://login.taobao.com/member/login.jhtml",
                        wait=1.5,
                        bypass_block=True,
                    )
                except NeedsLogin:
                    pass
                try:
                    await self._page.bring_to_front()
                except Exception:
                    pass
                await self._show_qr_tab()

                deadline = time.monotonic() + max(15, min(int(wait_seconds), 600))
                while time.monotonic() < deadline:
                    await asyncio.sleep(2.0)
                    status = await self.login_status()
                    if status["logged_in"]:
                        try:
                            await self._page.goto(
                                "https://www.taobao.com/",
                                wait_until="domcontentloaded",
                                timeout=30000,
                            )
                        except Exception:
                            pass
                        await asyncio.sleep(1.5)
                        # Capture session cookies (unb/_tb_token_) before the
                        # headful browser is closed.
                        await self._save_state()
                        return {
                            "ok": True,
                            "status": "logged_in",
                            "username": status.get("username"),
                            "profile_dir": str(self.profile_dir),
                            "headless": self.headless,
                        }
                return {
                    "ok": False,
                    "status": "login_required",
                    "username": None,
                    "profile_dir": str(self.profile_dir),
                    "headless": self.headless,
                    "message": (
                        "Timed out waiting for login. The window is closing; "
                        "call taobao_login again to reopen the QR page."
                    ),
                }
            finally:
                if restore_headless and not self.headless:
                    try:
                        await self._relaunch(True)
                    except Exception:
                        pass

    async def status(self) -> dict:
        async with self._lock:
            running = False
            error: str | None = None
            # A fresh process has no page yet; opening the persistent profile
            # is the only reliable way to read whether cookies are still valid.
            try:
                await self.start()
                running = True
            except Exception as exc:
                error = str(exc)
            session = (
                await self.login_status()
                if running
                else {"logged_in": False, "cookies": {}}
            )
            result = {
                "browser_running": running,
                "logged_in": bool(session.get("logged_in")),
                "username": session.get("username"),
                "profile_dir": str(self.profile_dir),
                "headless": self.headless,
                "channel": self.channel,
                "cookies": session.get("cookies", {}),
                "page_url": self._page.url if running and self._page else None,
                "rate_limit": self.gate.status(),
            }
            if error:
                result["error"] = error
            return result

    async def _ensure_session(self, *, require_login: bool = True) -> None:
        await self.start()
        if require_login:
            status = await self.login_status()
            if not status["logged_in"]:
                raise NeedsLogin(
                    "No logged-in Taobao session. Call taobao_login, scan the QR "
                    "code in the browser window, then retry.",
                    detail="Required cookies: unb + (dnk or _tb_token_).",
                )

    async def _ensure_origin(self) -> None:
        """Make sure MTOP fetch/JSONP runs from a taobao.com document."""
        if self._page is None:
            await self.start()
        url = self._page.url or ""
        if not url.startswith("http") or not (
            "taobao.com" in url or "tmall.com" in url
        ):
            await self._goto("https://www.taobao.com/", wait=1.8)
            await self._check_block()

    # ----------------------------------------------------------------- cache
    def _cache_get(self, key: str):
        entry = self._cache.get(key)
        if not entry:
            return None
        expires, value = entry
        if time.monotonic() > expires:
            self._cache.pop(key, None)
            return None
        return copy.deepcopy(value)

    def _cache_set(self, key: str, value: Any, ttl: int | None = None) -> None:
        self._cache[key] = (time.monotonic() + (ttl or self.cache_ttl), copy.deepcopy(value))

    # ---------------------------------------------------------------- search
    async def search(
        self,
        query: str,
        *,
        sort: str = "default",
        price_min: float | None = None,
        price_max: float | None = None,
        tmall_only: bool = False,
        free_shipping: bool = False,
        location: str | None = None,
        page: int = 1,
        limit: int = 20,
    ) -> dict:
        query = (query or "").strip()
        if not query:
            raise BadInput("query must be a non-empty search keyword.")
        page = max(1, int(page or 1))
        limit = max(1, min(int(limit or 20), 60))
        sort_key = SORT_TO_MTOP.get(str(sort).strip().lower(), SORT_TO_MTOP["default"])

        cache_key = json.dumps(
            ["search", query, sort_key, price_min, price_max, tmall_only,
             free_shipping, location, page, limit],
            ensure_ascii=False,
        )

        async with self._lock:
            await self._ensure_session()
            cached = self._cache_get(cache_key)
            if cached is not None:
                cached["cached"] = True
                return cached
            await self._ensure_origin()

            items: list[dict] = []
            total: int | None = None
            source = "mtop"
            try:
                items, total = await self._mtop_search(
                    query,
                    sort_key=sort_key,
                    price_min=price_min,
                    price_max=price_max,
                    tmall_only=tmall_only,
                    free_shipping=free_shipping,
                    location=location,
                    page=page,
                    limit=limit,
                )
            except NeedsHumanVerification:
                raise
            except NeedsLogin:
                raise
            except MtopError:
                items = []

            if not items:
                source = "dom"
                items = await self._dom_search(
                    query,
                    sort_key=sort_key,
                    price_min=price_min,
                    price_max=price_max,
                    tmall_only=tmall_only,
                    location=location,
                    page=page,
                )

            items = self._apply_filters(
                items,
                price_min=price_min,
                price_max=price_max,
                tmall_only=tmall_only,
                free_shipping=free_shipping,
                location=location,
            )[:limit]

            for index, item in enumerate(items, 1):
                item["position"] = index

            has_more = bool(total and page * PAGE_SIZE < total) or (
                total is None and len(items) >= limit
            )
            result = {
                "query": query,
                "page": page,
                "limit": limit,
                "sort": sort,
                "filters": {
                    "price_min": price_min,
                    "price_max": price_max,
                    "tmall_only": tmall_only,
                    "free_shipping": free_shipping,
                    "location": location,
                },
                "total": total,
                "count": len(items),
                "has_more": has_more,
                "next_page": page + 1 if has_more else None,
                "source": source,
                "items": items,
                "scraped_at": _now(),
            }
            self._cache_set(cache_key, result, ttl=180)
            result["cached"] = False
            return result

    async def _mtop_search(
        self,
        query: str,
        *,
        sort_key: str,
        price_min: float | None,
        price_max: float | None,
        tmall_only: bool,
        free_shipping: bool,
        location: str | None,
        page: int,
        limit: int,
    ) -> tuple[list[dict], int | None]:
        assert self._mtop is not None

        base = {
            "q": query,
            "search_action": "initiative",
            "sversion": "9.9.9",
            "vm": "nw",
            "style": "list",
            "sort": sort_key,
            "searchFramework": "true",
            "needTabs": "true",
            "filterEmpty": "true",
            "filterUnused": "true",
            "itemfields": "commentCount,newDsr",
        }
        strict = dict(base)
        if price_min is not None:
            strict["start_price"] = str(int(price_min))
        if price_max is not None:
            strict["end_price"] = str(int(price_max))
        if tmall_only:
            strict["tab"] = "mall"
        if location:
            strict["loc"] = location
        if free_shipping:
            strict["filter"] = "service:freeshipping"

        async def fetch(payload: dict, start_page: int, want: int) -> tuple[list[dict], int | None]:
            collected: list[dict] = []
            total: int | None = None
            current = start_page
            pages = 0
            while len(collected) < want and pages < 4:
                body = dict(payload)
                body["page"] = str(current)
                body["n"] = str(PAGE_SIZE)
                await self._pace()
                data = await self._mtop.call(
                    "mtop.taobao.wsearch.appsearch", "1.0", body
                )
                raw = find_item_list(data)
                batch = normalise_items(raw, limit=want - len(collected))
                if total is None:
                    total = self._extract_total(data)
                if not batch:
                    break
                collected.extend(batch)
                current += 1
                pages += 1
                await asyncio.sleep(1.5 + random.random())
            return collected, total

        try:
            items, total = await fetch(strict, page, limit)
        except MtopError:
            items, total = [], None

        # If filters were too tight for the endpoint, relax once and post-filter.
        if not items and len(strict) > len(base):
            try:
                items, total = await fetch(base, page, limit)
            except MtopError:
                items, total = [], None

        # Second endpoint used by the PC frontend; only when the mobile one failed.
        if not items:
            try:
                body = dict(strict)
                body["page"] = str(page)
                body["n"] = str(PAGE_SIZE)
                await self._pace()
                data = await self._mtop.call(
                    "mtop.taobao.wsearch.h5search", "1.0", body
                )
                items = normalise_items(find_item_list(data), limit=limit)
                total = self._extract_total(data) or total
            except MtopError:
                pass

        return items, total

    @staticmethod
    def _extract_total(data: dict) -> int | None:
        for key in ("totalResults", "total", "totalCount", "count"):
            value = data.get(key)
            if value is None:
                continue
            try:
                return int(float(str(value)))
            except Exception:
                continue
        return None

    async def _dom_search(
        self,
        query: str,
        *,
        sort_key: str,
        price_min: float | None,
        price_max: float | None,
        tmall_only: bool,
        location: str | None,
        page: int,
    ) -> list[dict]:
        params: dict[str, str] = {"q": query}
        dom_sort = MTOP_TO_DOM_SORT.get(sort_key, "")
        if dom_sort:
            params["sort"] = dom_sort
        if price_min is not None or price_max is not None:
            low = "" if price_min is None else str(int(price_min))
            high = "" if price_max is None else str(int(price_max))
            params["filter"] = f"reserve_price[{low},{high}]"
        if tmall_only:
            params["tab"] = "mall"
        if location:
            params["loc"] = location
        if page > 1:
            params["s"] = str((page - 1) * 44)

        url = "https://s.taobao.com/search?" + urlencode(params, quote_via=quote)

        # Capture the page's own MTOP search responses.  This is the most
        # reliable fallback: legitimate signed calls, structured prices.
        captured: list[dict] = []
        tasks: list[asyncio.Task] = []

        def on_response(response):
            response_url = response.url or ""
            if "h5api.m.taobao.com" not in response_url:
                return
            if not any(k in response_url for k in ("search", "recommend", "wsearch")):
                return

            async def grab():
                try:
                    text = await asyncio.wait_for(response.text(), timeout=4.0)
                    stripped = text.strip()
                    if stripped.startswith("mtopjsonp"):
                        start, end = stripped.find("("), stripped.rfind(")")
                        if start != -1 and end > start:
                            stripped = stripped[start + 1:end]
                    body = json.loads(stripped)
                    if isinstance(body, dict):
                        captured.append(body)
                except Exception:
                    pass

            tasks.append(asyncio.create_task(grab()))

        self._page.on("response", on_response)
        try:
            await self._goto(url, wait=1.8)
            await self._wait_for_cards(timeout=15)
            await self._check_block()
            await asyncio.sleep(1.0)
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            try:
                self._page.remove_listener("response", on_response)
            except Exception:
                pass

        best: list[dict] = []
        for body in captured:
            payload = body.get("data", body)
            items = normalise_items(find_item_list(payload), limit=60)
            if len(items) > len(best):
                best = items
        if best:
            return best

        page_body = await self._body_text(1200)
        if "亲，请登录" in page_body or ("请登录" in page_body and "免费注册" in page_body):
            raise NeedsLogin("Taobao search requires login. Run taobao_login first.")

        cards = await self._page.evaluate(JS_SEARCH_CARDS)
        return parse_dom_cards(cards, limit=60)

    async def _wait_for_cards(self, timeout: float = 12.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                count = await self._page.evaluate(
                    "document.querySelectorAll('a[href*=\"item.htm\"]').length"
                )
            except Exception:
                count = 0
            if count:
                return
            body = await self._body_text(500)
            if "亲，请登录" in body:
                return
            if await self._page.query_selector(CAPTCHA_SELECTOR):
                return
            await asyncio.sleep(0.5)

    @staticmethod
    def _apply_filters(
        items: list[dict],
        *,
        price_min: float | None,
        price_max: float | None,
        tmall_only: bool,
        free_shipping: bool,
        location: str | None,
    ) -> list[dict]:
        out: list[dict] = []
        for item in items:
            value = item.get("price_value")
            if price_min is not None and (value is None or value < price_min):
                continue
            if price_max is not None and (value is None or value > price_max):
                continue
            if tmall_only and not item.get("is_tmall"):
                continue
            if location and (
                not item.get("location") or location[:2] not in str(item["location"])
            ):
                continue
            if free_shipping and item.get("free_shipping") is False:
                continue
            out.append(item)
        return dedupe(out, key="item_id")

    # ------------------------------------------------------------------ shop
    async def find_shop(self, keyword: str, *, limit: int = 10) -> list[dict]:
        keyword = (keyword or "").strip()
        if not keyword:
            raise BadInput("keyword must be a non-empty shop name.")
        async with self._lock:
            await self._ensure_session()
            await self._ensure_origin()
            return await self._find_shop_unlocked(keyword, limit=limit)

    async def _find_shop_unlocked(self, keyword: str, *, limit: int = 10) -> list[dict]:
        shops: list[dict] = []
        try:
            url = "https://s.taobao.com/search?" + urlencode(
                {"q": keyword, "tab": "shop"}, quote_via=quote
            )
            await self._goto(url, wait=1.6)
            await asyncio.sleep(1.5)
            cards = await self._page.evaluate(JS_SHOP_CARDS)
            shops = parse_shop_cards(cards, limit=limit)
        except (NeedsLogin, NeedsHumanVerification):
            raise
        except Exception:
            shops = []

        if not shops:
            try:
                url = "https://shopsearch.taobao.com/search?" + urlencode(
                    {"q": keyword, "app": "shopsearch"}, quote_via=quote
                )
                await self._goto(url, wait=1.6)
                cards = await self._page.evaluate(JS_SHOP_CARDS)
                shops = parse_shop_cards(cards, limit=limit)
            except (NeedsLogin, NeedsHumanVerification):
                raise
            except Exception:
                shops = []

        if not shops:
            # Last resort: search products by the shop name and collect the
            # distinct shop identities attached to the results.
            try:
                items, _ = await self._mtop_search(
                    keyword,
                    sort_key="_coefp",
                    price_min=None,
                    price_max=None,
                    tmall_only=False,
                    free_shipping=False,
                    location=None,
                    page=1,
                    limit=24,
                )
                seen: set[str] = set()
                for item in items:
                    key = item.get("shop_id") or item.get("seller_id") or item.get("shop")
                    if not key or key in seen or not item.get("shop"):
                        continue
                    seen.add(key)
                    shop_id = item.get("shop_id")
                    shops.append(
                        {
                            "name": item.get("shop"),
                            "url": (
                                f"https://shop{shop_id}.taobao.com/"
                                if shop_id
                                else None
                            ),
                            "domain": None,
                            "shop_id": shop_id,
                            "seller_id": item.get("seller_id"),
                            "is_tmall": item.get("is_tmall"),
                            "text": item.get("title", "")[:120],
                        }
                    )
                    if len(shops) >= limit:
                        break
            except (NeedsLogin, NeedsHumanVerification):
                raise
            except Exception:
                pass

        return shops[:limit]

    async def resolve_shop(self, shop: str) -> dict:
        shop = (shop or "").strip()
        if not shop:
            raise BadInput("shop must be a shop URL, shop id, or seller nick.")
        async with self._lock:
            return await self._resolve_shop_unlocked(shop)

    async def _resolve_shop_unlocked(self, shop: str) -> dict:
        cached = self._shop_cache.get(shop)
        if cached and time.monotonic() < cached[0]:
            return copy.deepcopy(cached[1])

        await self._ensure_session()
        await self._ensure_origin()

        url = await self._shop_url_for(shop)
        await self._goto(url, wait=2.0)
        info = await self._page.evaluate(JS_SHOP_INFO)
        info["input"] = shop

        # If we landed on a login/verification page, surface that.
        if info.get("has_login_wall"):
            raise NeedsLogin("Shop page requires login. Run taobao_login first.")

        if not info.get("name"):
            info["name"] = info.get("nick") or shop
        info["seller_nick"] = info.get("nick")
        if not info.get("shop_id") and not info.get("seller_id"):
            raise NotFound(
                f"Could not resolve shop '{shop}' to a shopId/sellerId. "
                "Pass a shop URL such as https://shop123.taobao.com or "
                "https://brand.tmall.com.",
                detail=json.dumps(info, ensure_ascii=False)[:500],
            )

        self._shop_cache[shop] = (
            time.monotonic() + 3600,
            copy.deepcopy(info),
        )
        return info

    async def _shop_url_for(self, shop: str) -> str:
        if shop.startswith("//"):
            shop = "https:" + shop
        if shop.startswith("http"):
            parsed = urlparse(shop)
            host = parsed.netloc.lower()
            if _looks_like_shop_host(host):
                return f"https://{host}/"
            # Tmall shop given as a bare brand domain without scheme.
            raise BadInput(
                f"'{shop}' is not a shop home page. Use the shop URL, e.g. "
                "https://shop123.taobao.com or https://brand.tmall.com."
            )
        if re.fullmatch(r"\d{5,}", shop):
            return f"https://shop{shop}.taobao.com/"
        # Try the two common nick-derived hosts before falling back to search.
        if re.fullmatch(r"[A-Za-z0-9_\-\.]+", shop):
            for candidate in (f"https://{shop}.tmall.com/", f"https://shop{shop}.taobao.com/"):
                try:
                    await self._goto(candidate, wait=1.5)
                    body = await self._body_text(300)
                    if "404" not in body and "页面不存在" not in body:
                        return candidate
                except (NeedsLogin, NeedsHumanVerification):
                    raise
                except Exception:
                    continue
        shops = await self._find_shop_unlocked(shop, limit=1)
        if not shops:
            raise NotFound(f"No shop found for '{shop}'.")
        if shops[0].get("url"):
            return shops[0]["url"]
        if shops[0].get("shop_id"):
            return f"https://shop{shops[0]['shop_id']}.taobao.com/"
        raise NotFound(f"Shop '{shop}' was found but has no navigable URL.")

    async def search_shop(
        self,
        shop: str,
        query: str = "",
        *,
        sort: str = "default",
        price_min: float | None = None,
        price_max: float | None = None,
        page: int = 1,
        limit: int = 20,
    ) -> dict:
        query = (query or "").strip()
        page = max(1, int(page or 1))
        limit = max(1, min(int(limit or 20), 60))
        sort_key = SORT_TO_MTOP.get(str(sort).strip().lower(), SORT_TO_MTOP["default"])

        async with self._lock:
            await self._ensure_session()
            info = await self._resolve_shop_unlocked(shop)
            cache_key = json.dumps(
                ["shop", info.get("shop_id"), info.get("seller_id"), query,
                 sort_key, price_min, price_max, page, limit],
                ensure_ascii=False,
            )
            cached = self._cache_get(cache_key)
            if cached is not None:
                cached["cached"] = True
                return cached

            items: list[dict] = []
            total: int | None = None
            source = "mtop"
            shop_id = info.get("shop_id")
            seller_id = info.get("seller_id")

            if shop_id or seller_id:
                payload: dict[str, Any] = {
                    "m": "shopitemsearch",
                    "vm": "nw",
                    "sversion": "9.9.9",
                    "style": "wf",
                    "page": str(page),
                    "n": str(PAGE_SIZE),
                    "sort": sort_key,
                }
                if shop_id:
                    payload["shopId"] = str(shop_id)
                if seller_id:
                    payload["sellerId"] = str(seller_id)
                if query:
                    payload["q"] = query
                if price_min is not None:
                    payload["start_price"] = str(int(price_min))
                if price_max is not None:
                    payload["end_price"] = str(int(price_max))
                try:
                    assert self._mtop is not None
                    current_page = page
                    pages_fetched = 0
                    while len(items) < limit and pages_fetched < 3:
                        body = dict(payload)
                        body["page"] = str(current_page)
                        await self._pace()
                        data = await self._mtop.call(
                            "mtop.taobao.wsearch.appsearch", "1.0", body
                        )
                        batch = normalise_items(
                            find_item_list(data), limit=limit - len(items)
                        )
                        if total is None:
                            total = self._extract_total(data)
                        if not batch:
                            break
                        items.extend(batch)
                        current_page += 1
                        pages_fetched += 1
                        await asyncio.sleep(1.4 + random.random())
                except (NeedsLogin, NeedsHumanVerification):
                    raise
                except MtopError:
                    items = []

            if not items:
                source = "dom"
                items = await self._shop_dom_search(
                    info, query, page=page, sort_key=sort_key
                )

            items = self._apply_filters(
                items,
                price_min=price_min,
                price_max=price_max,
                tmall_only=False,
                free_shipping=False,
                location=None,
            )[:limit]
            if sort_key == "price-asc":
                items.sort(key=lambda i: (i.get("price_value") is None, i.get("price_value") or 0))
            elif sort_key == "price-desc":
                items.sort(key=lambda i: (i.get("price_value") is None, -(i.get("price_value") or 0)))
            for index, item in enumerate(items, 1):
                item["position"] = index
                if not item.get("shop"):
                    item["shop"] = info.get("name")

            has_more = bool(total and page * PAGE_SIZE < total) or (
                total is None and len(items) >= limit
            )
            result = {
                "shop": info,
                "query": query,
                "page": page,
                "limit": limit,
                "sort": sort,
                "filters": {"price_min": price_min, "price_max": price_max},
                "total": total,
                "count": len(items),
                "has_more": has_more,
                "next_page": page + 1 if has_more else None,
                "source": source,
                "items": items,
                "scraped_at": _now(),
            }
            self._cache_set(cache_key, result, ttl=180)
            result["cached"] = False
            return result

    async def _shop_dom_search(
        self,
        info: dict,
        query: str,
        *,
        page: int,
        sort_key: str,
    ) -> list[dict]:
        host = urlparse(info.get("url") or "").netloc
        if not host:
            raise NotFound("Resolved shop has no usable URL.")

        candidates: list[str] = []
        if query:
            q_utf8 = quote(query, safe="")
            q_gb = quote(query.encode("gb2312", errors="ignore"), safe="")
            candidates.extend(
                [
                    f"https://{host}/search.htm?q={q_utf8}&search=y&pageNo={page}",
                    f"https://{host}/search.htm?q={q_gb}&search=y&pageNo={page}",
                    f"https://{host}/category.htm?q={q_utf8}&search=y&pageNo={page}",
                ]
            )
        else:
            candidates.append(f"https://{host}/category.htm?search=y&pageNo={page}")

        for url in candidates:
            try:
                await self._goto(url, wait=1.6)
            except (NeedsLogin, NeedsHumanVerification):
                raise
            except Exception:
                continue
            await asyncio.sleep(1.2)
            cards = await self._page.evaluate(JS_SEARCH_CARDS)
            items = parse_dom_cards(cards, limit=60)
            if items:
                return items

        # Fallback: use the shop's own search box.
        if query:
            selectors = [
                'input[name="keyword"]',
                'input[name="q"]',
                'input[placeholder*="搜索"]',
                '#J_SearchForm input[type="text"]',
                'input[type="search"]',
            ]
            for selector in selectors:
                try:
                    element = await self._page.query_selector(selector)
                    if not element:
                        continue
                    await element.click()
                    await element.fill(query)
                    await element.press("Enter")
                    await asyncio.sleep(2.5)
                    cards = await self._page.evaluate(JS_SEARCH_CARDS)
                    items = parse_dom_cards(cards, limit=60)
                    if items:
                        return items
                except (NeedsLogin, NeedsHumanVerification):
                    raise
                except Exception:
                    continue
        return []

    # --------------------------------------------------------------- product
    async def get_product(
        self,
        product: str,
        *,
        include_images: bool = True,
        image_types: list[str] | None = None,
        image_offset: int = 0,
        image_limit: int = 8,
        include_reviews: bool = True,
        include_screenshot: bool = False,
    ) -> dict:
        item_id = extract_item_id(product)
        if not item_id:
            raise BadInput(
                f"Could not extract a Taobao item id from: {product!r}. Pass an "
                "item URL or the numeric id."
            )
        if isinstance(image_types, str):
            image_types = [part.strip() for part in image_types.split(",")]
        image_types = [t for t in (image_types or ["gallery", "detail"]) if t]
        image_offset = max(0, int(image_offset or 0))
        image_limit = max(1, min(int(image_limit or 8), 20))

        async with self._lock:
            await self._ensure_session()
            await self._ensure_origin()

            cache_key = json.dumps(["product", item_id], ensure_ascii=False)
            base = self._cache_get(cache_key)
            if base is None:
                base = await self._scrape_product(item_id, product)
                self._cache_set(cache_key, base, ttl=900)

            result = copy.deepcopy(base)
            if not include_reviews:
                result["reviews"] = []

            images = self._select_images(result, image_types)
            page_images = images[image_offset:image_offset + image_limit]
            has_more = image_offset + image_limit < len(images)
            result["images"] = {
                "total": len(images),
                "by_type": {
                    t: sum(1 for i in images if i["type"] == t)
                    for t in sorted({i["type"] for i in images})
                },
                "returned": [
                    {"type": i["type"], "url": i["url"]} for i in page_images
                ],
                "offset": image_offset,
                "limit": image_limit,
                "has_more": has_more,
                "next_offset": image_offset + image_limit if has_more else None,
            }

            blobs: list[dict] = []
            if include_images and page_images and fetch_image_as_base64 is not None:
                semaphore = asyncio.Semaphore(8)

                async def fetch_one(img: dict):
                    async with semaphore:
                        try:
                            fetched = await fetch_image_as_base64(img["url"])
                        except Exception:
                            fetched = None
                    if not fetched:
                        return None
                    data, mime = fetched
                    return {"type": img["type"], "url": img["url"], "data": data, "mime": mime}

                fetched = await asyncio.gather(
                    *(fetch_one(img) for img in page_images), return_exceptions=True
                )
                blobs = [f for f in fetched if isinstance(f, dict)]

            if include_screenshot:
                shot = await self._description_screenshot()
                if shot:
                    blobs.append(shot)

            result["_image_blobs"] = blobs
            return result

    async def _scrape_product(self, item_id: str, original: str) -> dict:
        assert self._page is not None
        mtop_info: dict = {}
        if self._mtop is not None:
            try:
                await self._pace()
                data = await self._mtop.call(
                    "mtop.taobao.detail.getdetail",
                    "6.0",
                    {
                        "id": item_id,
                        "itemId": item_id,
                        "exParams": json.dumps({"id": item_id}, separators=(",", ":")),
                    },
                )
                mtop_info = self._parse_mtop_detail(data)
            except (NeedsLogin, NeedsHumanVerification):
                raise
            except MtopError:
                mtop_info = {}

        prefer_tmall = "tmall.com" in original.lower()
        urls = [
            f"https://detail.tmall.com/item.htm?id={item_id}",
            f"https://item.taobao.com/item.htm?id={item_id}",
        ]
        if not prefer_tmall:
            urls.reverse()

        dom: dict = {}
        last_error: Exception | None = None
        for url in urls:
            try:
                await self._goto(url, wait=2.0)
                body = await self._body_text(600)
                if "亲，请登录" in body:
                    raise NeedsLogin("Product page requires login. Run taobao_login.")
                dom = await self._extract_dom_product()
                if dom.get("title") or dom.get("title_attr"):
                    break
            except (NeedsLogin, NeedsHumanVerification):
                raise
            except Exception as exc:
                last_error = exc
                continue

        if not dom:
            if last_error:
                raise TaobaoError(f"Could not load product {item_id}: {last_error}")
            raise NotFound(f"Product {item_id} not found.")

        header = dom.get("header") or {}
        title = self._clean_product_title(
            mtop_info.get("title")
            or header.get("title")
            or dom.get("title_attr")
            or dom.get("title")
            or ""
        )
        if not title:
            raise NotFound(
                f"Product {item_id} has no title. It may be delisted or region-locked."
            )

        price = mtop_info.get("price") or self._first_price(dom.get("price_candidates") or [])
        original_price = mtop_info.get("original_price")

        images: dict[str, list[dict]] = {"gallery": [], "detail": [], "sku": [], "review": []}
        raw_images = dom.get("images") or {}
        for kind in images:
            for entry in raw_images.get(kind) or []:
                cleaned = clean_image_url(entry.get("url"))
                if cleaned:
                    images[kind].append({"url": cleaned, "type": kind})
        for kind in images:
            images[kind] = dedupe(images[kind], key="url")

        parameters = dom.get("parameters") or []
        if not parameters and mtop_info.get("parameters"):
            parameters = mtop_info["parameters"]
        parameters = self._normalise_parameters(parameters)

        specs = dom.get("specifications") or {}
        if not specs and mtop_info.get("specifications"):
            specs = mtop_info["specifications"]
        specs = self._normalise_specifications(specs)

        reviews = dom.get("reviews") or []

        return {
            "product_id": item_id,
            "url": dom.get("url") or f"https://item.taobao.com/item.htm?id={item_id}",
            "title": title,
            "price": price,
            "price_value": price_value(price),
            "original_price": original_price,
            "shop": (
                mtop_info.get("shop")
                or header.get("shop")
                or dom.get("shop")
                or None
            ),
            "shop_metrics": header.get("shop_metrics") or dom.get("shop_metrics"),
            "shop_id": mtop_info.get("shop_id") or dom.get("shop_id"),
            "seller_id": mtop_info.get("seller_id") or dom.get("seller_id"),
            "seller_nick": mtop_info.get("seller_nick") or dom.get("seller_nick"),
            "description_text": (dom.get("description_text") or "").strip()[:20000],
            "parameters": parameters[:60],
            "specifications": specs,
            "reviews": reviews[:10],
            "images_raw": images,
            "scraped_at": _now(),
        }

    async def _extract_dom_product(self) -> dict:
        assert self._page is not None
        # Capture the header before clicking tabs/scrolling: the SPA may
        # re-render the title area and leave a review heading first in DOM.
        header: dict = {}
        try:
            header = await self._page.evaluate(JS_PRODUCT_HEADER)
        except Exception:
            header = {}
        try:
            await self._pace("ui")
            await self._page.evaluate(JS_CLICK_DETAIL_TAB)
            await asyncio.sleep(1.2)
        except Exception:
            pass

        # Scroll to trigger lazy detail images without hammering the page.
        try:
            for _ in range(4):
                await self._page.mouse.wheel(0, 1100)
                await asyncio.sleep(0.45)
            await self._page.evaluate("window.scrollTo(0, 0)")
            await asyncio.sleep(0.4)
        except Exception:
            pass

        dom = await self._page.evaluate(JS_PRODUCT)
        dom["header"] = header
        if dom.get("has_captcha"):
            raise NeedsHumanVerification(
                "Taobao is showing a slider/captcha on the product page. "
                "Complete it in the browser, then retry."
            )
        if dom.get("has_login_wall"):
            raise NeedsLogin("Product page requires login. Run taobao_login.")
        return dom

    async def _description_screenshot(self) -> dict | None:
        assert self._page is not None
        try:
            element = await self._page.query_selector(DETAIL_SELECTOR)
            if not element:
                return None
            try:
                await element.scroll_into_view_if_needed(timeout=5000)
            except Exception:
                pass
            png = await element.screenshot(type="png")
            # Descriptions can be tens of thousands of pixels tall.  Crop to a
            # readable top slice so the MCP image stays a sane size.
            try:
                import base64
                from io import BytesIO

                from PIL import Image

                image = Image.open(BytesIO(png))
                width, height = image.size
                if height > 1800:
                    image = image.crop((0, 0, width, 1800))
                output = BytesIO()
                image.save(output, format="PNG")
                png = output.getvalue()
            except Exception:
                pass
            import base64

            return {
                "type": "screenshot",
                "url": "description screenshot (top 1800px)",
                "data": base64.b64encode(png).decode("ascii"),
                "mime": "image/png",
            }
        except Exception:
            return None

    @staticmethod
    def _select_images(product: dict, types: list[str]) -> list[dict]:
        raw = product.get("images_raw") or {}
        out: list[dict] = []
        order = [t for t in types if t in raw]
        for kind in order:
            out.extend(raw.get(kind) or [])
        return dedupe(out, key="url")

    @staticmethod
    def _clean_product_title(title: str) -> str:
        title = re.sub(
            r"[-_—|]\s*(tmall\.com|天猫|淘宝网|淘宝).*$", "", title or "", flags=re.I
        )
        return re.sub(r"\s+", " ", title).strip()

    @staticmethod
    def _normalise_parameters(parameters: list[dict]) -> list[dict]:
        labels = {
            "品牌", "型号", "键数", "颜色", "材质", "功能", "上市时间",
            "售后服务", "质保期限", "适用场景", "兼容平台", "轴体品牌型号",
            "灯光配置", "连接方式", "接口类型", "是否机械键盘",
            "是否支持人体工程学", "成色", "产地", "毛重", "包装体积",
        }
        out: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for entry in parameters or []:
            name = str(entry.get("name", "")).strip()
            value = str(entry.get("value", "")).strip()
            if not name or not value:
                continue
            if value in labels and name not in labels:
                name, value = value, name
            elif name in value and len(name) < len(value):
                for label in labels:
                    if label != value and value.endswith(label):
                        name, value = label, name
                        break
            key = (name, value)
            if key in seen:
                continue
            seen.add(key)
            out.append({"name": name, "value": value})
        return out

    @staticmethod
    def _normalise_specifications(specs: dict) -> dict:
        out: dict[str, list[str]] = {}
        for label, values in (specs or {}).items():
            if not isinstance(values, list):
                continue
            cleaned: list[str] = []
            for value in values:
                value = str(value).strip()
                if not value or value.startswith("----") or "以下为" in value:
                    continue
                if value not in cleaned:
                    cleaned.append(value)
            if cleaned:
                out[str(label).strip()] = cleaned
        return out

    @staticmethod
    def _first_price(candidates: list[str]) -> str | None:
        for candidate in candidates:
            match = re.search(r"[¥￥]\s*(\d{1,7}(?:,\d{3})*(?:\.\d{1,2})?)", candidate)
            if match:
                return match.group(1).replace(",", "")
            match = re.search(r"(\d{1,7}(?:,\d{3})*(?:\.\d{1,2})?)\s*元", candidate)
            if match:
                return match.group(1).replace(",", "")
        return None

    # ------------------------------------------------------------------ chat
    async def contact_service(
        self,
        target: str,
        *,
        message: str | None = None,
        wait_reply_seconds: int = 0,
        auto_send: bool = True,
        chat_mode: str = "auto",
        include_screenshot: bool = False,
        monitor: bool = False,
        monitor_interval: int = 8,
        callback_url: str | None = None,
        mcp_session=None,
    ) -> dict:
        """Open a shop's 客服 chat and optionally send one message.

        ``target`` may be a product URL/id, a shop URL/id/name, or a seller
        nick.  ``message=None`` only opens the chat.  Nothing is sent unless
        the caller supplies a message and ``auto_send`` is true.

        When ``monitor`` is true (or the legacy ``wait_reply_seconds`` is
        non-zero), a background monitor is started and this call returns
        immediately.  Poll ``chat_messages`` for seller replies; this call
        never sleeps waiting for one.
        """
        message = (message or "").strip() or None
        chat_mode = (chat_mode or "auto").strip().lower()
        if chat_mode not in ("auto", "web", "launcher", "desktop"):
            raise BadInput(
                "chat_mode must be one of: auto, web, launcher, desktop."
            )
        try:
            callback_url = validate_callback_url(callback_url)
        except ValueError as exc:
            raise BadInput(str(exc)) from exc
        start_monitor = bool(monitor) or int(wait_reply_seconds or 0) > 0
        monitor_interval = max(3, min(int(monitor_interval or 8), 60))

        async with self._lock:
            await self._ensure_session()
            await self._ensure_origin()
            context = await self._chat_context(target)

            desktop_result: dict | None = None
            if chat_mode in ("auto", "desktop"):
                bridge = DesktopChatBridge()
                if chat_mode == "desktop" or await bridge.available():
                    desktop_result = await bridge.open_chat(context, message)
                    if desktop_result.get("ok") and (
                        desktop_result.get("sent") or not message
                    ):
                        return {
                            "target": context,
                            "message": message,
                            "replies": [],
                            "monitor_id": None,
                            "monitor_available": False,
                            **desktop_result,
                        }
                    if chat_mode == "desktop":
                        raise NeedsDesktopClient(
                            "Taobao Desktop client MCP did not open the chat.",
                            detail=json.dumps(desktop_result, ensure_ascii=False)[:800],
                        )

            # A bare seller nick has no page with a "联系卖家" button; the
            # launcher URL is the only browser option.
            web_mode = (
                "launcher"
                if chat_mode == "auto" and context.get("kind") == "seller"
                else chat_mode
            )
            web_result = await self._web_chat(
                context,
                message,
                auto_send=auto_send,
                chat_mode=web_mode,
                include_screenshot=include_screenshot,
                start_monitor=start_monitor,
                monitor_interval=monitor_interval,
                monitor_callback_url=callback_url,
                mcp_session=mcp_session,
            )
            result = {
                "target": context,
                "message": message,
                "chat_mode": chat_mode,
                **web_result,
            }
            if desktop_result is not None:
                result["desktop_attempt"] = desktop_result
            return result

    async def _chat_context(self, target: str) -> dict:
        target = (target or "").strip()
        if not target:
            raise BadInput("target must be a product, shop, or seller nick.")

        item_id = extract_item_id(target)
        if item_id:
            product = await self._scrape_product(item_id, target)
            shop_id = product.get("shop_id")
            return {
                "kind": "product",
                "target": target,
                "product_id": item_id,
                "product_url": product.get("url")
                or f"https://item.taobao.com/item.htm?id={item_id}",
                "title": product.get("title"),
                "shop": product.get("shop"),
                "shop_id": shop_id,
                "seller_id": product.get("seller_id"),
                "seller_nick": product.get("seller_nick"),
                "shop_url": (
                    f"https://shop{shop_id}.taobao.com/" if shop_id else None
                ),
            }

        try:
            info = await self._resolve_shop_unlocked(target)
            return {
                "kind": "shop",
                "target": target,
                "product_id": None,
                "product_url": None,
                "title": info.get("name"),
                "shop": info.get("name"),
                "shop_id": info.get("shop_id"),
                "seller_id": info.get("seller_id"),
                "seller_nick": info.get("nick") or info.get("seller_nick"),
                "shop_url": info.get("url"),
            }
        except NotFound:
            if re.fullmatch(r"[A-Za-z0-9_\-\.]{2,}", target):
                return {
                    "kind": "seller",
                    "target": target,
                    "product_id": None,
                    "product_url": None,
                    "title": None,
                    "shop": target,
                    "shop_id": None,
                    "seller_id": None,
                    "seller_nick": target,
                    "shop_url": None,
                }
            raise

    def _launcher_url(self, context: dict) -> str | None:
        seller_id = context.get("seller_id")
        if seller_id:
            return (
                "https://www.taobao.com/go/market/webww/ww.php?"
                + urlencode(
                    {
                        "ver": "3",
                        "touid": seller_id,
                        "siteid": "cntaobao",
                        "status": "2",
                        "charset": "utf-8",
                    }
                )
            )
        nick = context.get("seller_nick")
        if nick:
            return (
                "https://amos.alicdn.com/getcid.aw?"
                + urlencode(
                    {
                        "v": "3",
                        "uid": nick,
                        "site": "cntaobao",
                        "s": "1",
                        "charset": "utf-8",
                    }
                )
            )
        return None

    def _live_surfaces(self) -> list:
        surfaces = []
        if self._context is not None:
            for page in self._context.pages:
                try:
                    if not page.is_closed():
                        surfaces.append(page)
                except Exception:
                    continue
        if self._page is not None and self._page not in surfaces:
            surfaces.insert(0, self._page)
        return surfaces

    @staticmethod
    async def _surface_text(pages: list) -> str:
        chunks: list[str] = []
        for page in pages:
            try:
                chunks.append(
                    await page.evaluate(
                        "document.body ? document.body.innerText : ''"
                    )
                )
            except Exception:
                pass
            try:
                frames = page.frames
            except Exception:
                frames = []
            for frame in frames:
                try:
                    chunks.append(
                        await frame.evaluate(
                            "document.body ? document.body.innerText : ''"
                        )
                    )
                except Exception:
                    continue
        return "\n".join(chunk for chunk in chunks if chunk)

    async def _find_chat_input(
        self, surfaces: list, prefer_url: str | None = None
    ) -> dict | None:
        best: dict | None = None
        best_score = -99
        candidates: list[tuple] = []
        if prefer_url:
            for page in surfaces:
                try:
                    frames = page.frames
                except Exception:
                    continue
                for frame in frames:
                    if prefer_url in (frame.url or "") or prefer_url in (page.url or ""):
                        candidates.append((page, frame))
        if not candidates:
            for page in surfaces:
                try:
                    frames = page.frames
                except Exception:
                    continue
                for frame in frames:
                    candidates.append((page, frame))
        for page, frame in candidates:
            for selector in CHAT_INPUT_SELECTORS:
                    try:
                        elements = await frame.query_selector_all(selector)
                    except Exception:
                        continue
                    for element in elements:
                        try:
                            if not await element.is_visible():
                                continue
                            if not await element.is_enabled():
                                continue
                            meta = await element.evaluate(
                                """
                                (el) => {
                                  const r = el.getBoundingClientRect();
                                  return {
                                    placeholder: el.getAttribute('placeholder') || '',
                                    aria: el.getAttribute('aria-label') || '',
                                    cls: String(el.className || ''),
                                    tag: el.tagName,
                                    y: r.y, h: r.height, w: r.width,
                                    ce: !!el.isContentEditable,
                                  };
                                }
                                """
                            )
                        except Exception:
                            continue

                        hint = (
                            str(meta.get("placeholder", ""))
                            + str(meta.get("aria", ""))
                            + str(meta.get("cls", ""))
                        ).lower()
                        score = 0
                        if any(
                            key in hint
                            for key in (
                                "输入", "消息", "说", "回复", "发送",
                                "chat", "message", "im", "ww", "editor",
                            )
                        ):
                            score += 5
                        if meta.get("ce"):
                            score += 2
                        if meta.get("h", 0) >= 20 and meta.get("w", 0) >= 120:
                            score += 1
                        if selector.startswith("input") and not any(
                            key in hint
                            for key in ("输入", "消息", "说", "回复", "chat", "message")
                        ):
                            score -= 3

                        if score > best_score:
                            best_score = score
                            best = {
                                "page": page,
                                "frame": frame,
                                "element": element,
                                "selector": selector,
                            }
        # Require at least a hint/size signal.  A bare textarea on a product
        # page is more likely a review/question box than the chat input.
        return best if best_score >= 2 else None

    async def _focus_and_fill(self, info: dict, message: str) -> None:
        element = info["element"]
        try:
            await element.click(timeout=3000)
        except Exception:
            pass
        try:
            await element.fill(message)
        except Exception:
            await element.evaluate(
                """
                (el, text) => {
                  if ('value' in el) {
                    el.value = text;
                  } else {
                    el.innerText = text;
                  }
                  el.dispatchEvent(new Event('input', {bubbles: true}));
                }
                """,
                message,
            )

    async def _input_value(self, info: dict) -> str:
        try:
            return await info["element"].evaluate(
                "el => ('value' in el ? el.value : el.innerText) || ''"
            )
        except Exception:
            return ""

    async def _click_send(self, info: dict) -> bool:
        for selector in CHAT_SEND_SELECTORS:
            try:
                button = await info["frame"].query_selector(selector)
            except Exception:
                button = None
            if not button:
                continue
            try:
                if await button.is_visible():
                    await button.click(timeout=3000)
                    return True
            except Exception:
                continue
        return False

    async def _send_chat_message(self, info: dict, message: str) -> bool:
        await self._pace("chat_send")
        await self._focus_and_fill(info, message)
        await asyncio.sleep(0.4)
        try:
            await info["element"].press("Enter")
        except Exception:
            try:
                await info["page"].keyboard.press("Enter")
            except Exception:
                pass
        await asyncio.sleep(1.0)

        if (await self._input_value(info)).strip():
            if await self._click_send(info):
                await asyncio.sleep(1.0)

        if (await self._input_value(info)).strip():
            return False

        try:
            body = await info["frame"].evaluate(
                "document.body ? document.body.innerText : ''"
            )
        except Exception:
            body = ""
        return message in body or not (await self._input_value(info)).strip()

    async def _prefill_chat_message(self, info: dict, message: str) -> bool:
        await self._focus_and_fill(info, message)
        return bool((await self._input_value(info)).strip())

    async def _read_chat_replies(
        self, info: dict, before: str, seconds: int, sent_message: str | None = None
    ) -> list[str]:
        frame = info["frame"]
        seen: set[str] = set()
        replies: list[str] = []
        deadline = time.monotonic() + max(1, seconds)
        while time.monotonic() < deadline:
            await asyncio.sleep(1.5)
            try:
                after = await frame.evaluate(
                    "document.body ? document.body.innerText : ''"
                )
            except Exception:
                break
            new_text = after[len(before):] if before and after.startswith(before) else after
            for line in new_text.split("\n"):
                line = re.sub(r"\s+", " ", line).strip()
                if not line or len(line) > 500:
                    continue
                if line in CHAT_NOISE or line in seen:
                    continue
                if sent_message and line == sent_message.strip():
                    continue
                seen.add(line)
                replies.append(line)
            if len(replies) >= 40:
                break
        return replies[-30:]

    async def _chat_screenshot(self, page) -> dict | None:
        try:
            png = await page.screenshot(type="png")
        except Exception:
            return None
        import base64

        return {
            "type": "screenshot",
            "url": page.url,
            "data": base64.b64encode(png).decode("ascii"),
            "mime": "image/png",
        }

    async def _web_chat(
        self,
        context: dict,
        message: str | None,
        *,
        auto_send: bool,
        chat_mode: str,
        include_screenshot: bool,
        start_monitor: bool = False,
        monitor_interval: int = 8,
        monitor_callback_url: str | None = None,
        mcp_session=None,
    ) -> dict:
        clicked = None
        if chat_mode != "launcher" and self._page is not None:
            await self._pace("chat_open")
            try:
                clicked = await self._page.evaluate(_js_click_chat_entry())
            except Exception:
                clicked = None
            if clicked:
                await asyncio.sleep(random.uniform(2.0, 4.0))

        surfaces = self._live_surfaces()
        body = await self._surface_text(surfaces)
        if any(marker in body for marker in _DESKTOP_CHAT_MARKERS):
            return {
                "source": "web",
                "chat_opened": False,
                "sent": False,
                "needs_human": True,
                "needs_desktop_client": True,
                "surface_url": self._page.url if self._page else None,
                "launcher_url": self._launcher_url(context),
                "monitor_id": None,
                "hint": (
                    "Taobao only exposes this shop chat through the Ali "
                    "Wangwang/Qianniu desktop client. Install the Taobao "
                    "Desktop client and enable its MCP service, or open the "
                    "launcher URL manually."
                ),
            }

        prefer_url = str(
            context.get("product_id") or context.get("shop_id") or ""
        ) or None
        input_info: dict | None = None
        for _ in range(10):
            surfaces = self._live_surfaces()
            input_info = await self._find_chat_input(surfaces, prefer_url=prefer_url)
            if input_info:
                break
            await asyncio.sleep(0.8)

        if input_info is None and chat_mode == "launcher":
            launcher = self._launcher_url(context)
            if launcher:
                try:
                    await self._goto(launcher, wait=2.0)
                except Exception:
                    pass
                await asyncio.sleep(2.0)
                surfaces = self._live_surfaces()
                body = await self._surface_text(surfaces)
                if any(marker in body for marker in _DESKTOP_CHAT_MARKERS):
                    return {
                        "source": "web",
                        "chat_opened": False,
                        "sent": False,
                        "needs_human": True,
                        "needs_desktop_client": True,
                        "surface_url": launcher,
                        "launcher_url": launcher,
                        "monitor_id": None,
                    }
                input_info = await self._find_chat_input(
                    surfaces, prefer_url=prefer_url
                )

        if input_info is None:
            return {
                "source": "web",
                "chat_opened": bool(clicked),
                "sent": False,
                "needs_human": True,
                "surface_url": self._page.url if self._page else None,
                "launcher_url": self._launcher_url(context),
                "monitor_id": None,
                "hint": (
                    "Chat entry was clicked but no message box was found. The "
                    "window is open; type the message manually."
                    if clicked
                    else "No chat entry/message box was found on this page."
                ),
            }

        sent = False
        prefilled = False
        if message:
            if auto_send:
                sent = await self._send_chat_message(input_info, message)
            else:
                prefilled = await self._prefill_chat_message(input_info, message)

        monitor_id = None
        monitor_error = None
        if start_monitor:
            try:
                monitor = await self._start_chat_monitor(
                    input_info,
                    context,
                    interval=monitor_interval,
                    callback_url=monitor_callback_url,
                    session=mcp_session,
                )
                monitor_id = monitor.id
            except Exception as exc:
                monitor_error = f"{type(exc).__name__}: {exc}"

        screenshot = (
            await self._chat_screenshot(input_info["page"])
            if include_screenshot
            else None
        )

        return {
            "source": "web",
            "chat_opened": True,
            "sent": sent,
            "prefilled": prefilled,
            "needs_human": bool(message) and not sent and not prefilled,
            "surface_url": input_info["page"].url,
            "surface_frame_url": input_info["frame"].url,
            "input_selector": input_info["selector"],
            "launcher_url": self._launcher_url(context),
            "monitor_id": monitor_id,
            "monitor_interval": monitor_interval if start_monitor else None,
            "monitor_error": monitor_error,
            "replies": [],
            "_screenshot": screenshot,
        }

    # --------------------------------------------------------------- chat files
    @staticmethod
    def _validate_chat_file(file_path) -> Path:
        path = Path(str(file_path)).expanduser()
        if not path.is_file():
            raise BadInput(f"File not found: {path}")
        size = path.stat().st_size
        if size <= 0:
            raise BadInput(f"File is empty: {path}")
        max_mb = _env_float("TAOBAO_CHAT_MAX_FILE_MB", 50.0)
        if size > max_mb * 1024 * 1024:
            raise BadInput(
                f"File is {size / 1024 / 1024:.1f} MB; limit is {max_mb:.0f} MB."
            )
        blocked = {
            ".exe", ".dll", ".dylib", ".so", ".app", ".command", ".sh",
            ".bat", ".cmd", ".ps1", ".scr", ".msi", ".pkg", ".dmg", ".jar",
        }
        if (
            path.suffix.lower() in blocked
            and not _env_bool("TAOBAO_CHAT_ALLOW_ANY_FILE", False)
        ):
            raise BadInput(
                f"Refusing to send executable/script file type {path.suffix}. "
                "Set TAOBAO_CHAT_ALLOW_ANY_FILE=1 to override."
            )
        return path

    @staticmethod
    async def _wait_file_sent(
        frame, file_name: str, baseline: dict | None = None, timeout: float = 45.0
    ) -> bool:
        baseline = baseline or {}
        base_name = int(baseline.get("name", 0))
        base_short = int(baseline.get("short", 0))
        base_downloads = int(baseline.get("downloads", 0))
        short = file_name[:12]
        tail = file_name[-8:]
        deadline = time.monotonic() + max(5.0, timeout)
        while time.monotonic() < deadline:
            try:
                body = await frame.evaluate(
                    "document.body ? document.body.innerText : ''"
                )
            except Exception:
                return False
            downloads = body.count("下载文件")
            name_count = body.count(file_name)
            short_count = body.count(short)
            new_item = name_count > base_name or short_count > base_short
            if "文件发送失败" in body and new_item:
                return False
            if downloads > base_downloads and (
                new_item or "文件发送成功" in body or tail in body
            ):
                return True
            if new_item and ("[文件]" in body or "下载文件" in body):
                return True
            await asyncio.sleep(0.6)
        return False

    async def send_chat_file(
        self,
        target: str,
        files,
        *,
        message: str | None = None,
        monitor: bool = False,
        monitor_interval: int = 8,
        callback_url: str | None = None,
        mcp_session=None,
        wait_reply_seconds: int = 0,
    ) -> dict:
        """Upload local files into a shop chat.

        Taobao's chat-core exposes a generic ``input[name=file]``; setting it
        uploads to ``wwimfile.oss-...`` and sends immediately (no 发送 click).
        This is outward-facing: the seller can download the file.
        """
        if isinstance(files, (str, Path)):
            files = [files]
        paths = [self._validate_chat_file(path) for path in (files or [])]
        if not paths:
            raise BadInput("files must contain at least one local path.")
        if len(paths) > 2:
            raise BadInput(
                "Hard limit: max 2 files per call. Send the rest in another "
                "call after the gate's inter-message delay."
            )
        message = (message or "").strip() or None
        try:
            callback_url = validate_callback_url(callback_url)
        except ValueError as exc:
            raise BadInput(str(exc)) from exc
        start_monitor = bool(monitor) or int(wait_reply_seconds or 0) > 0
        monitor_interval = max(3, min(int(monitor_interval or 8), 60))

        async with self._lock:
            await self._ensure_session()
            await self._ensure_origin()
            context = await self._chat_context(target)
            prefer_url = str(
                context.get("product_id") or context.get("shop_id") or ""
            ) or None

            web = await self._web_chat(
                context,
                None,
                auto_send=True,
                chat_mode="web",
                include_screenshot=False,
            )
            if web.get("needs_desktop_client"):
                raise NeedsDesktopClient(
                    "Taobao only exposes this chat through the desktop client."
                )
            if not web.get("chat_opened"):
                raise NotFound(web.get("hint") or "Could not open the chat.")

            info = await self._find_chat_input(
                self._live_surfaces(), prefer_url=prefer_url
            )
            if info is None:
                raise NeedsHumanVerification(
                    "Chat opened but no message box was found."
                )

            results = []
            for path in paths:
                frame = info["frame"]
                try:
                    body = await frame.evaluate(
                        "document.body ? document.body.innerText : ''"
                    )
                except Exception:
                    body = ""
                baseline = {
                    "name": body.count(path.name),
                    "short": body.count(path.name[:12]),
                    "downloads": body.count("下载文件"),
                }

                file_input = None
                inputs = await frame.query_selector_all('input[type="file"]')
                for candidate in inputs:
                    accept = await candidate.get_attribute("accept")
                    if accept is None or not accept.strip():
                        file_input = candidate
                        break
                if file_input is None and inputs:
                    file_input = inputs[0]
                if file_input is None:
                    results.append(
                        {
                            "name": path.name,
                            "path": str(path),
                            "sent": False,
                            "error": "no file input found in chat frame",
                        }
                    )
                    continue
                try:
                    await self._pace("chat_file")
                    await file_input.set_input_files(str(path))
                except Exception as exc:
                    results.append(
                        {
                            "name": path.name,
                            "path": str(path),
                            "sent": False,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                    continue

                sent = await self._wait_file_sent(
                    frame, path.name, baseline=baseline, timeout=60
                )
                results.append(
                    {
                        "name": path.name,
                        "path": str(path),
                        "size": path.stat().st_size,
                        "sent": sent,
                    }
                )
                await asyncio.sleep(1.0)

            text_sent = False
            if message:
                info2 = await self._find_chat_input(
                    self._live_surfaces(), prefer_url=prefer_url
                ) or info
                text_sent = await self._send_chat_message(info2, message)

            monitor_id = None
            if start_monitor:
                info3 = await self._find_chat_input(
                    self._live_surfaces(), prefer_url=prefer_url
                ) or info
                monitor_obj = await self._start_chat_monitor(
                    info3,
                    context,
                    interval=monitor_interval,
                    callback_url=callback_url,
                    session=mcp_session,
                )
                monitor_id = monitor_obj.id

            files_ok = all(entry.get("sent") for entry in results)
            return {
                "source": "web",
                "target": context,
                "chat_opened": True,
                "files": results,
                "files_sent": files_ok,
                "message": message,
                "message_sent": text_sent,
                "monitor_id": monitor_id,
                "surface_url": info["page"].url,
                "input_selector": info["selector"],
                "needs_human": not files_ok,
            }

    async def _start_chat_monitor(
        self,
        info: dict,
        context: dict,
        *,
        interval: int = 8,
        callback_url: str | None = None,
        session=None,
    ) -> ChatMonitor:
        # Chat history loads asynchronously.  Let it settle so existing
        # messages are baselined instead of replayed as new seller replies.
        await asyncio.sleep(2.0)
        baseline_data = await info["frame"].evaluate(JS_CHAT_MESSAGES)
        await asyncio.sleep(0.8)
        more = await info["frame"].evaluate(JS_CHAT_MESSAGES)
        if len(more or []) > len(baseline_data or []):
            baseline_data = more
        baseline = {
            item.get("key")
            for item in (baseline_data or [])
            if item.get("key")
        }
        if self._chat_monitor is not None:
            await self._chat_monitor.stop()
        monitor = ChatMonitor(
            self,
            info["page"],
            info["frame"],
            context,
            baseline=baseline,
            interval=interval,
            callback_url=callback_url,
            session=session,
        )
        self._chat_monitor = monitor
        await monitor.start()
        return monitor

    @staticmethod
    def _same_conversation(a: dict, b: dict) -> bool:
        if not a or not b:
            return False
        for key in ("product_id", "shop_id", "seller_id", "seller_nick", "target"):
            if a.get(key) and b.get(key) and str(a[key]) == str(b[key]):
                return True
        return False

    async def chat_monitor_start(
        self,
        target: str,
        *,
        interval_seconds: int = 8,
        callback_url: str | None = None,
        session=None,
    ) -> dict:
        """Open (if needed) a chat and start polling it in the background."""
        try:
            callback_url = validate_callback_url(callback_url)
        except ValueError as exc:
            raise BadInput(str(exc)) from exc
        interval_seconds = max(3, min(int(interval_seconds or 8), 60))

        async with self._lock:
            await self._ensure_session()
            await self._ensure_origin()
            context = await self._chat_context(target)
            prefer_url = str(
                context.get("product_id") or context.get("shop_id") or ""
            ) or None

            if (
                self._chat_monitor is not None
                and self._chat_monitor.running
                and self._same_conversation(self._chat_monitor.context, context)
            ):
                return {
                    "monitor": self._chat_monitor.status(),
                    "chat": {
                        "chat_opened": True,
                        "surface_url": self._chat_monitor.surface_url,
                    },
                    "reused": True,
                }

            if self._chat_monitor is not None:
                await self._chat_monitor.stop()
                self._chat_monitor = None

            web = await self._web_chat(
                context,
                None,
                auto_send=True,
                chat_mode="auto",
                include_screenshot=False,
            )
            if web.get("needs_desktop_client"):
                raise NeedsDesktopClient(
                    "Taobao only exposes this chat through the desktop client.",
                    detail=json.dumps(web, ensure_ascii=False)[:500],
                )
            if not web.get("chat_opened"):
                raise NotFound(web.get("hint") or "Could not open the chat.")

            info = await self._find_chat_input(
                self._live_surfaces(), prefer_url=prefer_url
            )
            if info is None:
                raise NeedsHumanVerification(
                    "Chat opened but no message box was found; leave it open "
                    "for a human."
                )
            monitor = await self._start_chat_monitor(
                info,
                context,
                interval=interval_seconds,
                callback_url=callback_url,
                session=session,
            )
            return {
                "monitor": monitor.status(),
                "chat": {
                    key: web.get(key)
                    for key in (
                        "chat_opened",
                        "surface_url",
                        "surface_frame_url",
                        "input_selector",
                        "launcher_url",
                    )
                },
                "reused": False,
            }

    def _get_chat_monitor(self, monitor_id: str | None = None) -> ChatMonitor:
        monitor = self._chat_monitor
        if monitor is None:
            raise NoMonitor(
                "No active chat monitor. Call taobao_chat_monitor_start first."
            )
        if monitor_id and monitor.id != monitor_id:
            raise NoMonitor(
                f"Monitor '{monitor_id}' not found; active monitor is '{monitor.id}'."
            )
        return monitor

    async def chat_messages(
        self,
        monitor_id: str | None = None,
        *,
        since_id: int = 0,
        wait_seconds: int = 0,
        include_self: bool = False,
    ) -> dict:
        """Return queued seller messages.

        ``wait_seconds > 0`` waits on the monitor's event, not a busy loop.
        """
        monitor = self._get_chat_monitor(monitor_id)
        since_id = max(0, int(since_id or 0))
        wait_seconds = max(0, min(int(wait_seconds or 0), 120))
        if wait_seconds > 0:
            messages = await monitor.wait_for_new(
                since_id, wait_seconds, include_self
            )
        else:
            messages = monitor.snapshot(since_id, include_self)
        status = monitor.status()
        return {
            "monitor_id": monitor.id,
            "seller": monitor.seller,
            "running": monitor.running,
            "latest_id": status["latest_id"],
            "count": len(messages),
            "messages": messages,
            "status": status,
        }

    async def chat_monitor_status(self, monitor_id: str | None = None) -> dict:
        if self._chat_monitor is None:
            return {"running": False, "monitor_id": None}
        return self._get_chat_monitor(monitor_id).status()

    async def chat_monitor_stop(self, monitor_id: str | None = None) -> dict:
        monitor = self._get_chat_monitor(monitor_id)
        status = await monitor.stop()
        messages = monitor.snapshot(0, include_self=True)
        self._chat_monitor = None
        return {"monitor": status, "messages": messages}

    # ----------------------------------------------------------------- orders
    async def _read_orders(self) -> dict:
        """Read bought orders and their refund/return entry URLs."""
        assert self._page is not None
        captured: list[dict] = []

        async def grab(response):
            if "queryboughtlistv2" not in response.url:
                return
            try:
                payload = await response.json()
            except Exception:
                try:
                    payload = json.loads(await response.text())
                except Exception:
                    return
            if isinstance(payload, dict) and payload.get("data"):
                captured.append(payload)

        def on_response(response):
            asyncio.create_task(grab(response))

        self._page.on("response", on_response)
        try:
            await self._goto(
                "https://buyertrade.taobao.com/trade/itemlist/"
                "list_bought_items.htm",
                wait=2.0,
            )
            for _ in range(20):
                if captured:
                    break
                await asyncio.sleep(0.5)
            await asyncio.sleep(0.5)
        finally:
            try:
                self._page.remove_listener("response", on_response)
            except Exception:
                pass

        if not captured:
            raise TaobaoError(
                "Could not read bought orders (no queryboughtlistv2 response)."
            )
        parsed = parse_orders_payload(captured[-1])
        parsed["url"] = self._page.url
        parsed["scraped_at"] = _now()
        return parsed

    async def orders(self) -> dict:
        async with self._lock:
            await self._ensure_session()
            return await self._read_orders()

    def refund_history(self, limit: int = 20) -> list[dict]:
        return self.refund_store.history(limit)

    async def refund_apply(
        self,
        order_id: str | None = None,
        item: str | None = None,
        service_type: str = "refund",
        reason: str | None = None,
        amount: float | None = None,
        description: str | None = None,
        *,
        include_qr: bool = True,
    ) -> dict:
        """Prepare a refund/return; never submit it.

        Taobao's PC and mobile-web router both require the Taobao mobile app.
        The tool resolves the order, opens the official refund URL, and returns
        the app QR code (plus its local path) for a human to scan.
        """
        service_type = (service_type or "refund").strip().lower()
        if service_type not in ("refund", "return_refund", "after_sale"):
            raise BadInput(
                "service_type must be refund, return_refund, or after_sale."
            )

        async with self._lock:
            await self._ensure_session()
            order_data = await self._read_orders()
            order, item_hit = find_order(
                order_data["orders"], order_id=order_id, item=item
            )
            if order is None:
                target = order_id or item or "most recent order"
                raise NotFound(f"No bought order found for {target}.")

            action = choose_refund_action(order, service_type)
            if action is None:
                result = {
                    "status": "NOT_REFUNDABLE",
                    "submitted": False,
                    "order": _order_summary(order, item_hit),
                    "service_type": service_type,
                    "message": (
                        "Taobao did not expose a 退款/退货/售后 action for this "
                        "order. It may be outside the after-sales window or "
                        "already have an active refund."
                    ),
                }
                entry = self.refund_store.log(
                    "refund_prepare",
                    order_id=order["order_id"],
                    item_id=(item_hit or {}).get("item_id"),
                    service_type=service_type,
                    status=result["status"],
                    submitted=False,
                )
                result["action_id"] = entry["id"]
                return result

            apply_url = action.get("url") or (
                "https://refund2.taobao.com/dispute/applyRouter.htm"
                f"?bizOrderId={order['order_id']}"
            )
            await self._goto(apply_url, wait=2.0)
            await asyncio.sleep(2.0)
            page = await self._page.evaluate(JS_REFUND_PAGE)
            mobile_only = bool(page.get("mobile_only") or page.get("qr_src"))

            qr_path = None
            qr_src = page.get("qr_src") or ""
            if include_qr and qr_src.startswith("data:image/"):
                try:
                    header, encoded = qr_src.split(",", 1)
                    ext = "jpg" if "jpeg" in header or "jpg" in header else "png"
                    path = (
                        self.profile_dir.parent
                        / f"refund_qr_{order['order_id']}.{ext}"
                    )
                    path.write_bytes(base64.b64decode(encoded))
                    try:
                        os.chmod(path, 0o600)
                    except Exception:
                        pass
                    qr_path = str(path)
                except Exception:
                    qr_path = None

            status = "NEEDS_MOBILE_APP" if mobile_only else "FORM_READY"
            result = {
                "status": status,
                "submitted": False,
                "order": _order_summary(order, item_hit),
                "service_type": service_type,
                "service_action": action,
                "apply_url": apply_url,
                "mobile_only": mobile_only,
                "qr_image_path": qr_path,
                "qr_alt": page.get("qr_alt"),
                "form_fields": page.get("inputs") or [],
                "requested": {
                    "reason": reason,
                    "amount": amount,
                    "description": description,
                },
                "message": (
                    "Taobao requires the Taobao mobile app to submit refund/"
                    "return requests. Scan the QR (or open apply_url on a phone) "
                    "to complete it. Nothing was submitted from this tool."
                    if mobile_only
                    else "The refund form is ready; Taobao still requires the "
                    "mobile app to submit it. Nothing was submitted."
                ),
                "page_head": (page.get("body_head") or "")[:800],
            }
            entry = self.refund_store.log(
                "refund_prepare",
                order_id=order["order_id"],
                item_id=(item_hit or {}).get("item_id"),
                service_type=service_type,
                status=status,
                submitted=False,
                apply_url=apply_url,
                qr_image_path=qr_path,
                reason=reason,
                amount=amount,
                description=description,
            )
            result["action_id"] = entry["id"]
            return result

    # -------------------------------------------------------------------- cart
    async def _read_cart(self) -> dict:
        """Navigate to the cart and parse the page's own query.bag response."""
        assert self._page is not None
        captured: list[dict] = []

        async def grab(response):
            if "mtop.trade.query.bag" not in response.url:
                return
            try:
                payload = await response.json()
            except Exception:
                try:
                    payload = json.loads(await response.text())
                except Exception:
                    return
            if isinstance(payload, dict) and payload.get("data"):
                captured.append(payload)

        def on_response(response):
            asyncio.create_task(grab(response))

        self._page.on("response", on_response)
        try:
            await self._goto("https://cart.taobao.com/cart.htm", wait=2.0)
            for _ in range(20):
                if captured:
                    break
                await asyncio.sleep(0.5)
            await asyncio.sleep(0.5)
        finally:
            try:
                self._page.remove_listener("response", on_response)
            except Exception:
                pass

        if not captured:
            raise TaobaoError(
                "Could not read cart data (no query.bag response)."
            )
        parsed = parse_cart_payload(captured[-1])
        parsed["url"] = self._page.url
        parsed["scraped_at"] = _now()
        return parsed

    async def cart_snapshot(self) -> dict:
        async with self._lock:
            await self._ensure_session()
            return await self._read_cart()

    async def cart_list(
        self, group_by: str = "shop", *, include_items: bool = True
    ) -> dict:
        group_by = (group_by or "shop").strip().lower()
        if group_by not in ("shop", "local_group", "native_group"):
            raise BadInput(
                "group_by must be shop, local_group, or native_group."
            )
        snapshot = await self.cart_snapshot()
        items = snapshot["items"]
        local_map = (
            self.cart_store.group_for_items(items)
            if group_by == "local_group"
            else {}
        )

        groups: dict[str, dict] = {}
        for item in items:
            if group_by == "local_group":
                name = local_map.get(item_key(item)) or "未分组"
            elif group_by == "native_group":
                name = item.get("native_group") or item.get("shop") or "未分组"
            else:
                name = item.get("shop") or "未知店铺"
            group = groups.setdefault(
                name,
                {
                    "name": name,
                    "item_count": 0,
                    "quantity": 0,
                    "subtotal": 0.0,
                    "items": [],
                },
            )
            group["item_count"] += 1
            group["quantity"] += int(item.get("quantity") or 1)
            group["subtotal"] += float(item.get("subtotal") or 0)
            if include_items:
                group["items"].append(
                    {
                        **item,
                        "local_group": local_map.get(item_key(item)),
                    }
                )

        group_list = sorted(
            groups.values(), key=lambda g: (-g["subtotal"], g["name"])
        )
        for group in group_list:
            group["subtotal"] = round(group["subtotal"], 2)

        return {
            "group_by": group_by,
            "count": snapshot["count"],
            "total_quantity": snapshot["total_quantity"],
            "subtotal": snapshot["subtotal"],
            "groups": group_list,
            "scraped_at": snapshot["scraped_at"],
            "url": snapshot["url"],
        }

    def cart_groups(self) -> list[dict]:
        return self.cart_store.groups()

    def cart_group_create(self, name: str) -> dict:
        try:
            result = self.cart_store.group_create(name)
        except ValueError as exc:
            raise BadInput(str(exc)) from exc
        self.cart_store.log_action(
            "group_create", [], group=result.get("name"), status="ok"
        )
        return result

    async def cart_group_assign(self, name: str, selectors) -> dict:
        snapshot = await self.cart_snapshot()
        matched = resolve_cart_items(snapshot["items"], selectors)
        if not matched:
            raise NotFound("No cart items matched the given selectors.")
        try:
            group = self.cart_store.group_assign(name, matched)
        except ValueError as exc:
            raise BadInput(str(exc)) from exc
        self.cart_store.log_action(
            "group_assign", matched, group=name, status="ok"
        )
        return {"group": group, "matched": matched}

    async def cart_group_remove(self, name: str, selectors=None) -> dict:
        snapshot = await self.cart_snapshot()
        matched = resolve_cart_items(snapshot["items"], selectors or [])
        if selectors and not matched:
            raise NotFound("No cart items matched the given selectors.")
        try:
            group = self.cart_store.group_remove(name, matched or None)
        except KeyError as exc:
            raise NotFound(str(exc)) from exc
        self.cart_store.log_action(
            "group_remove", matched, group=name, status="ok"
        )
        return {"group": group, "matched": matched}

    def cart_group_delete(self, name: str) -> dict:
        try:
            result = self.cart_store.group_delete(name)
        except KeyError as exc:
            raise NotFound(str(exc)) from exc
        self.cart_store.log_action("group_delete", [], group=name, status="ok")
        return result

    def cart_history(self, limit: int = 20) -> list[dict]:
        return self.cart_store.history(limit)

    def _log_cart_add(self, result: dict, action: str = "add", status=None) -> None:
        if not isinstance(result, dict):
            return
        quantity = result.get("quantity")
        if isinstance(quantity, dict):
            quantity = quantity.get("requested") or quantity.get("submitted")
        cart_id = result.get("cart_id") or result.get("cartId")
        item = {
            "cart_id": str(cart_id) if cart_id else None,
            "item_id": result.get("item_id"),
            "sku_id": result.get("sku_id"),
            "title": result.get("title"),
            "shop": result.get("shop"),
            "quantity": quantity,
            "price": result.get("price"),
            "cart_count": result.get("cart_count"),
        }
        self.cart_store.log_action(
            action,
            [item],
            status=status or ("added" if result.get("added") else "failed"),
            add_method=result.get("add_method"),
            message=result.get("message"),
            ret=result.get("ret"),
        )

    async def _re_add_item(self, item: dict) -> dict:
        """Re-add a removed cart line by its exact SKU id."""
        sku_id = item.get("sku_id")
        if not sku_id:
            raise BadInput(
                "The logged item has no sku_id; cannot re-add it reliably."
            )
        async with self._lock:
            await self._ensure_session()
            await self._ensure_origin()
            result = await self._direct_addbag(
                str(item["item_id"]),
                {"sku_id": str(sku_id)},
                {"shop": item.get("shop"), "title": item.get("title")},
                int(item.get("quantity") or 1),
            )
            if result is not None:
                self._log_cart_add(result, action="undo_add")
            return result or {
                "added": False,
                "message": "Direct addbag could not re-add the item.",
            }

    async def cart_undo(self, action_id: str, *, dry_run: bool = False) -> dict:
        entry = self.cart_store.get_action(action_id)
        if entry is None:
            raise NotFound(f"Cart action '{action_id}' not found.")
        if entry.get("action") not in ("remove", "remove_result"):
            raise BadInput("Only removal actions can be undone.")
        items = entry.get("items") or []
        if not items:
            raise NotFound("That removal has no item snapshot to restore.")

        snapshot = await self.cart_snapshot()
        existing = {
            (str(i.get("item_id")), i.get("sku_id")) for i in snapshot["items"]
        }
        results = []
        for item in items:
            key = (str(item.get("item_id")), item.get("sku_id"))
            if key in existing:
                results.append(
                    {
                        "item_id": item.get("item_id"),
                        "sku_id": item.get("sku_id"),
                        "title": item.get("title"),
                        "status": "already_in_cart",
                    }
                )
                continue
            if dry_run:
                results.append(
                    {
                        "item_id": item.get("item_id"),
                        "sku_id": item.get("sku_id"),
                        "title": item.get("title"),
                        "status": "would_add",
                    }
                )
                continue
            try:
                if item.get("sku_id"):
                    result = await self._re_add_item(item)
                    if not result.get("added") and item.get("sku_text"):
                        result = await self.add_to_cart(
                            str(item["item_id"]),
                            sku=item.get("sku_text"),
                            quantity=int(item.get("quantity") or 1),
                            verify=False,
                        )
                else:
                    result = await self.add_to_cart(
                        str(item["item_id"]),
                        sku=item.get("sku_text"),
                        quantity=int(item.get("quantity") or 1),
                        verify=False,
                    )
                results.append(
                    {
                        "item_id": item.get("item_id"),
                        "sku_id": item.get("sku_id"),
                        "title": item.get("title"),
                        "status": "added" if result.get("added") else "failed",
                        "message": result.get("message"),
                    }
                )
            except Exception as exc:
                results.append(
                    {
                        "item_id": item.get("item_id"),
                        "sku_id": item.get("sku_id"),
                        "title": item.get("title"),
                        "status": "error",
                        "message": f"{type(exc).__name__}: {exc}",
                    }
                )

        if not dry_run:
            self.cart_store.log_action(
                "undo", items, parent_id=action_id, results=results
            )
        ok_statuses = {"added", "already_in_cart"}
        if dry_run:
            ok_statuses.add("would_add")
        return {
            "action_id": action_id,
            "dry_run": dry_run,
            "results": results,
            "all_added": all(r["status"] in ok_statuses for r in results),
        }

    async def cart_remove(self, selectors, *, dry_run: bool = False) -> dict:
        if isinstance(selectors, (str, dict)):
            selectors = [selectors]
        async with self._lock:
            await self._ensure_session()
            snapshot = await self._read_cart()
            targets = resolve_cart_items(snapshot["items"], selectors)
            if not targets:
                raise NotFound("No cart items matched the given selectors.")
            if dry_run:
                return {
                    "dry_run": True,
                    "targets": targets,
                    "count": len(targets),
                    "note": "Nothing deleted.",
                }

            attempt = self.cart_store.log_action(
                "remove",
                targets,
                status="attempted",
                selectors=[str(s) for s in selectors],
                note="Taobao moves deleted cart items to 收藏.",
            )

            deselect = await self._page.evaluate(JS_CART_DESELECT_ALL)
            await asyncio.sleep(0.4)

            selected = []
            for item in targets:
                await self._pace("ui")
                selection = await self._page.evaluate(
                    JS_CART_SELECT_ITEM,
                    {
                        "itemId": item.get("item_id"),
                        "skuId": item.get("sku_id"),
                    },
                )
                selected.append(
                    {
                        "cart_id": item.get("cart_id"),
                        "item_id": item.get("item_id"),
                        "result": selection,
                    }
                )
                await asyncio.sleep(0.2)

            failed = [entry for entry in selected if not entry["result"].get("ok")]
            if failed:
                self.cart_store.log_action(
                    "remove_result",
                    [],
                    parent_id=attempt["id"],
                    status="not_deleted",
                    failed=failed,
                )
                raise TaobaoError(
                    "Could not select all requested cart items; nothing deleted.",
                    detail=json.dumps(failed, ensure_ascii=False)[:1200],
                )

            checked = await self._page.evaluate(JS_CART_CHECKED_COUNT)
            if checked.get("checked") != len(targets):
                self.cart_store.log_action(
                    "remove_result",
                    [],
                    parent_id=attempt["id"],
                    status="not_deleted",
                    selected_count=checked,
                    expected=len(targets),
                )
                raise TaobaoError(
                    "Selected-row count mismatch; nothing deleted.",
                    detail=(
                        f"expected {len(targets)} selected rows, saw "
                        f"{checked.get('checked')}: {json.dumps(checked)}"
                    ),
                )

            await self._pace("cart")
            clicked = await self._page.evaluate(JS_CART_CLICK_DELETE)
            await asyncio.sleep(1.0)
            confirmed = await self._page.evaluate(JS_CART_CONFIRM_DELETE)
            await asyncio.sleep(2.0)

            after = await self._read_cart()
            after_keys = {item_key(i) for i in after["items"]}
            removed = [i for i in targets if item_key(i) not in after_keys]
            still = [i for i in targets if item_key(i) in after_keys]

            result = {
                "attempt_id": attempt["id"],
                "clicked_delete": clicked,
                "confirmed": confirmed,
                "deselect": deselect,
                "removed": removed,
                "still_present": still,
                "removed_count": len(removed),
                "all_removed": not still,
                "note": "Taobao moves deleted cart items to 收藏.",
            }
            self.cart_store.log_action(
                "remove_result",
                removed,
                parent_id=attempt["id"],
                status="removed" if not still else "partial",
                still_present=still,
            )
            return result

    def _url_sku_id(self) -> str | None:
        match = re.search(r"[?&]skuId=(\d+)", self._page.url or "")
        return match.group(1) if match else None

    async def _sku_groups(self) -> list[dict]:
        data = await self._page.evaluate(JS_PRODUCT_SKU_OPTIONS)
        return (data or {}).get("groups") or []

    async def _select_sku(self, sku=None) -> dict:
        groups = await self._sku_groups()
        selected: list[dict] = []
        if not groups:
            return {"groups": [], "selected": [], "sku_id": self._url_sku_id()}

        if isinstance(sku, dict):
            targets = [(str(k), str(v)) for k, v in sku.items()]
        elif isinstance(sku, (list, tuple)):
            targets = [("", str(value)) for value in sku]
        elif sku:
            targets = [("", str(sku))]
        else:
            targets = []

        used: set[int] = set()
        for group in groups:
            chosen = None
            for index, (label, target) in enumerate(targets):
                if index in used:
                    continue
                if label and label not in str(group.get("label", "")):
                    continue
                for value in group.get("values") or []:
                    text = str(value.get("text", ""))
                    if (
                        value.get("vid") == target
                        or target.lower() in text.lower()
                        or text.lower() in target.lower()
                    ):
                        chosen = value
                        used.add(index)
                        break
                if chosen:
                    break
            if chosen is None:
                chosen = next(
                    (v for v in group.get("values") or [] if v.get("selected")),
                    None,
                )
            if chosen is None:
                chosen = next(
                    (v for v in group.get("values") or [] if not v.get("disabled")),
                    None,
                )
            if chosen is None:
                continue

            clicked = False
            if not chosen.get("selected"):
                try:
                    await self._pace("ui")
                    await self._page.locator(
                        f'[data-vid="{chosen["vid"]}"]'
                    ).first.click(timeout=5000)
                    await asyncio.sleep(0.7)
                    clicked = True
                except Exception:
                    pass
            selected.append(
                {
                    "group": group.get("label"),
                    "vid": chosen.get("vid"),
                    "text": chosen.get("text"),
                    "clicked": clicked,
                }
            )

        await asyncio.sleep(0.4)
        return {
            "groups": await self._sku_groups(),
            "selected": selected,
            "sku_id": self._url_sku_id(),
            "url": self._page.url,
        }

    async def _set_quantity(self, quantity: int) -> dict:
        if quantity <= 1:
            return {"requested": quantity, "applied": True, "value": 1}
        selectors = (
            "input[class*='quantity']",
            "input[class*='Quantity']",
            "input[aria-label*='数量']",
            "[class*='quantity'] input",
            "[class*='Quantity'] input",
        )
        for selector in selectors:
            try:
                element = await self._page.query_selector(selector)
                if not element or not await element.is_visible():
                    continue
                await element.click()
                await element.fill(str(quantity))
                await element.press("Enter")
                await asyncio.sleep(0.5)
                value = await element.evaluate("el => el.value")
                return {
                    "requested": quantity,
                    "applied": str(value).strip() == str(quantity),
                    "value": value,
                }
            except Exception:
                continue
        return {
            "requested": quantity,
            "applied": False,
            "value": None,
            "hint": "quantity input not found; Taobao will add 1",
        }

    @staticmethod
    def _extract_ret(body: str) -> str | None:
        if not body:
            return None
        text = body.strip()
        if text.startswith("mtopjsonp"):
            start, end = text.find("("), text.rfind(")")
            if start != -1 and end > start:
                text = text[start + 1:end]
        try:
            payload = json.loads(text)
            ret = payload.get("ret")
            if isinstance(ret, list):
                return str(ret[0]) if ret else None
            if isinstance(ret, str):
                return ret
        except Exception:
            pass
        match = re.search(r'"ret"\s*:\s*\[\s*"([^"]+)"', text)
        return match.group(1) if match else None

    async def _verify_cart(self, title: str | None, sku_info: dict) -> dict:
        try:
            await self._goto("https://cart.taobao.com/cart.htm", wait=2.0)
            await asyncio.sleep(2.0)
            body = await self._page.evaluate(
                "document.body ? document.body.innerText : ''"
            )
            key = (title or "")[:10]
            sku_texts = [
                str(entry.get("text", ""))
                for entry in sku_info.get("selected") or []
                if entry.get("text")
            ]
            found = bool(key and key in body) or any(
                text[:10] in body for text in sku_texts
            )
            match = re.search(r"全部商品\((\d+)\)", body)
            return {
                "found": found,
                "cart_count": int(match.group(1)) if match else None,
                "url": self._page.url,
            }
        except Exception as exc:
            return {"found": False, "error": str(exc)}

    async def _direct_addbag(
        self,
        item_id: str,
        sku_info: dict,
        header: dict,
        quantity: int,
    ) -> dict | None:
        """Cart-add for direct-buy listings that have no 加入购物车 button."""
        sku_id = sku_info.get("sku_id")
        if not sku_id or self._mtop is None:
            return None
        seller = header.get("shop") or ""
        ex_params = json.dumps(
            {
                "id": item_id,
                "areaId": "310112",
                "sellerNick": seller,
                "serviceId": "",
                "spiPage": "pcTao",
            },
            separators=(",", ":"),
            ensure_ascii=False,
        )
        data = {
            "itemId": item_id,
            "skuId": sku_id,
            "quantity": quantity,
            "exParams": ex_params,
            "serviceId": "",
        }
        result = await self._mtop.call("mtop.trade.addbag", "3.1", data)
        success = result.get("msg") == "加购成功" or bool(result.get("cartId"))
        return {
            "item_id": item_id,
            "product_url": self._page.url,
            "title": header.get("title"),
            "shop": header.get("shop"),
            "sku": sku_info,
            "quantity": {
                "requested": quantity,
                "applied": True,
                "value": quantity,
                "submitted": quantity,
            },
            "sku_id": sku_id,
            "added": success,
            "ret": result.get("msg") or ("SUCCESS" if success else None),
            "message": result.get("msg"),
            "cart_id": result.get("cartId"),
            "cart_count": result.get("cartQuantity"),
            "cart_url": "https://cart.taobao.com/cart.htm",
            "add_method": "mtop.trade.addbag",
        }

    async def add_to_cart(
        self,
        product: str,
        *,
        sku=None,
        quantity: int = 1,
        verify: bool = False,
        dry_run: bool = False,
    ) -> dict:
        """Add a product/SKU to the logged-in user's Taobao cart.

        This is a write action.  It does not check out.  ``dry_run`` selects
        the SKU and reports the button state without clicking it.
        """
        item_id = extract_item_id(product)
        if not item_id:
            raise BadInput(f"Could not extract an item id from {product!r}.")
        quantity = max(1, min(int(quantity or 1), 10))

        async with self._lock:
            await self._ensure_session()
            await self._ensure_origin()

            prefer_tmall = "tmall.com" in (product or "").lower()
            urls = [
                f"https://detail.tmall.com/item.htm?id={item_id}",
                f"https://item.taobao.com/item.htm?id={item_id}",
            ]
            if not prefer_tmall:
                urls.reverse()

            opened = None
            for url in urls:
                try:
                    await self._goto(url, wait=2.0)
                    # Do NOT wait for the cart button here: direct-buy
                    # listings show "领券购买" and only reveal the SKU panel.
                    await self._page.wait_for_selector(
                        "[class*='mainTitle'],[class*='MainTitle'],"
                        "[class*='skuItem--'],[class*='SkuItem--']",
                        state="attached",
                        timeout=20000,
                    )
                    opened = url
                    break
                except (NeedsLogin, NeedsHumanVerification):
                    raise
                except Exception:
                    continue
            if opened is None:
                raise NotFound(f"Could not open a product page for {item_id}.")

            header = await self._page.evaluate(JS_PRODUCT_HEADER)
            sku_info = await self._select_sku(sku)
            qty_info = await self._set_quantity(quantity)

            button = None
            button_selector = None
            for selector in (
                "button:has-text('加入购物车')",
                "a:has-text('加入购物车')",
                "[class*='addCart']",
                "[class*='AddCart']",
            ):
                locator = self._page.locator(selector).first
                try:
                    if await locator.count() and await locator.is_visible():
                        button = locator
                        button_selector = selector
                        break
                except Exception:
                    continue
            button_found = button is not None

            if dry_run:
                return {
                    "item_id": item_id,
                    "product_url": self._page.url,
                    "title": header.get("title"),
                    "shop": header.get("shop"),
                    "sku": sku_info,
                    "quantity": qty_info,
                    "button_found": button_found,
                    "button_selector": button_selector,
                    "added": False,
                    "dry_run": True,
                }

            if not button_found:
                # Direct-buy listing: call the same MTOP addbag the page uses.
                fallback = await self._direct_addbag(
                    item_id, sku_info, header, quantity
                )
                if fallback is not None:
                    self._log_cart_add(fallback)
                    return fallback
                failed = {
                    "item_id": item_id,
                    "product_url": self._page.url,
                    "title": header.get("title"),
                    "shop": header.get("shop"),
                    "sku": sku_info,
                    "added": False,
                    "message": (
                        "No 加入购物车 button and no SKU id for the direct "
                        "addbag fallback."
                    ),
                }
                self._log_cart_add(failed, status="failed")
                return failed

            captured: list[dict] = []
            response_tasks: list[asyncio.Task] = []

            def on_request(request):
                if "mtop.trade.addbag" not in request.url:
                    return
                data = {}
                post = request.post_data or ""
                if post.startswith("data="):
                    raw = post[5:]
                    try:
                        data = json.loads(unquote(raw))
                    except Exception:
                        try:
                            data = json.loads(raw)
                        except Exception:
                            data = {}
                captured.append({"kind": "request", "data": data})

            async def read_response(response):
                if "mtop.trade.addbag" not in response.url:
                    return
                try:
                    body = await response.text()
                except Exception:
                    body = ""
                captured.append(
                    {"kind": "response", "status": response.status, "body": body[:2500]}
                )

            def on_response(response):
                response_tasks.append(asyncio.create_task(read_response(response)))

            self._page.on("request", on_request)
            self._page.on("response", on_response)
            try:
                await self._pace("cart")
                await button.click(timeout=8000)
                await asyncio.sleep(3.5)
            finally:
                try:
                    self._page.remove_listener("request", on_request)
                except Exception:
                    pass
                try:
                    self._page.remove_listener("response", on_response)
                except Exception:
                    pass
            if response_tasks:
                await asyncio.gather(*response_tasks, return_exceptions=True)

            body = await self._page.evaluate(
                "document.body ? document.body.innerText : ''"
            )
            request_data = next(
                (
                    entry.get("data", {})
                    for entry in captured
                    if entry.get("kind") == "request" and entry.get("data")
                ),
                {},
            )
            response_entry = next(
                (entry for entry in captured if entry.get("kind") == "response"),
                {},
            )
            ret = self._extract_ret(response_entry.get("body", ""))
            success = "成功加入购物车" in body or bool(
                ret and "SUCCESS" in ret.upper()
            )
            failure_message = None
            if "加购 sku 校验失败" in body:
                failure_message = "加购 sku 校验失败"
            elif "请选择" in body:
                failure_message = "请选择完整的商品规格"

            result = {
                "item_id": item_id,
                "product_url": self._page.url,
                "title": header.get("title"),
                "shop": header.get("shop"),
                "sku": sku_info,
                "quantity": {
                    **qty_info,
                    "submitted": request_data.get("quantity"),
                },
                "sku_id": request_data.get("skuId") or sku_info.get("sku_id"),
                "added": success,
                "ret": ret,
                "message": "成功加入购物车" if success else failure_message,
                "cart_url": "https://cart.taobao.com/cart.htm",
                "add_method": "ui_button",
            }
            self._log_cart_add(result)
            if verify:
                result["cart_verification"] = await self._verify_cart(
                    header.get("title"), sku_info
                )
            return result

    @staticmethod
    def _parse_mtop_detail(data: dict) -> dict:
        item = data.get("item") if isinstance(data, dict) else None
        if not isinstance(item, dict):
            item = data if isinstance(data, dict) else {}

        title = item.get("title") or item.get("itemTitle") or item.get("name")
        price = None
        price_block = item.get("price")
        if isinstance(price_block, dict):
            price = price_block.get("priceMoney") or price_block.get("price") or price_block.get("priceText")
        elif price_block is not None:
            price = price_block
        if isinstance(price, dict):
            price = price.get("price") or price.get("value")
        if price is None:
            price = item.get("priceMoney")

        seller = item.get("seller") if isinstance(item.get("seller"), dict) else {}
        shop = seller.get("shopName") or seller.get("nick") or item.get("shopName")
        shop_id = seller.get("shopId") or item.get("shopId")
        seller_id = seller.get("sellerId") or seller.get("userId") or item.get("sellerId")

        parameters = []
        for prop in item.get("props") or []:
            if isinstance(prop, dict) and prop.get("name") and prop.get("value"):
                parameters.append({"name": prop["name"], "value": prop["value"]})

        specifications: dict[str, list[str]] = {}
        sku_base = item.get("skuBase") or {}
        if isinstance(sku_base, dict):
            for prop in sku_base.get("props") or []:
                name = prop.get("name")
                values = [
                    v.get("name")
                    for v in prop.get("values") or []
                    if isinstance(v, dict) and v.get("name")
                ]
                if name and values:
                    specifications[name] = values

        return {
            "title": title,
            "price": str(price) if price is not None else None,
            "original_price": None,
            "shop": shop,
            "shop_id": str(shop_id) if shop_id else None,
            "seller_id": str(seller_id) if seller_id else None,
            "seller_nick": seller.get("nick") or seller.get("sellerNick") or item.get("sellerNick"),
            "parameters": parameters,
            "specifications": specifications,
        }
