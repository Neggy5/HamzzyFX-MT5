# HamzzyFX MT5 Telegram Bot

A Telegram MT5 bot and Mini App with SQLite persistence, Finnhub market headlines, optional high-impact news protection, and an authenticated MT5 bridge. Railway can host the Telegram webhook, Mini App/API, scanner, and persistent SQLite database. Real MT5 connectivity requires a Windows host running the MetaTrader 5 terminal and Python connector.

## What is implemented

- Telegram polling bot with `/start`, pair/timeframe selection, status, signals, lessons, AI teacher, news, Prop protection, subscriptions, trade history, and Admin controls.
- Telegram Mini App with TradingView Lightweight Charts, signal list, trackers, trade controls, Prop rules, journal, plans, and Admin panel.
- MT5 rates, quotes, symbol mapping, account checks, risk sizing using MT5 profit calculation, market order, SL/TP modification, partial/full close, and closed-trade sync.
- 80-point deterministic core (SMC, Smart Money, Maths, Technical) and optional AI contribution up to 20. AI cannot reverse a core WAIT or signal side; AI errors leave the core active.
- Demo simulator whose trades are separately labeled and never sent to the broker.
- Admin-editable switches, market watchlist, Premium-only pair and strategy allowlists, timeframe list, score weights/threshold, risk settings, user access, plans, payment methods, news events and firm evidence.
- Telegram Stars billing, Admin-reviewed bank/USDT requests, and optional Stripe Checkout with signed webhook and server-side verification. Stripe secrets and MT5 broker credentials are encrypted at rest and entered in Admin Settings.
- Premium users can select active pairs, favorites, Beginner/Pro defaults, and entry strategies. Admin controls default strategy switches; FTMO Safe remains a mandatory risk guard. Strategy rules are explicit candle/indicator logic, not claims of institutional order-flow access.
- One-time Admin-configurable Demo-only trial, with daily trial notices; trial access never enables Real or Prop orders.
- Admin-managed ATR stop/target multipliers, stop-distance limits, break-even/trailing thresholds, session switches, weekday guards, Friday close, and AI confidence threshold.
- Multiple Admin-managed OpenAI-compatible provider profiles. Provider keys are encrypted locally and only the active provider is used for subsequent calls.
- Finnhub general-news cache and News Hub in the Mini App; headline polling runs on startup and every 2 minutes. The optional News Filter is OFF by default, blocks new entries 30 minutes before/after USD/EUR/GBP/JPY high-impact calendar events when enabled, and never closes open positions.
- English-only bot lessons, analysis explanations, AI prompts, news summaries, and support responses.
- Telegram Mini App identity is validated using Telegram `initData`; there is no bot PIN/password/OTP login.

Broker-provided order book depth is displayed only when the connected MT5 broker publishes it. Derivatives and sentiment switches stay locked until their data feeds are configured. Prop-firm status is Admin-entered with evidence; a live external complaint feed is not assumed. NYS loss and phase calculations use the connected MT5 equity and the configured static account balance.

## Requirements

- Python 3.11 or newer (64-bit) and a Telegram bot token. Live MT5 connectivity requires Windows 10/11, MetaTrader 5 desktop, and the Windows MetaTrader5 Python package.
- The MT5 terminal must be open, logged in to the intended broker account, connected, and have algorithmic trading allowed for execution. Signals and chart data still require the terminal connection.
- A public HTTPS URL for the Mini App. Telegram will not open the Web App button from a plain HTTP/local address. For development, use a trusted HTTPS tunnel and set that URL in `.env`.

## Install and start

1. Run `setup.bat`.
2. Edit `.env`: set `BOT_TOKEN`, your numeric `ADMIN_ID` (or `ADMIN_CHAT_IDS`), and the HTTPS `MINI_APP_URL`. Add `FINNHUB_API_KEY` for headlines. The free Faireconomy calendar feed is used for scheduled event times; Admin can also add events. Set optional `NEWS_CHAT_ID` for the daily calendar post. Broker credentials can be entered in Admin > MT5; these encrypted values override environment fallbacks.
3. Start MT5 and sign in to the intended account. Check the account yourself before enabling orders.
4. Run `run.bat`; then open the bot and send `/start`. The Mini App button appears in the bot and Telegram menu.
5. Check `/status`, verify the chart/quotes, and use Demo. Admin enables live trading only after configuring limits and confirming the terminal account.

Never publish `.env`, `data/.local-secret.key`, the SQLite file, a Telegram token, or the Admin AI key. Back up `data/` and `backups/` securely. If the encryption key is lost, the saved AI key cannot be decrypted and must be entered again.

## Private workspaces and MT5 execution

Each paying Telegram user has a private in-bot workspace. A verified subscription creates/activates it; the user then connects their own MT5 login, password and broker server in Mini App → Workspace. Broker credentials are encrypted in Railway SQLite, never sent back to the dashboard, and never shared between workspace owners. Login/server pairs cannot be linked to two users. Trade queries and live position checks are scoped to the owning user and account. A user's subscription expiry suspends their workspace; a new verified payment restores it.

The old Admin-connected single-account execution path remains available for existing installations when the account Worker queue is OFF. Private multi-user account switching is refused in that legacy single-terminal mode. Use the outbound Windows MT5 Worker or the signed HTTPS MT5 bridge for private workspaces. Railway continues hosting the Telegram bot, dashboard, payments and SQLite database. The Worker polls Railway over HTTPS, receives one scoped job at a time, verifies the connected MT5 login/server before returning a result, and does not open an inbound port. It can run on the same Windows laptop now and a Windows VPS later using the same `worker.py`; only its local environment file and MT5 terminal installation are required.

The job queue encrypts credentials in SQLite while waiting for the Worker and erases them when a job completes. If the Worker times out after claiming an order, the job is marked indeterminate and the dashboard tells the operator to verify MT5 history before retrying. Do not run several Worker processes against the same MT5 terminal. Live orders remain governed by the existing Admin live switch, subscription access, account-specific checks, spread/sizing/SL/TP, daily and max loss rules. No system guarantees profit or eliminates broker/network risk.

Risk modes are database records managed in Mini App → Admin → Workspace trading modes. Admin can add, rename, edit, deactivate and delete a mode; deletion is refused while a user still selects it. Each percentage rule stores its baseline: max loss and profit target use the MT5 account's initial balance (captured on first account link), and daily loss uses equity sampled at the 21:00 UTC reset. Dashboard amounts are calculated from those live baselines, so they update with the account's rules and balance history. Existing NYS firm/plan/phase rule templates remain in the Prop Rule Engine and keep their own firm-specific limits.

## Admin operation

- Set Telegram numeric ID(s) before first launch. Admin UI routes return 403 to other IDs.
- Open `/admin` in the Mini App or send `/admin`.
- AI key is encrypted locally and masked on retrieval; blank key on save preserves the existing key. Clearing it allows `.env` fallback.
- Settings save to SQLite and are read at request time; most edits take effect without a process restart.
- The Admin Panel exposes trial length, enabled sessions, stop/trailing settings, AI minimum confidence, and the entry strategies used as scanner defaults. FTMO Safe cannot be switched off.
- Per-user MT5 Login/Password/Server are encrypted in SQLite and used only inside that user’s workspace. Admin can view account owner, masked login, connection state and balance, but not the password.
- Admin Prop daily loss %, static max loss %, and warning threshold are read at runtime on every Prop status/risk check. Admin USDT wallet changes appear in the next payment request.
- Add additional AI providers in **AI provider profiles**; provider API keys are separately encrypted. Selecting one applies on the next AI request.
- Beginner pair defaults are EURUSD and XAUUSD; Pro defaults use up to eight configured pairs. Premium users may change their active watchlist and selected strategy set. Per-user pair preferences filter alerts and user-triggered analysis; each workspace's live account data is scoped to its own MT5 login.
- Enable live execution only after Demo qualification and review. Keep auto-trade off until separately validated.
- Stripe keys are encrypted in SQLite. Configure `/api/webhooks/stripe` in the Stripe dashboard. Automatic workspace activation happens only after the signed webhook or server-side provider verification confirms the exact payment, amount and currency. Telegram Stars are confirmed by Telegram; bank and USDT/crypto requests remain Admin-reviewed manual options.
- Emergency Stop pauses scanning, disables live and automated entries, and submits close requests across linked workspaces. Check returned per-ticket results and verify each affected MT5 account.

The strategy selector implements observable ICT-style sweep/FVG/killzone checks, EMA trend checks, simplified Mamba checks, pin-bar/structure price action, range boundaries, volume-confirmed breakouts, M5 scalping, M15/H1 intraday, H1/H4 swing, and Gold/BTC profiles. Candle trend score is a bounded EMA/slope heuristic, not trained ML and not a win probability. Voice alerts use free gTTS MP3 audio for Telegram and WebSocket plus browser speech synthesis for the Mini App. Per-user voice settings default OFF; `/voice on`, `/voice off`, and `/voice test` control and verify them. Voice input uses browser speech recognition when available and answers from the signed-in user trade journal. MT5 market depth is returned only when the connected broker supports it. Prop balances and loss limits are calculated from the connected MT5 account; external firm news/complaints must be entered by Admin with evidence. The Windows Worker serializes account-scoped requests through the existing MT5 terminal and reconnects to the requested login before each operation; it verifies account identity before returning broker data. The terminal is not operated concurrently across accounts. Automated copying between user accounts is not part of this workspace/payment upgrade. The backtest is a historical CORE replay and does not claim to validate every selectable strategy.

## News feed shape

Finnhub general headlines are fetched from `https://finnhub.io/api/v1/news?category=general` and saved in SQLite. The Mini App refreshes the News Hub every 2 minutes and shows source, title, summary, and publication time in Africa/Lagos; opening a headline shows its full available summary and a link to the publisher. Calendar times come from the free Faireconomy weekly RSS feed, with Admin-entered events and the configured HTTPS calendar feed also supported. The optional News Filter is OFF by default and checks high-impact USD, EUR, GBP, and JPY events. If the calendar is stale or unavailable, it fails open, displays “News feed unavailable, trading with caution,” and does not block every trade by mistake. Finnhub API keys are used for headlines; the premium economic-calendar endpoint is not required. The Admin `TRADE ANYWAY / OVERRIDE` bypasses an active news pause; `Resume Trading` turns the filter off. Neither action closes open positions.

## Voice notifications

Voice alerts are optional per user and default OFF. `/voice on` enables text plus generated Telegram voice notes for trade signals, payment updates and admin alerts; `/voice off` makes notifications text-only; `/voice test` sends a sample. In the Mini App dashboard settings, turn on **Voice notifications** to receive authenticated WebSocket alerts and read them aloud in the open app. Audio synthesis uses the free gTTS service over the internet, needs no paid API key, and may fall back to text when the service is unreachable. Two sample MP3 files are in `assets/voice_samples/`. The Railway Docker image installs FFmpeg for audio tooling.

## Signal Mode and win cards

In Mini App → Admin, set **Execution mode** to **Signal Mode** and save trading controls. Market scans can still publish analysis, but scanner orders and generated-signal trade buttons are blocked. Users can submit BUY/SELL, pair, entry, stop-loss, take-profit, and account mode from Trade Management or the Telegram command `/execute BUY EURUSD ENTRY SL TP [DEMO|PROP|REAL]`; the bot checks live price against the submitted entry and applies existing account, news, spread, access, and Prop guards. In Signal Mode, the configured daily trade cap is at most 3, open positions at most 1, and the consecutive-loss stop at most 2 (lower Admin limits remain effective).

When the Mini App observes a trade change from OPEN to CLOSED with positive realized P/L, it displays a confetti win card. The image is prepared automatically and can be saved or sent to the user's Telegram chat. Losing trades do not trigger a celebration. Keep the Mini App open for trade-close detection and the popup; trade execution and risk checks run on the server.

Signal Mode manual execution uses a Telegram confirmation flow. Send `BUY XAUUSD 2650 SL 2640 TP 2670`; select one or more account modes (DEMO is preselected), review temporary per-mode risk/lot/SL/TP values, and confirm at the final step. `BACK`, `/back`, `CANCEL`, and `/cancel` work until final confirmation. Account-specific values are discarded after that signal. Demo remains unlocked for practice and shows a daily-loss warning only. Prop and Real enforce three trades per day, one open trade, two daily losses, and their configured loss caps; Real daily-limit unlocks require an extra confirmation and last until the local day ends. The optional News Filter is OFF by default; when enabled it blocks new entries 30 minutes before and after high-impact events; manual signals ask for explicit news override consent.

DEMO, PROP FIRM and REAL are execution labels stored with each user's own trades. The broker login used for an order comes from that user's private workspace; an Admin-connected account is never substituted for a missing user account.

To start scanner Auto Mode, choose accounts in Admin Settings or use `/autotrade`, then confirm Start. It only scans the selected account modes and resets to off when the bot process restarts, requiring a fresh account selection for the next session.

Admins can edit Prop phase 1/2 profit targets in the Admin risk controls. Premium users can set personal daily-loss, maximum-loss, and profit goals, but personal loss caps cannot exceed the Admin's hard limits.


## Railway deployment

1. Push this project to a private GitHub repository. In Railway choose **New Project → Deploy from GitHub** and select the repository. `railway.json`, `Dockerfile`, `Procfile`, and `main.py` are included; Railway serves the bot and Mini App on its assigned `PORT`.
2. Add a Railway Volume mounted at `/data`. Keep a single Railway replica while using SQLite. Set these service variables in Railway (never commit real values):
   - `BOT_TOKEN`, `ADMIN_ID`, `FINNHUB_API_KEY`
   - `WEBHOOK_URL=https://YOUR-RAILWAY-DOMAIN`, `MINI_APP_URL=https://YOUR-RAILWAY-DOMAIN`
   - `DATA_DIR=/data`, `DATABASE_URL=sqlite:////data/hamzzyfx.sqlite3`
   - `TRADING_MODE=railway_plus_vps`, `TRADING_ROLE=all`, `WORKER_QUEUE_ENABLED=true`, `WORKER_API_KEY=<long random shared secret>`, `WORKER_API_URL=https://YOUR-RAILWAY-DOMAIN`, `TIMEZONE=Africa/Lagos`
3. Do not set a fixed `PORT`; the app reads Railway's `PORT`. `/health` is the Railway health-check path. The database, settings, news cache, and trade records persist on `/data` across deploys/restarts.
4. After Railway generates the HTTPS domain, set both URL variables above. In BotFather use `/newapp`, select the bot, and paste the Railway URL as the Mini App URL; set the matching HTTPS domain for the Web App.
5. The included deployment config uses Telegram's signed webhook when `WEBHOOK_URL` is set; otherwise the existing long-polling mode is used. Do not run multiple Railway replicas with SQLite. `FINNHUB_API_KEY` is read from the environment and is never logged or included in bot responses.

Railway's normal Linux container cannot connect directly to an installed Windows MT5 terminal. Railway-only hosting can serve the Telegram bot, Mini App, Admin settings, and Finnhub News Hub; MT5-dependent candles, quotes, trackers, Demo execution, and live orders require the Windows VPS bridge described below. The existing database layer is SQLite; a Railway PostgreSQL `DATABASE_URL` is deliberately rejected instead of silently pretending PostgreSQL works.

## Windows MT5 Worker (private user accounts)

1. In Railway, use the persistent SQLite Volume and configure `TRADING_MODE=railway_plus_vps`, `TRADING_ROLE=all`, `WORKER_QUEUE_ENABLED=true`, and a long random `WORKER_API_KEY`. `WORKER_API_URL` should be the public Railway HTTPS origin. Set the exact same Worker key in the Windows Worker environment.
2. On the Windows laptop, install Python 3.11+ 64-bit, project requirements and MetaTrader 5 desktop. Keep the terminal installed and reachable to the logged-in Windows service account. Copy `worker/.env.example` to `worker/.env`; set the Railway HTTPS URL, shared Worker key, and optional MT5 terminal path. Keep that file private.
3. Run `worker/run-worker.bat` for a foreground check or install it as a Windows service with `worker/install-service.ps1 -NssmPath <path-to-nssm.exe>`. Confirm Railway `/health` reports `mt5_worker_online: true`. The Worker initiates all connections outbound to Railway; no router port-forwarding is required.
4. Users buy a plan using Stripe, Telegram Stars, or an Admin-reviewed manual payment method. When payment is verified, Railway creates their workspace. They open Workspace in the Mini App, enter their own MT5 login/password/server and use Test & Save. Railway encrypts that credential and sends it only inside the authenticated Worker job.
5. To move the Worker to a Windows VPS, install the same repository/runtime/MT5 terminal there and copy the Worker environment values. Stop the laptop Worker before starting the VPS Worker. The Worker application code and Railway database do not change. Keep one Worker process connected to one terminal to avoid account-switch overlap.

Worker status is visible at `/health`. When the Worker is offline, broker requests fail with an explicit unavailable/indeterminate response; do not blindly retry an order that timed out after the Worker claimed it.

## Stripe wiring

In Mini App → Admin → Plans & payments, save Stripe Secret Key and Stripe Webhook Signing Secret, then enable Stripe. Register `https://YOUR_PUBLIC_HOST/api/webhooks/stripe` for `checkout.session.completed`, `checkout.session.expired` and `checkout.session.async_payment_failed`. Stripe checkout uses hosted Checkout; return verification is server-to-server and the signed webhook is authoritative. Test with Stripe test keys first.

## Railway plus Windows VPS MT5 bridge

This mode keeps the Railway SQLite database as the only source of user/settings/trade state. Railway runs the Telegram webhook, Mini App, analysis and risk checks; every MT5 data, account, and order call is forwarded over signed HTTPS to the Windows VPS bridge. The VPS does not poll Telegram or run another scanner, so it cannot create a second auto-trade loop.

1. On Railway set `TRADING_MODE=railway_plus_vps`, `TRADING_ROLE=all`, `VPS_URL=https://YOUR-BRIDGE-DOMAIN`, a long random `VPS_API_KEY`, and a Redis `REDIS_URL`. Redis provides a renewable single-leader lease for the market scanner; if unavailable, scanner execution fails closed. Keep one Railway replica with the current SQLite storage.
2. On the Windows VPS install Python 3.11+ (64-bit), this repository, project requirements, and MetaTrader 5 desktop. Log the MT5 terminal into the intended account and keep it open/connected. Install dependencies with `python -m pip install -r requirements.txt`. Copy `vps/.env.example` to both the repository root `.env` and `vps/.env`; set the same strong `VPS_API_KEY` in both and set `MT5_TERMINAL_PATH`.
3. Run `vps/install-service.ps1` with the installed NSSM executable to register the native Python bridge as a Windows service. Configure DNS for the bridge domain, then use the included `vps/docker-compose.yml` Caddy HTTPS reverse proxy (`vps/.env` needs `BRIDGE_DOMAIN`). The VPS bridge exposes `/health`; verify it reports `mt5_connected: true` before enabling live trading.
4. For updates, run `vps/deploy.sh` from Git Bash on the Windows VPS. It pulls the repository, restarts the HTTPS proxy, and restarts the native bridge service. Keep the Admin MT5 credentials in the Railway Admin Panel; signed HTTPS bridge calls send them to the VPS only for the MT5 request and do not log them.
5. VPS bridge requests require a fresh timestamp, unique nonce, HMAC signature, and HTTPS. Never expose port 9000 directly to the internet; expose Caddy HTTPS only. Use a firewall allowlist if possible.

The provided systemd unit is an API-process template for Linux environments, but MetaTrader5's Python connector in this project is Windows-only. A Linux VPS can host the proxy/API shell, but it cannot itself provide a live MT5 terminal connection; use the native Windows VPS bridge for real trading. `VPS_API_KEY` and `VPS_URL` are not payment/AI credentials and must be distinct secrets.

## News Filter controls

News Filter starts OFF on a fresh database. The Admin can change it in Mini App → Admin → MT5 & emergency controls, or from the Dashboard News Filter card. The toggle is saved in Railway SQLite and works while the VPS is disconnected. When ON, only new entries are blocked ±30 minutes around high-impact USD/EUR/GBP/JPY events. Existing positions remain managed normally. Manual signals show an explicit Yes/No news override prompt; Auto Mode skips blocked entries. The Admin override bypasses this news pause, and the Resume Trading action disables the filter immediately. Filter blocks are shown as “Blocked by News Filter” in analysis details, audit records, and application logs.

## Checks

Run the project checks from the repository root:

```powershell
python -m compileall -q bot.py main.py backend vps
python -m pytest -q
```

`/health` is a Railway liveness endpoint and does not require a broker connection. Check `/status` in Telegram and `https://YOUR-BRIDGE-DOMAIN/health` for actual MT5 connectivity before enabling live orders.
