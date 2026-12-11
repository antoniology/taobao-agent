#!/usr/bin/env python3
"""Live calibration probe.

Run AFTER logging in. It exercises the same layers the agent uses and prints
what the live page/API actually returns, which is useful when Taobao changes
its DOM or MTOP payload shapes.

    .venv/bin/python scripts/probe_session.py "耳机"
    .venv/bin/python scripts/probe_session.py --shop "https://shop123.taobao.com" "键帽"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from taobao_agent.agent import TaobaoAgent  # noqa: E402
from taobao_agent.errors import TaobaoError  # noqa: E402
from taobao_agent.mtop import compact_json  # noqa: E402
from taobao_agent.parsers import JS_SEARCH_CARDS, JS_SHOP_INFO, find_item_list  # noqa: E402


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("query", nargs="?", default="耳机")
    parser.add_argument("--shop")
    parser.add_argument("--page", type=int, default=1)
    args = parser.parse_args()

    agent = TaobaoAgent()
    try:
        status = await agent.status()
        print("STATUS:", json.dumps(status, ensure_ascii=False, indent=2))
        if not status["logged_in"]:
            print("NOT LOGGED IN. Run: python -m taobao_agent login", file=sys.stderr)
            return 2

        async with agent._lock:
            await agent._ensure_session()
            await agent._ensure_origin()

            if args.shop:
                info = await agent._resolve_shop_unlocked(args.shop)
                print("SHOP:", json.dumps(info, ensure_ascii=False, indent=2))

            # 1) Raw MTOP payload shape
            print("\n=== MTOP appsearch ===")
            payload = {
                "q": args.query,
                "search_action": "initiative",
                "page": str(args.page),
                "n": "24",
                "sversion": "9.9.9",
                "vm": "nw",
                "style": "list",
                "sort": "_coefp",
            }
            print("payload:", compact_json(payload))
            try:
                data = await agent._mtop.call(
                    "mtop.taobao.wsearch.appsearch", "1.0", payload
                )
                print("top-level keys:", list(data.keys()))
                print("total:", agent._extract_total(data))
                raw = find_item_list(data)
                print("raw item count:", len(raw))
                if raw:
                    print("first raw item:", json.dumps(raw[0], ensure_ascii=False)[:1200])
            except TaobaoError as exc:
                print("MTOP ERROR:", exc.code, exc.message)

        # 2) Public search (adds normalisation + fallback; takes the lock itself)
        print("\n=== agent.search ===")
        result = await agent.search(args.query, page=args.page, limit=5)
        print("source:", result["source"], "count:", result["count"],
              "total:", result["total"])
        for item in result["items"]:
            print(" ", item["item_id"], item["price"], item["title"][:40])

        # 3) DOM shape for comparison
        print("\n=== DOM cards ===")
        async with agent._lock:
            page = agent._page
            if page:
                cards = await page.evaluate(JS_SEARCH_CARDS)
                print("card count:", len(cards))
                if cards:
                    print("first card:", json.dumps(cards[0], ensure_ascii=False)[:800])
                if args.shop:
                    print("shop info:", json.dumps(
                        await page.evaluate(JS_SHOP_INFO), ensure_ascii=False
                    ))
        return 0
    finally:
        await agent.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
