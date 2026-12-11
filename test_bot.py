import csv
import importlib.util
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

BOT_PATH = Path(__file__).resolve().parent / "bot.py"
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
