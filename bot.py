"""Vice City Merch Monitor.

A public-page monitor for official Rockstar Store GTA VI merchandise.
Checks watched product pages on every GitHub Actions run, periodically scans
Rockstar catalogue pages for new listings, tracks reliable stock/price/variant
signals, and delivers durable Discord webhook notifications.

The monitor respects robots.txt and stops on HTTP 401/403/429. It does not
execute page JavaScript, bypass access controls, or make purchases.
"""
from __future__ import annotations

import csv
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import StringIO
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# Configuration. Invalid values fail clearly rather than silently weakening
# the monitor or creating unexpectedly aggressive request behaviour.
# ---------------------------------------------------------------------------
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


# One webhook per Discord channel. The existing DISCORD_WEBHOOK_URL remains
# the fallback for #out-of-stock so the user's current webhook keeps working.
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

ROUTE_DEFAULT_COLORS = {
    "priority": 0x9B59B6,      # purple identity for the personal watchlist
    "in_stock": 0x2ECC71,     # green
    "out_of_stock": 0xE74C3C, # red
    "status": 0x3498DB,       # blue
}
EVENT_COLORS = {
    "restock": 0x2ECC71,
    "in_stock": 0x2ECC71,
    "out_of_stock": 0xE74C3C,
    "price_drop": 0xF1C40F,
    "price_increase": 0xE67E22,
    "discovery": 0x3498DB,
    "error": 0xE67E22,
    "recovery": 0x2ECC71,
    "health": 0x95A5A6,
    "unknown": 0x9B59B6,
    "preorder": 0xF1C40F,
    "backorder": 0xE67E22,
}
