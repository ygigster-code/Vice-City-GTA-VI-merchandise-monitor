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

DEFAULT_PRIORITY_URLS = {
    "https://store.rockstargames.com/merchandise/buy-vice-city-manatees-football-jersey",
    "https://store.rockstargames.com/merchandise/buy-vice-city-manatees-snapback-hat",
    "https://store.rockstargames.com/merchandise/buy-white-grand-theft-auto-vi-macca-the-gator-tee",
}
PRIORITY_PRODUCT_URLS = {
    url.strip() for url in os.getenv("PRIORITY_PRODUCT_URLS", "").split(";") if url.strip()
} or DEFAULT_PRIORITY_URLS

WATCHLIST_FILE = Path(os.getenv("WATCHLIST_FILE", "watchlist.csv"))
STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))
USER_AGENT = os.getenv(
    "MONITOR_USER_AGENT",
    "ViceCityMerchMonitor/6.0 (personal public-page monitor; respects robots.txt)",
).strip()
REQUEST_TIMEOUT = env_int("REQUEST_TIMEOUT", 20, 5, 60)
MAX_ATTEMPTS = env_int("MAX_ATTEMPTS", 3, 1, 5)
DISCOVERY_INTERVAL_MINUTES = env_int("DISCOVERY_INTERVAL_MINUTES", 30, 5, 1440)
HEARTBEAT_INTERVAL_MINUTES = env_int("HEARTBEAT_INTERVAL_MINUTES", 60, 15, 1440)
MIN_REQUEST_INTERVAL_SECONDS = env_float("MIN_REQUEST_INTERVAL_SECONDS", 0.75, 0.25, 10.0)
MAX_OUTBOX_MESSAGES = env_int("MAX_OUTBOX_MESSAGES", 250, 20, 1000)
MAX_NOTIFICATIONS_PER_RUN = env_int("MAX_NOTIFICATIONS_PER_RUN", 10, 1, 50)
# Failures back off instead of repeatedly hitting pages that are timing out or blocking requests.
TRANSIENT_FAILURE_BASE_MINUTES = env_int("TRANSIENT_FAILURE_BASE_MINUTES", 5, 1, 60)
RESTRICTED_FAILURE_BASE_MINUTES = env_int("RESTRICTED_FAILURE_BASE_MINUTES", 60, 15, 360)
MAX_FAILURE_BACKOFF_MINUTES = env_int("MAX_FAILURE_BACKOFF_MINUTES", 360, 30, 1440)
ALERT_ON_PAGE_TEXT_CHANGES = os.getenv("ALERT_ON_PAGE_TEXT_CHANGES", "false").lower() == "true"
FORCE_DISCOVERY = os.getenv("FORCE_DISCOVERY", "false").lower() == "true"
SEND_DISCORD_TEST = os.getenv("SEND_DISCORD_TEST", "false").lower() == "true"

# UK estimate display is informational only. The actual Rockstar price and
# source currency remain the source of truth for state/history/price alerts.
# Only USD source prices require conversion; GBP source prices are already GBP.
FX_RATE_URL = "https://api.frankfurter.dev/v2/rate/usd/gbp"
FX_CACHE_HOURS = env_int("FX_CACHE_HOURS", 24, 1, 72)
FX_MAX_STALE_DAYS = env_int("FX_MAX_STALE_DAYS", 7, 1, 30)

# The first page is the dedicated GTA VI collection. New Arrivals is the
# current general catalogue; it is filtered to GTA VI/Vice City-related links.
# The legacy GTA VI arrivals page is retained as a secondary discovery source.
DISCOVERY_PAGES = (
    "https://store.rockstargames.com/grand-theft-auto-vi-collection",
    "https://store.rockstargames.com/new-arrivals",
    "https://store.rockstargames.com/gta-new-arrivals",
)

GTA_VI_TERMS = (
    "grand theft auto vi", "grand-theft-auto-vi", "gta vi", "gta-vi",
    "gta 6", "gta-6", "vice city", "vice-city", "vice beach", "vice-beach",
    "manatee", "macca", "leonida", "goodtime state", "goodtime-state",
    "i heart vc", "i-heart-vc", "chunkee", "local legends", "local-legends",
    "golden bear", "golden-bear", "winmau",
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("vice-city-monitor")

session = requests.Session()
session.headers.update({
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
})
_last_request_at = 0.0


class StoreAccessError(RuntimeError):
    """The store blocks a request or robots.txt disallows it."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_iso(value: datetime | None = None) -> str:
    return (value or utc_now()).isoformat(timespec="seconds")


def parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def canonical_product_url(url: str) -> str:
    """Accept only public HTTPS Rockstar merchandise product URLs."""
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https" or host != "store.rockstargames.com":
        raise ValueError(f"Not an official Rockstar Store HTTPS URL: {url}")
    if parsed.username or parsed.password:
        raise ValueError("Credentials are not allowed in a product URL.")
    if not parsed.path.startswith("/merchandise/"):
        raise ValueError(f"Not a Rockstar merchandise product URL: {url}")
    return urlunparse(("https", "store.rockstargames.com", parsed.path.rstrip("/"), "", "", ""))


def default_state() -> dict[str, Any]:
    return {
        "schema_version": 7,
        "products": {},
        "errors": {},
        "discovered": {},
        "discovery_pages": {},
        "outbox": [],
        "fx_reference": None,
        "fx_retry_after": None,
        "last_heartbeat_at": None,
    }


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return default_state()
    try:
        raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        backup = STATE_FILE.with_name(f"{STATE_FILE.stem}.corrupt-{int(time.time())}{STATE_FILE.suffix}")
        try:
            STATE_FILE.replace(backup)
            log.warning("Unreadable state file backed up to %s: %s", backup, exc)
        except OSError:
            log.exception("Could not back up unreadable state file")
        return default_state()

    if not isinstance(raw, dict):
        return default_state()

    # Very early builds stored URL -> page digest directly at the JSON root.
    # Migrate those entries too, so an existing state.json is never discarded.
    if not isinstance(raw.get("products"), dict):
        legacy_products: dict[str, Any] = {}
        for key, value in raw.items():
            if isinstance(key, str) and key.startswith("https://store.rockstargames.com/merchandise/"):
                if isinstance(value, str):
                    legacy_products[key] = {
                        "digest": value, "availability": "unknown", "price": None,
                        "currency": None, "variants": [],
                    }
                elif isinstance(value, dict):
                    legacy_products[key] = value
        if legacy_products:
            raw = dict(raw)
            raw["products"] = legacy_products

    state = default_state()
    state.update(raw)
    state["schema_version"] = 7
    if not isinstance(state.get("fx_reference"), dict):
        state["fx_reference"] = None
    for key in ("products", "errors", "discovered", "discovery_pages"):
        if not isinstance(state.get(key), dict):
            state[key] = {}
    if not isinstance(state.get("outbox"), list):
        state["outbox"] = []
    else:
        # Ignore malformed queue entries while preserving all valid pending messages.
        state["outbox"] = [
            entry for entry in state["outbox"]
            if isinstance(entry, dict) and isinstance(entry.get("content"), str)
        ]

    # Migrate older URL -> digest-only and v3 product state formats.
    for url, value in list(state["products"].items()):
        if isinstance(value, str):
            state["products"][url] = {
                "digest": value, "availability": "unknown", "price": None,
                "currency": None, "variants": [],
            }
        elif isinstance(value, dict):
            value.setdefault("availability", "unknown")
            value.setdefault("price", None)
            value.setdefault("currency", None)
            value.setdefault("variants", [])
    return state


def atomic_write_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def save_state(state: dict[str, Any]) -> None:
    atomic_write_text(STATE_FILE, json.dumps(state, indent=2, ensure_ascii=False) + "\n")


def load_watchlist() -> list[dict[str, str]]:
    if not WATCHLIST_FILE.exists():
        raise FileNotFoundError(f"{WATCHLIST_FILE} is missing from the repository.")
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    with WATCHLIST_FILE.open("r", newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError("watchlist.csv is empty or has no header row.")
        field_map = {(field or "").strip().lower(): field for field in reader.fieldnames}
        if not {"name", "url"}.issubset(field_map):
            raise ValueError("watchlist.csv must contain 'name' and 'url' columns.")
        for row_number, row in enumerate(reader, start=2):
            name = (row.get(field_map["name"]) or "").strip()
            raw_url = (row.get(field_map["url"]) or "").strip()
            if not name and not raw_url:
                continue
            try:
                url = canonical_product_url(raw_url)
            except ValueError as exc:
                log.warning("Skipping watchlist row %s (%s): %s", row_number, name or "unnamed", exc)
                continue
            if url in seen:
                log.warning("Skipping duplicate watchlist URL on row %s: %s", row_number, url)
                continue
            seen.add(url)
            priority_field = field_map.get("priority")
            raw_priority = (row.get(priority_field) or "").strip().lower() if priority_field else ""
            if raw_priority:
                priority = raw_priority in {"1", "true", "yes", "y", "priority", "high"}
            else:
                priority = url in PRIORITY_PRODUCT_URLS
            items.append({
                "name": name or url.rsplit("/", 1)[-1].replace("-", " ").title(),
                "url": url,
                "priority": priority,
            })
    if not items:
        raise ValueError("No valid Rockstar merchandise product URLs found in watchlist.csv.")
    return items


def write_watchlist(items: list[dict[str, str]]) -> None:
    buffer = StringIO()
    writer = csv.DictWriter(buffer, fieldnames=["name", "url", "priority"], lineterminator="\n")
    writer.writeheader()
    writer.writerows({
        "name": item["name"],
        "url": item["url"],
        "priority": "true" if item.get("priority") else "false",
    } for item in items)
    atomic_write_text(WATCHLIST_FILE, buffer.getvalue())


def _paced_get(url: str) -> requests.Response:
    """Apply a small delay between requests to avoid hammering the store."""
    global _last_request_at
    elapsed = time.monotonic() - _last_request_at
    if elapsed < MIN_REQUEST_INTERVAL_SECONDS:
        time.sleep(MIN_REQUEST_INTERVAL_SECONDS - elapsed)
    response = session.get(url, timeout=REQUEST_TIMEOUT)
    _last_request_at = time.monotonic()
    return response


def get_robots_parser(url: str, cache: dict[str, RobotFileParser]) -> RobotFileParser:
    parsed = urlparse(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    if robots_url in cache:
        return cache[robots_url]
    response: requests.Response | None = None
    last_error: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = _paced_get(robots_url)
            if response.status_code >= 500 and attempt < MAX_ATTEMPTS:
                time.sleep(1.0 * attempt)
                continue
            break
        except requests.RequestException as exc:
            last_error = exc
            if attempt < MAX_ATTEMPTS:
                time.sleep(1.0 * attempt)
    if response is None:
        raise StoreAccessError(f"Could not retrieve robots.txt: {type(last_error).__name__}: {last_error}")
    if response.status_code in (401, 403, 429):
        raise StoreAccessError(f"Could not check robots.txt (HTTP {response.status_code}); stopping to respect store restrictions.")
    if response.status_code >= 500:
        raise StoreAccessError(f"Rockstar robots.txt returned HTTP {response.status_code}.")
    parser = RobotFileParser()
    parser.set_url(robots_url)
    if response.status_code == 404:
        parser.parse([])
    else:
        response.raise_for_status()
        parser.parse(response.text.splitlines())
    cache[robots_url] = parser
    return parser


def get_page(url: str, robots_cache: dict[str, RobotFileParser]) -> str:
    parser = get_robots_parser(url, robots_cache)
    if not parser.can_fetch(USER_AGENT, url):
        raise StoreAccessError("Rockstar robots.txt disallows this page; no request was made.")

    last_error: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = _paced_get(url)
            if response.status_code in (401, 403, 429):
                raise StoreAccessError(
                    f"Rockstar returned HTTP {response.status_code}; the monitor will not bypass this restriction."
                )
            if response.status_code in (500, 502, 503, 504) and attempt < MAX_ATTEMPTS:
                time.sleep(1.25 * attempt)
                continue
            response.raise_for_status()
            final_host = (urlparse(response.url).hostname or "").lower()
            if final_host != "store.rockstargames.com":
                raise StoreAccessError(f"Rockstar product page redirected to an unexpected host: {final_host}")
            content_type = response.headers.get("Content-Type", "").lower()
            if "html" not in content_type and "xml" not in content_type:
                raise ValueError(f"Unexpected content type for {url}: {content_type or 'missing'}")
            return response.text
        except StoreAccessError:
            raise
        except (requests.Timeout, requests.ConnectionError) as exc:
            last_error = exc
            if attempt < MAX_ATTEMPTS:
                time.sleep(1.25 * attempt)
        except requests.HTTPError as exc:
            last_error = exc
            status = exc.response.status_code if exc.response is not None else None
            if status in (403, 429):
                raise StoreAccessError(f"Rockstar returned HTTP {status}; check stopped without retrying.") from exc
            if status not in (500, 502, 503, 504) or attempt >= MAX_ATTEMPTS:
                raise
            time.sleep(1.25 * attempt)
    raise RuntimeError(f"Request failed after {MAX_ATTEMPTS} attempts: {last_error}")


def iter_dicts(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from iter_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from iter_dicts(child)


def _type_names(obj: dict[str, Any]) -> set[str]:
    raw = obj.get("@type", [])
    values = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    return {str(value).rsplit("/", 1)[-1].lower() for value in values}


def normalise_availability(raw: Any) -> str:
    value = str(raw or "").lower().rsplit("/", 1)[-1]
    value = re.sub(r"[^a-z]", "", value)
    if any(token in value for token in ("instock", "limitedavailability")):
        return "in_stock"
    if any(token in value for token in ("outofstock", "soldout", "discontinued")):
        return "out_of_stock"
    if any(token in value for token in ("preorder", "presale")):
        return "preorder"
    if "backorder" in value:
        return "backorder"
    return "unknown"


def money_value(value: Any) -> str | None:
    if value is None or value == "":
        return None
    cleaned = re.sub(r"[^0-9.\-]", "", str(value).replace(",", "")).strip()
    try:
        amount = Decimal(cleaned)
        if not amount.is_finite() or amount < 0:
            return None
        return f"{amount:.2f}"
    except (InvalidOperation, ValueError):
        return None


def _as_dicts(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def _select_product_node(data_objects: list[dict[str, Any]], url: str, page_title: str) -> dict[str, Any] | None:
    product_nodes = [obj for obj in data_objects if _type_names(obj) & {"product", "productgroup"}]
    if not product_nodes:
        # Fallback for embedded store state that has no Schema.org @type.
        target_slug = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1].lower()
        embedded = []
        for obj in data_objects:
            has_variant_data = isinstance(obj.get("variants"), (list, dict))
            has_product_identity = any(key in obj for key in ("handle", "productUrl", "product_url", "sku"))
            if has_variant_data and has_product_identity:
                embedded.append(obj)
        matches = [obj for obj in embedded if target_slug and target_slug in json.dumps(obj, ensure_ascii=False).lower()]
        if len(matches) == 1:
            return matches[0]
        if len(embedded) == 1:
            return embedded[0]
        return None

    target_path = urlparse(url).path.rstrip("/").lower()
    target_slug = target_path.rsplit("/", 1)[-1]
    title_key = re.sub(r"[^a-z0-9]+", "", page_title.lower())
    scored: list[tuple[int, dict[str, Any]]] = []
    for obj in product_nodes:
        score = 0
        references = " ".join(str(obj.get(key, "")) for key in ("url", "@id", "mainEntityOfPage", "sku"))
        name = str(obj.get("name") or "")
        if target_path and target_path in references.lower():
            score += 10
        if target_slug and target_slug in references.lower():
            score += 8
        name_key = re.sub(r"[^a-z0-9]+", "", name.lower())
        if name_key and title_key and (name_key == title_key or name_key in title_key or title_key in name_key):
            score += 5
        if target_slug and target_slug in re.sub(r"[^a-z0-9]+", "-", name.lower()):
            score += 3
        scored.append((score, obj))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    if scored and scored[0][0] > 0:
        return scored[0][1]
    return product_nodes[0] if len(product_nodes) == 1 else None


def extract_price_currency(
    soup: BeautifulSoup,
    offers: list[dict[str, Any]],
    visible_text: str,
) -> tuple[str | None, str | None]:
    """Return one unambiguous ORIGINAL store price and its original currency.

    The store amount is never rewritten or replaced by an FX estimate. If a
    page exposes several regional/variant prices and the visible price cannot
    identify which one applies, the function returns no price rather than guess.
    """
    structured_prices: set[tuple[str, str | None]] = set()
    for offer in offers:
        raw_price = offer.get("price") or offer.get("lowPrice")
        price = money_value(raw_price)
        if price:
            currency = str(offer.get("priceCurrency") or "").upper() or None
            structured_prices.add((price, currency))

    # If several currencies/variants are embedded, prefer the single price
    # visibly shown on the page, but only when it matches a structured offer.
    visible_prices = _visible_currency_prices(visible_text)
    visible_structured = structured_prices.intersection(visible_prices)
    if len(visible_structured) == 1:
        return next(iter(visible_structured))

    # A single structured amount is safe even when the page omits a symbol.
    if len(structured_prices) == 1:
        price, currency = next(iter(structured_prices))
        if currency:
            return price, currency
        # Infer the currency only if the visible text contains one unambiguous
        # amount and currency combination.
        if len(visible_prices) == 1:
            visible_price, visible_currency = next(iter(visible_prices))
            if visible_price == price:
                return price, visible_currency

    if len(structured_prices) > 1:
        return None, None

    # Metadata price is useful when the page has no JSON-LD Offer.
    for selector in (
        'meta[property="product:price:amount"]',
        'meta[property="og:price:amount"]',
        'meta[itemprop="price"]',
        'meta[name="twitter:data1"]',
    ):
        tag = soup.select_one(selector)
        if not tag or not tag.get("content"):
            continue
        price = money_value(tag["content"])
        if not price:
            continue
        currency_tag = soup.select_one(
            'meta[property="product:price:currency"], meta[itemprop="priceCurrency"]'
        )
        currency = (
            (currency_tag.get("content") or currency_tag.get("value") or "").upper()
            if currency_tag else ""
        )
        if currency:
            return price, currency
        matching_visible = {pair for pair in visible_prices if pair[0] == price}
        if len(matching_visible) == 1:
            return next(iter(matching_visible))

    # Last resort: accept one distinct visible price with a known currency.
    if len(visible_prices) == 1:
        return next(iter(visible_prices))
    return None, None


def _visible_currency_prices(visible_text: str) -> set[tuple[str, str]]:
    """Extract distinct, explicitly symbol-labelled prices from page text."""
    patterns = (
        ("CAD", r"CA\$\s*([0-9][0-9,]*(?:\.\d{2})?)"),
        ("AUD", r"A\$\s*([0-9][0-9,]*(?:\.\d{2})?)"),
        ("USD", r"(?:US\$|(?<![A-Z])\$)\s*([0-9][0-9,]*(?:\.\d{2})?)"),
        ("GBP", r"£\s*([0-9][0-9,]*(?:\.\d{2})?)"),
        ("EUR", r"€\s*([0-9][0-9,]*(?:\.\d{2})?)"),
    )
    found: set[tuple[str, str]] = set()
    for currency, pattern in patterns:
        for match in re.finditer(pattern, visible_text, flags=re.IGNORECASE):
            price = money_value(match.group(1))
            if price:
                found.add((price, currency))
    return found


def _first_image_value(value: Any) -> str | None:
    """Unwrap common JSON-LD image shapes into one URL candidate."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, list):
        for item in value:
            candidate = _first_image_value(item)
            if candidate:
                return candidate
    if isinstance(value, dict):
        for key in ("url", "contentUrl", "src"):
            candidate = _first_image_value(value.get(key))
            if candidate:
                return candidate
    return None


def _safe_product_image_url(candidate: str | None, page_url: str) -> str | None:
    """Accept HTTPS image URLs found in Rockstar's own product metadata."""
    if not candidate:
        return None
    absolute = urljoin(page_url, candidate.strip())
    parsed = urlparse(absolute)
    host = (parsed.hostname or "").lower()
    allowed_host = (
        host == "store.rockstargames.com"
        or host.endswith(".rockstargames.com")
        or host == "ctfassets.net"
        or host.endswith(".ctfassets.net")
    )
    if (
        parsed.scheme != "https"
        or not allowed_host
        or parsed.username
        or parsed.password
        or len(absolute) > 2048
    ):
        return None
    return absolute


def extract_product_image(
    soup: BeautifulSoup,
    product_node: dict[str, Any] | None,
    page_url: str,
) -> str | None:
    """Find a product-specific image URL suitable for a small Discord thumbnail."""
    candidates: list[str] = []
    if isinstance(product_node, dict):
        product_image = _first_image_value(product_node.get("image"))
        if product_image:
            candidates.append(product_image)

    for selector in (
        'meta[property="og:image"]',
        'meta[property="og:image:url"]',
        'meta[name="twitter:image"]',
        'meta[name="twitter:image:src"]',
        'meta[itemprop="image"]',
        'link[rel="image_src"]',
    ):
        tag = soup.select_one(selector)
        if tag:
            candidates.append(str(tag.get("content") or tag.get("href") or ""))

    # Last resort: a product image with meaningful alt text. Avoid logos/icons.
    for image in soup.select("main img[alt], [role='main'] img[alt]"):
        alt = str(image.get("alt") or "").strip().lower()
        if alt and not any(token in alt for token in ("logo", "icon", "avatar", "flag")):
            candidate = image.get("src") or image.get("data-src")
            if candidate:
                candidates.append(str(candidate))
                break

    for candidate in candidates:
        safe = _safe_product_image_url(candidate, page_url)
        if safe:
            return safe
    return None


def _collect_json_objects(soup: BeautifulSoup) -> list[dict[str, Any]]:
    parsed_objects: list[dict[str, Any]] = []
    for script in soup.find_all("script"):
        raw = script.string or script.get_text()
        if not raw or len(raw) > 2_000_000:
            continue
        script_type = str(script.get("type") or "").lower()
        script_id = str(script.get("id") or "").lower()
        if "json" not in script_type and script_id != "__next_data__" and "__next_data__" not in raw[:200]:
            continue
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        parsed_objects.extend(iter_dicts(data))
    return parsed_objects


def _extract_product_variants(product_node: dict[str, Any] | None) -> tuple[list[str], list[dict[str, str]]]:
    offers: list[dict[str, Any]] = []
    variants: dict[str, dict[str, str]] = {}
    if product_node is None:
        return [], []
    for obj in iter_dicts(product_node):
        types = _type_names(obj)
        is_offer = bool(types & {"offer", "aggregateoffer"}) or (
            "availability" in obj and any(key in obj for key in ("price", "lowPrice", "priceCurrency"))
        )
        if is_offer:
            offers.append(obj)
            status = normalise_availability(obj.get("availability"))
            variant_name = str(obj.get("name") or obj.get("sku") or "").strip()
            if variant_name and status != "unknown":
                variants[variant_name] = {"name": variant_name, "availability": status}
        # Shopify/product-state variants commonly expose a boolean available.
        if isinstance(obj.get("available"), bool) and any(
            key in obj for key in ("sku", "option1", "option2", "option3", "selectedOptions")
        ):
            name = str(
                obj.get("title") or obj.get("name") or obj.get("sku")
                or " / ".join(str(obj.get(k)) for k in ("option1", "option2", "option3") if obj.get(k))
                or obj.get("id") or "Option"
            ).strip()
            variants[name] = {
                "name": name,
                "availability": "in_stock" if obj["available"] else "out_of_stock",
            }
    return offers, sorted(variants.values(), key=lambda row: row["name"].lower())


def _choose_availability(statuses: list[str]) -> str:
    reliable = [status for status in statuses if status != "unknown"]
    if not reliable:
        return "unknown"
    # If any real option can be bought, the product has at least one available
    # option. Only mark the whole product out of stock when all options say so.
    if "in_stock" in reliable:
        return "in_stock"
    if all(status == "out_of_stock" for status in reliable):
        return "out_of_stock"
    if "preorder" in reliable:
        return "preorder"
    if "backorder" in reliable:
        return "backorder"
    return "unknown"


def extract_product_data(html: str, url: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "html.parser")
    title_tag = soup.find("h1") or soup.select_one('meta[property="og:title"]') or soup.find("title")
    if title_tag and title_tag.name == "meta":
        title = str(title_tag.get("content") or url).strip()
    else:
        title = title_tag.get_text(" ", strip=True) if title_tag else url

    data_objects = _collect_json_objects(soup)
    product_node = _select_product_node(data_objects, url, title)
    product_image_url = extract_product_image(soup, product_node, url)
    offers, variants = _extract_product_variants(product_node)

    # If there is no clear product node, use only explicit product availability
    # metadata and page text rather than borrowing offers from related products.
    statuses = [normalise_availability(offer.get("availability")) for offer in offers]
    statuses.extend(variant["availability"] for variant in variants)

    meta_status = "unknown"
    for selector in (
        'meta[property="product:availability"]',
        'meta[property="og:availability"]',
        'meta[itemprop="availability"]',
        'meta[name="availability"]',
    ):
        tag = soup.select_one(selector)
        if tag:
            meta_status = normalise_availability(
                tag.get("content") or tag.get("href") or tag.get_text(" ", strip=True)
            )
            if meta_status != "unknown":
                break

    # Use product/main content only; remove scripts, navigation and common
    # recommendation sections to reduce accidental matches from other items.
    for unwanted in soup.select("script, style, noscript, svg, header, footer, nav, aside"):
        unwanted.decompose()
    for node in soup.find_all(True):
        marker = " ".join([
            str(node.get("id", "")),
            " ".join(node.get("class", [])) if isinstance(node.get("class"), list) else str(node.get("class", "")),
        ]).lower()
        if any(word in marker for word in ("recommend", "related-product", "cross-sell", "upsell", "recently-viewed")):
            node.decompose()

    main_region = soup.find("main") or soup.find(attrs={"role": "main"}) or soup.body or soup
    visible_text = re.sub(r"\s+", " ", " ".join(main_region.stripped_strings)).strip()[:160_000]
    lowered = visible_text.lower()
    text_out = bool(re.search(r"\b(out\s+of\s+stock|sold\s+out|currently unavailable)\b", lowered))
    text_preorder = bool(re.search(r"\b(pre[- ]?order|pre[- ]?sale)\b", lowered))
    text_backorder = bool(re.search(r"\b(back[- ]?order)\b", lowered))
    text_in = bool(re.search(r"\b(in stock|available now)\b", lowered))
    enabled_purchase_controls: list[str] = []
    for node in main_region.find_all(["button", "a", "input"]):
        classes = node.get("class", [])
        class_text = " ".join(classes) if isinstance(classes, list) else str(classes)
        disabled = (
            node.has_attr("disabled")
            or str(node.get("aria-disabled", "")).lower() == "true"
            or str(node.get("data-disabled", "")).lower() == "true"
            or bool(re.search(r"disabled|unavailable|sold[-_ ]?out", class_text, re.I))
        )
        if disabled:
            continue
        control_text = node.get("value", "") if node.name == "input" else node.get_text(" ", strip=True)
        if control_text:
            enabled_purchase_controls.append(str(control_text))
    purchase_controls = " ".join(enabled_purchase_controls).lower()
    add_to_cart = bool(re.search(r"\b(add to (cart|bag|basket)|buy now)\b", purchase_controls))

    availability = _choose_availability(statuses)
    if availability == "unknown":
        if meta_status != "unknown":
            availability = meta_status
        elif text_out and not (text_in or text_preorder or text_backorder or add_to_cart):
            availability = "out_of_stock"
        elif text_preorder and not text_out:
            availability = "preorder"
        elif text_backorder and not text_out:
            availability = "backorder"
        elif (text_in or add_to_cart) and not text_out:
            availability = "in_stock"

    price, currency = extract_price_currency(soup, offers, visible_text)
    json_summary = " ".join(
        (script.string or script.get_text()).strip()[:100_000]
        for script in BeautifulSoup(html, "html.parser").find_all("script")
        if "json" in str(script.get("type") or "").lower()
    )[:150_000]
    digest = hashlib.sha256(
        f"{title}\n{visible_text}\n{json_summary}".encode("utf-8", errors="replace")
    ).hexdigest()
    price_note = None
    if price is None:
        page_currencies = {
            str(offer.get("priceCurrency") or "").upper()
            for offer in offers if offer.get("price") or offer.get("lowPrice")
        }
        page_currencies.update(currency for _, currency in _visible_currency_prices(visible_text))
        if page_currencies:
            page_note = ", ".join(sorted(value for value in page_currencies if value))
            price_note = (
                f"The page exposed multiple or ambiguous prices ({page_note}); "
                "no single store price was guessed."
            )


    return {
        "title": title,
        "availability": availability,
        "price": price,
        "currency": currency,
        "price_note": price_note,
        "image_url": product_image_url,
        "variants": variants,
        "digest": digest,
    }


def clean_listing_label(anchor: Any, parsed_path: str) -> str:
    label = re.sub(r"\s+", " ", anchor.get_text(" ", strip=True)).strip()
    if not label:
        image_tag = anchor.find("img")
        label = (
            ((image_tag.get("alt") or "") if image_tag else "")
            or anchor.get("aria-label", "")
            or anchor.get("title", "")
        )
        label = re.sub(r"\s+", " ", str(label)).strip()
    if not label:
        label = parsed_path.rstrip("/").rsplit("/", 1)[-1].replace("-", " ").title()
    label = re.sub(r"^Buy\s+", "", label, flags=re.IGNORECASE)
    label = re.sub(r"\s+(?:New\s*)?[$£€]\s*[0-9][0-9,]*(?:\.\d{2})?\s*$", "", label, flags=re.IGNORECASE)
    label = re.sub(r"\s+New\s*$", "", label, flags=re.IGNORECASE)
    label = re.sub(r"\s+(?:Out of stock|Sold out|Sale)\s*$", "", label, flags=re.IGNORECASE)
    return label.strip()[:160]


def discover_candidates(html: str, listing_url: str) -> dict[str, str]:
    soup = BeautifulSoup(html, "html.parser")
    listing_path = urlparse(listing_url).path
    dedicated = listing_path in (
        "/grand-theft-auto-vi-collection",
        "/gta-new-arrivals",
    )
    candidates: dict[str, str] = {}
    for anchor in soup.find_all("a", href=True):
        absolute = urljoin(listing_url, str(anchor["href"]))
        parsed = urlparse(absolute)
        if (parsed.hostname or "").lower() != "store.rockstargames.com":
            continue
        if not parsed.path.startswith("/merchandise/"):
            continue
        try:
            clean_url = canonical_product_url(absolute)
        except ValueError:
            continue
        label = clean_listing_label(anchor, parsed.path)
        haystack = f"{label} {parsed.path}".lower()
        gta_related = any(term in haystack for term in GTA_VI_TERMS)
        # Every product linked from the official dedicated VI collection is
        # relevant. The general arrivals page must pass GTA VI term matching.
        if not dedicated and not gta_related:
            continue
        if label.lower() in {"shop now", "learn more", "view product", "quick view", "view details"}:
            continue
        candidates[clean_url] = label
    return candidates


def _discord_payload(
    message: str,
    route: str,
    title: str | None = None,
    color: int | None = None,
    url: str | None = None,
    image_url: str | None = None,
) -> dict[str, Any]:
    """Build a compact Discord embed with a consistent status colour."""
    route = route if route in WEBHOOKS else "status"
    embed: dict[str, Any] = {
        "title": (title or "VICE CITY INTELLIGENCE")[:256],
        "description": message.strip()[:3900],
        "color": int(color if color is not None else ROUTE_DEFAULT_COLORS[route]),
        "timestamp": utc_iso(),
        "footer": {"text": "VICE CITY INTELLIGENCE • Automated page monitoring"},
    }
    if url and url.startswith("https://store.rockstargames.com/"):
        embed["url"] = url
    safe_thumbnail = _safe_product_image_url(image_url, url or "https://store.rockstargames.com/")
    if safe_thumbnail:
        # Discord's thumbnail is the compact right-hand preview, not a full-width image.
        embed["thumbnail"] = {"url": safe_thumbnail}
    return {
        # The existing channel webhooks keep their URLs and destinations; this
        # sets one consistent display name for every routed notification.
        "username": "VICE CITY INTELLIGENCE",
        "embeds": [embed],
        "allowed_mentions": {"parse": []},
    }


def queue_discord(
    state: dict[str, Any],
    message: str,
    route: str = "status",
    title: str | None = None,
    color: int | None = None,
    url: str | None = None,
    image_url: str | None = None,
) -> None:
    """Persist channel routing and the rendered embed before attempting delivery."""
    content = message.strip()
    if not content:
        return
    if route not in WEBHOOKS:
        raise ValueError(f"Unknown Discord notification route: {route}")
    outbox = state.setdefault("outbox", [])
    if len(outbox) >= MAX_OUTBOX_MESSAGES:
        raise RuntimeError(
            "Discord notification outbox is full. No queued notification was deleted; "
            "restore Discord delivery before continuing."
        )
    outbox.append({
        "content": content[:3900],
        "route": route,
        "payload": _discord_payload(content, route, title=title, color=color, url=url, image_url=image_url),
        "created_at": utc_iso(),
        "attempts": 0,
    })
    save_state(state)


def configured_webhooks() -> dict[str, str]:
    """Read current module settings so tests and runtime overrides stay consistent."""
    return {
        "priority": WEBHOOK_PRIORITY_URL,
        "in_stock": WEBHOOK_IN_STOCK_URL,
        "out_of_stock": WEBHOOK_OUT_OF_STOCK_URL or WEBHOOK_URL,
        "status": WEBHOOK_STATUS_URL,
    }


def webhook_for_route(route: str) -> str:
    """Return the configured webhook for a channel, including legacy OOS fallback."""
    urls = configured_webhooks()
    if route not in urls:
        raise ValueError(f"Unknown Discord notification route: {route}")
    return urls[route]


def send_discord(route: str, payload: dict[str, Any]) -> None:
    webhook_url = webhook_for_route(route)
    if not webhook_url.startswith((
        "https://discord.com/api/webhooks/",
        "https://discordapp.com/api/webhooks/",
    )):
        raise RuntimeError(
            f"Discord webhook for route '{route}' is missing or invalid. "
            "Check the matching GitHub Actions repository secret."
        )
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = session.post(
                webhook_url,
                json=payload,
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 429:
                try:
                    delay = float(response.json().get("retry_after", 1.0))
                except (ValueError, TypeError, AttributeError):
                    delay = 1.0
                if attempt < MAX_ATTEMPTS and delay <= 10.0:
                    time.sleep(max(delay, 0.5))
                    continue
                response.raise_for_status()
            if response.status_code >= 500 and attempt < MAX_ATTEMPTS:
                time.sleep(1.25 * attempt)
                continue
            response.raise_for_status()
            return
        except (requests.Timeout, requests.ConnectionError):
            if attempt >= MAX_ATTEMPTS:
                raise
            time.sleep(1.25 * attempt)
    raise RuntimeError("Discord notification failed after retries.")


def deliver_outbox(state: dict[str, Any], limit: int = MAX_NOTIFICATIONS_PER_RUN) -> int:
    """Deliver queued messages in order, preserving their original channel route."""
    sent = 0
    outbox = state.setdefault("outbox", [])
    now = utc_now()
    while outbox and sent < limit:
        entry = outbox[0]
        retry_at = parse_utc(entry.get("next_attempt_at")) if isinstance(entry, dict) else None
        if retry_at is not None and now < retry_at:
            break
        try:
            route = entry.get("route", "status")  # Legacy queued messages go to status.
            payload = entry.get("payload")
            if not isinstance(payload, dict):
                payload = _discord_payload(str(entry.get("content", "")), route)
            send_discord(route, payload)
        except Exception as exc:
            try:
                attempts = int(entry.get("attempts", 0)) + 1
            except (TypeError, ValueError):
                attempts = 1
            delay_minutes = min(5 * (2 ** min(attempts - 1, 4)), 60)
            response = getattr(exc, "response", None)
            if response is not None and getattr(response, "status_code", None) == 429:
                try:
                    retry_after = float(response.json().get("retry_after", 0))
                except (ValueError, TypeError, AttributeError):
                    retry_after = 0
                if retry_after > 0:
                    delay_minutes = max(delay_minutes, int((retry_after + 59) // 60))
            delay_minutes = min(delay_minutes, 360)
            entry["attempts"] = attempts
            entry["last_error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
            entry["next_attempt_at"] = utc_iso(now + timedelta(minutes=delay_minutes))
            log.error(
                "Discord delivery failed for route %s; notification retained for retry in %s minute(s): %s",
                entry.get("route", "status"), delay_minutes, entry["last_error"],
            )
            break
        outbox.pop(0)
        sent += 1
    return sent

def failure_is_in_cooldown(state: dict[str, Any], key: str, now: datetime) -> bool:
    """Return True while a previous failure is waiting for its scheduled retry."""
    record = state.setdefault("errors", {}).get(key)
    if not isinstance(record, dict):
        return False
    retry_at = parse_utc(record.get("next_retry_at"))
    return retry_at is not None and now < retry_at


def record_failure(
    state: dict[str, Any], key: str, name: str, error: Exception,
    now: datetime | None = None,
) -> None:
    now = now or utc_now()
    message = f"{type(error).__name__}: {str(error)[:260]}"
    fingerprint = hashlib.sha256(message.encode("utf-8", errors="replace")).hexdigest()[:20]
    errors = state.setdefault("errors", {})
    old = errors.get(key)
    same_failure = isinstance(old, dict) and old.get("fingerprint") == fingerprint
    try:
        previous_count = int(old.get("count", 0)) if same_failure else 0
    except (TypeError, ValueError):
        previous_count = 0
    count = previous_count + 1

    # Access denials and robots restrictions deserve a much longer pause than
    # transient network errors. We never try to work around store restrictions.
    restricted = isinstance(error, StoreAccessError) and any(
        marker in message.lower()
        for marker in ("http 401", "http 403", "http 429", "robots.txt disallows", "disallows this page")
    )
    base_minutes = RESTRICTED_FAILURE_BASE_MINUTES if restricted else TRANSIENT_FAILURE_BASE_MINUTES
    exponent = min(max(count - 1, 0), 8)
    delay_minutes = min(base_minutes * (2 ** exponent), MAX_FAILURE_BACKOFF_MINUTES)
    retry_at = now + timedelta(minutes=delay_minutes)

    errors[key] = {
        "fingerprint": fingerprint,
        "message": message,
        "count": count,
        "first_seen_at": old.get("first_seen_at", utc_iso(now)) if same_failure else utc_iso(now),
        "last_seen_at": utc_iso(now),
        "next_retry_at": utc_iso(retry_at),
        "backoff_minutes": delay_minutes,
    }
    if not same_failure:
        queue_discord(
            state,
            "⚠️ **VICE CITY MERCH MONITOR — CHECK FAILED**\n"
            f"**Page/item:** {name}\n**Problem:** {message}\n"
            f"The check is paused for approximately {delay_minutes} minute(s) before retrying. "
            "This is a monitoring error, not a stock status.",
            route="status", title="⚠️ MONITORING CHECK FAILED", color=EVENT_COLORS["error"],
        )
    else:
        log.warning("Repeated failure for %s; next retry scheduled in %s minute(s).", name, delay_minutes)


def clear_failure(state: dict[str, Any], key: str, name: str) -> None:
    old = state.setdefault("errors", {}).pop(key, None)
    if old:
        queue_discord(
            state,
            f"✅ **MONITORING RECOVERED**\n**Page/item:** {name}\n"
            "The page can be checked successfully again.",
            route="status", title="✅ MONITORING RECOVERED", color=EVENT_COLORS["recovery"],
        )


def add_discovered_products(
    state: dict[str, Any],
    robots_cache: dict[str, RobotFileParser],
    now: datetime,
) -> tuple[list[dict[str, str]], int, int]:
    existing_items = load_watchlist()
    existing_urls = {item["url"] for item in existing_items}
    discovered_state = state.setdefault("discovered", {})
    page_state = state.setdefault("discovery_pages", {})
    candidates: dict[str, str] = {}
    successful_scans = 0
    scan_failures = 0
    deferred_scans = 0

    for listing_url in DISCOVERY_PAGES:
        page_record = page_state.get(listing_url)
        if not isinstance(page_record, dict):
            page_record = {}
            page_state[listing_url] = page_record
        last_success = parse_utc(page_record.get("last_success_at"))
        due = FORCE_DISCOVERY or last_success is None or (now - last_success) >= timedelta(minutes=DISCOVERY_INTERVAL_MINUTES)
        if not due:
            continue
        failure_key = f"discovery:{listing_url}"
        if failure_is_in_cooldown(state, failure_key, now):
            deferred_scans += 1
            log.info("Deferring catalogue scan during failure backoff: %s", listing_url)
            continue
        try:
            html = get_page(listing_url, robots_cache)
            found = discover_candidates(html, listing_url)
            candidates.update(found)
            page_record["last_success_at"] = utc_iso(now)
            page_record.pop("last_error", None)
            successful_scans += 1
            clear_failure(state, failure_key, listing_url)
            log.info("Catalogue checked: %s (%s matching product link(s))", listing_url, len(found))
        except Exception as exc:
            scan_failures += 1
            log.exception("Could not scan catalogue page %s", listing_url)
            record_failure(state, failure_key, listing_url, exc, now)

    # A previously detected product that a user deliberately removed from the
    # watchlist is not silently re-added on every future catalogue scan.
    new_items: list[dict[str, str]] = []
    for url, name in sorted(candidates.items()):
        if url in existing_urls:
            continue
        history = discovered_state.get(url, {})
        if isinstance(history, dict) and history.get("added_to_watchlist"):
            continue
        new_items.append({"name": name, "url": url})

    if new_items:
        write_watchlist(existing_items + new_items)
        for item in new_items:
            discovered_state[item["url"]] = {
                "name": item["name"],
                "first_seen_at": utc_iso(now),
                "source": "official Rockstar catalogue",
                "added_to_watchlist": True,
            }
        for start in range(0, len(new_items), 7):
            chunk = new_items[start:start + 7]
            lines = [f"• **{item['name']}**\n{item['url']}" for item in chunk]
            queue_discord(
                state,
                "🆕 **GTA VI MERCH LISTING DETECTED — ADDED TO MONITOR**\n"
                + "\n".join(lines)
                + "\nThe listing has been added to the watchlist and will be checked in this run."
                " Detection does not mean the item is in stock.",
                route="status", title="🆕 NEW GTA VI MERCHANDISE DETECTED", color=EVENT_COLORS["discovery"],
            )
        log.info("Automatically added %s newly discovered product(s).", len(new_items))

    if successful_scans:
        log.info("Discovery completed: %s of %s catalogue page(s) checked successfully.", successful_scans, len(DISCOVERY_PAGES))
    return new_items, scan_failures, deferred_scans


def describe_availability(value: str) -> str:
    return {
        "in_stock": "IN STOCK — page confirms availability",
        "out_of_stock": "OUT OF STOCK — page confirms unavailable",
        "preorder": "PRE-ORDER — page identifies a preorder",
        "backorder": "BACKORDER — page identifies a backorder",
        "unknown": "NOT CONFIRMED — page did not expose a reliable stock status",
    }.get(value, "NOT CONFIRMED")


def valid_fx_reference(reference: Any) -> bool:
    if not isinstance(reference, dict):
        return False
    try:
        rate = Decimal(str(reference.get("rate")))
        rate_date = datetime.strptime(str(reference.get("date")), "%Y-%m-%d").date()
    except (InvalidOperation, TypeError, ValueError):
        return False
    age_days = (utc_now().date() - rate_date).days
    return (
        reference.get("base") == "USD"
        and reference.get("quote") == "GBP"
        and rate.is_finite()
        and rate > 0
        and 0 <= age_days <= FX_MAX_STALE_DAYS
    )


def refresh_fx_reference(state: dict[str, Any], now: datetime | None = None) -> dict[str, Any] | None:
    """Refresh a cached USD/GBP reference rate, never failing product monitoring.

    Frankfurter provides dated reference rates without an API key. We cache the
    response in state.json to avoid calling the FX service on every 5-minute run.
    If the service is unavailable, a recent cached rate may be used for display;
    old rates are not presented as current. Failed lookups are held for six
    hours so a third-party FX outage does not cause one request every run.
    """
    now = now or utc_now()
    cached = state.get("fx_reference")
    if valid_fx_reference(cached):
        fetched_at = parse_utc(cached.get("fetched_at"))
        if fetched_at and now - fetched_at < timedelta(hours=FX_CACHE_HOURS):
            return cached

    retry_after = parse_utc(state.get("fx_retry_after"))
    if retry_after and now < retry_after:
        return cached if valid_fx_reference(cached) else None

    try:
        response = session.get(FX_RATE_URL, timeout=min(10, REQUEST_TIMEOUT))
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("FX service returned an unexpected response.")
        base = str(data.get("base", "")).upper()
        quote = str(data.get("quote", "")).upper()
        rate = Decimal(str(data.get("rate")))
        rate_date = datetime.strptime(str(data.get("date")), "%Y-%m-%d").date()
        if base != "USD" or quote != "GBP" or not rate.is_finite() or rate <= 0:
            raise ValueError("FX service returned an invalid USD/GBP reference rate.")
        if rate_date > now.date():
            raise ValueError("FX service returned a future-dated reference rate.")
        reference = {
            "base": base,
            "quote": quote,
            "rate": format(rate, "f"),
            "date": rate_date.isoformat(),
            "fetched_at": utc_iso(now),
            "source": "Frankfurter",
        }
        state["fx_reference"] = reference
        state["fx_retry_after"] = None
        log.info(
            "Updated reference exchange rate: 1 USD = %s GBP (rate date %s).",
            reference["rate"], reference["date"],
        )
        return reference
    except Exception as exc:
        log.warning("Could not refresh USD/GBP reference rate: %s", exc)
        state["fx_retry_after"] = utc_iso(now + timedelta(hours=6))
        if valid_fx_reference(cached):
            try:
                old_date = datetime.strptime(cached["date"], "%Y-%m-%d").date()
                if 0 <= (now.date() - old_date).days <= FX_MAX_STALE_DAYS:
                    log.warning("Using cached FX reference rate dated %s for approximate display only.", cached["date"])
                    return cached
            except (KeyError, TypeError, ValueError):
                pass
        state["fx_reference"] = None
        return None


def format_price(
    price: str | None,
    currency: str | None,
    fx_reference: dict[str, Any] | None = None,
) -> str:
    """Show Rockstar's original listing price followed by a UK GBP estimate.

    The first amount is always the actual price and currency reported by
    Rockstar. For USD listings, a dated GBP reference rate provides an
    informational UK estimate. If Rockstar already reports GBP, the UK
    estimate is the same amount and no conversion is performed. Converted
    values are display-only and never affect stored prices or price alerts.
    """
    if price is None:
        return "Price not reliably shown by Rockstar"
    curr = (currency or "").upper()
    try:
        amount = Decimal(str(price))
        if not amount.is_finite() or amount < 0:
            return "Price not reliably shown by Rockstar"
    except (InvalidOperation, ValueError):
        return "Price not reliably shown by Rockstar"

    if curr == "GBP":
        # Rockstar already supplied a UK-pound price: preserve it and avoid
        # presenting a redundant USD conversion.
        original = f"🇬🇧 **£{amount:.2f}**"
        return f"{original}  ·  🇬🇧 UK estimate: **£{amount:.2f}** _(already priced in GBP)_"

    if curr == "USD":
        original = f"🇺🇸 **US${amount:.2f}**"
        if not valid_fx_reference(fx_reference):
            return f"{original}  ·  🇬🇧 UK estimate temporarily unavailable"
        rate = Decimal(str(fx_reference["rate"]))
        converted = (amount * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        rate_date = datetime.strptime(str(fx_reference["date"]), "%Y-%m-%d").strftime("%d %b %Y")
        return (
            f"{original}  ·  🇬🇧 UK estimate: **£{converted:.2f}** "
            f"_(reference rate: {rate_date}; approximate only)_"
        )

    symbols = {"EUR": "€", "CAD": "CA$", "AUD": "A$", "PLN": "zł", "JPY": "¥"}
    prefix = symbols.get(curr, f"{curr} " if curr else "")
    original = f"{prefix}{amount:.2f}"
    return f"{original}  ·  UK estimate unavailable for this source currency"


def choose_notification_route(
    item: dict[str, Any],
    observed_status: str,
    old_status: str,
    alerts: list[str],
) -> tuple[str, str, int]:
    """Route priority products first; otherwise route confirmed stock events."""
    is_priority = bool(item.get("priority")) or item.get("url") in PRIORITY_PRODUCT_URLS
    if not alerts:
        return "status", "📋 INITIAL STATUS BASELINE", ROUTE_DEFAULT_COLORS["status"]
    if is_priority:
        if observed_status == "out_of_stock" and old_status != "out_of_stock":
            return "priority", "🔴 PRIORITY PRODUCT — OUT OF STOCK", EVENT_COLORS["out_of_stock"]
        if observed_status == "in_stock" and old_status != "in_stock":
            return "priority", "🟢 PRIORITY PRODUCT — IN STOCK / RESTOCK", EVENT_COLORS["restock"]
        if any("OPTIONS NOW AVAILABLE" in alert for alert in alerts):
            return "priority", "🟢 PRIORITY PRODUCT — OPTION AVAILABLE", EVENT_COLORS["in_stock"]
        if any("OPTIONS NOW UNAVAILABLE" in alert for alert in alerts):
            return "priority", "🔴 PRIORITY PRODUCT — OPTION UNAVAILABLE", EVENT_COLORS["out_of_stock"]
        if any("PRICE DROP" in alert for alert in alerts):
            return "priority", "💰 PRIORITY PRODUCT — PRICE DROP", EVENT_COLORS["price_drop"]
        if any("PRICE INCREASE" in alert for alert in alerts):
            return "priority", "🟠 PRIORITY PRODUCT — PRICE INCREASE", EVENT_COLORS["price_increase"]
        if observed_status == "preorder" and old_status != "preorder":
            return "priority", "🟡 PRIORITY PRODUCT — PRE-ORDER", EVENT_COLORS["preorder"]
        if observed_status == "backorder" and old_status != "backorder":
            return "priority", "🟠 PRIORITY PRODUCT — BACKORDER", EVENT_COLORS["backorder"]
        return "priority", "🟣 PRIORITY WATCHLIST UPDATE", ROUTE_DEFAULT_COLORS["priority"]

    if observed_status != old_status:
        if observed_status == "out_of_stock":
            if old_status in ("in_stock", "preorder", "backorder"):
                return "out_of_stock", "🔴 PRODUCT NOW OUT OF STOCK", EVENT_COLORS["out_of_stock"]
            return "status", "🟣 STOCK STATUS FIRST CONFIRMED AS OUT OF STOCK", EVENT_COLORS["unknown"]
        if observed_status == "in_stock":
            label = "🟢 PRODUCT RESTOCKED" if old_status == "out_of_stock" else "🟢 PRODUCT AVAILABILITY CONFIRMED"
            return "in_stock", label, EVENT_COLORS["in_stock"]
        if observed_status == "preorder":
            return "status", "🟡 PRE-ORDER STATUS UPDATE", EVENT_COLORS["preorder"]
        if observed_status == "backorder":
            return "status", "🟠 BACKORDER STATUS UPDATE", EVENT_COLORS["backorder"]

    if any("OPTIONS NOW AVAILABLE" in alert for alert in alerts):
        return "in_stock", "🟢 PRODUCT OPTIONS NOW AVAILABLE", EVENT_COLORS["in_stock"]
    if any("OPTIONS NOW UNAVAILABLE" in alert for alert in alerts):
        return "status", "🔴 PRODUCT OPTION NO LONGER AVAILABLE", EVENT_COLORS["out_of_stock"]
    if any("PRICE DROP" in alert for alert in alerts):
        return "status", "💰 PRODUCT PRICE DROP", EVENT_COLORS["price_drop"]
    if any("PRICE INCREASE" in alert for alert in alerts):
        return "status", "🟠 PRODUCT PRICE INCREASE", EVENT_COLORS["price_increase"]
    return "status", "🔵 PRODUCT PAGE UPDATE", ROUTE_DEFAULT_COLORS["status"]


def compare_and_alert(state: dict[str, Any], item: dict[str, str], observed: dict[str, Any]) -> list[str]:
    url, name = item["url"], item["name"]
    products = state.setdefault("products", {})
    previous = products.get(url)
    if isinstance(previous, str):
        previous = {"digest": previous, "availability": "unknown", "price": None, "currency": None, "variants": []}

    previous_availability_history = previous.get("availability_history", []) if isinstance(previous, dict) else []
    previous_price_history = previous.get("price_history", []) if isinstance(previous, dict) else []
    if not isinstance(previous_price_history, list):
        previous_price_history = []
    # Keep the actual store amount and its currency together. If an earlier
    # GBP-only build suppressed USD as the current price, recover the last
    # original-currency observation from its labelled history when available.
    previous_currency = previous.get("currency") if isinstance(previous, dict) else None
    previous_price = previous.get("price") if isinstance(previous, dict) else None
    if money_value(previous_price) is None or not previous_currency:
        latest_source_history = next((
            entry for entry in reversed(previous_price_history)
            if isinstance(entry, dict)
            and entry.get("currency") in {"USD", "GBP"}
            and money_value(entry.get("price")) is not None
        ), None)
        if latest_source_history:
            previous_price = latest_source_history.get("price")
            previous_currency = latest_source_history.get("currency")

    observed_price = observed.get("price")
    observed_currency = (observed.get("currency") or "").upper() or None
    if money_value(observed_price) is None or not observed_currency:
        observed_price = None
        observed_currency = None

    current = {
        "availability": observed.get("availability", "unknown"),
        # Persist the store's original price/currency. FX values are display-only.
        "price": observed_price,
        "currency": observed_currency,
        "price_note": observed.get("price_note"),
        "image_url": observed.get("image_url") or (previous.get("image_url") if isinstance(previous, dict) else None),
        "variants": observed.get("variants", []) if isinstance(observed.get("variants"), list) else [],
        "availability_history": list(previous_availability_history) if isinstance(previous_availability_history, list) else [],
        "price_history": list(previous_price_history),
    }
    old_status = previous.get("availability", "unknown") if isinstance(previous, dict) else "unknown"
    observed_status = current["availability"]
    old_price = previous_price
    old_currency = previous_currency
    observed_price = current["price"]
    observed_currency = current["currency"]

    # Preserve the last known good values when Rockstar's HTML does not expose
    # a reliable signal on this request. Unknown must never mean sold out.
    if observed_status == "unknown" and old_status != "unknown":
        current["availability"] = old_status
    # Exchange-rate estimates are never persisted as product listing prices.
    if not current["variants"] and isinstance(previous, dict):
        current["variants"] = previous.get("variants", [])
    if ALERT_ON_PAGE_TEXT_CHANGES:
        current["digest"] = observed.get("digest")

    alerts: list[str] = []
    now_stamp = utc_iso()

    # Keep a compact event history, rather than writing a new state commit for
    # every five-minute check when nothing meaningful has changed.
    if observed_status != "unknown" and (not current["availability_history"] or observed_status != old_status):
        current["availability_history"].append({"status": observed_status, "observed_at": now_stamp})
        current["availability_history"] = current["availability_history"][-50:]
    if observed_price is not None and observed_currency:
        price_changed = (
            old_price is None
            or observed_price != old_price
            or (observed_currency and old_currency and observed_currency != old_currency)
        )
        if not current["price_history"] or price_changed:
            current["price_history"].append({
                "price": observed_price,
                "currency": observed_currency,
                "observed_at": now_stamp,
            })
            current["price_history"] = current["price_history"][-50:]

    if isinstance(previous, dict):
        new_status = current["availability"]
        if observed_status != "unknown" and new_status != old_status:
            if new_status == "in_stock":
                if old_status == "out_of_stock":
                    alerts.append("🟢 **RESTOCK — NOW CONFIRMED IN STOCK**")
                else:
                    alerts.append("🟢 **STOCK AVAILABILITY NOW CONFIRMED**")
            elif new_status == "out_of_stock":
                if old_status in ("in_stock", "preorder", "backorder"):
                    alerts.append("🔴 **NOW CONFIRMED OUT OF STOCK**")
                else:
                    alerts.append("🟣 **STOCK STATUS FIRST CONFIRMED AS OUT OF STOCK**")
            elif new_status == "preorder":
                alerts.append("🟡 **PRE-ORDER AVAILABLE**")
            elif new_status == "backorder":
                alerts.append("🟠 **BACKORDER AVAILABLE**")

        new_price = current["price"]
        new_currency = current["currency"]
        if new_price is not None and old_price is not None and (
            new_price != old_price or (new_currency and old_currency and new_currency != old_currency)
        ):
            old_display = format_price(old_price, old_currency, state.get("fx_reference"))
            new_display = format_price(new_price, new_currency, state.get("fx_reference"))
            if old_currency and new_currency and old_currency == new_currency:
                try:
                    old_amount, new_amount = Decimal(str(old_price)), Decimal(str(new_price))
                    if not old_amount.is_finite() or not new_amount.is_finite():
                        raise InvalidOperation
                except (InvalidOperation, ValueError):
                    alerts.append(f"💷 **PRICE CHANGE (comparison unavailable):** {old_display} → {new_display}")
                else:
                    if new_amount < old_amount:
                        percentage = ((old_amount - new_amount) / old_amount * 100) if old_amount else None
                        suffix = f" ({percentage:.1f}% lower)" if percentage is not None else ""
                        alerts.append(f"💷 **PRICE DROP (measured in {new_currency}):** {old_display} → {new_display}{suffix}")
                    elif new_amount > old_amount:
                        percentage = ((new_amount - old_amount) / old_amount * 100) if old_amount else None
                        suffix = f" ({percentage:.1f}% higher)" if percentage is not None else ""
                        alerts.append(f"💷 **PRICE INCREASE (measured in {new_currency}):** {old_display} → {new_display}{suffix}")
                    else:
                        alerts.append(f"💷 **PRICE CURRENCY/DETAIL CHANGE:** {old_display} → {new_display}")
            else:
                # Missing or different currency metadata makes a percentage
                # comparison unsafe; report a change without claiming a drop.
                alerts.append(f"💷 **PRICE CHANGE (currency not confirmed/comparable):** {old_display} → {new_display}")
        elif old_price is None and new_price is not None:
            alerts.append(f"💷 **PRICE NOW CONFIRMED:** {format_price(new_price, new_currency, state.get('fx_reference'))}")

        previous_variants = previous.get("variants", [])
        if not isinstance(previous_variants, list):
            previous_variants = []
        old_variants = {
            variant.get("name"): variant.get("availability")
            for variant in previous_variants if isinstance(variant, dict)
        }
        new_variants = {
            variant.get("name"): variant.get("availability")
            for variant in current.get("variants", []) if isinstance(variant, dict)
        }
        newly_available = [
            variant_name for variant_name, status in new_variants.items()
            if status in ("in_stock", "preorder") and old_variants.get(variant_name) not in ("in_stock", "preorder")
        ]
        newly_unavailable = [
            variant_name for variant_name, status in new_variants.items()
            if status == "out_of_stock" and old_variants.get(variant_name) not in (None, "out_of_stock")
        ]
        if newly_available:
            alerts.append("📏 **OPTIONS NOW AVAILABLE:** " + ", ".join(newly_available[:12]))
        if newly_unavailable:
            alerts.append("📏 **OPTIONS NOW UNAVAILABLE:** " + ", ".join(newly_unavailable[:12]))

        if ALERT_ON_PAGE_TEXT_CHANGES and previous.get("digest") != current.get("digest") and not alerts:
            alerts.append("🔎 **PRODUCT PAGE CONTENT CHANGED.** No definite stock or price change was confirmed; please review the listing.")
    # First observation is a baseline, not a fabricated restock alert.
    products[url] = current
    if alerts:
        route, embed_title, embed_color = choose_notification_route(
            item, observed_status, old_status, alerts
        )
        queue_discord(
            state,
            "🌴 **ROCKSTAR MERCH UPDATE**\n"
            f"**Item:** {name}\n"
            + "\n".join(alerts)
            + f"\n**Current page reading:** {describe_availability(current.get('availability', 'unknown'))}"
            + f"\n**Store price:** {format_price(current.get('price'), current.get('currency'), state.get('fx_reference'))}"
            + (f"\n_{current['price_note']}_" if current.get("price_note") else "")
            + "\n_Automated page reading. Open Rockstar and confirm the exact size/variant before checkout._",
            route=route, title=embed_title, color=embed_color, url=url,
            image_url=current.get("image_url"),
        )
        log.info("Product-change notification queued for %s via %s.", name, route)
    return alerts


def validate_webhook() -> None:
    missing = [route for route, url in configured_webhooks().items() if not url.startswith((
        "https://discord.com/api/webhooks/",
        "https://discordapp.com/api/webhooks/",
    ))]
    if missing:
        secret_names = {
            "priority": "DISCORD_WEBHOOK_PRIORITY",
            "in_stock": "DISCORD_WEBHOOK_IN_STOCK",
            "out_of_stock": "DISCORD_WEBHOOK_OUT_OF_STOCK (or existing DISCORD_WEBHOOK_URL)",
            "status": "DISCORD_WEBHOOK_STATUS",
        }
        details = "; ".join(secret_names[route] for route in missing)
        raise RuntimeError("Missing or invalid Discord webhook secret(s): " + details)


def _should_send_heartbeat(state: dict[str, Any], now: datetime) -> bool:
    previous = parse_utc(state.get("last_heartbeat_at"))
    if previous is None:
        state["last_heartbeat_at"] = utc_iso(now)
        return False
    if now - previous >= timedelta(minutes=HEARTBEAT_INTERVAL_MINUTES):
        state["last_heartbeat_at"] = utc_iso(now)
        return True
    return False


def main() -> int:
    validate_webhook()
    if SEND_DISCORD_TEST:
        test_cards = {
            "priority": ("🟣 PRIORITY CHANNEL TEST", ROUTE_DEFAULT_COLORS["priority"]),
            "in_stock": ("🟢 IN-STOCK CHANNEL TEST", EVENT_COLORS["in_stock"]),
            "out_of_stock": ("🔴 OUT-OF-STOCK CHANNEL TEST", EVENT_COLORS["out_of_stock"]),
            "status": ("🔵 BOT-STATUS CHANNEL TEST", ROUTE_DEFAULT_COLORS["status"]),
        }
        for route, (title, color) in test_cards.items():
            message = f"🧪 **{title}**\nDiscord routing is connected for the `{route}` destination."
            send_discord(route, _discord_payload(message, route, title=title, color=color))
        log.info("Discord routing tests delivered to all four configured channels.")
    state = load_state()
    now = utc_now()
    # One small, cached USD/GBP reference-rate lookup per day. FX failure never
    # prevents Rockstar product checks or stock alerts from running.
    refresh_fx_reference(state, now)
    robots_cache: dict[str, RobotFileParser] = {}

    # Old notifications are delivered first; new ones are delivered after the
    # monitoring pass. A failed delivery stays in state.json for a later run.
    delivered_before = deliver_outbox(state, limit=MAX_NOTIFICATIONS_PER_RUN)
    save_state(state)

    new_items, discovery_failures, discovery_deferred = add_discovered_products(state, robots_cache, now)
    items = load_watchlist()
    log.info(
        "Starting monitor pass: %s watched products; %s new catalogue listings added; discovery interval %s minutes.",
        len(items), len(new_items), DISCOVERY_INTERVAL_MINUTES,
    )

    successes = product_failures = unknowns = product_deferred = 0
    baseline_rows: list[str] = []
    new_rows: list[str] = []
    new_available_rows: list[str] = []
    new_urls = {item["url"] for item in new_items}

    for item in items:
        url, name = item["url"], item["name"]
        if failure_is_in_cooldown(state, url, now):
            product_deferred += 1
            log.info("Deferring %s until its failure retry time.", name)
            continue
        try:
            html = get_page(url, robots_cache)
            observed = extract_product_data(html, url)
            first_observation = url not in state.setdefault("products", {})
            compare_and_alert(state, item, observed)
            if observed["availability"] == "unknown":
                unknowns += 1
            if first_observation:
                row = (
                    f"• **{name}** — {describe_availability(observed['availability'])}; "
                    f"price: {format_price(observed['price'], observed['currency'])}\n{url}"
                )
                if url in new_urls and observed["availability"] == "in_stock":
                    new_available_rows.append(row)
                elif url in new_urls:
                    new_rows.append(row)
                else:
                    baseline_rows.append(row)
            clear_failure(state, url, name)
            successes += 1
            log.info(
                "Checked %s | stock=%s | price=%s",
                name, describe_availability(observed["availability"]),
                format_price(observed["price"], observed["currency"], state.get("fx_reference")),
            )
        except Exception as exc:
            product_failures += 1
            log.exception("Could not check %s", name)
            record_failure(state, url, name, exc, now)

    for start in range(0, len(baseline_rows), 6):
        queue_discord(
            state,
            "🔎 **INITIAL MONITORING BASELINE**\n"
            + "\n".join(baseline_rows[start:start + 6])
            + "\nThese are first observations, not stock-transition alerts. 'Not confirmed' does not mean sold out.",
            route="status", title="📋 INITIAL WATCHLIST BASELINE", color=ROUTE_DEFAULT_COLORS["status"],
        )
    for start in range(0, len(new_rows), 6):
        queue_discord(
            state,
            "📋 **INITIAL CHECK RESULTS FOR NEWLY ADDED LISTINGS**\n"
            + "\n".join(new_rows[start:start + 6])
            + "\nInitial out-of-stock/unknown readings are baselines, not sold-out alerts.",
            route="status", title="📋 INITIAL STATUS OF NEW LISTINGS", color=ROUTE_DEFAULT_COLORS["status"],
        )
    for start in range(0, len(new_available_rows), 6):
        queue_discord(
            state,
            "🟢 **NEWLY DISCOVERED LISTINGS ALREADY SHOWING AVAILABILITY**\n"
            + "\n".join(new_available_rows[start:start + 6])
            + "\nThese are first observations, not restock claims. Confirm size/variant on Rockstar before checkout.",
            route="in_stock", title="🟢 NEW LISTINGS — AVAILABILITY CONFIRMED", color=EVENT_COLORS["in_stock"],
        )

    failures = discovery_failures + product_failures
    deferred = discovery_deferred + product_deferred
    if _should_send_heartbeat(state, now):
        queue_discord(
            state,
            "💚 **VICE CITY MERCH MONITOR HEALTH CHECK**\n"
            f"Watched listings: **{len(items)}** | Checked successfully: **{successes}** | "
            f"Failures this run: **{failures}** | Deferred by retry backoff: **{deferred}** | "
            f"Stock status not confirmed: **{unknowns}**\n"
            f"New listings added this run: **{len(new_items)}**\n"
            "This is a monitoring-health report, not a claim that every item has confirmed stock.",
            route="status", title="💚 HOURLY MONITOR HEALTH REPORT", color=EVENT_COLORS["health"],
        )

    save_state(state)
    remaining_delivery_budget = max(0, MAX_NOTIFICATIONS_PER_RUN - delivered_before)
    delivered_after = deliver_outbox(state, limit=remaining_delivery_budget)
    delivered = delivered_before + delivered_after
    save_state(state)
    pending = len(state.get("outbox", []))
    log.info(
        "Monitor pass finished: %s successful checks, %s unknown stock readings, "
        "%s new products, %s failures, %s checks deferred, "
        "%s Discord messages delivered, %s still queued.",
        successes, unknowns, len(new_items), failures, deferred, delivered, pending,
    )
    return 1 if failures or pending else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log.exception("Monitor could not start: %s", exc)
        status_url = WEBHOOK_STATUS_URL
        if status_url.startswith(("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")):
            try:
                message = (
                    f"{type(exc).__name__}: {str(exc)[:350]}\n"
                    "No stock conclusion should be drawn from this failed run."
                )
                send_discord("status", _discord_payload(
                    message, "status", title="🚨 MONITOR FAILED TO START", color=EVENT_COLORS["error"]
                ))
            except Exception:
                log.exception("Could not send fatal-error alert to the status channel.")
        sys.exit(1)
