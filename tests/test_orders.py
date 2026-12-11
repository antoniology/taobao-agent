import tempfile
import unittest

from taobao_agent.orders import (
    RefundStore,
    choose_refund_action,
    find_order,
    parse_orders_payload,
)


def sample_payload():
    return {
        "data": {
            "data": {
                "shopInfo_100": {
                    "fields": {
                        "orderId": "100",
                        "shopName": "Test Shop",
                        "sellerName": "test_seller",
                        "tradeTitle": "卖家已发货",
                        "createTime": "2026-12-07 10:00:00",
                        "orderDetailUrl": "//trade.taobao.com/trade/detail/trade_order_detail.htm?biz_order_id=100",
                    }
                },
                "orderItemInfo_100_1": {
                    "fields": {
                        "orderId": "100",
                        "item": {
                            "itemId": "9001",
                            "title": "Test Widget",
                            "skuText": "Red;Large",
                            "quantity": "2",
                            "priceInfo": {"actualTotalFee": "￥12.50"},
                            "itemUrl": "//item.taobao.com/item.htm?id=9001",
                        },
                        "suborderop": {
                            "values": [
                                {
                                    "name": "退款",
                                    "event": "wirelessRefund",
                                    "eventData": {
                                        "params": {
                                            "url": "https://refund2.taobao.com/dispute/"
                                            "applyRouter.htm?bizOrderId=100"
                                        }
                                    },
                                }
                            ]
                        },
                    }
                },
                "orderItemInfo_101_1": {
                    "fields": {
                        "orderId": "101",
                        "item": {
                            "itemId": "9002",
                            "title": "No Refund",
                            "quantity": "1",
                            "priceInfo": {"actualTotalFee": "￥3.00"},
                        },
                    }
                },
            }
        }
    }


class OrdersParseTests(unittest.TestCase):
    def test_parse_order_and_refund_action(self):
        parsed = parse_orders_payload(sample_payload())
        self.assertEqual(parsed["count"], 2)
        self.assertEqual(parsed["refundable_count"], 1)
        order = next(o for o in parsed["orders"] if o["order_id"] == "100")
        self.assertEqual(order["shop"], "Test Shop")
        self.assertEqual(order["status"], "卖家已发货")
        self.assertTrue(order["refundable"])
        self.assertEqual(
            order["refund_url"],
            "https://refund2.taobao.com/dispute/applyRouter.htm?bizOrderId=100",
        )
        self.assertEqual(order["items"][0]["item_id"], "9001")
        self.assertEqual(order["items"][0]["price"], 12.5)
        self.assertEqual(order["paid"], 25.0)

    def test_choose_refund_action(self):
        parsed = parse_orders_payload(sample_payload())
        order = next(o for o in parsed["orders"] if o["order_id"] == "100")
        self.assertEqual(choose_refund_action(order, "refund")["name"], "退款")
        self.assertEqual(
            choose_refund_action(order, "return_refund")["url"], order["refund_url"]
        )
        self.assertIsNone(
            choose_refund_action(
                next(o for o in parsed["orders"] if o["order_id"] == "101"),
                "refund",
            )
        )

    def test_find_order(self):
        parsed = parse_orders_payload(sample_payload())
        order, item = find_order(parsed["orders"], order_id="100")
        self.assertEqual(order["order_id"], "100")
        self.assertIsNone(item)
        order, item = find_order(parsed["orders"], item="widget")
        self.assertEqual(item["item_id"], "9001")


class RefundStoreTests(unittest.TestCase):
    def test_log_and_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RefundStore(tmp)
            entry = store.log(
                "refund_prepare",
                order_id="100",
                status="NEEDS_MOBILE_APP",
                submitted=False,
            )
            self.assertTrue(entry["id"].startswith("refund-"))
            history = store.history(5)
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["order_id"], "100")
            self.assertFalse(history[0]["submitted"])
            self.assertTrue(store.path.exists())
            self.assertEqual(store.path.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
