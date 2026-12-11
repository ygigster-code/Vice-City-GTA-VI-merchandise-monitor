"""Vice City Merch Monitor.

A polite monitor for publicly accessible Rockstar Store merchandise pages.
It reads product pages and catalogue links without browser automation, login,
CAPTCHA bypass, cart actions, or purchases. Unknown page data is never treated
as proof that an item is out of stock.
"""
from __future__ import annotations

import csv
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

ROOT = Path(__file__).resolve().parent
WATCHLIST_FILE = ROOT / "watchlist.csv"
STATE_FILE = ROOT / "state.json"
USER_AGENT = "ViceCityMerchMonitor/8.1 (+public-page-monitor; respectful-rate-limits)"
STORE_HOST = "store.rockstargames.com"
FX_URL = "https://api.frankfurter.dev/v2/rate/usd/gbp"


def env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer.") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"Environment variable {name} must be between {minimum} and {maximum}.")
    return value


def env_float(name: str, default: float, minimum: float, maximum: float) -> float:
    raw = os.getenv(name, str(default)).strip()
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be a number.") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"Environment variable {name} must be between {minimum} and {maximum}.")
    return value


WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
WEBHOOK_PRIORITY_URL = os.getenv("DISCORD_WEBHOOK_PRIORITY", "").strip()
WEBHOOK_IN_STOCK_URL = os.getenv("DISCORD_WEBHOOK_IN_STOCK", "").strip()
WEBHOOK_OUT_OF_STOCK_URL = os.getenv("DISCORD_WEBHOOK_OUT_OF_STOCK", "").strip() or WEBHOOK_URL
WEBHOOK_STATUS_URL = os.getenv("DISCORD_WEBHOOK_STATUS", "").strip()
WEBHOOKS = {
    "priority": WEBHOOK_PRIORITY_URL,
    "in_stock": WEBHOOK_IN_STOCK_URL,
    "out_of_stock": WEBHOOK_OUT_OF_STOCK_URL,
    "status": WEBHOOK_STATUS_URL,
}
ROUTE_DEFAULT_COLORS = {"priority": 0x9B59B6, "in_stock": 0x2ECC71, "out_of_stock": 0xE74C3C, "status": 0x3498DB}
EVENT_COLORS = {
    "restock": 0x2ECC71, "in_stock": 0x2ECC71, "out_of_stock": 0xE74C3C,
    "price_drop": 0xF1C40F, "price_increase": 0xE67E22, "discovery": 0x3498DB,
    "error": 0xE67E22, "recovery": 0x2ECC71, "health": 0x95A5A6,
    "unknown": 0x9B59B6, "preorder": 0xF1C40F, "backorder": 0xE67E22,
    "baseline": 0x3498DB,
}

DISCOVERY_INTERVAL_MINUTES = env_int("DISCOVERY_INTERVAL_MINUTES", 30, 5, 1440)
HEARTBEAT_INTERVAL_MINUTES = env_int("HEARTBEAT_INTERVAL_MINUTES", 60, 5, 10080)
MIN_REQUEST_INTERVAL_SECONDS = env_float("MIN_REQUEST_INTERVAL_SECONDS", 0.75, 0.25, 60.0)
MAX_NOTIFICATIONS_PER_RUN = env_int("MAX_NOTIFICATIONS_PER_RUN", 10, 1, 100)
MAX_ATTEMPTS = env_int("MAX_ATTEMPTS", 3, 1, 8)
REQUEST_TIMEOUT = env_int("REQUEST_TIMEOUT", 20, 5, 120)
TRANSIENT_FAILURE_BASE_MINUTES = env_int("TRANSIENT_FAILURE_BASE_MINUTES", 5, 1, 120)
RESTRICTED_FAILURE_BASE_MINUTES = env_int("RESTRICTED_FAILURE_BASE_MINUTES", 60, 5, 1440)
MAX_FAILURE_BACKOFF_MINUTES = env_int("MAX_FAILURE_BACKOFF_MINUTES", 360, 5, 10080)
FX_CACHE_HOURS = 24
FX_MAX_STALE_DAYS = 7

PRIORITY_PRODUCT_URLS = {
    "https://store.rockstargames.com/merchandise/buy-vice-city-manatees-football-jersey",
    "https://store.rockstargames.com/merchandise/buy-vice-city-manatees-snapback-hat",
    "https://store.rockstargames.com/merchandise/buy-white-grand-theft-auto-vi-macca-the-gator-tee",
