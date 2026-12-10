"""Vice City Merch Monitor

One run checks the configured product pages once, records state.json, and exits.
Designed to be triggered by GitHub Actions / Google Apps Script every five minutes.
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
WATCHLIST_FILE = Path("watchlist.csv")
STATE_FILE = Path("state.json")
USER_AGENT = "ViceCityMerchMonitor/2.0 (personal product availability checker)"
REQUEST_TIMEOUT = 20
MAX_ATTEMPTS = 3
HEARTBEAT_EVERY_RUNS = 12
DISCOVERY_EVERY_RUNS = 3

DISCOVERY_PAGES = [
    "https://store.rockstargames.com/grand-theft-auto-vi-collection",
    "https://store.rockstargames.com/gta-new-arrivals",
]

DISCOVERY_TERMS = (
    "grand theft auto vi", "gta vi", "gta 6", "vice city", "macca",
    "manatee", "leonida", "goodtime state",
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)

session = requests.Session()
session.headers.update({
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
})


class StoreAccessError(RuntimeError):
    """Raised when Rockstar blocks a request or robots.txt disallows it."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def send_discord(message: str) -> None:
    if not WEBHOOK_URL.startswith((
        "https://discord.com/api/webhooks/",
        "https://discordapp.com/api/webhooks/",
    )):
        raise RuntimeError(
            "DISCORD_WEBHOOK_URL is missing or is not a valid Discord webhook URL."
        )

    response = session.post(
        WEBHOOK_URL,
        json={
            "content": message[:1900],
            "allowed_mentions": {"parse": []},
        },
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()


def load_watchlist() -> list[dict[str, str]]:
    if not WATCHLIST_FILE.exists():
        raise FileNotFoundError("watchlist.csv is missing from the repository.")

    items: list[dict[str, str]] = []

    with WATCHLIST_FILE.open("r", newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)

        if not reader.fieldnames or not {"name", "url"}.issubset(
            {field.strip().lower() for field in reader.fieldnames}
        ):
            raise ValueError("watchlist.csv must have 'name' and 'url' columns.")

        for row in reader:
            lowered = {
                (key or "").strip().lower(): value
                for key, value in row.items()
            }

            name = (lowered.get("name") or "").strip()
            url = (lowered.get("url") or "").strip()

            if name and url.startswith("https://"):
                items.append({"name": name, "url": url})
            elif name or url:
                logging.warning(
                    "Skipping incomplete/unsupported watchlist row: %s", name
                )

    if not items:
        raise ValueError("No valid HTTPS products found in watchlist.csv.")

    return items


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {
            "schema_version": 2,
            "products": {},
            "errors": {},
            "discovered": {},
        }

    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        logging.warning(
            "Could not read existing state.json; starting a fresh baseline: %s",
            exc,
        )
        return {
            "schema_version": 2,
            "products": {},
            "errors": {},
            "discovered": {},
        }

    if not isinstance(data, dict):
        data = {}

    if isinstance(data.get("products"), dict):
        data.setdefault("errors", {})
        data.setdefault("discovered", {})
        data.setdefault("run_count", 0)
        data["schema_version"] = 2
        return data

    migrated = {
        "schema_version": 2,
        "products": {},
        "errors": {},
        "discovered": {},
        "run_count": 0,
    }

    for key, value in data.items():
        if (
            isinstance(key, str)
            and key.startswith("https://")
            and isinstance(value, str)
        ):
            migrated["products"][key] = {
                "digest": value,
                "availability": "unknown",
                "price": None,
                "variants": [],
            }

    return migrated


def save_state(state: dict[str, Any]) -> None:
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(state, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    temporary.replace(STATE_FILE)


def get_robots_parser(
    url: str,
    cache: dict[str, RobotFileParser],
) -> RobotFileParser:

    parsed = urlparse(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"

    if robots_url in cache:
        return cache[robots_url]

    response = session.get(robots_url, timeout=REQUEST_TIMEOUT)

    if response.status_code in (401, 403, 429):
        raise StoreAccessError(
            f"Could not check robots.txt ({response.status_code}); "
            "stopping to respect store restrictions."
        )

    if response.status_code >= 500:
        raise StoreAccessError(
            f"Rockstar robots.txt returned HTTP {response.status_code}."
        )

    parser = RobotFileParser()
    parser.set_url(robots_url)

    if response.status_code == 404:
        parser.parse([])
    else:
        response.raise_for_status()
        parser.parse(response.text.splitlines())

    cache[robots_url] = parser
    return parser


def check_robots_allowed(
    url: str,
    cache: dict[str, RobotFileParser],
) -> None:

    parser = get_robots_parser(url, cache)

    if not parser.can_fetch(USER_AGENT, url):
        raise StoreAccessError(
            "Rockstar robots.txt disallows this page; no request was made."
        )


def get_page(
    url: str,
    robots_cache: dict[str, RobotFileParser],
) -> str:

    check_robots_allowed(url, robots_cache)

    last_error: Exception | None = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = session.get(url, timeout=REQUEST_TIMEOUT)

            if response.status_code in (403, 429):
                raise StoreAccessError(
                    f"Rockstar returned HTTP {response.status_code}. "
                    "The monitor will not bypass this restriction."
                )

            if (
                response.status_code in (500, 502, 503, 504)
                and attempt < MAX_ATTEMPTS
            ):
                time.sleep(1.5 * attempt)
                continue

            response.raise_for_status()

            content_type = response.headers.get("Content-Type", "").lower()

            if "html" not in content_type and "xml" not in content_type:
                raise ValueError(
                    f"Unexpected content type for {url}: "
                    f"{content_type or 'missing'}"
                )

            return response.text

        except StoreAccessError:
            raise

        except (requests.Timeout, requests.ConnectionError) as exc:
            last_error = exc

            if attempt < MAX_ATTEMPTS:
                time.sleep(1.5 * attempt)

        except requests.HTTPError as exc:
            last_error = exc
            status = (
                exc.response.status_code
                if exc.response is not None
                else None
            )

            if status in (403, 429):
                raise StoreAccessError(
                    f"Rockstar returned HTTP {status}; "
                    "check stopped without retrying."
                ) from exc

            if status not in (500, 502, 503, 504) or attempt >= MAX_ATTEMPTS:
                raise

            time.sleep(1.5 * attempt)

    raise RuntimeError(
        f"Request failed after {MAX_ATTEMPTS} attempts: {last_error}"
    )


def iter_dicts(value: Any):
    if isinstance(value, dict):
        yield value

        for child in value.values():
            yield from iter_dicts(child)

    elif isinstance(value, list):
        for child in value:
            yield from iter_dicts(child)


def normalise_availability(raw: Any) -> str:
    value = str(raw or "").lower().rsplit("/", 1)[-1].replace("_", "")
    value = re.sub(r"[^a-z]", "", value)

    if any(
        token in value
        for token in ("instock", "limitedavailability", "onlineonly")
    ):
        return "in_stock"

    if any(
        token in value
        for token in ("outofstock", "soldout", "discontinued")
    ):
        return "out_of_stock"

    if any(token in value for token in ("preorder", "presale")):
        return "preorder"

    if "backorder" in value:
        return "backorder"

    return "unknown"


def money_value(value: Any) -> str | None:
    if value is None or value == "":
        return None

    try:
        amount = Decimal(str(value).replace(",", "").strip())

        if amount < 0:
            return None

        return f"{amount:.2f}"

    except (InvalidOperation, ValueError):
        return None


def extract_product_data(html: str, url: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "html.parser")

    title_tag = soup.find("h1") or soup.find("title")
    title = title_tag.get_text(" ", strip=True) if title_tag else url

    offer_records: list[dict[str, Any]] = []
    schema_prices: list[str] = []
    schema_statuses: list[str] = []

    for script in soup.find_all(
        "script",
        attrs={"type": re.compile("ld\\+json", re.I)},
    ):
        raw = script.string or script.get_text()

        if not raw:
            continue

        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue

        for obj in iter_dicts(data):
            types = obj.get("@type", [])

            if isinstance(types, str):
                types = [types]

            if "Offer" not in types and "AggregateOffer" not in types:
                continue

            price = money_value(obj.get("price") or obj.get("lowPrice"))
            availability = normalise_availability(obj.get("availability"))
            offer_name = str(
                obj.get("name") or obj.get("sku") or ""
            ).strip()

            if price:
                schema_prices.append(price)

            if availability != "unknown":
                schema_statuses.append(availability)

            if offer_name or availability != "unknown" or price:
                offer_records.append({
                    "name": offer_name,
                    "sku": str(obj.get("sku") or "").strip(),
                    "availability": availability,
                    "price": price,
                })

    meta_price = None

    for selector in (
        'meta[property="product:price:amount"]',
        'meta[property="og:price:amount"]',
        'meta[itemprop="price"]',
        'meta[name="twitter:data1"]',
    ):
        tag = soup.select_one(selector)

        if tag and tag.get("content"):
            meta_price = money_value(tag["content"])

            if meta_price:
                break

    meta_status = "unknown"

    for selector in (
        'meta[property="product:availability"]',
        'meta[property="og:availability"]',
        'meta[itemprop="availability"]',
        'meta[name="availability"]',
    ):
        tag = soup.select_one(selector)

        if tag:
            raw_status = (
                tag.get("content")
                or tag.get("href")
                or tag.get_text(" ", strip=True)
            )

            meta_status = normalise_availability(raw_status)

            if meta_status != "unknown":
                break

    for unwanted in soup.select(
        "script, style, noscript, svg, header, footer, nav, aside"
    ):
        unwanted.decompose()

    for node in soup.find_all(True):
        marker = " ".join([
            str(node.get("id", "")),
            " ".join(node.get("class", []))
            if isinstance(node.get("class"), list)
            else str(node.get("class", "")),
        ]).lower()

        if any(
            word in marker
            for word in (
                "recommend",
                "related-product",
                "cross-sell",
                "upsell",
                "recently-viewed",
            )
        ):
            node.decompose()

    main_region = (
        soup.find("main")
        or soup.find(attrs={"role": "main"})
        or soup.body
        or soup
    )

    visible_text = " ".join(main_region.stripped_strings)
    visible_text = re.sub(r"\s+", " ", visible_text).strip()[:120000]

    lowered_text = visible_text.lower()

    has_out = bool(re.search(
        r"\b(out\s+of\s+stock|sold\s+out|currently unavailable|not available)\b",
        lowered_text,
    ))

    has_preorder = bool(re.search(
        r"\b(pre[- ]?order|pre[- ]?sale)\b",
        lowered_text,
    ))

    purchase_controls = " ".join(
        node.get_text(" ", strip=True)
        for node in main_region.find_all(["button", "a", "input"])
    ).lower()

    has_add_button = bool(re.search(
        r"\b(add to (cart|bag|basket)|buy now)\b",
        purchase_controls,
    ))

    has_in_stock = (
        bool(re.search(r"\b(in stock|available now)\b", lowered_text))
        or has_add_button
    )

    if "in_stock" in schema_statuses:
        availability = "in_stock"

    elif schema_statuses and all(
        value == "out_of_stock"
        for value in schema_statuses
    ):
        availability = "out_of_stock"

    elif "preorder" in schema_statuses:
        availability = "preorder"

    elif "backorder" in schema_statuses:
        availability = "backorder"

    elif meta_status != "unknown":
        availability = meta_status

    elif has_out and not (has_in_stock or has_preorder):
        availability = "out_of_stock"

    elif has_preorder and not has_out:
        availability = "preorder"

    elif has_in_stock and not has_out:
        availability = "in_stock"

    else:
        availability = "unknown"

    price = schema_prices[0] if schema_prices else meta_price

    if price is None:
        visible_prices = {
            money_value(match.group(1))
            for match in re.finditer(
                r"£\s*([0-9][0-9,]*(?:\.\d{2})?)",
                visible_text,
            )
        }

        visible_prices.discard(None)

        if len(visible_prices) == 1:
            price = next(iter(visible_prices))

    variant_set = {
        (
            record["name"] or record["sku"],
            record["availability"],
            record["price"],
        )
        for record in offer_records
        if record["name"] or record["sku"]
    }

    variants = sorted(
        variant_set,
        key=lambda row: tuple(str(value or "") for value in row),
    )

    variant_data = [
        {"name": name, "availability": status, "price": amount}
        for name, status, amount in variants
    ]

    jsonld_text = " ".join(
        (script.string or script.get_text()).strip()
        for script in BeautifulSoup(
            html,
            "html.parser",
        ).find_all(
            "script",
            attrs={"type": re.compile("ld\\+json", re.I)},
        )
        if (script.string or script.get_text()).strip()
    )[:50000]

    digest_source = f"{title}\n{visible_text}\n{jsonld_text}"
    digest = hashlib.sha256(digest_source.encode("utf-8")).hexdigest()

    return {
        "title": title,
        "digest": digest,
        "availability": availability,
        "price": price,
        "variants": variant_data,
        "checked_at": utc_now(),
    }


def short_hash(value: str) -> str:
    return hashlib.sha256(
        value.encode("utf-8", errors="replace")
    ).hexdigest()[:16]


def record_failure(
    state: dict[str, Any],
    key: str,
    name: str,
    error: Exception,
) -> None:

    message = f"{type(error).__name__}: {str(error)[:240]}"
    fingerprint = short_hash(message)
    old = state.setdefault("errors", {}).get(key, {})
    count = int(old.get("count", 0)) + 1

    if old.get("fingerprint") != fingerprint:
        send_discord(
            "⚠️ **Vice City Merch Monitor CHECK FAILED**\n"
            f"**Item:** {name}\n"
            f"**Problem:** {message}\n"
            "The monitor will try again on a later scheduled check."
        )

        logging.error(
            "Failure alert sent for %s: %s",
            name,
            message,
        )

    state["errors"][key] = {
        "fingerprint": fingerprint,
        "message": message,
        "count": count,
        "last_seen": utc_now(),
    }


def clear_failure(
    state: dict[str, Any],
    key: str,
    name: str,
) -> None:

    old = state.setdefault("errors", {}).pop(key, None)

    if old:
        send_discord(
            "✅ **Monitoring recovered**\n"
            f"**Item:** {name}\n"
            "The product page can be checked successfully again."
        )


def describe_availability(value: str) -> str:
    return {
        "in_stock": "IN STOCK",
        "out_of_stock": "OUT OF STOCK",
        "preorder": "PRE-ORDER",
        "backorder": "BACKORDER",
        "unknown": "not confirmed by the page",
    }.get(value, "not confirmed by the page")


def compare_and_alert(
    state: dict[str, Any],
    item: dict[str, str],
    current: dict[str, Any],
) -> None:

    url = item["url"]
    name = item["name"]

    previous = state.setdefault("products", {}).get(url)

    if isinstance(previous, str):
        previous = {
            "digest": previous,
            "availability": "unknown",
            "price": None,
            "variants": [],
        }

    alerts: list[str] = []

    if previous is None:
        if current["availability"] in ("in_stock", "preorder"):
            alerts.append(
                f"🟢 First check finds this item marked "
                f"**{describe_availability(current['availability'])}**."
            )

        logging.info(
            "Baseline saved for %s (stock: %s; price: %s)",
            name,
            describe_availability(current["availability"]),
            current["price"] or "not shown",
        )

    else:
        old_stock = previous.get("availability", "unknown")
        new_stock = current["availability"]

        if old_stock != new_stock and new_stock != "unknown":
            if new_stock == "in_stock":
                alerts.append("🟢 **RESTOCK / IN STOCK**")

            elif new_stock == "out_of_stock":
                alerts.append("🔴 **NOW OUT OF STOCK**")

            elif new_stock == "preorder":
                alerts.append("🟡 **PRE-ORDER AVAILABLE**")

            elif new_stock == "backorder":
                alerts.append("🟠 **BACKORDER AVAILABLE**")

        old_price = previous.get("price")
        new_price = current.get("price")

        if old_price != new_price and new_price is not None:
            if old_price is None:
                alerts.append(
                    f"💷 Price is now listed as **£{new_price}**."
                )
            else:
                alerts.append(
                    f"💷 **PRICE CHANGE:** £{old_price} → £{new_price}"
                )

        old_variants = previous.get("variants", [])
        new_variants = current.get("variants", [])

        if old_variants and new_variants and old_variants != new_variants:
            alerts.append(
                "📏 **Product options/variant availability changed.** "
                "Open the listing to check sizes and options."
            )

        if previous.get("digest") != current.get("digest") and not alerts:
            alerts.append(
                "🔎 **PRODUCT PAGE CHANGED.** The page content changed, "
                "but a definite stock or price change could not be confirmed. "
                "Please check the listing."
            )

    if alerts:
        send_discord(
            "🌴 **ROCKSTAR MERCH UPDATE**\n"
            f"**Item:** {name}\n"
            + "\n".join(alerts)
            + f"\n{url}\n"
            "_Please open Rockstar to confirm the live listing and selected size._"
        )

        logging.info("Product update alert sent for %s", name)

    state["products"][url] = current


def canonical_product_url(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}"


def add_products_to_watchlist(
    products: list[tuple[str, str]],
) -> list[tuple[str, str]]:

    """Append newly discovered Rockstar product URLs without duplicating entries."""

    if not products:
        return []

    existing_rows: list[dict[str, str]] = []
    fieldnames = ["name", "url"]

    if WATCHLIST_FILE.exists():
        with WATCHLIST_FILE.open(
            "r",
            newline="",
            encoding="utf-8-sig",
        ) as handle:

            reader = csv.DictReader(handle)

            if reader.fieldnames:
                fieldnames = [
                    field.strip()
                    for field in reader.fieldnames
                ]

                lower_fields = {
                    field.lower()
                    for field in fieldnames
                }

                if not {"name", "url"}.issubset(lower_fields):
                    raise ValueError(
                        "watchlist.csv must contain name and url columns."
                    )

                for source_row in reader:
                    row = {}

                    for original, cleaned in zip(
                        reader.fieldnames,
                        fieldnames,
                    ):
                        row[cleaned] = source_row.get(original, "") or ""

                    existing_rows.append(row)

    name_field = next(
        field for field in fieldnames if field.lower() == "name"
    )

    url_field = next(
        field for field in fieldnames if field.lower() == "url"
    )

    existing_urls = {
        canonical_product_url(str(row.get(url_field, "")).strip())
        for row in existing_rows
        if str(row.get(url_field, "")).strip()
    }

    added: list[tuple[str, str]] = []

    for name, url in products:
        clean_url = canonical_product_url(url)

        if clean_url in existing_urls:
            continue

        row = {field: "" for field in fieldnames}
        row[name_field] = name.strip()[:160]
        row[url_field] = clean_url

        existing_rows.append(row)
        existing_urls.add(clean_url)

        added.append((name.strip()[:160], clean_url))

    if added:
        temporary = WATCHLIST_FILE.with_suffix(".tmp")

        with temporary.open(
            "w",
            newline="",
            encoding="utf-8",
        ) as handle:

            writer = csv.DictWriter(
                handle,
                fieldnames=fieldnames,
                extrasaction="ignore",
            )

            writer.writeheader()
            writer.writerows(existing_rows)

        temporary.replace(WATCHLIST_FILE)

        logging.info(
            "Automatically added %s newly discovered product(s) to watchlist.csv.",
            len(added),
        )

    return added


def discover_new_products(
    state: dict[str, Any],
    robots_cache: dict[str, RobotFileParser],
) -> None:

    known = state.setdefault("discovered", {})
    candidates: dict[str, str] = {}

    for listing_url in DISCOVERY_PAGES:
        try:
            html = get_page(listing_url, robots_cache)
            soup = BeautifulSoup(html, "html.parser")

            for anchor in soup.find_all("a", href=True):
                href = urljoin(listing_url, anchor["href"])
                parsed = urlparse(href)

                if parsed.netloc.lower() != "store.rockstargames.com":
                    continue

                if not parsed.path.startswith("/merchandise/"):
                    continue

                label = re.sub(
                    r"\s+",
                    " ",
                    anchor.get_text(" ", strip=True),
                ).strip()

                if not label:
                    image = anchor.find("img")

                    label = (
                        (image.get("alt", "") if image else "")
                        or anchor.get("aria-label", "")
                        or anchor.get("title", "")
                    )

                    label = re.sub(
                        r"\s+",
                        " ",
                        str(label),
                    ).strip()

                if not label:
                    label = (
                        parsed.path.rstrip("/")
                        .rsplit("/", 1)[-1]
                        .replace("-", " ")
                        .title()
                    )

                label_lower = label.lower()
                path_lower = parsed.path.lower()

                is_dedicated_gta_collection = (
                    "grand-theft-auto-vi-collection" in listing_url
                )

                matches_gta_terms = any(
                    term in label_lower
                    or term.replace(" ", "-") in path_lower
                    for term in DISCOVERY_TERMS
                )

                if not is_dedicated_gta_collection and not matches_gta_terms:
                    continue

                if label_lower in {
                    "shop now",
                    "learn more",
                    "view product",
                    "quick view",
                }:
                    continue

                clean_url = canonical_product_url(
                    f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                )

                if clean_url not in known:
                    candidates[clean_url] = label[:160]

        except Exception as exc:
            record_failure(
                state,
                f"discovery:{listing_url}",
                "GTA VI merchandise listing",
                exc,
            )

        else:
            clear_failure(
                state,
                f"discovery:{listing_url}",
                "GTA VI merchandise listing",
            )

    if not candidates:
        return

    first_catalogue_scan = not known

    if first_catalogue_scan:
        for url, name in candidates.items():
            known[url] = {
                "name": name,
                "first_seen": utc_now(),
                "baseline": True,
            }

        logging.info(
            "Initial GTA VI catalogue baseline recorded: %s listing(s).",
            len(candidates),
        )

        return

    added_rows = add_products_to_watchlist([
        (name, url)
        for url, name in candidates.items()
    ])

    added_urls = {
        url
        for _, url in added_rows
    }

    for url, name in candidates.items():
        known[url] = {
            "name": name,
            "first_seen": utc_now(),
            "auto_added": url in added_urls,
        }

    if added_rows:
        lines = [
            f"• **{name}** — {url}"
            for name, url in added_rows
        ]

        for start in range(0, len(lines), 8):
            send_discord(
                "🆕 **NEW GTA VI MERCHANDISE FOUND AND ADDED AUTOMATICALLY**\n"
                + "\n".join(lines[start:start + 8])
                + "\n✅ Added to your watchlist automatically. "
                "Stock/price monitoring starts on the next five-minute run."
            )

        logging.info(
            "Discovered and auto-added %s new GTA VI merchandise page(s).",
            len(added_rows),
        )


def main() -> int:
    if not WEBHOOK_URL.startswith((
        "https://discord.com/api/webhooks/",
        "https://discordapp.com/api/webhooks/",
    )):
        raise RuntimeError(
            "DISCORD_WEBHOOK_URL is missing or invalid in GitHub Actions secrets."
        )

    items = load_watchlist()
    state = load_state()
    robots_cache: dict[str, RobotFileParser] = {}

    state["run_count"] = int(state.get("run_count", 0)) + 1
    run_count = state["run_count"]

    successes = 0
    failures = 0

    logging.info(
        "Starting one-shot check #%s for %s watched product(s).",
        run_count,
        len(items),
    )

    for item in items:
        url = item["url"]
        name = item["name"]

        try:
            html = get_page(url, robots_cache)
            current = extract_product_data(html, url)

            compare_and_alert(state, item, current)
            clear_failure(state, url, name)

            successes += 1

            logging.info(
                "Checked %s | stock=%s | price=%s",
                name,
                describe_availability(current["availability"]),
                current["price"] or "not shown",
            )

        except Exception as exc:
            failures += 1

            logging.exception("Could not check %s", name)

            record_failure(
                state,
                url,
                name,
                exc,
            )

    if run_count == 1 or run_count % DISCOVERY_EVERY_RUNS == 0:
        discover_new_products(state, robots_cache)

    if (
        successes == len(items)
        and failures == 0
        and run_count % HEARTBEAT_EVERY_RUNS == 0
    ):
        send_discord(
            "💚 **VICE CITY MERCH MONITOR HEALTH CHECK**\n"
            f"All {successes} watched product page(s) checked successfully.\n"
            "No missed-check errors were recorded in this run. Monitoring remains active."
        )

    state["last_run_at"] = utc_now()
    state["last_run_successes"] = successes
    state["last_run_failures"] = failures

    save_state(state)

    logging.info(
        "Finished one-shot check #%s: %s successful, %s failed.",
        run_count,
        successes,
        failures,
    )

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())

    except Exception as exc:
        logging.exception(
            "Monitor run could not start: %s",
            exc,
        )

        if WEBHOOK_URL.startswith((
            "https://discord.com/api/webhooks/",
            "https://discordapp.com/api/webhooks/",
        )):
            try:
                send_discord(
                    "🚨 **VICE CITY MERCH MONITOR FAILED TO START**\n"
                    f"{type(exc).__name__}: {str(exc)[:300]}"
                )

            except Exception:
                logging.exception(
                    "Could not send fatal-error alert to Discord."
                )

        sys.exit(1)
