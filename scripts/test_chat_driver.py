#!/usr/bin/env python3
"""Offline smoke test for the browser chat driver.

Loads a local mock chat page (textarea + contenteditable), then exercises
``_find_chat_input`` / ``_send_chat_message`` / ``_read_chat_replies``.  This
does not touch Taobao; it proves the generic driver before live calibration.

    .venv/bin/python scripts/test_chat_driver.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from taobao_agent.agent import TaobaoAgent  # noqa: E402

FIXTURE = (ROOT / "scripts" / "chat_fixture.html").as_uri()


async def main() -> int:
    agent = TaobaoAgent(
        profile_dir="/tmp/tb_chat_driver_profile",
        headless=True,
        channel="chromium",
        min_interval=0,
    )
    failures = 0
    try:
        await agent.start()
        await agent._page.goto(FIXTURE, wait_until="domcontentloaded")
        await agent._page.evaluate("document.getElementById('ce').remove()")

        # 1) textarea + send button
        info = await agent._find_chat_input([agent._page])
        print("textarea input:", bool(info), info and info["selector"])
        if not info:
            failures += 1
        else:
            before = await agent._surface_text([info["page"]])
            sent = await agent._send_chat_message(info, "请问有现货吗？")
            log = await info["frame"].evaluate(
                "document.getElementById('log').innerText"
            )
            replies = await agent._read_chat_replies(
                info, before, 4, "请问有现货吗？"
            )
            print("textarea sent:", sent, "log:", log.strip().replace("\n", " | "))
            print("textarea replies:", replies)
            if not sent or not any("现货" in r for r in replies):
                failures += 1

        # 2) contenteditable + Enter
        await agent._page.goto(FIXTURE, wait_until="domcontentloaded")
        await agent._page.evaluate(
            "document.getElementById('msg').remove();"
            "document.querySelector('button').remove();"
        )
        ce = await agent._page.query_selector("#ce")
        await ce.click()
        ce_info = {
            "page": agent._page,
            "frame": agent._page.main_frame,
            "element": ce,
            "selector": "[contenteditable='true']",
        }
        sent = await agent._send_chat_message(ce_info, "contenteditable 测试")
        log = await agent._page.evaluate(
            "document.getElementById('log').innerText"
        )
        print("contenteditable sent:", sent, "log:", log.strip().replace("\n", " | "))
        if not sent or "contenteditable 测试" not in log:
            failures += 1

        return 0 if failures == 0 else 2
    finally:
        await agent.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
