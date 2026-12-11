"""Offline unit tests for the Vice City Merch Monitor.

All tests use local HTML, temporary files, or mocked HTTP. No live store or
Discord requests are made by this test suite.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup

import bot

PRODUCT_URL = "https://store.rockstargames.com/merchandise/test-tee"


def product_html(availability="https://schema.org/InStock", price="29.99", currency="USD", url=PRODUCT_URL):
    offer = {"@type": "Offer", "availability": availability, "price": price, "priceCurrency": currency}
    product = {"@type": "Product", "name": "Test Tee", "url": url, "offers": offer}
    return f'<html><head><script type="application/ld+json">{json.dumps(product)}</script></head><body><main><h1>Test Tee</h1></main></body></html>'


class CanonicalUrlTests(unittest.TestCase):
    def test_01_canonical_url_removes_tracking_query(self):
        value = bot.canonical_product_url(PRODUCT_URL + "?utm_source=x#details")
        self.assertEqual(value, PRODUCT_URL)

    def test_02_canonical_url_rejects_non_rockstar_host(self):
        with self.assertRaises(ValueError):
            bot.canonical_product_url("https://example.com/merchandise/test-tee")

    def test_03_canonical_url_rejects_non_merchandise_page(self):
        with self.assertRaises(ValueError):
            bot.canonical_product_url("https://store.rockstargames.com/new-arrivals")

    def test_04_canonical_url_removes_fragment(self):
        self.assertEqual(bot.canonical_product_url(PRODUCT_URL + "#size"), PRODUCT_URL)

    def test_05_canonical_url_normalises_host_and_scheme(self):
        value = bot.canonical_product_url("http://STORE.ROCKSTARGAMES.COM/merchandise/test-tee")
        self.assertEqual(value, PRODUCT_URL)

    def test_06_canonical_url_rejects_ftp(self):
        with self.assertRaises(ValueError):
            bot.canonical_product_url("ftp://store.rockstargames.com/merchandise/test-tee")

    def test_07_canonical_url_keeps_non_tracking_variant_query(self):
        value = bot.canonical_product_url(PRODUCT_URL + "?variant=large")
        self.assertIn("variant=large", value)

    def test_08_canonical_url_rejects_merchandise_index(self):
        with self.assertRaises(ValueError):
            bot.canonical_product_url("https://store.rockstargames.com/merchandise")


class AvailabilityTests(unittest.TestCase):
    def test_09_normalise_schema_in_stock(self):
        self.assertEqual(bot.normalise_availability("https://schema.org/InStock"), "in_stock")

    def test_10_normalise_schema_out_of_stock(self):
        self.assertEqual(bot.normalise_availability("https://schema.org/OutOfStock"), "out_of_stock")

    def test_11_normalise_preorder(self):
        self.assertEqual(bot.normalise_availability("PreOrder"), "preorder")

    def test_12_normalise_backorder(self):
        self.assertEqual(bot.normalise_availability("BackOrder"), "backorder")

    def test_13_normalise_online_only_is_unknown(self):
        self.assertEqual(bot.normalise_availability("OnlineOnly"), "unknown")

    def test_14_normalise_is_case_insensitive(self):
        self.assertEqual(bot.normalise_availability("https://schema.org/INstock"), "in_stock")

    def test_15_choose_availability_uses_any_available_option(self):
        self.assertEqual(bot._choose_availability(["out_of_stock", "in_stock"]), "in_stock")

    def test_16_choose_availability_out_when_all_options_out(self):
        self.assertEqual(bot._choose_availability(["out_of_stock", "out_of_stock"]), "out_of_stock")

    def test_17_choose_availability_prefers_preorder_to_unknown(self):
        self.assertEqual(bot._choose_availability(["unknown", "preorder"]), "preorder")

    def test_18_choose_availability_does_not_infer_out_from_unknown_variant(self):
        self.assertEqual(bot._choose_availability(["out_of_stock", "unknown"]), "unknown")


class ProductExtractionTests(unittest.TestCase):
    def test_19_jsonld_stock_and_price_are_extracted(self):
        result = bot.extract_product_data(product_html(), PRODUCT_URL)
