import csv
import importlib.util
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

BOT_PATH = Path(__file__).resolve().parents[1] / "bot.py"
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
        self.assertEqual(state["schema_version"], 5)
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
                patch.object(bot, "get_page", return_value=html),
                patch.object(bot, "add_discovered_products", return_value=([], 0, 0)),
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
        self.assertIn("currency not confirmed/comparable", message)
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
        self.assertEqual(state["schema_version"], 5)
        self.assertEqual(len(state["outbox"]), 1)
        self.assertEqual(state["outbox"][0]["content"], "keep this notification")


if __name__ == "__main__":
    unittest.main(verbosity=2)
