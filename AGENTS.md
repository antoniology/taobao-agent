# Calling contract for other agents

You can call this agent over MCP (`server.py`) or as a shell CLI
(`python -m taobao_agent ... --json`).

## Rules

1. **Check the session first.** Call `taobao_status`. If `logged_in` is false,
   call `taobao_login` and have the human scan the QR code. Sessions last days to
   weeks; an occasional re-login is expected.
2. **Search returns JSON, not images.** `taobao_search` / `taobao_search_shop`
   give `items[]` with `item_id`, `price`, `price_value`, `sales`, `shop`,
   `location`, `url`, `is_tmall`.
3. **Use `item_id`, not the URL, for follow-ups.**
4. **Descriptions are visual.** `taobao_get_product` returns description images
   (`image_types=["detail"]`) plus `description_text`, parameters, specs and
   reviews. Page images with `image_offset` until `images.has_more` is false.
5. **Branch on error codes**, not prose: `NEEDS_LOGIN`,
   `NEEDS_HUMAN_VERIFICATION`, `NOT_FOUND`, `BAD_INPUT`, `MTOP_ERROR`,
   `RATE_LIMITED`.
6. **Do not hammer.** One query at a time; the server serialises and caches.

## Recipes

```
search for under 300 CNY, best sellers:
  taobao_search(query="机械键盘", sort="sales", price_max=300, limit=20)

look at what the description says:
  taobao_get_product(product=<item_id>, image_types=["detail"], image_limit=8)
  ... then image_offset=8 if has_more

buy from one shop only:
  taobao_find_shop("三只松鼠")           -> pick shops[0].url
  taobao_search_shop(shop=<url>, query="坚果")

shop catalog with no keyword:
  taobao_search_shop(shop=<url>, query="")
```

## Cart

```
dry-run: select SKU and verify the button, without changing the cart
  taobao_add_to_cart(product=<item_id>, sku="白色无光", dry_run=true)

add one unit and verify it in the cart:
  taobao_add_to_cart(product=<item_id>, sku="白色无光", quantity=1,
                     verify=true)
```

- This is a **write action** but not a purchase: no checkout, no address, no
  payment. Remove the line in `cart.taobao.com` if unwanted.
- If `sku` is omitted the tool selects the first enabled value in each SKU
  group. If Taobao has multiple valid SKU combinations and you care, pass an
  explicit value id or text.
- If `added=false`, read `message`/`ret`; “加购 sku 校验失败” means the SKU
  selection was rejected.

## Rate limits (important)

- Every action is serialized and spaced (nav 5–8 s, MTOP 2.5–4 s, chat open
  20–30 s, chat send 5–8 s, file 6–9 s).
- Hard caps: 12 actions/min, 4/10 s burst, **3 chat opens/10 min**, **8 chat
  sends+files/10 min**, **max 2 files per call**.
- If a tool returns `RATE_LIMITED`, wait `retry_after_seconds` and retry. Do
  **not** loop or open more chats.
- A CAPTCHA/RGV587 trips a 15-minute local breaker. Use `taobao_verify` to open
  a visible window for a human, then `taobao_resume`; otherwise wait.
- `taobao_status` includes `rate_limit`.

## Sending files

```
send a DXF/Gerber/PDF/ZIP to a supplier chat:
  taobao_chat_send_file(target=<item_id or shop URL>,
                        files=["/abs/path/part.dxf"],
                        message="请确认能否加工")
```

- The file is sent immediately (the chat auto-sends on upload); `files_sent`
  reports success per file.
- Outward-facing: the seller can download it. No checkout.
- Executables/scripts are blocked unless `TAOBAO_CHAT_ALLOW_ANY_FILE=1`;
  max 50 MB.
- Use a product/shop target, not a bare seller nick.

## Customer service chat

```
open the shop's 客服 chat (no message sent):
  taobao_contact_service(target=<item_id or shop URL>)

ask one question, then monitor for the reply without blocking:
  taobao_contact_service(target=<item_id>, message="请问有现货吗？",
                         monitor=true)
  # returns immediately with monitor_id + seller
  taobao_chat_messages(since_id=0, wait_seconds=30)
  # event-driven: returns as soon as a seller message arrives, or at timeout

start a monitor without sending:
  taobao_chat_monitor_start(target=<item_id>, interval_seconds=8)
  taobao_chat_messages(wait_seconds=60)
  taobao_chat_monitor_status()
  taobao_chat_monitor_stop()
```

- Nothing is sent unless `message` is explicitly supplied.
- `wait_reply_seconds` is legacy: it now starts a background monitor and returns
  immediately. Prefer `monitor=true` + `taobao_chat_messages`.
- `taobao_chat_messages` uses an `asyncio.Event`; a 120 s wait does not burn
  120 s of polling, and a message at 1 s returns at 1 s.
- Each seller message is also emitted as an MCP `notifications/message` log
  and optionally POSTed to a localhost `callback_url`.
- If the result has `needs_desktop_client: true`, Taobao only offers the
  Ali Wangwang/Qianniu desktop client for that shop. Use the returned
  `launcher_url` with a human, or install the Taobao Desktop client and enable
  its MCP service at `127.0.0.1:3654` (currently remote-disabled by Taobao).
- `chat_mode="desktop"` requires that desktop MCP; `"web"` forces the browser
  UI; `"launcher"` opens the `aliim:`/webww launcher.
- Never auto-reply to a seller, send marketing content, or run bulk chats.

## CLI equivalents

```bash
python -m taobao_agent search "机械键盘" --sort sales --price-max 300 --json
python -m taobao_agent shop-search "<shop-url>" "坚果" --json
python -m taobao_agent product <item_id> --image-types detail --image-limit 8 --json
python -m taobao_agent product <item_id> --download-to ./images --json
python -m taobao_agent send-file <item_id> /abs/path/part.dxf --json
python -m taobao_agent cart-add <item_id> --sku "白色无光" --verify --json
python -m taobao_agent chat <item_id> -m "请问有现货吗？" --json
python -m taobao_agent monitor <item_id> --interval 8 --wait 30 --json
```
