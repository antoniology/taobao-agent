import json
import tempfile
import unittest
from pathlib import Path

from taobao_agent.cart import (
    CartStore,
    item_key,
    parse_cart_payload,
    resolve_cart_items,
)


def sample_payload(custom_group=False):
    bundle_id = "g_42" if custom_group else "s_1"
    return {
        "data": {
            "data": {
                "bundleHeader_s_1": {
                    "fields": {
                        "bundleId": "s_1",
                        "title": "Shop One",
                        "isCustomBundle": False,
                    }
                },
                "bundleHeader_g_42": {
                    "fields": {
                        "bundleId": "g_42",
                        "title": "My Group",
                        "isCustomBundle": True,
                    }
                },
                "item_1001": {
                    "fields": {
                        "cartId": "1001",
                        "itemId": "9001",
                        "bundleId": bundle_id,
                        "groupId": bundle_id,
                        "shopTitle": "Shop One",
                        "shopId": "55",
                        "title": "Red Widget",
                        "quantity": 2,
                        "pay": {"now": 6900, "total": 13800},
                        "sku": {"skuId": "7001", "title": "Red; Large"},
                        "pic": "//img.example/1.jpg",
                        "outerUrl": "https://item.taobao.com/item.htm?id=9001",
                    }
                },
                "item_1002": {
                    "fields": {
                        "cartId": "1002",
                        "itemId": "9002",
                        "bundleId": "s_1",
                        "shopTitle": "Shop One",
                        "title": "Blue Gadget",
                        "quantity": 1,
                        "pay": {"now": 1200, "total": 1200},
                        "sku": {"skuId": "7002", "skuMap": {"Color": "Blue"}},
                    }
                },
            }
        }
    }


class ParseCartTests(unittest.TestCase):
    def test_parses_items_and_totals(self):
        parsed = parse_cart_payload(sample_payload())
        self.assertEqual(parsed["count"], 2)
        self.assertEqual(parsed["total_quantity"], 3)
        self.assertEqual(parsed["subtotal"], 150.0)
        first = parsed["items"][0]
        self.assertEqual(first["cart_id"], "1001")
        self.assertEqual(first["sku_id"], "7001")
        self.assertEqual(first["price"], 69.0)
        self.assertEqual(first["subtotal"], 138.0)
        self.assertEqual(first["shop"], "Shop One")
        self.assertEqual(first["image"], "https://img.example/1.jpg")
        self.assertIsNone(first["native_group"])

    def test_native_custom_group(self):
        parsed = parse_cart_payload(sample_payload(custom_group=True))
        self.assertEqual(parsed["items"][0]["native_group"], "My Group")

    def test_resolve_by_ids_and_title(self):
        items = parse_cart_payload(sample_payload())["items"]
        self.assertEqual(
            [i["cart_id"] for i in resolve_cart_items(items, ["1001"])], ["1001"]
        )
        self.assertEqual(
            [i["cart_id"] for i in resolve_cart_items(items, ["9002"])], ["1002"]
        )
        self.assertEqual(
            [i["cart_id"] for i in resolve_cart_items(items, ["red widget"])],
            ["1001"],
        )
        self.assertEqual(
            len(resolve_cart_items(items, [{"item_id": "9001"}])), 1
        )


class CartStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = CartStore(self.tmp.name)
        self.items = parse_cart_payload(sample_payload())["items"]

    def tearDown(self):
        self.tmp.cleanup()

    def test_group_create_assign_move_and_delete(self):
        self.store.group_create("A")
        self.store.group_create("B")
        self.store.group_assign("A", [self.items[0]])
        self.assertEqual(
            [g["name"] for g in self.store.groups()], ["A", "B"]
        )
        self.store.group_assign("B", [self.items[0]])
        groups = {g["name"]: g for g in self.store.groups()}
        self.assertEqual(groups["A"]["items"], {})
        self.assertIn(item_key(self.items[0]), groups["B"]["items"])
        self.store.group_remove("B", [self.items[0]])
        self.assertEqual(
            {g["name"]: g for g in self.store.groups()}["B"]["items"], {}
        )
        self.store.group_delete("B")
        self.assertEqual([g["name"] for g in self.store.groups()], ["A"])

    def test_log_and_get_action(self):
        entry = self.store.log_action(
            "remove", [self.items[0]], status="removed"
        )
        self.assertTrue(entry["id"].startswith("cart-"))
        self.assertEqual(self.store.get_action(entry["id"])["status"], "removed")
        history = self.store.history(10)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["items"][0]["cart_id"], "1001")
        self.assertTrue(self.store.actions_path.exists())
        mode = self.store.actions_path.stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_group_for_items(self):
        self.store.group_assign("A", [self.items[1]])
        mapping = self.store.group_for_items(self.items)
        self.assertEqual(mapping[item_key(self.items[1])], "A")
        self.assertNotIn(item_key(self.items[0]), mapping)


if __name__ == "__main__":
    unittest.main()
