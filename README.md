# Gold Profit Chaser (GPC)

Local-only GOLD market-analysis and signal-generation console for MetaTrader 5 (Windows) with Telegram delivery and a real-time localhost dashboard at `http://127.0.0.1:8765`.

## Scope & Architecture Boundaries

**Gold Profit Chaser (GPC) is strictly read-only on MT5.** It exclusively:
- Reads `GOLD` M1 candles and quotes from MetaTrader 5 (never substitutes another symbol).
- Derives completed M15 and H1 candles internally from M1 history.
- Evaluates the H1 EMA 50/200 + M15 EMA 20 pullback + RSI 14 + ATR 14 strategy every **2 minutes**.
- Calculates SL/TP for qualified signals and stores them with the completed M15 confirmation close.
- Limits signal delivery to one attempt per 120 seconds across restarts.
- Sends signals via Telegram only when the GoldPilot parser contract is verified; delivery is currently blocked pending that verification.
- Reassesses active setups every **10 minutes** alongside the normal 2-minute cycle.
- Persists signals, evaluations, reassessments, and logs in SQLite (`runtime/gpc_state.db`).

**GoldPilot** remains solely responsible for receiving signals, executing trades, and managing open positions. GPC remains read-only on MT5 and does not execute trades.

## GoldPilot Message Contract Status

> **PENDING VERIFICATION:** No GoldPilot parser or incoming message contract was included in the supplied archive.
> Outgoing formatting is isolated in `gold_profit_chaser/integration/signal_adapter.py` (`PendingContractSignalAdapter`).
> GPC calculates and persists SL/TP for each qualified setup, but does not send Telegram signal messages until the parser format is inspected and verified. Do not treat the current minimal adapter formatting as a compatible SL/TP contract.

## Strategy Rules (Completed Candles Only)

**BUY (all 7 required):**
1. Completed H1 candle closes above H1 EMA 200.
2. H1 EMA 50 is above H1 EMA 200.
3. M15 price pulls back toward M15 EMA 20 without invalidating the prior bullish swing low.
4. Completed bullish M15 candle (`close > open`) closes above the previous completed M15 candle's high.
5. M15 RSI 14 supports bullish momentum (default `50.0` to `72.0`).
6. M15 ATR 14 confirms suitable volatility (default `0.50` to `35.00`).
7. Spread, data-quality, and candle-completeness filters pass.

**SELL:** exact inverse of all 7 conditions.

Incomplete, conflicting, or invalid conditions always yield **NO SIGNAL**.

## Windows Installation & Startup

Requires **64-bit Python 3.10–3.13** and **MetaTrader 5** installed and logged into a broker providing exact symbol `GOLD`.

```bat
REM 1. One-time setup (creates .venv, installs requirements, verifies imports & MetaTrader5)
setup_windows.bat

REM 2. Launch dashboard at http://127.0.0.1:8765 (strictly uses .venv\Scripts\python.exe)
start_dashboard.bat
```

Optional CLI launch inside `.venv`:

```bat
.venv\Scripts\python.exe run_dashboard.py --port 8765
```

Pass `--no-browser` if you do not want the launcher to open your browser automatically.

## Telegram Configuration

1. Create a bot via `@BotFather` and copy the bot token.
2. Add the bot to your target channel/chat with permission to post messages, and obtain the numeric chat ID (e.g. `-100...`).
3. Open `http://127.0.0.1:8765`, enter the Bot Token and Chat ID under **Telegram Delivery & Credentials**, and click **Save Credentials**.
   - On Windows, credentials are encrypted per-user with **Windows DPAPI** (`runtime/telegram.dpapi`).
   - On non-Windows systems, set `GPC_TELEGRAM_BOT_TOKEN` and `GPC_TELEGRAM_CHAT_ID` environment variables.
4. Click **Verify Connection** (`getMe` + `getChat`) and optionally **Send Test Message**.

Tokens are automatically scrubbed from all HTTP errors, logs, and dashboard responses.

## Engine Lifecycle States

Pressing **Start** launches the real `GoldProfitChaserEngine` directly (no observer-only or mock fallback):

`Initializing` → `Connecting` → `Running` (or `Error` with exact failure detail)

- **Pause** halts new evaluations and signal generation safely.
- **Resume** resumes without re-emitting prior setups (SQLite UNIQUE deduplication).
- **Stop** transitions through `Stopping`, releases the MT5 binding and instance lock cleanly, then reaches `Stopped`.

## Running Automated Tests

Tests use simulated candle data only and never execute trades or connect to live MT5:

```bat
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## Notes for MT5 Historical Data

For H1 EMA 200 warmup (default `min_h1_candles=220`), ensure MetaTrader 5 keeps enough M1 bars cached:
**Tools → Options → Charts → Max bars in chart → `50000`** (or higher), and confirm `GOLD` is visible in Market Watch.
