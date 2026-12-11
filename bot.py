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

# Only report the configured local price currency. The default is GBP for the UK.
# This does NOT convert USD to GBP: if Rockstar serves a USD page to the GitHub
# runner, the bot suppresses that price rather than presenting it as a UK price.
PREFERRED_PRICE_CURRENCY = os.getenv("PREFERRED_PRICE_CURRENCY", "GBP").strip().upper()
if PREFERRED_PRICE_CURRENCY not in {"GBP", "USD", "EUR", "CAD", "AUD", "PLN", "JPY"}:
    raise ValueError("PREFERRED_PRICE_CURRENCY must be a supported ISO currency code.")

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
        "schema_version": 6,
        "products": {},
        "errors": {},
        "discovered": {},
        "discovery_pages": {},
        "outbox": [],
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
    state["schema_version"] = 6
    for key in ("products", "errors", "discovered", "discovery_pages"):
        if not isinstance(state.get(key), dict):
            state[key] = {}
    if not isinstance(state.get("outbox"), list):
        state["outbox"] = []
