# Vice City Merch Monitor (Discord + Python)

This is a starter page-change monitor. It is **not** a verified inventory checker
and does not place orders, add items to a basket, log into Rockstar, or make
payments. A page change can be caused by many things and is not proof of a restock.

## 1. Requirements
- Windows PC with Python 3.10 or newer
- A Discord account and a private server/channel
- Internet access

## 2. Create a Discord webhook
1. Open your Discord server and select the channel for alerts.
2. Open **Edit Channel → Integrations → Webhooks**.
3. Choose **New Webhook**, give it a name, and choose the alert channel.
4. Copy the webhook URL.
5. Treat it like a password. Do not post it publicly or send it to anyone.

If you cannot see Integrations/Webhooks, you may not have permission in that server.

## 3. Configure the bot
1. Rename `.env.example` to `.env`.
2. Open `.env` in Notepad.
3. Replace the placeholder with your Discord webhook URL.
4. Save the file.
5. Edit `watchlist.csv` in Notepad or Excel. Replace the example row with product
   page URLs you want to watch. Keep the header row `name,url`.

Use only product pages that Rockstar makes publicly accessible and that its
robots.txt and terms permit you to check. If a product-specific page is not
available yet, wait until Rockstar publishes it.

## 4. Run on Windows
Double-click `run_windows.bat`. The first run installs the Python dependencies.
You should receive an online message in Discord.

Leave the command window open while you want monitoring to run. Press Ctrl+C
to stop it.

## 5. What alerts mean
- The first check saves a baseline and does not send a product-change alert.
- Later checks compare the public page text with that baseline.
- A change sends a Discord message with the product link.
- Verify stock, size, price, shipping and availability on Rockstar's website.

The monitor checks every 300 seconds by default. Do not reduce the interval to
evade limits. If the store returns 403 or 429, the monitor stops.

## 6. Privacy and security
- Never share `.env`, your webhook URL, passwords, or payment details.
- Do not commit `.env` to a public repository.
- Revoke and recreate the webhook in Discord if it is exposed.

## 7. Important limitations
Rockstar pages may be rendered dynamically, so this basic HTML monitor may not
see product data that appears only after browser JavaScript runs. It does not
bypass CAPTCHA, queues, rate limits, access controls, or purchase restrictions.
It does not automate checkout or payment. You complete any purchase yourself.
