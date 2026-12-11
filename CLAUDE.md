# CLAUDE.md

Guidance for working in this repository.

## What this is

A Taobao/Tmall agent exposed as an MCP server and a CLI. It searches products,
searches inside shops, and returns full product descriptions including detail
images. Access is login-gated by Taobao, so the agent runs a persistent
real-Chrome profile and uses signed in-page MTOP calls.

## Layout

```
server.py                     MCP server (26 tools + 2 aliases), JSON envelopes
taobao_agent/
  agent.py                    TaobaoAgent: session, login, search, shop, product
  mtop.py                     sign + in-page fetch/JSONP transport, retry classes
  cart.py                     cart parsing, local groups, action log/undo
  orders.py                   bought-order parsing, refund/return prep log
  chat.py                     desktop MCP bridge + background ChatMonitor
  parsers.py                  MTOP/DOM normalisers, browser-side extractors
  browser_compat.py           init-script browser environment shims
  cli.py / __main__.py        shell interface (`python -m taobao_agent`)
  errors.py                   typed errors with stable codes
image_utils.py                CDN image fetch, AVIF→WebP (shared)
tests/test_core.py            offline unit tests
scripts/probe_session.py      live calibration probe (run after login)
user_data/chrome_profile/     persistent cookies (gitignored)
```

## Commands

```bash
# session
.venv/bin/python -m taobao_agent login --wait 180
.venv/bin/python -m taobao_agent status --json

# search / shop / product
.venv/bin/python -m taobao_agent search "耳机" --sort sales --json
.venv/bin/python -m taobao_agent find-shop "三只松鼠" --json
.venv/bin/python -m taobao_agent shop-search "https://shop123.taobao.com" "键帽" --json
.venv/bin/python -m taobao_agent product 881280651752 --image-limit 8 --json
.venv/bin/python -m taobao_agent send-file 881280651752 /abs/path/part.dxf --json
.venv/bin/python -m taobao_agent cart-add 881280651752 --sku "白色无光" --verify --json
.venv/bin/python -m taobao_agent cart-list --group-by shop --no-items --json
.venv/bin/python -m taobao_agent cart-group-create "Conrad 2027" --json
.venv/bin/python -m taobao_agent cart-group-assign "Conrad 2027" "佰瑞特" --json
.venv/bin/python -m taobao_agent cart-remove "欧姆龙" --dry-run --json
.venv/bin/python -m taobao_agent cart-history --limit 20 --json
.venv/bin/python -m taobao_agent cart-undo cart-123 --dry-run --json
.venv/bin/python -m taobao_agent orders --json
.venv/bin/python -m taobao_agent refund-apply --order-id 3316601391268008666 --service-type refund --json
.venv/bin/python -m taobao_agent refund-history --limit 20 --json
.venv/bin/python -m taobao_agent chat 881280651752 -m "请问有现货吗？" --json
.venv/bin/python -m taobao_agent monitor 881280651752 --interval 8 --wait 30 --json

# tests
.venv/bin/python -m unittest discover -s tests -v

# live calibration (after login)
.venv/bin/python scripts/probe_session.py "耳机"
```

## Design rules

- **Never bypass login or solve CAPTCHAs.** Return `NEEDS_LOGIN` /
  `NEEDS_HUMAN_VERIFICATION`; a human scans or drags.
- **API first, DOM second.** MTOP gives correct prices and shop scoping; the DOM
  fallback exists for drift, not as the primary path.
- **One browser, one lock.** All public agent methods serialise on
  `asyncio.Lock`. Do not spawn parallel pages for speed.
- **Pace every navigation and MTOP call** (`_pace`, min 2.5 s). Request storms
  trigger RGV587.
- **Force direct networking** (`--no-proxy-server`). An overseas exit is a
  risk-control signal.
- **Typed errors.** Every failure maps to a code in `errors.py`; the MCP layer
  adds an `action` hint.
- **Prices as both display and float** (`price`, `price_value`) so callers can
  filter without parsing.
- **Chat is opt-in and human-paced.** Nothing is sent without an explicit
  `message`; never auto-reply, send marketing, or bulk-message sellers. Prefer
  the in-page chat UI (validated at
  `market.m.taobao.com/app/im/chat-core/index.html`); then the desktop MCP;
  return `NEEDS_DESKTOP_CLIENT` rather than fighting an `aliim:` launcher.
- **Headless by default.** Normal tools must not open a visible Chrome window.
  `login()` temporarily relaunches headful only for the QR page, then returns
  to headless. Use `--headful` / `TAOBAO_HEADLESS=0` only for debugging.
- **One gate for every outbound action.** `taobao_agent/gate.py` enforces one
  action at a time, random per-kind intervals, per-minute/burst caps, chat
  open/send caps, and a 15-minute CAPTCHA/RGV587 circuit breaker. Never bypass
  it by calling `page.goto`/chat/file sends directly; use `_pace(kind)`.
- **Hard file limit:** max 2 files per `send_chat_file` call. Batch the rest
  behind the chat-file interval.
- **Recovery:** `taobao_verify` is the only intentional visible-window path for
  a CAPTCHA; after a human solves it, `taobao_resume` clears the breaker and
  returns to headless.
- **File sending is outward-facing.** `send_chat_file` uploads via the chat's
  generic `input[name=file]` (Taobao OSS) and auto-sends. Validate paths, block
  executables, enforce size limits, and report per-file success.
- **Never block on a reply.** `ChatMonitor` polls in the background and
  `taobao_chat_messages(wait_seconds=...)` waits on an `asyncio.Event`, so a
  120 s budget returns as soon as a message arrives. Do not reintroduce
  `sleep()` polling in tool handlers.
- **Cart is a write action, never a purchase.** `add_to_cart` selects a SKU and
  clicks 加入购物车; it must never click checkout/pay. Default to `dry_run` when
  the caller is unsure, and verify `ret`/`added` before reporting success.
- **Cart removal moves items to 收藏.** `cart_remove` selects only the requested
  rows, clicks the batch 删除, confirms the dialog, and re-reads the cart to
  verify. Log the item snapshot *before* deleting; `cart_undo` re-adds by exact
  `skuId` through `mtop.trade.addbag`. Never remove by position alone.
- **Cart groups are agent-side on PC.** The PC cart displays native groups but
  cannot create them; `cart_group_*` writes `user_data/cart_groups.json`.
  `group_by="native_group"` surfaces app-created groups when the API returns
  `isCustomBundle`.
- **Refund/return is prepare-only.** Taobao’s PC and mobile-web applyRouter both
  return “只能在手机端申请” and a QR. `refund_apply` resolves the order, opens the
  official URL, saves the QR, and returns `NEEDS_MOBILE_APP`; it must never click
  submit or claim success. Only the Taobao mobile app can submit.

## Adding a tool

1. Add a `Tool(...)` entry in `server.py` with a compact but explicit
   description (agents read these).
2. Add an async handler returning `_ok(...)` / raising a `TaobaoError`.
3. Route it in `call_tool`.
4. Add a contract test in `tests/test_core.py`.

## Gotchas

- `networkidle` never settles on Taobao; use `domcontentloaded` + fixed waits.
- Page `q=` for **in-shop** search is sometimes GB2312, not UTF-8; the agent
  tries both and falls back to the shop search box.
- Shop-scoped MTOP uses `"m": "shopitemsearch"` with `shopId` / `sellerId`;
  resolve those from the shop page before calling.
- `_m_h5_tk` must come from the live browser jar, not a cached copy.
- The profile directory is locked by Chrome; two agent processes cannot share
  it. Use `TAOBAO_PROFILE_DIR` to separate them.
- Buyer chat is often `aliim:sendmsg` only; the old `webww` page now launches
  the desktop client. Check `needs_desktop_client` before assuming send worked.
- Real chat DOM: `.message-item` (`.self` for your own), `.nick`, `.time`,
  `.content`; the app lives in the `chat-core` iframe. Baseline history before
  monitoring so old replies are not replayed.
- The Taobao Desktop app's MCP is currently remote-disabled
  (`remote-config.json: mcpDisabledText`), so the browser path is primary.
- Cart add is `mtop.trade.addbag`; the page computes the full `skuId` after a
  SKU value is clicked. Adding without a selected SKU fails with
  “加购 sku 校验失败”. SKU values carry `data-vid`; selected state is
  `isSelected--*`.
- The Taobao Desktop client's local MCP is `http://127.0.0.1:3654/mcp` with
  `open_chat` / `send_chat_message`; its schema is discovered at runtime.
