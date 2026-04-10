# Tradovate Webhook Click Bot

This repository contains a small Python webhook server that opens a Playwright browser and clicks Buy/Sell buttons on https://trader.tradovate.com/ when it receives webhook alerts (for example from TradingView).

Quick setup

1. Create and activate a Python virtualenv (recommended):

```bash
python3 -m venv .venv
source .venv/bin/activate
```

2. Install dependencies:

```bash
pip install -r requirements.txt
```

3. Install Playwright browsers:

```bash
playwright install
```

Optional: automated login via environment variables

You can provide credentials via environment variables so the bot attempts to log in automatically when the server starts. This keeps secrets out of the codebase.

```bash
export TRADOVATE_USER="your_username"
export TRADOVATE_PASS="your_password"
```

Start the server after exporting the variables and the bot will try to log in using those credentials. If login selectors need tuning, you can instead open the browser Playwright launches and log in manually.

4. Start the server (this will open a browser window where you should log in):

```bash
python server.py
```

5. Configure TradingView alert webhook to POST JSON to `http://<your-ip>:8000/webhook` with a payload containing `{"action":"long"}` or `{"action":"short"}` or `{"action":"stop"}` for close all. Alternatively, send plain text messages like "Long", "Short", or "Stop" in the body or message field.

Example curl webhook test:

```bash
curl -X POST http://localhost:8000/webhook -H 'Content-Type: application/json' -d '{"action":"long"}'
curl -X POST http://localhost:8000/webhook -H 'Content-Type: text/plain' -d 'Short'
```

Notes and safety

- The server opens a browser using a persistent profile directory `profile/`. Log into Tradovate in that window — the bot will reuse that session.
- Automating trading UI carries risk. Use a demo account first and add additional confirmations or safety checks as needed.
- If your machine is behind NAT, use a tool like `ngrok` to expose your local webhook endpoint to TradingView.

Optional config

You can customize selectors or add quantity handling later by editing `bot.py`.
