                if label_lower in {"shop now", "learn more", "view product", "quick view"}:
                    continue

                clean_url = canonical_product_url(f"{parsed.scheme}://{parsed.netloc}{parsed.path}")
                if clean_url not in known:
                    candidates[clean_url] = label[:160]
        except Exception as exc:
            record_failure(state, f"discovery:{listing_url}", "GTA VI merchandise listing", exc)
        else:
            clear_failure(state, f"discovery:{listing_url}", "GTA VI merchandise listing")

    if not candidates:
        return

    # The first catalogue scan is a baseline: existing listings are recorded but
    # not all bulk-added. This prevents a large first-run import and avoids flooding
    # Rockstar with dozens of product-page checks. Only products appearing after
    # that baseline are automatically added to the user's watchlist.
    first_catalogue_scan = not known
    if first_catalogue_scan:
        for url, name in candidates.items():
            known[url] = {"name": name, "first_seen": utc_now(), "baseline": True}
        logging.info("Initial GTA VI catalogue baseline recorded: %s listing(s).", len(candidates))
        return

    added_rows = add_products_to_watchlist([(name, url) for url, name in candidates.items()])

    # Only mark products as discovered after the watchlist write succeeded. If the
    # write fails, the next catalogue scan will retry instead of silently losing it.
    added_urls = {url for _, url in added_rows}
    for url, name in candidates.items():
        known[url] = {"name": name, "first_seen": utc_now(), "auto_added": url in added_urls}

    if added_rows:
        lines = [f"• **{name}** — {url}" for name, url in added_rows]
        for start in range(0, len(lines), 8):
            send_discord(
                "🆕 **NEW GTA VI MERCHANDISE FOUND AND ADDED AUTOMATICALLY**\n"
                + "\n".join(lines[start:start + 8])
                + "\n✅ Added to your watchlist automatically. Stock/price monitoring starts on the next five-minute run."
            )
        logging.info("Discovered and auto-added %s new GTA VI merchandise page(s).", len(added_rows))


def main() -> int:
    if not WEBHOOK_URL.startswith((
        "https://discord.com/api/webhooks/",
        "https://discordapp.com/api/webhooks/",
    )):
        raise RuntimeError("DISCORD_WEBHOOK_URL is missing or invalid in GitHub Actions secrets.")

    items = load_watchlist()
    state = load_state()
    robots_cache: dict[str, RobotFileParser] = {}
    state["run_count"] = int(state.get("run_count", 0)) + 1
    run_count = state["run_count"]
    successes = 0
    failures = 0

    logging.info("Starting one-shot check #%s for %s watched product(s).", run_count, len(items))

    # Keep the three user-selected products on the five-minute cadence.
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
                name, describe_availability(current["availability"]), current["price"] or "not shown",
            )
        except Exception as exc:
            failures += 1
            logging.exception("Could not check %s", name)
            record_failure(state, url, name, exc)

    # Scan Rockstar's official collection/new-arrivals pages hourly for new GTA VI listings.
    if run_count == 1 or run_count % DISCOVERY_EVERY_RUNS == 0:
        discover_new_products(state, robots_cache)

    # Send a heartbeat about once an hour, but only when all watched products checked OK.
    if successes == len(items) and failures == 0 and run_count % HEARTBEAT_EVERY_RUNS == 0:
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
        run_count, successes, failures,
    )
    # Product-level errors are reported to Discord and persisted in state.json.
    # Keep this step successful so the workflow can save state.json back to GitHub.
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        logging.exception("Monitor run could not start: %s", exc)
        # If Discord is configured, make a best-effort startup/fatal-error alert.
        if WEBHOOK_URL.startswith(("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")):
            try:
                send_discord(
                    "🚨 **VICE CITY MERCH MONITOR FAILED TO START**\n"
                    f"{type(exc).__name__}: {str(exc)[:300]}"
                )
            except Exception:
                logging.exception("Could not send fatal-error alert to Discord.")
        sys.exit(1)
