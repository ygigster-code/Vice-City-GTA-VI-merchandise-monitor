import csv
import importlib.util
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

BOT_PATH = Path(__file__).resolve().parent / "vice_city_monitor_v8_1.py"
spec = importlib.util.spec_from_file_location("vice_city_bot", BOT_PATH)
bot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bot)

PRODUCT_URL = "https://store.rockstargames.com/merchandise/test-tee"


class MonitorTests(unittest.TestCase):
    def test_normalise_schema_stock_values(self):
        self.assertEqual(bot.normalise_availability("https://schema.org/InStock"), "in_stock")
        self.assertEqual(bot.normalise_availability("https://schema.org/OutOfStock"), "out_of_stock")
        self.assertEqual(bot.normalise_availability("PreOrder"), "preorder")
        self.assertEqual(bot.normalise_availability("BackOrder"), "backorder")
        self.assertEqual(bot.normalise_availability("OnlineOnly"), "unknown")

    def test_canonical_url_removes_tracking_query(self):
        url = bot.canonical_product_url(
            "https://store.rockstargames.com/merchandise/test-tee?utm_source=x#details"
        )
        self.assertEqual(url, PRODUCT_URL)

    def test_canonical_url_rejects_non_rockstar_host(self):
        with self.assertRaises(ValueError):
            bot.canonical_product_url("https://example.com/merchandise/test-tee")

    def test_jsonld_stock_and_price_are_extracted(self):
        html = f'''<html><head><script type="application/ld+json">
        {{"@type":"Product","name":"Test Tee","url":"{PRODUCT_URL}","offers":{{"@type":"Offer","price":"29.99","priceCurrency":"USD","availability":"https://schema.org/InStock"}}}}
        </script></head><body><main><h1>Test Tee</h1></main></body></html>'''
        result = bot.extract_product_data(html, PRODUCT_URL)
        self.assertEqual(result["availability"], "in_stock")
        self.assertEqual(result["price"], "29.99")
        self.assertEqual(result["currency"], "USD")
        self.assertIsNone(result["price_note"])

    def test_related_product_offer_does_not_override_target_product(self):
        payload = [
            {"@type": "Product", "name": "Target Tee", "url": PRODUCT_URL,
             "offers": {"@type": "Offer", "availability": "https://schema.org/InStock", "price": "29.99", "priceCurrency": "USD"}},
            {"@type": "Product", "name": "Suggested Hat", "url": "https://store.rockstargames.com/merchandise/suggested-hat",
             "offers": {"@type": "Offer", "availability": "https://schema.org/OutOfStock", "price": "19.99", "priceCurrency": "USD"}},
        ]
        html = f'<html><head><script type="application/ld+json">{json.dumps(payload)}</script></head><body><main><h1>Target Tee</h1></main></body></html>'
        result = bot.extract_product_data(html, PRODUCT_URL)
        self.assertEqual(result["availability"], "in_stock")
        self.assertEqual(result["price"], "29.99")
        self.assertEqual(result["currency"], "USD")

    def test_unknown_page_does_not_claim_out_of_stock(self):
        html = "<html><body><main><h1>Test Tee</h1><p>Product details</p></main></body></html>"
        result = bot.extract_product_data(html, PRODUCT_URL)
        self.assertEqual(result["availability"], "unknown")

    def test_variant_availability_uses_any_available_option(self):
        self.assertEqual(bot._choose_availability(["out_of_stock", "in_stock"]), "in_stock")
        self.assertEqual(bot._choose_availability(["out_of_stock", "out_of_stock"]), "out_of_stock")
        self.assertEqual(bot._choose_availability(["unknown", "preorder"]), "preorder")

    def test_listing_label_removes_badge_and_price(self):
        from bs4 import BeautifulSoup
        anchor = BeautifulSoup(
            '<a href="/merchandise/x">Vice City Manatees Jersey New $69.99</a>',
            "html.parser",
        ).a
        self.assertEqual(
            bot.clean_listing_label(anchor, "/merchandise/buy-vice-city-jersey"),
            "Vice City Manatees Jersey",
        )

    def test_general_new_arrivals_filters_non_gta_products(self):
        html = '''<html>
        <a href="/merchandise/buy-vice-city-hat">Vice City Hat</a>
        <a href="/merchandise/buy-red-dead-shirt">Red Dead Shirt</a>
        </html>'''
        result = bot.discover_candidates(html, "https://store.rockstargames.com/new-arrivals")
        self.assertEqual(list(result.values()), ["Vice City Hat"])

    def test_discovery_adds_new_product_once_and_respects_interval(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            watchlist = root / "watchlist.csv"
            state_file = root / "state.json"
            watchlist.write_text(f"name,url\nTest Tee,{PRODUCT_URL}\n", encoding="utf-8")
            old_watchlist, old_state, old_pages = bot.WATCHLIST_FILE, bot.STATE_FILE, bot.DISCOVERY_PAGES
            bot.WATCHLIST_FILE, bot.STATE_FILE = watchlist, state_file
            bot.DISCOVERY_PAGES = ("https://store.rockstargames.com/grand-theft-auto-vi-collection",)
            listing_html = '<a href="/merchandise/new-manatee-hat">New Manatee Hat New $25.00</a>'
            state = bot.default_state()
            now = bot.utc_now()
            try:
                with patch.object(bot, "get_page", return_value=listing_html) as get_page:
                    added, scan_failures, deferred_scans = bot.add_discovered_products(state, {}, now)
                    self.assertEqual(len(added), 1)
                    self.assertEqual(added[0]["name"], "New Manatee Hat")
                    self.assertEqual(scan_failures, 0)
                    self.assertEqual(deferred_scans, 0)
                    self.assertEqual(len(bot.load_watchlist()), 2)
                    # Second call one minute later should not rescan a page
                    # whose successful discovery is still inside the interval.
                    added_again, scan_failures, deferred_scans = bot.add_discovered_products(
                        state, {}, now + timedelta(minutes=1)
                    )
                    self.assertEqual(added_again, [])
                    self.assertEqual(scan_failures, 0)
                    self.assertEqual(deferred_scans, 0)
                    self.assertEqual(get_page.call_count, 1)
            finally:
                bot.WATCHLIST_FILE, bot.STATE_FILE, bot.DISCOVERY_PAGES = old_watchlist, old_state, old_pages

    def test_dedicated_gta_collection_keeps_all_merchandise_links(self):
        html = '''<html>
        <a href="/merchandise/buy-logo-cap">Logo Cap</a>
        <a href="/merchandise/buy-manatee-plush">Manatee Plush</a>
        </html>'''
        result = bot.discover_candidates(
            html,
            "https://store.rockstargames.com/grand-theft-auto-vi-collection",
        )
        self.assertEqual(len(result), 2)

    def test_load_state_migrates_legacy_root_url_map(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            path.write_text(json.dumps({PRODUCT_URL: "legacy-digest"}), encoding="utf-8")
            old = bot.STATE_FILE
            bot.STATE_FILE = path
            try:
                state = bot.load_state()
            finally:
                bot.STATE_FILE = old
        self.assertEqual(state["schema_version"], 7)
        self.assertEqual(state["products"][PRODUCT_URL]["digest"], "legacy-digest")
        self.assertEqual(state["products"][PRODUCT_URL]["availability"], "unknown")

    def test_watchlist_deduplicates_urls(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "watchlist.csv"
            path.write_text(
                "name,url\nFirst,https://store.rockstargames.com/merchandise/test-tee?x=1\n"
                "Duplicate,https://store.rockstargames.com/merchandise/test-tee\n",
                encoding="utf-8",
            )
            old = bot.WATCHLIST_FILE
            bot.WATCHLIST_FILE = path
            try:
                items = bot.load_watchlist()
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0]["name"], "First")
                self.assertEqual(items[0]["url"], PRODUCT_URL)
            finally:
                bot.WATCHLIST_FILE = old

    def test_unknown_observation_preserves_last_known_status(self):
        state = bot.default_state()
        state["products"][PRODUCT_URL] = {
            "availability": "in_stock", "price": "29.99", "currency": "USD", "variants": [],
        }
        with patch.object(bot, "save_state", lambda state: None):
            bot.compare_and_alert(state, {"name": "Test Tee", "url": PRODUCT_URL}, {
                "availability": "unknown", "price": None, "currency": None, "variants": [],
            })
        self.assertEqual(state["products"][PRODUCT_URL]["availability"], "in_stock")
        self.assertEqual(state["outbox"], [])

    def test_out_of_stock_to_in_stock_queues_restock_alert(self):
        state = bot.default_state()
        state["products"][PRODUCT_URL] = {
            "availability": "out_of_stock", "price": "29.99", "currency": "USD", "variants": [],
        }
        with patch.object(bot, "save_state", lambda state: None):
            bot.compare_and_alert(state, {"name": "Test Tee", "url": PRODUCT_URL}, {
                "availability": "in_stock", "price": "29.99", "currency": "USD", "variants": [],
            })
        self.assertTrue(any("RESTOCK" in item["content"] for item in state["outbox"]))

    def test_price_drop_includes_percentage_and_history(self):
        state = bot.default_state()
        state["products"][PRODUCT_URL] = {
            "availability": "in_stock", "price": "40.00", "currency": "GBP", "variants": [],
            "price_history": [{"price": "40.00", "currency": "GBP", "observed_at": "2026-01-01T00:00:00+00:00"}],
        }
        with patch.object(bot, "save_state", lambda state: None):
            bot.compare_and_alert(state, {"name": "Test Tee", "url": PRODUCT_URL}, {
                "availability": "in_stock", "price": "30.00", "currency": "GBP", "variants": [],
            })
        message = state["outbox"][0]["content"]
        self.assertIn("PRICE DROP", message)
        self.assertIn("25.0% lower", message)
        self.assertEqual(len(state["products"][PRODUCT_URL]["price_history"]), 2)

    def test_outbox_keeps_messages_when_discord_fails(self):
        state = bot.default_state()
        state["outbox"] = [{"content": "hello", "attempts": 0}]
        with patch.object(bot, "send_discord", side_effect=RuntimeError("offline")):
            sent = bot.deliver_outbox(state, limit=1)
        self.assertEqual(sent, 0)
        self.assertEqual(len(state["outbox"]), 1)
        self.assertEqual(state["outbox"][0]["attempts"], 1)

    def test_main_completes_a_mocked_monitor_pass_and_persists_baseline(self):
        html = f'''<html><head><script type="application/ld+json">
        {{"@type":"Product","name":"Test Tee","url":"{PRODUCT_URL}","offers":{{"@type":"Offer","price":"29.99","priceCurrency":"GBP","availability":"https://schema.org/InStock"}}}}
        </script></head><body><main><h1>Test Tee</h1></main></body></html>'''
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            watchlist = root / "watchlist.csv"
            state_file = root / "state.json"
            watchlist.write_text(f"name,url\nTest Tee,{PRODUCT_URL}\n", encoding="utf-8")
            patches = [
                patch.object(bot, "WATCHLIST_FILE", watchlist),
                patch.object(bot, "STATE_FILE", state_file),
                patch.object(bot, "WEBHOOK_URL", "https://discord.com/api/webhooks/example/token"),
                patch.object(bot, "WEBHOOK_PRIORITY_URL", "https://discord.com/api/webhooks/example/priority"),
                patch.object(bot, "WEBHOOK_IN_STOCK_URL", "https://discord.com/api/webhooks/example/instock"),
                patch.object(bot, "WEBHOOK_OUT_OF_STOCK_URL", "https://discord.com/api/webhooks/example/outofstock"),
                patch.object(bot, "WEBHOOK_STATUS_URL", "https://discord.com/api/webhooks/example/status"),
                patch.object(bot, "get_page", return_value=html),
                patch.object(bot, "add_discovered_products", return_value=([], 0, 0)),
                patch.object(bot, "refresh_fx_reference", return_value=None),
                patch.object(bot, "send_discord"),
            ]
            active = []
            try:
                for item in patches:
                    active.append(item.start())
                result = bot.main()
            finally:
                for item in reversed(patches):
                    item.stop()
            self.assertEqual(result, 0)
            saved = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["products"][PRODUCT_URL]["availability"], "in_stock")
            self.assertEqual(saved["products"][PRODUCT_URL]["price"], "29.99")
            self.assertEqual(saved["outbox"], [])


    def test_disabled_add_to_cart_button_does_not_claim_in_stock(self):
        html = "<html><body><main><h1>Test Tee</h1><button disabled>Add to cart</button></main></body></html>"
        result = bot.extract_product_data(html, PRODUCT_URL)
        self.assertEqual(result["availability"], "unknown")

    def test_enabled_add_to_cart_button_can_confirm_in_stock(self):
        html = "<html><body><main><h1>Test Tee</h1><button>Add to cart</button></main></body></html>"
        result = bot.extract_product_data(html, PRODUCT_URL)
        self.assertEqual(result["availability"], "in_stock")

    def test_generic_unavailable_text_does_not_claim_product_sold_out(self):
        html = "<html><body><main><h1>Test Tee</h1><p>Some sizes may be unavailable.</p></main></body></html>"
        result = bot.extract_product_data(html, PRODUCT_URL)
        self.assertEqual(result["availability"], "unknown")

    def test_transient_failure_uses_exponential_retry_cooldown(self):
        from datetime import datetime, timezone
        state = bot.default_state()
        now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
        error = bot.requests.ConnectionError("temporary network issue")
        with patch.object(bot, "save_state", lambda state: None):
            bot.record_failure(state, PRODUCT_URL, "Test Tee", error, now)
            self.assertTrue(bot.failure_is_in_cooldown(state, PRODUCT_URL, now + timedelta(minutes=4)))
            bot.record_failure(state, PRODUCT_URL, "Test Tee", error, now + timedelta(minutes=5))
        self.assertEqual(state["errors"][PRODUCT_URL]["count"], 2)
        self.assertEqual(state["errors"][PRODUCT_URL]["backoff_minutes"], 10)

    def test_access_denial_uses_longer_cooldown(self):
        from datetime import datetime, timezone
        state = bot.default_state()
        now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
        with patch.object(bot, "save_state", lambda state: None):
            bot.record_failure(
                state, PRODUCT_URL, "Test Tee",
                bot.StoreAccessError("Rockstar returned HTTP 403"), now,
            )
        self.assertEqual(state["errors"][PRODUCT_URL]["backoff_minutes"], 60)
        self.assertTrue(bot.failure_is_in_cooldown(
            state, PRODUCT_URL, now + timedelta(minutes=59)
        ))

    def test_full_notification_outbox_does_not_discard_old_messages(self):
        state = bot.default_state()
        state["outbox"] = [{"content": f"message-{i}"} for i in range(bot.MAX_OUTBOX_MESSAGES)]
        with patch.object(bot, "save_state", lambda state: None):
            with self.assertRaises(RuntimeError):
                bot.queue_discord(state, "important restock alert")
        self.assertEqual(len(state["outbox"]), bot.MAX_OUTBOX_MESSAGES)
        self.assertEqual(state["outbox"][0]["content"], "message-0")


    def test_failed_outbox_message_waits_before_retrying_again(self):
        state = bot.default_state()
        state["outbox"] = [{"content": "important alert", "attempts": 0}]
        with patch.object(bot, "send_discord", side_effect=RuntimeError("offline")) as sender:
            first = bot.deliver_outbox(state, limit=1)
            second = bot.deliver_outbox(state, limit=1)
        self.assertEqual(first, 0)
        self.assertEqual(second, 0)
        self.assertEqual(sender.call_count, 1)
        self.assertEqual(state["outbox"][0]["attempts"], 1)
        self.assertIn("next_attempt_at", state["outbox"][0])

    def test_failed_catalogue_scan_enters_retry_cooldown(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            watchlist = root / "watchlist.csv"
            watchlist.write_text(f"name,url\nTest Tee,{PRODUCT_URL}\n", encoding="utf-8")
            old_watchlist, old_pages = bot.WATCHLIST_FILE, bot.DISCOVERY_PAGES
            bot.WATCHLIST_FILE = watchlist
            bot.DISCOVERY_PAGES = ("https://store.rockstargames.com/grand-theft-auto-vi-collection",)
            state = bot.default_state()
            now = bot.utc_now()
            try:
                with patch.object(bot, "get_page", side_effect=bot.requests.ConnectionError("offline")) as getter, \
                     patch.object(bot, "save_state", lambda state: None):
                    first = bot.add_discovered_products(state, {}, now)
                    second = bot.add_discovered_products(state, {}, now + timedelta(minutes=1))
                self.assertEqual(first, ([], 1, 0))
                self.assertEqual(second, ([], 0, 1))
                self.assertEqual(getter.call_count, 1)
            finally:
                bot.WATCHLIST_FILE, bot.DISCOVERY_PAGES = old_watchlist, old_pages


    def test_price_change_without_matching_currency_does_not_claim_percentage(self):
        state = bot.default_state()
        state["products"][PRODUCT_URL] = {
            "availability": "in_stock", "price": "40.00", "currency": None, "variants": [],
            "price_history": [{"price": "40.00", "currency": None, "observed_at": "2026-01-01T00:00:00+00:00"}],
        }
        with patch.object(bot, "save_state", lambda state: None):
            bot.compare_and_alert(state, {"name": "Test Tee", "url": PRODUCT_URL}, {
                "availability": "in_stock", "price": "30.00", "currency": "GBP", "variants": [],
            })
        message = state["outbox"][0]["content"]
        self.assertIn("PRICE CHANGE (currency not confirmed/comparable)", message)
        self.assertNotIn("% lower", message)

    def test_malformed_legacy_price_does_not_crash_comparison(self):
        state = bot.default_state()
        state["products"][PRODUCT_URL] = {
            "availability": "in_stock", "price": "not-a-price", "currency": "GBP", "variants": [],
        }
        with patch.object(bot, "save_state", lambda state: None):
            bot.compare_and_alert(state, {"name": "Test Tee", "url": PRODUCT_URL}, {
                "availability": "in_stock", "price": "30.00", "currency": "GBP", "variants": [],
            })
        self.assertTrue(state["products"][PRODUCT_URL])
        self.assertTrue(state["outbox"])


    def test_load_state_discards_only_malformed_outbox_entries(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            path.write_text(json.dumps({
                "schema_version": 4,
                "products": {},
                "outbox": ["bad-entry", {"content": "keep this notification", "attempts": 1}],
            }), encoding="utf-8")
            old = bot.STATE_FILE
            bot.STATE_FILE = path
            try:
                state = bot.load_state()
            finally:
                bot.STATE_FILE = old
        self.assertEqual(state["schema_version"], 7)
        self.assertEqual(len(state["outbox"]), 1)
        self.assertEqual(state["outbox"][0]["content"], "keep this notification")


    def test_priority_watchlist_urls_are_marked_priority_without_changing_csv(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "watchlist.csv"
            path.write_text(
                "name,url\n" + "Priority Tee," + next(iter(sorted(bot.DEFAULT_PRIORITY_URLS))) + "\n",
                encoding="utf-8",
            )
            old = bot.WATCHLIST_FILE
            bot.WATCHLIST_FILE = path
            try:
                items = bot.load_watchlist()
            finally:
                bot.WATCHLIST_FILE = old
        self.assertTrue(items[0]["priority"])

    def test_priority_product_routes_every_change_to_priority_channel(self):
        priority_url = next(iter(sorted(bot.DEFAULT_PRIORITY_URLS)))
        state = bot.default_state()
        state["products"][priority_url] = {
            "availability": "out_of_stock", "price": "39.99", "currency": "GBP", "variants": [],
        }
        item = {"name": "Priority Item", "url": priority_url, "priority": True}
        with patch.object(bot, "save_state", lambda state: None):
            bot.compare_and_alert(state, item, {
                "availability": "in_stock", "price": "39.99", "currency": "GBP", "variants": [],
            })
        queued = state["outbox"][-1]
        self.assertEqual(queued["route"], "priority")
        self.assertEqual(queued["payload"]["embeds"][0]["color"], bot.EVENT_COLORS["restock"])

    def test_catalogue_restock_routes_to_in_stock_channel(self):
        state = bot.default_state()
        state["products"][PRODUCT_URL] = {
            "availability": "out_of_stock", "price": "29.99", "currency": "GBP", "variants": [],
        }
        with patch.object(bot, "save_state", lambda state: None):
            bot.compare_and_alert(state, {"name": "Catalogue Tee", "url": PRODUCT_URL, "priority": False}, {
                "availability": "in_stock", "price": "29.99", "currency": "GBP", "variants": [],
            })
        self.assertEqual(state["outbox"][-1]["route"], "in_stock")
        self.assertEqual(state["outbox"][-1]["payload"]["embeds"][0]["color"], bot.EVENT_COLORS["in_stock"])

    def test_catalogue_sold_out_transition_routes_to_out_of_stock(self):
        state = bot.default_state()
        state["products"][PRODUCT_URL] = {
            "availability": "in_stock", "price": "29.99", "currency": "GBP", "variants": [],
        }
        with patch.object(bot, "save_state", lambda state: None):
            bot.compare_and_alert(state, {"name": "Catalogue Tee", "url": PRODUCT_URL, "priority": False}, {
                "availability": "out_of_stock", "price": "29.99", "currency": "GBP", "variants": [],
            })
        self.assertEqual(state["outbox"][-1]["route"], "out_of_stock")
        self.assertEqual(state["outbox"][-1]["payload"]["embeds"][0]["color"], bot.EVENT_COLORS["out_of_stock"])

    def test_new_listing_baseline_does_not_route_as_sold_out(self):
        route, title, color = bot.choose_notification_route(
            {"name": "New Tee", "url": PRODUCT_URL, "priority": False},
            "out_of_stock", "unknown", [],
        )
        self.assertEqual(route, "status")

    def test_legacy_outbox_entry_defaults_to_status_route(self):
        state = bot.default_state()
        state["outbox"] = [{"content": "legacy notification", "attempts": 0}]
        with patch.object(bot, "send_discord") as sender:
            sent = bot.deliver_outbox(state, limit=1)
        self.assertEqual(sent, 1)
        args = sender.call_args.args
        self.assertEqual(args[0], "status")

    def test_webhook_validation_requires_all_routed_channels(self):
        with patch.object(bot, "WEBHOOK_PRIORITY_URL", ""), \
             patch.object(bot, "WEBHOOK_IN_STOCK_URL", ""), \
             patch.object(bot, "WEBHOOK_STATUS_URL", ""):
            with self.assertRaisesRegex(RuntimeError, "DISCORD_WEBHOOK_PRIORITY"):
                bot.validate_webhook()


    def test_unknown_to_out_of_stock_routes_to_status_not_out_of_stock(self):
        state = bot.default_state()
        state["products"][PRODUCT_URL] = {
            "availability": "unknown", "price": "29.99", "currency": "GBP", "variants": [],
        }
        with patch.object(bot, "save_state", lambda state: None):
            bot.compare_and_alert(state, {"name": "Catalogue Tee", "url": PRODUCT_URL, "priority": False}, {
                "availability": "out_of_stock", "price": "29.99", "currency": "GBP", "variants": [],
            })
        self.assertEqual(state["outbox"][-1]["route"], "status")

    def test_non_priority_variant_loss_does_not_claim_whole_product_sold_out(self):
        route, _, _ = bot.choose_notification_route(
            {"name": "Catalogue Tee", "url": PRODUCT_URL, "priority": False},
            "in_stock", "in_stock", ["OPTIONS NOW UNAVAILABLE: Large"],
        )
        self.assertEqual(route, "status")

    def test_preorder_does_not_go_to_in_stock_channel(self):
        route, _, _ = bot.choose_notification_route(
            {"name": "Catalogue Tee", "url": PRODUCT_URL, "priority": False},
            "preorder", "out_of_stock", ["PRE-ORDER AVAILABLE"],
        )
        self.assertEqual(route, "status")

    def test_outbox_payload_keeps_route_and_colour_on_retry(self):
        state = bot.default_state()
        with patch.object(bot, "save_state", lambda state: None):
            bot.queue_discord(
                state, "restock message", route="in_stock",
                title="RESTOCK", color=bot.EVENT_COLORS["in_stock"], url=PRODUCT_URL,
            )
        queued = state["outbox"][0]
        self.assertEqual(queued["route"], "in_stock")
        self.assertEqual(queued["payload"]["embeds"][0]["color"], bot.EVENT_COLORS["in_stock"])
        self.assertEqual(queued["payload"]["embeds"][0]["url"], PRODUCT_URL)

    def test_recovery_message_routes_to_status_with_green_embed(self):
        state = bot.default_state()
        state["errors"][PRODUCT_URL] = {"fingerprint": "old", "count": 1}
        with patch.object(bot, "save_state", lambda state: None):
            bot.clear_failure(state, PRODUCT_URL, "Test Tee")
        queued = state["outbox"][-1]
        self.assertEqual(queued["route"], "status")
        self.assertEqual(queued["payload"]["embeds"][0]["color"], bot.EVENT_COLORS["recovery"])

    def test_send_discord_uses_webhook_for_selected_route_and_embeds(self):
        class FakeResponse:
            status_code = 204
            def raise_for_status(self):
                return None
        payload = bot._discord_payload("A confirmed restock", "in_stock", title="RESTOCK")
        with patch.object(bot, "WEBHOOK_IN_STOCK_URL", "https://discord.com/api/webhooks/example/in-stock"), \
             patch.object(bot.session, "post", return_value=FakeResponse()) as post:
            bot.send_discord("in_stock", payload)
        self.assertEqual(post.call_args.args[0], "https://discord.com/api/webhooks/example/in-stock")
        self.assertIn("embeds", post.call_args.kwargs["json"])
        self.assertEqual(post.call_args.kwargs["json"]["embeds"][0]["title"], "RESTOCK")
        self.assertEqual(post.call_args.kwargs["json"]["username"], "VICE CITY INTELLIGENCE")


    def test_gbp_price_is_selected_when_page_exposes_uk_offer(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup("<html><body><main>£65.00</main></body></html>", "html.parser")
        price, currency = bot.extract_price_currency(
            soup,
            [
                {"price": "69.99", "priceCurrency": "USD"},
                {"price": "65.00", "priceCurrency": "GBP"},
            ],
            "£65.00",
        )
        self.assertEqual(price, "65.00")
        self.assertEqual(currency, "GBP")

    def test_usd_source_price_is_preserved_as_usd(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup("<html><body><main>$69.99</main></body></html>", "html.parser")
        price, currency = bot.extract_price_currency(
            soup,
            [{"price": "69.99", "priceCurrency": "USD"}],
            "$69.99",
        )
        self.assertEqual(price, "69.99")
        self.assertEqual(currency, "USD")

    def test_product_open_graph_image_is_extracted(self):
        html = f'''<html><head>
        <meta property="og:title" content="Test Tee">
        <meta property="og:image" content="https://images.ctfassets.net/store/test-tee.webp">
        </head><body><main><h1>Test Tee</h1></main></body></html>'''
        result = bot.extract_product_data(html, PRODUCT_URL)
        self.assertEqual(
            result["image_url"],
            "https://images.ctfassets.net/store/test-tee.webp",
        )

    def test_product_jsonld_image_is_extracted(self):
        html = f'''<html><head><script type="application/ld+json">
        {json.dumps({"@type": "Product", "name": "Test Tee", "url": PRODUCT_URL,
                     "image": ["https://images.ctfassets.net/store/test-tee-front.webp"]})}
        </script></head><body><main><h1>Test Tee</h1></main></body></html>'''
        result = bot.extract_product_data(html, PRODUCT_URL)
        self.assertEqual(
            result["image_url"],
            "https://images.ctfassets.net/store/test-tee-front.webp",
        )

    def test_discord_payload_uses_small_thumbnail_not_full_image(self):
        image_url = "https://images.ctfassets.net/store/test-tee-front.webp"
        payload = bot._discord_payload(
            "Restock confirmed", "in_stock", title="RESTOCK", url=PRODUCT_URL,
            image_url=image_url,
        )
        embed = payload["embeds"][0]
        self.assertEqual(embed["thumbnail"], {"url": image_url})
        self.assertNotIn("image", embed)

    def test_untrusted_image_host_is_not_added_to_discord_embed(self):
        payload = bot._discord_payload(
            "Restock confirmed", "in_stock", title="RESTOCK", url=PRODUCT_URL,
            image_url="https://not-rockstar.example/fake.png",
        )
        self.assertNotIn("thumbnail", payload["embeds"][0])

    def test_existing_usd_price_history_is_preserved_as_original_currency(self):
        state = bot.default_state()
        state["products"][PRODUCT_URL] = {
            "availability": "out_of_stock",
            "price": "29.99",
            "currency": "USD",
            "price_history": [{"price": "29.99", "currency": "USD", "observed_at": "2026-12-10T00:00:00+00:00"}],
            "variants": [],
        }
        with patch.object(bot, "save_state", lambda state: None):
            bot.compare_and_alert(
                state,
                {"name": "Test Tee", "url": PRODUCT_URL},
                {"availability": "in_stock", "price": None, "currency": None,
                 "price_note": "Price not reliably exposed on this check.",
                 "image_url": None, "variants": []},
            )
        current = state["products"][PRODUCT_URL]
        self.assertIsNone(current["price"])
        self.assertIsNone(current["currency"])
        self.assertIn("USD", current["price_history"][0]["currency"])
        self.assertEqual(state["outbox"][-1]["route"], "in_stock")

    def test_stock_alert_keeps_product_thumbnail_in_outbox(self):
        state = bot.default_state()
        state["products"][PRODUCT_URL] = {
            "availability": "out_of_stock", "price": "65.00", "currency": "GBP",
            "image_url": "https://images.ctfassets.net/store/test-tee-front.webp",
            "variants": [],
        }
        with patch.object(bot, "save_state", lambda state: None):
            bot.compare_and_alert(
                state,
                {"name": "Test Tee", "url": PRODUCT_URL},
                {"availability": "in_stock", "price": "65.00", "currency": "GBP",
                 "image_url": "https://images.ctfassets.net/store/test-tee-front.webp", "variants": []},
            )
        self.assertEqual(
            state["outbox"][-1]["payload"]["embeds"][0]["thumbnail"]["url"],
            "https://images.ctfassets.net/store/test-tee-front.webp",
        )



    def _test_fx_reference(self, rate="0.7500", rate_date=None):
        from datetime import date
        return {
            "base": "USD",
            "quote": "GBP",
            "rate": rate,
            "date": rate_date or date.today().isoformat(),
            "fetched_at": bot.utc_iso(),
            "source": "Frankfurter",
        }

    def test_usd_price_displays_original_usd_and_approximate_gbp(self):
        display = bot.format_price("29.99", "USD", self._test_fx_reference("0.7500"))
        self.assertIn("US$29.99", display)
        self.assertIn("UK estimate: **£22.49**", display)
        self.assertIn("reference rate", display)

    def test_gbp_price_displays_original_gbp_and_uk_estimate_without_usd_conversion(self):
        display = bot.format_price("65.00", "GBP", self._test_fx_reference("0.8000"))
        self.assertIn("£65.00", display)
        self.assertIn("UK estimate: **£65.00**", display)
        self.assertNotIn("US$", display)

    def test_missing_fx_rate_keeps_original_currency_visible(self):
        usd = bot.format_price("29.99", "USD", None)
        gbp = bot.format_price("65.00", "GBP", None)
        self.assertIn("US$29.99", usd)
        self.assertIn("UK estimate temporarily unavailable", usd)
        self.assertIn("£65.00", gbp)
        self.assertIn("UK estimate: **£65.00**", gbp)
        self.assertNotIn("USD", gbp)

    def test_fx_refresh_fetches_and_caches_dated_usd_gbp_rate(self):
        class FakeResponse:
            def raise_for_status(self):
                return None
            def json(self):
                from datetime import date
                return {
                    "base": "USD", "quote": "GBP",
                    "rate": 0.7812, "date": date.today().isoformat(),
                }
        state = bot.default_state()
        with patch.object(bot.session, "get", return_value=FakeResponse()) as get:
            result = bot.refresh_fx_reference(state)
        self.assertEqual(result["base"], "USD")
        self.assertEqual(result["quote"], "GBP")
        self.assertEqual(result["rate"], "0.7812")
        self.assertEqual(state["fx_reference"], result)
        get.assert_called_once()

    def test_fx_refresh_uses_fresh_cache_without_network_call(self):
        state = bot.default_state()
        state["fx_reference"] = self._test_fx_reference("0.7500")
        with patch.object(bot.session, "get") as get:
            result = bot.refresh_fx_reference(state)
        self.assertEqual(result["rate"], "0.7500")
        get.assert_not_called()

    def test_fx_refresh_falls_back_to_recent_cache_when_api_fails(self):
        state = bot.default_state()
        state["fx_reference"] = self._test_fx_reference("0.7500")
        state["fx_reference"]["fetched_at"] = "2026-12-01T00:00:00+00:00"
        with patch.object(bot.session, "get", side_effect=bot.requests.ConnectionError("offline")):
            result = bot.refresh_fx_reference(state)
        self.assertEqual(result["rate"], "0.7500")
        self.assertIsNotNone(state["fx_retry_after"])

    def test_fx_refresh_does_not_use_expired_cache_as_current(self):
        state = bot.default_state()
        state["fx_reference"] = self._test_fx_reference("0.7500", "2026-11-01")
        state["fx_reference"]["fetched_at"] = "2026-11-01T00:00:00+00:00"
        with patch.object(bot.session, "get", side_effect=bot.requests.ConnectionError("offline")):
            result = bot.refresh_fx_reference(state)
        self.assertIsNone(result)
        self.assertIsNone(state["fx_reference"])

    def test_price_drop_compares_original_usd_not_converted_gbp(self):
        state = bot.default_state()
        state["fx_reference"] = self._test_fx_reference("0.7500")
        state["products"][PRODUCT_URL] = {
            "availability": "in_stock", "price": "40.00", "currency": "USD",
            "variants": [], "price_history": [],
        }
        with patch.object(bot, "save_state", lambda state: None):
            bot.compare_and_alert(
                state,
                {"name": "Test Tee", "url": PRODUCT_URL},
                {"availability": "in_stock", "price": "30.00", "currency": "USD", "variants": []},
            )
        message = state["outbox"][0]["content"]
        self.assertIn("PRICE DROP (measured in USD)", message)
        self.assertIn("25.0% lower", message)
        self.assertIn("US$40.00", message)
        self.assertIn("US$30.00", message)
        self.assertIn("UK estimate: **£22.50**", message)

    def test_currency_change_does_not_create_false_percentage_price_drop(self):
        state = bot.default_state()
        state["fx_reference"] = self._test_fx_reference("0.7500")
        state["products"][PRODUCT_URL] = {
            "availability": "in_stock", "price": "40.00", "currency": "USD",
            "variants": [], "price_history": [],
        }
        with patch.object(bot, "save_state", lambda state: None):
            bot.compare_and_alert(
                state,
                {"name": "Test Tee", "url": PRODUCT_URL},
                {"availability": "in_stock", "price": "30.00", "currency": "GBP", "variants": []},
            )
        message = state["outbox"][0]["content"]
        self.assertIn("currency not confirmed/comparable", message)
        self.assertNotIn("% lower", message)

    def test_source_usd_is_saved_not_the_converted_gbp_estimate(self):
        state = bot.default_state()
        state["fx_reference"] = self._test_fx_reference("0.7500")
        with patch.object(bot, "save_state", lambda state: None):
            bot.compare_and_alert(
                state,
                {"name": "Test Tee", "url": PRODUCT_URL},
                {"availability": "in_stock", "price": "29.99", "currency": "USD", "variants": []},
            )
        saved = state["products"][PRODUCT_URL]
        self.assertEqual(saved["price"], "29.99")
        self.assertEqual(saved["currency"], "USD")
        self.assertNotEqual(saved["price"], "22.49")

    def test_visible_usd_and_gbp_page_price_prefers_visible_region(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup("<html><body><main>US$69.99</main></body></html>", "html.parser")
        price, currency = bot.extract_price_currency(
            soup,
            [
                {"price": "69.99", "priceCurrency": "USD"},
                {"price": "65.00", "priceCurrency": "GBP"},
            ],
            "US$69.99",
        )
        self.assertEqual((price, currency), ("69.99", "USD"))

    def test_ambiguous_multi_currency_price_without_visible_selection_is_not_guessed(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup("<html><body><main>Choose your region</main></body></html>", "html.parser")
        price, currency = bot.extract_price_currency(
            soup,
            [
                {"price": "69.99", "priceCurrency": "USD"},
                {"price": "65.00", "priceCurrency": "GBP"},
            ],
            "Choose your region",
        )
        self.assertIsNone(price)
        self.assertIsNone(currency)


if __name__ == "__main__":
    unittest.main(verbosity=2)
