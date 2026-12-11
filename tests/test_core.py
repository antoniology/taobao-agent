#!/usr/bin/env python3
"""Offline unit tests: signing, normalisation, filtering, tool schemas.

Run: .venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from taobao_agent.agent import (  # noqa: E402
    SORT_TO_MTOP,
    TaobaoAgent,
    extract_item_id,
)
from taobao_agent.mtop import compact_json, sign_request  # noqa: E402
from taobao_agent.parsers import (  # noqa: E402
    clean_image_url,
    find_item_list,
    normalise_item,
    normalise_items,
    parse_dom_cards,
    price_value,
    sales_value,
)


class TestMtopSigning(unittest.TestCase):
    def test_sign_matches_md5_contract(self):
        token, timestamp, data = "abc123", "1700000000000", '{"q":"耳机"}'
        expected = hashlib.md5(
            f"{token}&{timestamp}&12574478&{data}".encode()
        ).hexdigest()
        self.assertEqual(sign_request(token, timestamp, data), expected)

    def test_compact_json_is_stable_and_preserves_chinese(self):
        value = {"q": "耳机", "page": "1", "n": "24"}
        self.assertEqual(compact_json(value), '{"q":"耳机","page":"1","n":"24"}')
        self.assertEqual(compact_json(value), compact_json(dict(value)))

    def test_compact_json_no_spaces(self):
        self.assertNotIn(" ", compact_json({"a": 1, "b": [1, 2]}))


class TestItemIds(unittest.TestCase):
    def test_urls(self):
        self.assertEqual(
            extract_item_id("https://detail.tmall.com/item.htm?id=881280651752"),
            "881280651752",
        )
        self.assertEqual(
            extract_item_id("https://item.taobao.com/item.htm?spm=x&id=123456789012&skuId=1"),
            "123456789012",
        )
        self.assertEqual(extract_item_id("881280651752"), "881280651752")

    def test_share_text(self):
        self.assertEqual(
            extract_item_id("【淘宝】超值好物 https://e.tb.cn/h.abc 881280651752"),
            "881280651752",
        )

    def test_rejects_junk(self):
        self.assertIsNone(extract_item_id("hello world"))
        self.assertIsNone(extract_item_id(""))


class TestNormalisation(unittest.TestCase):
    def test_full_mtop_item(self):
        raw = {
            "item_id": "123456789012",
            "title": "测试耳机",
            "priceShowWithIcon": {"price": "199.00", "originPrice": "299"},
            "realSales": "1.2万",
            "shopInfo": {"title": "测试店", "shopId": "555", "sellerId": "777"},
            "picUrl": "//img.alicdn.com/x.jpg",
            "itemLoc": "浙江 杭州",
            "isTmall": True,
        }
        item = normalise_item(raw)
        self.assertIsNotNone(item)
        self.assertEqual(item["price"], "199.00")
        self.assertEqual(item["price_value"], 199.0)
        self.assertEqual(item["original_price"], "299")
        self.assertEqual(item["sales_value"], 12000)
        self.assertEqual(item["shop"], "测试店")
        self.assertEqual(item["shop_id"], "555")
        self.assertEqual(item["seller_id"], "777")
        self.assertEqual(item["image"], "https://img.alicdn.com/x.jpg")
        self.assertTrue(item["is_tmall"])
        self.assertIn("detail.tmall.com", item["url"])

    def test_nested_price_and_shop_list(self):
        raw = {
            "itemId": "123456789013",
            "title": "Nested",
            "price": {"priceText": "¥88.50"},
            "shop": [{"nick": "NestedShop"}],
            "pic_url": "https://img.alicdn.com/y.png",
        }
        item = normalise_item(raw)
        self.assertEqual(item["price"], "88.50")
        self.assertEqual(item["shop"], "NestedShop")

    def test_rejects_non_items(self):
        self.assertIsNone(normalise_item({"title": "no id"}))
        self.assertIsNone(normalise_item({"item_id": "short", "title": "x"}))

    def test_dedupe_and_limit(self):
        raws = [
            {"item_id": str(100000000000 + i), "title": f"t{i}", "price": "1"}
            for i in range(3)
        ] + [{"item_id": "100000000000", "title": "dup", "price": "2"}]
        items = normalise_items(raws, limit=10)
        self.assertEqual(len(items), 3)

    def test_find_item_list_nested(self):
        payload = {"data": {"result": {"itemsArray": [
            {"item_id": "123456789012", "title": "a", "price": "1"},
            {"item_id": "123456789013", "title": "b", "price": "2"},
        ]}}}
        self.assertEqual(len(find_item_list(payload)), 2)

    def test_sales_and_price_helpers(self):
        self.assertEqual(sales_value("1.5万+人付款"), 15000)
        self.assertEqual(sales_value("300人收货"), 300)
        self.assertEqual(price_value("¥1,299.00"), 1299.0)


class TestDomCards(unittest.TestCase):
    def test_parse_card(self):
        cards = [{
            "item_id": "123456789012",
            "title": "测试耳机",
            "url": "https://item.taobao.com/item.htm?id=123456789012",
            "text": "测试耳机 ¥199.00 1.2万人付款 浙江 杭州 包邮",
            "shop": "测试店",
            "image": "//img.alicdn.com/x.jpg",
            "tags": ["包邮"],
        }]
        items = parse_dom_cards(cards)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["price"], "199.00")
        self.assertEqual(items[0]["sales_value"], 12000)
        self.assertEqual(items[0]["location"], "浙江")
        self.assertEqual(items[0]["shop"], "测试店")

    def test_dedupes_by_id(self):
        card = {
            "item_id": "123456789012",
            "title": "x",
            "url": "https://item.taobao.com/item.htm?id=123456789012",
            "text": "x ¥1",
        }
        self.assertEqual(len(parse_dom_cards([card, dict(card)])), 1)


class TestImageCleaning(unittest.TestCase):
    def test_resize_and_webp_suffixes(self):
        self.assertEqual(
            clean_image_url("//img.alicdn.com/a.jpg_100x100q50.jpg_.webp"),
            "https://img.alicdn.com/a.jpg",
        )
        self.assertEqual(
            clean_image_url("//img.alicdn.com/b.jpg_q50.jpg_.webp"),
            "https://img.alicdn.com/b.jpg",
        )
        self.assertEqual(
            clean_image_url("//img.alicdn.com/c.jpg_.webp"),
            "https://img.alicdn.com/c.jpg",
        )
        self.assertEqual(
            clean_image_url("//img.alicdn.com/d.jpg_60x60.jpg"),
            "https://img.alicdn.com/d.jpg",
        )

    def test_rejects_tracking(self):
        self.assertIsNone(clean_image_url("https://img.alicdn.com/spaceball.gif"))
        self.assertIsNone(clean_image_url("data:image/png;base64,xxx"))
        self.assertIsNone(clean_image_url(""))


class TestFilters(unittest.TestCase):
    def setUp(self):
        self.items = [
            {"item_id": "1", "price_value": 50, "is_tmall": False,
             "location": "浙江 杭州", "tags": []},
            {"item_id": "2", "price_value": 150, "is_tmall": True,
             "location": "广东 深圳", "tags": ["包邮"]},
            {"item_id": "3", "price_value": None, "is_tmall": True,
             "location": None, "tags": []},
        ]

    def test_price_range(self):
        out = TaobaoAgent._apply_filters(
            self.items, price_min=100, price_max=200,
            tmall_only=False, free_shipping=False, location=None,
        )
        self.assertEqual([i["item_id"] for i in out], ["2"])

    def test_tmall_only(self):
        out = TaobaoAgent._apply_filters(
            self.items, price_min=None, price_max=None,
            tmall_only=True, free_shipping=False, location=None,
        )
        self.assertEqual([i["item_id"] for i in out], ["2", "3"])

    def test_location(self):
        out = TaobaoAgent._apply_filters(
            self.items, price_min=None, price_max=None,
            tmall_only=False, free_shipping=False, location="杭州",
        )
        self.assertEqual([i["item_id"] for i in out], ["1"])


class TestProductParse(unittest.TestCase):
    def test_parse_mtop_detail(self):
        data = {
            "item": {
                "title": "某商品",
                "price": {"priceMoney": "59.90"},
                "seller": {"shopName": "某店", "shopId": "1", "userId": "2"},
                "props": [{"name": "品牌", "value": "X"}],
                "skuBase": {"props": [
                    {"name": "颜色", "values": [{"name": "红"}, {"name": "蓝"}]}
                ]},
            }
        }
        parsed = TaobaoAgent._parse_mtop_detail(data)
        self.assertEqual(parsed["title"], "某商品")
        self.assertEqual(parsed["price"], "59.90")
        self.assertEqual(parsed["shop"], "某店")
        self.assertEqual(parsed["parameters"][0]["name"], "品牌")
        self.assertEqual(parsed["specifications"]["颜色"], ["红", "蓝"])


class _FakeContext:
    def __init__(self, token="abc123_1700000000000"):
        self.token = token

    async def cookies(self, urls=None):
        if not self.token:
            return []
        return [{"name": "_m_h5_tk", "value": self.token}]


class _FakePage:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls = []

    async def evaluate(self, script, arg):
        self.calls.append(arg)
        index = min(len(self.calls) - 1, len(self.payloads) - 1)
        payload = self.payloads[index]
        if payload is None:
            return {"ok": False, "error": "transport"}
        return {"ok": True, "json": payload}


class TestMtopClient(unittest.TestCase):
    def test_success_and_signature(self):
        from urllib.parse import parse_qs, unquote, urlparse

        from taobao_agent.mtop import MtopClient

        page = _FakePage([{"ret": ["SUCCESS::ok"], "data": {"itemsArray": []}}])
        client = MtopClient(_FakeContext(), page)
        data = asyncio.run(client.call("mtop.taobao.wsearch.appsearch", "1.0", {"q": "耳机"}))
        self.assertEqual(data, {"itemsArray": []})

        url = page.calls[0]
        query = parse_qs(urlparse(url).query)
        data_json = unquote(query["data"][0])
        expected = sign_request("abc123", query["t"][0], data_json)
        self.assertEqual(query["sign"][0], expected)

    def test_string_ret_and_data(self):
        from taobao_agent.mtop import MtopClient

        page = _FakePage([{"ret": "SUCCESS::ok", "data": '{"x": 2}'}])
        result = asyncio.run(MtopClient(_FakeContext(), page).call("api", "1.0", {}))
        self.assertEqual(result, {"x": 2})

    def test_token_rotation_retries(self):
        from taobao_agent.mtop import MtopClient

        page = _FakePage([
            {"ret": ["FAIL_SYS_TOKEN_EMPTY::令牌为空"]},
            {"ret": ["SUCCESS::ok"], "data": {"x": 1}},
        ])
        result = asyncio.run(MtopClient(_FakeContext(), page).call("api", "1.0", {}))
        self.assertEqual(result, {"x": 1})
        self.assertEqual(len(page.calls), 2)

    def test_risk_control_raises_human(self):
        from taobao_agent.errors import NeedsHumanVerification
        from taobao_agent.mtop import MtopClient

        page = _FakePage([{"ret": ["RGV587_ERROR::SM::哎哟喂,被挤爆啦"]}])
        with self.assertRaises(NeedsHumanVerification):
            asyncio.run(
                MtopClient(_FakeContext(), page).call("api", "1.0", {}, attempts=2, risk_backoff=0)
            )

    def test_session_expired_raises_login(self):
        from taobao_agent.errors import NeedsLogin
        from taobao_agent.mtop import MtopClient

        page = _FakePage([{"ret": ["FAIL_SYS_SESSION_EXPIRED::Session过期"]}])
        with self.assertRaises(NeedsLogin):
            asyncio.run(MtopClient(_FakeContext(), page).call("api", "1.0", {}))

    def test_transport_failure_raises_mtop(self):
        from taobao_agent.errors import MtopError
        from taobao_agent.mtop import MtopClient

        page = _FakePage([None])
        with self.assertRaises(MtopError):
            asyncio.run(
                MtopClient(_FakeContext(), page).call("api", "1.0", {}, attempts=2)
            )


class TestLiveCalibration(unittest.TestCase):
    def test_clean_product_title(self):
        self.assertEqual(
            TaobaoAgent._clean_product_title("测试商品-tmall.com天猫"),
            "测试商品",
        )
        self.assertEqual(
            TaobaoAgent._clean_product_title("测试商品-淘宝网"),
            "测试商品",
        )

    def test_parameter_swaps_and_dedupe(self):
        params = [
            {"name": "RGB", "value": "RGB灯光配置"},
            {"name": "梦族", "value": "品牌"},
            {"name": "型号", "value": "Z75P+"},
            {"name": "型号", "value": "Z75P+"},
        ]
        out = TaobaoAgent._normalise_parameters(params)
        self.assertEqual(out[0], {"name": "灯光配置", "value": "RGB"})
        self.assertEqual(out[1], {"name": "品牌", "value": "梦族"})
        self.assertEqual(out[2], {"name": "型号", "value": "Z75P+"})
        self.assertEqual(len(out), 3)

    def test_specification_dedupe_and_filter(self):
        out = TaobaoAgent._normalise_specifications({
            "颜色": ["红", "红", "----以下为无线三模版本----", "蓝"],
        })
        self.assertEqual(out["颜色"], ["红", "蓝"])

    def test_shop_cards_filter_site_nav(self):
        from taobao_agent.parsers import parse_shop_cards

        cards = [
            {"url": "https://i.taobao.com", "name": "中国大陆", "text": "中国大陆"},
            {"url": "https://member1.taobao.com", "name": "账号管理", "text": "账号"},
            {
                "url": "https://shop61308578.taobao.com",
                "name": "乐诚数码专营店",
                "text": "乐诚数码专营店 65766粉丝 进入店铺",
            },
        ]
        out = parse_shop_cards(cards)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["name"], "乐诚数码专营店")
        self.assertEqual(out[0]["shop_id"], "61308578")


class _FakeChatFrame:
    def __init__(self):
        self.items = []

    async def evaluate(self, script):
        return list(self.items)


class _FakeChatAgent:
    def __init__(self):
        self._lock = asyncio.Lock()


class TestChatMonitor(unittest.TestCase):
    def test_diff_and_direction(self):
        from taobao_agent.chat import ChatMonitor

        frame = _FakeChatFrame()
        monitor = ChatMonitor(
            _FakeChatAgent(), None, frame, {"shop": "测试店"},
            baseline=set(), interval=3,
        )

        async def run():
            frame.items = [
                {"key": "t1|seller|hello", "self": False, "nick": "店:客服",
                 "time": "t1", "text": "hello", "has_image": False},
                {"key": "t2|me|hi", "self": True, "nick": "me",
                 "time": "t2", "text": "hi", "has_image": False},
            ]
            await monitor._poll()
            seller = monitor.snapshot(include_self=False)
            everything = monitor.snapshot(include_self=True)
            # existing items are not replayed on a second poll
            await monitor._poll()
            return seller, everything, monitor.snapshot(include_self=True)

        seller, everything, after = asyncio.run(run())
        self.assertEqual(len(seller), 1)
        self.assertEqual(seller[0]["text"], "hello")
        self.assertEqual(len(everything), 2)
        self.assertEqual(len(after), 2)

    def test_event_wait_returns_on_new_message(self):
        from taobao_agent.chat import ChatMonitor

        frame = _FakeChatFrame()
        monitor = ChatMonitor(
            _FakeChatAgent(), None, frame, {"shop": "测试店"},
            baseline=set(), interval=3,
        )

        async def run():
            waiter = asyncio.create_task(
                monitor.wait_for_new(timeout=20, include_self=False)
            )
            await asyncio.sleep(0.05)
            frame.items = [
                {"key": "t1|seller|new", "self": False, "nick": "店:客服",
                 "time": "t1", "text": "new", "has_image": False},
            ]
            await monitor._poll()
            return await asyncio.wait_for(waiter, timeout=2)

        messages = asyncio.run(run())
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["text"], "new")

    def test_callback_url_localhost_only(self):
        from taobao_agent.chat import validate_callback_url

        self.assertEqual(
            validate_callback_url("http://127.0.0.1:8765/hook"),
            "http://127.0.0.1:8765/hook",
        )
        with self.assertRaises(ValueError):
            validate_callback_url("http://example.com/hook")

    def test_chat_message_js_uses_real_selectors(self):
        from taobao_agent.parsers import JS_CHAT_MESSAGES

        self.assertIn(".message-item", JS_CHAT_MESSAGES)
        self.assertIn("self", JS_CHAT_MESSAGES)
        self.assertIn("已读", JS_CHAT_MESSAGES)


class TestCartHelpers(unittest.TestCase):
    def test_extract_ret_success(self):
        self.assertEqual(
            TaobaoAgent._extract_ret('{"ret":["SUCCESS::调用成功"],"data":{}}'),
            "SUCCESS::调用成功",
        )

    def test_extract_ret_jsonp(self):
        self.assertEqual(
            TaobaoAgent._extract_ret('mtopjsonp1({"ret":["SUCCESS::ok"]})'),
            "SUCCESS::ok",
        )

    def test_extract_ret_failure(self):
        self.assertIn(
            "FAIL",
            TaobaoAgent._extract_ret('{"ret":["FAIL_SYS_ILLEGAL_ACCESS::非法请求"]}'),
        )

    def test_sku_js_selectors(self):
        from taobao_agent.parsers import JS_PRODUCT_SKU_OPTIONS

        self.assertIn("data-vid", JS_PRODUCT_SKU_OPTIONS)
        self.assertIn("valueItem", JS_PRODUCT_SKU_OPTIONS)
        self.assertIn("isSelected", JS_PRODUCT_SKU_OPTIONS)


class TestChatFiles(unittest.TestCase):
    def test_dxf_allowed(self):
        import tempfile
        from pathlib import Path

        with tempfile.NamedTemporaryFile(suffix=".dxf", delete=False) as handle:
            handle.write(b"0\nSECTION\n0\nEOF\n")
            path = handle.name
        try:
            resolved = TaobaoAgent._validate_chat_file(path)
            self.assertEqual(resolved.suffix, ".dxf")
            self.assertTrue(resolved.is_file())
        finally:
            Path(path).unlink(missing_ok=True)

    def test_executable_blocked(self):
        import tempfile
        from pathlib import Path

        from taobao_agent.errors import BadInput

        with tempfile.NamedTemporaryFile(suffix=".exe", delete=False) as handle:
            handle.write(b"MZ")
            path = handle.name
        try:
            with self.assertRaises(BadInput):
                TaobaoAgent._validate_chat_file(path)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_missing_file(self):
        from taobao_agent.errors import BadInput

        with self.assertRaises(BadInput):
            TaobaoAgent._validate_chat_file("/tmp/definitely-not-here-xyz.dxf")


class TestChatHelpers(unittest.TestCase):
    def test_build_tool_args_maps_context(self):
        from taobao_agent.chat import build_tool_args

        schema = {
            "properties": {
                "product_id": {"type": "string"},
                "seller_id": {"type": "string"},
                "message": {"type": "string"},
                "url": {"type": "string"},
            }
        }
        context = {
            "product_id": "881280651752",
            "product_url": "https://item.taobao.com/item.htm?id=881280651752",
            "seller_id": "777",
            "seller_nick": "shopnick",
        }
        args = build_tool_args(schema, context, "请问有货吗？")
        self.assertEqual(args["product_id"], "881280651752")
        self.assertEqual(args["seller_id"], "777")
        self.assertEqual(args["message"], "请问有货吗？")
        self.assertIn("item.htm", args["url"])

    def test_build_tool_args_skips_unmapped(self):
        from taobao_agent.chat import build_tool_args

        schema = {"properties": {"conversation_id": {"type": "string"}}}
        args = build_tool_args(schema, {"product_id": "1"}, "hi")
        self.assertEqual(args, {})

    def test_desktop_bridge_unavailable(self):
        from taobao_agent.chat import DesktopChatBridge

        bridge = DesktopChatBridge("http://127.0.0.1:59999/mcp")
        self.assertFalse(asyncio.run(bridge.available(timeout=0.3)))

    def test_launcher_url(self):
        agent = TaobaoAgent()
        by_id = agent._launcher_url({"seller_id": "777"})
        self.assertIn("touid=777", by_id)
        by_nick = agent._launcher_url({"seller_nick": "abc_shop"})
        self.assertIn("uid=abc_shop", by_nick)
        self.assertIsNone(agent._launcher_url({}))

    def test_chat_context_from_product(self):
        from unittest.mock import AsyncMock

        agent = TaobaoAgent()
        agent._scrape_product = AsyncMock(return_value={
            "title": "测试商品",
            "url": "https://item.taobao.com/item.htm?id=881280651752",
            "shop": "测试店",
            "shop_id": "555",
            "seller_id": "777",
            "seller_nick": "testshop",
        })
        context = asyncio.run(agent._chat_context("881280651752"))
        self.assertEqual(context["kind"], "product")
        self.assertEqual(context["seller_nick"], "testshop")
        self.assertEqual(context["shop_url"], "https://shop555.taobao.com/")

    def test_chat_entry_js_contains_labels(self):
        from taobao_agent.agent import _js_click_chat_entry

        script = _js_click_chat_entry()
        self.assertIn("联系卖家", script)
        self.assertIn("联系客服", script)


class TestServerContract(unittest.TestCase):
    def test_tool_names(self):
        import server

        tools = asyncio.run(server.list_tools())
        names = {tool.name for tool in tools}
        for required in {
            "taobao_login",
            "taobao_status",
            "taobao_search",
            "taobao_find_shop",
            "taobao_search_shop",
            "taobao_get_product",
            "taobao_add_to_cart",
            "taobao_cart_list",
            "taobao_cart_group_create",
            "taobao_cart_group_assign",
            "taobao_cart_group_remove",
            "taobao_cart_group_delete",
            "taobao_cart_remove",
            "taobao_cart_history",
            "taobao_cart_undo",
            "taobao_orders",
            "taobao_refund_apply",
            "taobao_refund_history",
            "taobao_contact_service",
            "taobao_chat_send_file",
            "taobao_chat_monitor_start",
            "taobao_chat_messages",
            "taobao_chat_monitor_status",
            "taobao_chat_monitor_stop",
        }:
            self.assertIn(required, names)

    def test_error_envelope_has_action(self):
        import server
        from taobao_agent.errors import NeedsLogin

        content = server._err("taobao_search", NeedsLogin("no session"))
        payload = json.loads(content[0].text)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "NEEDS_LOGIN")
        self.assertIn("taobao_login", payload["error"]["action"])

    def test_sort_mapping(self):
        self.assertEqual(SORT_TO_MTOP["sales"], "_sale")
        self.assertEqual(SORT_TO_MTOP["price_asc"], "price-asc")
        self.assertEqual(SORT_TO_MTOP["price_desc"], "price-desc")


if __name__ == "__main__":
    unittest.main(verbosity=2)
