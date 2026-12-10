import csv
import hashlib
import json
import logging
import os
import time
import urllib.robotparser
from pathlib import Path
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
INTERVAL = int(os.getenv("CHECK_INTERVAL_SECONDS", "300"))
WATCHLIST_FILE = Path("watchlist.csv")
STATE_FILE = Path("state.json")
USER_AGENT = "ViceCityMerchMonitor/1.0 (personal availability-change checker)"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

session = requests.Session()
session.headers.update({"User-Agent": USER_AGENT})


def send_discord(message: str) -> None:
    response = session.post(
        WEBHOOK_URL,
        json={"content": message[:1900]},
        timeout=20,
    )
    response.raise_for_status()


def load_watchlist():
    if not WATCHLIST_FILE.exists():
        raise FileNotFoundError("watchlist.csv is missing.")
    items = []
    with WATCHLIST_FILE.open("r", newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            name = (row.get("name") or "").strip()
            url = (row.get("url") or "").strip()
            if name and url.startswith(("https://", "http://")):
                items.append({"name": name, "url": url})
    if not items:
        raise ValueError("Add at least one product page to watchlist.csv.")
    return items


def allowed_by_robots(url: str) -> bool:
    parsed = urlparse(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    parser = urllib.robotparser.RobotFileParser()
    parser.set_url(robots_url)
    parser.read()
    return parser.can_fetch(USER_AGENT, url)


def fetch_page(url: str) -> str:
    response = session.get(url, timeout=25)
    if response.status_code in (403, 429):
        raise PermissionError(
            f"Store returned HTTP {response.status_code}; stopping checks "
            "rather than retrying or bypassing its restrictions."
        )
    response.raise_for_status()

    content_type = response.headers.get("Content-Type", "")
    if "html" not in content_type.lower():
        raise ValueError("The URL did not return an HTML page.")

    soup = BeautifulSoup(response.text, "html.parser")
    for element in soup(["script", "style", "noscript", "svg"]):
        element.decompose()

    # This is a page-change signal, not a verified inventory/stock API.
    text = " ".join(soup.stripped_strings)
    return text[:150000]


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            logging.warning("Could not read state.json; starting a new baseline.")
    return {}


def save_state(state):
    STATE_FILE.write_text(
        json.dumps(state, indent=2),
        encoding="utf-8"
    )


def main():
    if not WEBHOOK_URL.startswith("https://discord.com/api/webhooks/"):
        raise RuntimeError(
            "Set DISCORD_WEBHOOK_URL in .env to your Discord channel webhook."
        )

    items = load_watchlist()
    for item in items:
        if not allowed_by_robots(item["url"]):
            raise PermissionError(
                f"robots.txt does not permit monitoring: {item['url']}"
            )

    state = load_state()
    send_discord(
        "🌴 **Vice City Merch Monitor is online**\n"
        f"Watching {len(items)} page(s), checking every {INTERVAL // 60} minutes.\n"
        "A page change is not proof of a restock; please verify on Rockstar."
    )

    while True:
        for item in items:
            key = item["url"]
            try:
                page_text = fetch_page(key)
                digest = hashlib.sha256(page_text.encode("utf-8")).hexdigest()

                if key not in state:
                    state[key] = digest
                    logging.info("Saved initial baseline for %s", item["name"])
                elif state[key] != digest:
                    send_discord(
                        f"🔎 **Rockstar product page changed**\n"
                        f"**Item:** {item['name']}\n"
                        f"Please check current availability and price:\n{key}\n"
                        "_A page change does not necessarily mean the item is in stock._"
                    )
                    state[key] = digest
                    logging.info("Page change alert sent for %s", item["name"])
                else:
                    logging.info("No page change: %s", item["name"])

                save_state(state)

            except PermissionError:
                logging.exception("Access restriction encountered; stopping.")
                return
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code in (403, 429):
                    logging.error("HTTP %s; stopping without retrying.",
                                  exc.response.status_code)
                    return
                logging.exception("HTTP error for %s", item["name"])
            except Exception:
                logging.exception("Could not check %s", item["name"])

        time.sleep(INTERVAL)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logging.info("Stopped by user.")
