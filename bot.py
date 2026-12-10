
import os
import csv
import json
import time
import hashlib
import requests
from bs4 import BeautifulSoup
from urllib.robotparser import RobotFileParser
from urllib.parse import urlparse

WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")
WATCHLIST_FILE = "watchlist.csv"
STATE_FILE = "state.json"

HEADERS = {
    "User-Agent": "ViceCityMerchMonitor/1.0 (product availability checker)"
}

def send_alert(message):
    if not WEBHOOK_URL:
        print("ERROR: Discord webhook secret is missing.")
        return

    try:
        response = requests.post(
            WEBHOOK_URL,
            json={"content": message},
            timeout=20
        )
        response.raise_for_status()
        print("Discord alert sent.")
    except requests.RequestException as error:
        print(f"Discord alert failed: {error}")

def allowed_by_robots(url):
    parsed = urlparse(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"

    try:
        response = requests.get(
            robots_url,
            headers=HEADERS,
            timeout=15
        )
        response.raise_for_status()

        parser = RobotFileParser()
        parser.set_url(robots_url)
        parser.parse(response.text.splitlines())

        return parser.can_fetch(HEADERS["User-Agent"], url)

    except requests.RequestException:
        print(f"Could not check robots.txt for {url}. Skipping.")
        return False

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as file:
            return json.load(file)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as file:
        json.dump(state, file, indent=2)

def find_product_data(data, results):
    if isinstance(data, dict):
        if data.get("@type") == "Product" or (
            isinstance(data.get("@type"), list)
            and "Product" in data.get("@type", [])
        ):
            results.append(data)

        for value in data.values():
            find_product_data(value, results)

    elif isinstance(data, list):
        for item in data:
            find_product_data(item, results)

def get_product_details(soup):
    products = []

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or script.get_text())
            find_product_data(data, products)
        except (json.JSONDecodeError, TypeError):
            continue

    if not products:
        return None, None

    product = products[0]
    offers = product.get("offers", {})

    if isinstance(offers, list):
        offers = offers[0] if offers else {}

    price = offers.get("price") or offers.get("lowPrice")
    availability = offers.get("availability")

    if isinstance(availability, str):
        availability = availability.rsplit("/", 1)[-1]

    return str(price) if price is not None else None, availability

def check_product(name, url, state):
    print(f"Checking: {name}")

    if not allowed_by_robots(url):
        print("Skipped: robots.txt does not allow checking.")
        return

    try:
        response = requests.get(
            url,
            headers=HEADERS,
            timeout=25
        )

        if response.status_code in (403, 429):
            print(f"Access blocked (HTTP {response.status_code}). Stopping.")
            raise SystemExit(1)

        response.raise_for_status()

        soup = BeautifulSoup(response.text, "html.parser")
        price, availability = get_product_details(soup)

        page_hash = hashlib.sha256(
            response.text.encode("utf-8")
        ).hexdigest()

        current = {
            "price": price,
            "availability": availability,
            "page_hash": page_hash
        }

        previous = state.get(url)

        if previous is None:
            print("First check: saving baseline.")
            state[url] = current
            return

        old_availability = previous.get("availability")
        old_price = previous.get("price")

        if availability and old_availability:
            if availability != old_availability:
                send_alert(
                    f"**GTA VI merchandise update: {name}**\n"
                    f"Availability changed: {old_availability} → {availability}\n"
                    f"{url}"
                )

        if price and old_price and price != old_price:
            send_alert(
                f"**Price change: {name}**\n"
                f"Previous price: {old_price}\n"
                f"New price: {price}\n{url}"
            )

        if (
            not availability
            and not old_availability
            and page_hash != previous.get("page_hash")
        ):
            print("Page changed, but stock status could not be confirmed.")
            
        state[url] = current
        print("Check complete.")

    except requests.RequestException as error:
        print(f"Could not check {name}: {error}")

def main():
    if not os.path.exists(WATCHLIST_FILE):
        print("ERROR: watchlist.csv is missing.")
        raise SystemExit(1)

    state = load_state()

    with open(WATCHLIST_FILE, newline="", encoding="utf-8-sig") as file:
        products = list(csv.DictReader(file))

    for product in products:
        name = product.get("name", "").strip()
        url = product.get("url", "").strip()

        if name and url:
            check_product(name, url, state)
            time.sleep(2)

    save_state(state)
    print("All checks finished.")

if __name__ == "__main__":
    main()
