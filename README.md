# Taobao Agent (MCP + CLI)

A callable Taobao/Tmall agent for other agents: **keyword search**, **filters**,
**search inside one shop**, and **full product descriptions with images**.

> Not affiliated with Alibaba Group. Automated access may violate Taobao's
> terms of service; use at your own risk. No warranty.

It is exposed two ways:

| Interface | Use it for |
|-----------|------------|
| **MCP server** (`server.py`) | Claude Code, Claude Desktop, or any MCP client. Fifteen tools + two aliases, JSON envelopes, images as MCP `ImageContent`. |
| **CLI** (`python -m taobao_agent`) | Shell-callable agents and scripts; `--json` output, optional image download. |

---

## Origin, credits, and scope

This repository began as **[JeremyDong22/taobao_mcp](https://github.com/JeremyDong22/taobao_mcp)
by Jeremy Dong** — an MCP server that fetched a single Taobao/Tmall product by
URL/id and returned DOM-scraped title, price, images, parameters, reviews and
Q&A. That original work is preserved here:

| Original file | Lines | Role |
|---|---:|---|
| `taobao_scraper.py` | 1,380 | Playwright DOM product scraper |
| `unified_fetcher.py` | 326 | Combined product + image fetcher |
| `image_utils.py` | 279 | CDN image fetch and AVIF→WebP (still used) |
| `server.py` (original two-tool version) | 389 | MCP wrapper |
| `USAGE.txt` | 128 | Original usage notes |

The current agent is a substantial rewrite and extension added here:

| Added | Lines | Scope |
|---|---:|---|
| `taobao_agent/` | ~6,150 | Signed in-page MTOP client, search/shop/product parsers, agent session, chat monitor, cart, rate gate, CLI |
| `server.py` | 1,008 | Rewritten 17-tool MCP server |
| `tests/` | 741 | 55 offline tests |
| `integrations/pi/` | 325 | Native pi extension |
| `scripts/` | 230 | Chat-driver fixture/smoke test and live calibration probe |

Added capabilities: keyword search with filters, shop-scoped search, product
description images, cart add (including direct-buy `mtop.trade.addbag`),
customer-service chat, DXF/PDF/ZIP file uploads, background chat monitoring,
headless-by-default operation with a QR-only visible login, storage-state
session persistence, cross-process request pacing and a CAPTCHA/RGV587 circuit
breaker, a CLI, and pi integration.

`taobao_scraper.py` and `unified_fetcher.py` are kept for reference and are
not imported by `taobao_agent`. `image_utils.py` is the one shared utility
(with logging changes). The git history is preserved, so Jeremy Dong remains
credited as a contributor for the original work.

---

## Why login is required

Taobao gates search and item pages behind an authenticated session. Anonymous
requests get a login modal and every MTOP API returns:

```
RGV587_ERROR::SM::哎哟喂,被挤爆啦,请稍后重试!
```

This agent therefore runs a **persistent real-Chrome profile**, exactly like
being logged into a normal browser. You scan a QR code occasionally (days to
weeks, like GitHub auth); the profile keeps the session for every later call.

The agent never tries to defeat a slider/CAPTCHA. If Taobao shows one it returns
`NEEDS_HUMAN_VERIFICATION` and asks a human to finish it in the visible browser.
Login and slider handling are the only human steps.

---

## Architecture

```
caller (MCP client / shell)
        │
        ▼
server.py ──► taobao_agent.TaobaoAgent (single asyncio lock, paced)
                    │
                    ├─ persistent real Chrome profile  (user_data/chrome_profile)
                    │     compatibility shims, zh-CN, direct route (no proxy)
                    │
                    ├─ in-page signed MTOP calls  ◄── primary, structured
                    │     mtop.taobao.wsearch.appsearch   (keyword + shop scoped)
                    │     mtop.taobao.wsearch.h5search    (PC fallback)
                    │     mtop.taobao.detail.getdetail    (product basics)
                    │
                    ├─ rendered-DOM extraction    ◄── fallback when APIs drift
                    │     search cards / shop cards / product page
                    │
                    └─ image_utils                 ◄── CDN fetch + AVIF→WebP
```

### Browser compatibility and pacing

1. **Authenticated persistent profile.** This is the single biggest factor.
2. **Real Chrome channel**, headless by default, zh-CN locale, Asia/Shanghai timezone.
3. **`--no-proxy-server`.** An overseas proxy exit is a risk-control trigger.
4. **Browser compatibility shims** (`taobao_agent/browser_compat.py`):
   standard values for `navigator.webdriver`, `window.chrome`, plugins,
   languages, WebGL strings and permissions.
5. **In-page transport.** Signed requests are issued with `fetch`/JSONP from a
   taobao.com document, carrying the browser fingerprint and cookies. Host HTTP
   clients get RGV587 much faster.
6. **Pacing.** One browser, one lock, ≥2.5 s between navigations/API calls,
   random jitter, no concurrent page loads. Request storms are a known trigger.
7. **Token rotation.** `_m_h5_tk` is read from the live jar; `TOKEN_*` responses
   rotate and retry once. `sign = md5(token & t & appKey & data)`.
8. **Layered fallback.** MTOP → alternate endpoint → rendered DOM → typed error.

---

## Setup

```bash
cd /Users/hacker/taobao_mcp
.venv/bin/playwright install chromium   # only needed if bundled Chromium is absent
.venv/bin/python -m taobao_agent status
```

Real Google Chrome is preferred (`channel="chrome"`); bundled Chromium is the
fallback. The profile lives at `user_data/chrome_profile/` and is gitignored — it
contains live cookies.

### First login

```bash
.venv/bin/python -m taobao_agent login --wait 180
```

A Chrome window opens on the Taobao QR page **only for the login step**. Scan
it, then the command returns `{"ok": true, "status": "logged_in"}` and the
agent returns to headless mode. All search/cart/chat/monitor calls run with no
browser window. Use `--headful` on a CLI subcommand for debugging.

### MCP configuration

```json
{
  "mcpServers": {
    "taobao-agent": {
      "command": "/Users/hacker/taobao_mcp/.venv/bin/python",
      "args": ["/Users/hacker/taobao_mcp/server.py"],
      "env": {
        "TAOBAO_PROFILE_DIR": "/Users/hacker/taobao_mcp/user_data/chrome_profile"
      }
    }
  }
}
```

Claude Code registers it with:

```bash
claude mcp add -s user taobao-agent -- \
  /Users/hacker/taobao_mcp/.venv/bin/python /Users/hacker/taobao_mcp/server.py
claude mcp get taobao-agent   # Status: ✔ Connected
```

**Restart Claude Code (or reconnect via `/mcp`)** after changing the server
code or name. A running session keeps the old MCP process until restarted.

### pi integration

pi does not use MCP; it loads a TypeScript extension:

Copy `integrations/pi/taobao.ts` to `~/.pi/agent/extensions/taobao.ts`
(or symlink it). Override the repo/venv paths with `TAOBAO_AGENT_DIR` and
`TAOBAO_AGENT_PY`.

It exposes the CLI as native tools: `taobao_search`, `taobao_find_shop`,
`taobao_search_shop`, `taobao_get_product`, `taobao_add_to_cart`,
`taobao_chat`, `taobao_send_file`, `taobao_status`, `taobao_login`,
`taobao_verify`, `taobao_resume`.

Restart pi or run `/reload`; the extension is auto-discovered. Chat monitoring
is available through the Claude Code MCP server (the CLI is process-local).

---

## MCP tools

All results are JSON envelopes:

```json
{"ok": true, "tool": "taobao_search", "data": { ... }}
{"ok": false, "tool": "taobao_search",
 "error": {"code": "NEEDS_LOGIN", "message": "...", "action": "Call taobao_login ..."}}
```

| Tool | What it does |
|------|--------------|
| `taobao_login` | Launch the profile and wait for QR login (`wait_seconds`, `force`). |
| `taobao_status` | Browser liveness, login state, username, cookie presence, profile path, **rate-limit/circuit-breaker state**. |
| `taobao_resume` | Clear the local circuit breaker and return to headless after a human solves verification. |
| `taobao_verify` | Open a **visible** browser at a URL for a human to solve a slider/CAPTCHA. |
| `taobao_search` | Keyword search + `sort`, `price_min/max`, `tmall_only`, `free_shipping`, `location`, `page`, `limit`. |
| `taobao_find_shop` | Resolve a shop name to shop URLs / ids. |
| `taobao_search_shop` | Search inside one shop: URL, numeric shop id, seller nick, or name. Empty query lists the catalog. |
| `taobao_get_product` | Title, price, shop, params, SKU specs, reviews, description text, **description images**, optional description screenshot. |
| `taobao_add_to_cart` | Add one product/SKU to the cart (`mtop.trade.addbag`); never checks out. Supports `dry_run` and cart verification. |
| `taobao_contact_service` | Open a shop's 客服 chat, optionally send **one** message, optionally start a background monitor. |
| `taobao_chat_send_file` | Upload local files (DXF/DWG/STEP/PDF/ZIP/Gerber/images) into a shop chat; sent immediately. |
| `taobao_chat_monitor_start` | Open the chat if needed and start background polling; returns immediately. |
| `taobao_chat_messages` | Fetch queued seller messages; `wait_seconds` waits on an event and returns early. |
| `taobao_chat_monitor_status` / `_stop` | Monitor liveness/last poll; stop and return the final queue. |
| `taobao_initialize_login`, `taobao_fetch_product` | Backwards-compatible aliases. |

### Item shape returned by search

```json
{
  "position": 1,
  "item_id": "881280651752",
  "title": "商品标题",
  "price": "199.00",
  "price_value": 199.0,
  "original_price": "299",
  "sales": "1.2万",
  "sales_value": 12000,
  "shop": "店铺名",
  "shop_id": "555",
  "seller_id": "777",
  "location": "浙江 杭州",
  "image": "https://img.alicdn.com/...",
  "url": "https://item.taobao.com/item.htm?id=881280651752",
  "is_tmall": false,
  "tags": ["包邮"]
}
```

### Seeing descriptions, not just reading them

`taobao_get_product` returns **image bytes** as MCP images. `image_types` defaults
to `["gallery","detail"]`; `detail` is the product-description image set. Use
`image_offset` / `image_limit` to page (max 20 per call). `include_screenshot=true`
also captures the rendered description block. Set `include_images=false` for
text-only responses.

Typical agent flow:

```
1. taobao_search("机械键盘", sort="sales", price_max=400)
2. taobao_get_product(item_id, image_types=["detail"], image_limit=8)
3. if data.images.has_more: taobao_get_product(..., image_offset=8)
```

Shop flow:

```
1. taobao_find_shop("三只松鼠")
2. taobao_search_shop(shop="https://sanzhisongshu.tmall.com", query="坚果")
```

### Adding to cart (write action)

`taobao_add_to_cart` selects a SKU, clicks the real “加入购物车” button, and
records the `mtop.trade.addbag` call. It **never checks out or pays**.

```text
taobao_add_to_cart(
  product="893186492096",
  sku="白色无光",        # SKU value id or text; omit for first available
  quantity=1,             # 1-10
  verify=True,            # open the cart page and confirm
  dry_run=False           # true = select SKU only, do not add
)
```

Live result shape:

```json
{
  "added": true,
  "sku_id": "5970702352784",
  "ret": "SUCCESS::调用成功",
  "message": "成功加入购物车",
  "quantity": {"requested": 1, "applied": true, "submitted": 1},
  "sku": {"selected": [{"group": "颜色分类", "text": "白色无光..."}]},
  "cart_verification": {"found": true, "cart_count": 294}
}
```

- SKU validation is strict: clicking add without a selected SKU returns
  “加购 sku 校验失败”. The tool selects the first enabled value in each SKU
  group by default, or matches `sku` by value id / text.
- `dry_run=true` is the safe way to check SKU availability without changing
  the cart.
- The cart line is reversible (remove it in `cart.taobao.com`); this tool never
  touches checkout, addresses, or payment.

### Sending files (DXF, PDF, ZIP, Gerber)

`taobao_chat_send_file` uploads local files into the shop chat. The chat-core
exposes a generic `input[name=file]`; setting it uploads to Taobao OSS
(`wwimfile.oss-cn-shanghai.aliyuncs.com`) and sends the file immediately. The
seller can download it.

```text
taobao_chat_send_file(
  target="893186492096",             # product/shop target (not a bare nick)
  files=["/Users/hacker/part.dxf"],
  message="你好，这是板材外形 DXF，请确认能否加工。",
  monitor=True                       # optional background reply monitor
)
```

- Live-verified: a DXF appears as `[文件] sample.dxf` + “文件发送成功”.
- Executables/scripts (`.exe`, `.app`, `.sh`, `.command`, `.msi`, …) are
  blocked unless `TAOBAO_CHAT_ALLOW_ANY_FILE=1`.
- Max size 50 MB (`TAOBAO_CHAT_MAX_FILE_MB`). **Max 2 files per call**; send
  the rest in another call so the request gate can space them out.
- **Outward-facing:** the seller can download the file. No checkout/payment.
- For PCB fabrication, Gerber ZIP is usually the right format; DXF is best for
  board outline / mechanical constraints.

### Chatting with customer service (客服)

`taobao_contact_service` opens the shop's 客服 chat and can send one
human-written message. The browser path is live-validated: clicking
“客服/联系卖家” on a product page opens
`market.m.taobao.com/app/im/chat-core/index.html`, whose `.message-item`
bubbles are readable and whose `contenteditable` box is writable.

Transport layers:

1. **In-page chat UI** — product/shop page “客服/联系卖家” → chat-core iframe.
   This is the primary path and works with the same logged-in profile.
2. **Taobao Desktop client MCP** — if the desktop app exposes
   `http://127.0.0.1:3654/mcp`, `open_chat` / `send_chat_message` are used.
   Note: as of 2026-12-08 the Taobao Desktop app's MCP is **remote-disabled**
   (`mcpDisabledText: 功能暂时关闭`, `mcpSettingsVisible: false`). The bridge
   auto-detects it if Taobao enables it later.
3. **Launcher / human fallback** — if only an `aliim:` launcher exists, the
   result sets `needs_desktop_client: true` and returns the launcher URL.

```text
taobao_contact_service(
  target="881280651752",              # product, shop, or seller nick
  message="请问这款有现货吗？",        # omit to only open the chat
  auto_send=true,                     # false = prefill only
  chat_mode="auto",                   # auto | web | launcher | desktop
  monitor=true                        # start background monitor, return at once
)
```

#### Background monitor (no blocking waits)

Sending does **not** sleep waiting for a reply. Start a monitor and poll only
when you want:

```text
taobao_chat_monitor_start(
  target="881280651752",
  interval_seconds=8,                  # DOM poll cadence
  callback_url="http://127.0.0.1:8765/hook"   # optional local push
)

taobao_chat_messages(
  since_id=0,
  wait_seconds=30,                     # event-driven: returns as soon as a
  include_self=false                   # seller message arrives, or at timeout
)
```

- The monitor polls the open chat tab in the background, baselines existing
  history (no replay), and queues new messages.
- `taobao_chat_messages(wait_seconds=...)` waits on an `asyncio.Event`, not a
  sleep loop. A message arriving at 1 s returns in ~1 s, even with a 120 s
  budget.
- Each seller message also emits an MCP `notifications/message` log (when a
  session is attached) and POSTs JSON to `callback_url` if supplied.
- `taobao_chat_monitor_status` shows liveness/last poll; `_stop` returns the
  final queue.
- Only localhost callbacks are allowed unless
  `TAOBAO_CHAT_ALLOW_REMOTE_CALLBACK=1`.

Safety: nothing is sent unless `message` is supplied. The agent never
auto-replies to a seller and is not designed for bulk/spam messaging. Keep
volume low; chat is more heavily monitored than search.

---

## CLI

```bash
# search
.venv/bin/python -m taobao_agent search "机械键盘" \
  --sort sales --price-max 400 --limit 20 --json

# inside a shop
.venv/bin/python -m taobao_agent shop-search \
  "https://shop123.taobao.com" "键帽" --sort price_asc --json

# resolve a shop name
.venv/bin/python -m taobao_agent find-shop "三只松鼠" --json

# product + description images, saved locally
.venv/bin/python -m taobao_agent product 881280651752 \
  --image-types gallery,detail --image-limit 8 --download-to ./out --json

# add to cart (--dry-run selects SKU only; --verify checks the cart page)
.venv/bin/python -m taobao_agent cart-add 893186492096 \
  --sku "白色无光" --verify --json

# send a DXF to a shop/supplier chat
.venv/bin/python -m taobao_agent send-file 893186492096 \
  /Users/hacker/part.dxf -m "请确认能否加工" --json

# chat with a shop's 客服 (opens chat; --message sends one message)
.venv/bin/python -m taobao_agent chat 881280651752 \
  --message "请问这款有现货吗？" --json

# background monitor: prints seller replies as they arrive
.venv/bin/python -m taobao_agent monitor 881280651752 \
  --interval 8 --wait 30 --json

# session
.venv/bin/python -m taobao_agent login
.venv/bin/python -m taobao_agent status --json
```

`--json` works before or after the subcommand.

---

## Error codes

| Code | Meaning / action |
|------|------------------|
| `NEEDS_LOGIN` | Call `taobao_login`, scan the QR, retry. |
| `NEEDS_HUMAN_VERIFICATION` | Slider/captcha is visible. Complete it in the browser, retry. |
| `BROWSER_CLOSED` | Browser was closed; call `taobao_login`. |
| `NEEDS_DESKTOP_CLIENT` | Shop chat requires Ali Wangwang/Qianniu; install the desktop client or use the launcher URL. |
| `NO_MONITOR` | Call `taobao_chat_monitor_start` (or `taobao_contact_service` with `monitor=true`) first. |
| `BAD_INPUT` | Unparseable item id / shop / empty query. |
| `NOT_FOUND` | Product/shop missing or has no title. |
| `MTOP_ERROR` | API shape/transport issue; retry once, then re-login. |
| `RATE_LIMITED` | Read `retry_after_seconds`. If a human solved a verification, call `taobao_resume`. |

---

## Rate limits / anti-lockout

Every outbound action goes through `taobao_agent/gate.py`, a hard,
cross-process request gate. It is designed to stop a burst before Taobao
triggers a 10–15 minute risk-control lockout.

| Guard | Default |
|---|---|
| Concurrent actions | **1** (in-process asyncio lock + cross-process `flock`) |
| Navigation interval | random **5–8 s** |
| MTOP interval | random **2.5–4 s** |
| UI click interval | random **2–4 s** |
| Chat open interval | random **20–30 s** |
| Chat message interval | random **5–8 s** |
| File upload interval | random **6–9 s** |
| Cart add interval | random **4–7 s** |
| Per-minute cap | **12** actions |
| Burst cap | **4** actions / 10 s |
| Chat opens | **3 / 10 min**, then **120 s** cooldown |
| Chat sends + files | **8 / 10 min**, then **60 s** cooldown |
| Files per `send_chat_file` call | **2** (hard error above that) |
| CAPTCHA / RGV587 | **15-minute circuit breaker** for all non-login actions |

- State is shared across MCP server and CLI in `user_data/rate_gate.json`.
- A call that would wait more than **30 s** returns `RATE_LIMITED` with
  `retry_after_seconds` instead of hanging.
- `taobao_status` shows `rate_limit` (blocked, retry_after, recent counts).
- After a human solves a slider/login, call `taobao_resume` (CLI:
  `python -m taobao_agent resume`) to clear the local breaker and return to
  headless.
- `taobao_verify --url <product/shop>` is the only command that intentionally
  opens a window; use it to solve a CAPTCHA, then `resume`.
- This does **not** bypass Taobao's server-side risk control; it prevents the
  agent from making it worse.

## Configuration

| Env var | Default | Meaning |
|---------|---------|---------|
| `TAOBAO_PROFILE_DIR` | `user_data/chrome_profile` | Persistent Chrome profile. |
| `TAOBAO_HEADLESS` | `true` | Headless for all tools. `taobao_login` temporarily launches headful for QR, then returns to headless. Set `0` for debugging. |
| `TAOBAO_CHANNEL` | `chrome` | `chrome`, `chromium`, or `bundled`. |
| `TAOBAO_GATE_MAX_PER_MIN` | `12` | Global actions per minute. |
| `TAOBAO_GATE_MAX_BURST` | `4` | Actions per burst window. |
| `TAOBAO_GATE_MAX_WAIT` | `30` | Longest a tool call will sleep; longer waits return `RATE_LIMITED`. |
| `TAOBAO_GATE_RISK_BLOCK` | `900` | Circuit-breaker seconds after CAPTCHA/RGV587. |
| `TAOBAO_GATE_CHAT_OPENS` | `3` | Chat opens per 10 min before a 120 s cooldown. |
| `TAOBAO_GATE_CHAT_SENDS` | `8` | Chat sends/files per 10 min before a 60 s cooldown. |
| `TAOBAO_MIN_INTERVAL` | `2.5` | Legacy; the gate's per-kind intervals take precedence. |

---

## Operational notes

- **One process per profile.** Chrome allows a single instance per
  `user_data_dir`. Do not run the MCP server and CLI against the same profile
  simultaneously; give the CLI its own directory with `TAOBAO_PROFILE_DIR` if
  you need both.
- **Session expiry** is normal. The agent returns `NEEDS_LOGIN`; a QR scan
  restores it. No credentials are ever typed by the agent.
- **Prices** from the MTOP path are authoritative. DOM-fallback prices can be
  font-obfuscated on some shop catalog pages; prefer the API path.
- **Volume**: keep searches human-paced. The agent serialises calls and caches
  search results for 3 minutes and product details for 15 minutes.
- **ToS**: automated access may violate Taobao's terms. Use at your own risk and
  keep volume low.

---

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

The suite covers the signing contract, item normalisation, DOM-card parsing,
image-URL cleaning, filters, product-detail parsing, chat target/schema
mapping, and the MCP tool/error envelope. Live tests require a logged-in
profile.

The browser chat driver has an offline smoke test against a local mock chat
page (textarea + contenteditable, send + reply):

```bash
.venv/bin/python scripts/test_chat_driver.py
```

Live-validated on 2026-12-08: authenticated MTOP search, shop-scoped search,
product description images (31 detail images), shop-name resolution, chat
open/send, seller replies, background monitor, event-driven message wait,
localhost callback delivery, and end-to-end cart add (`mtop.trade.addbag`,
SKU selected, cart page verified).

## License

The new code added in this repository is MIT; see [LICENSE](LICENSE). The
inherited original files (`taobao_scraper.py`, `unified_fetcher.py`,
`image_utils.py`, `USAGE.txt`) remain under their original author's copyright;
the original repository did not include a license file.
