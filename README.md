# STAR — Hammer & Shooting Star Telegram Scanner

## Features
- Scans hammer and shooting-star reversal patterns after candle close.
- 15m/1h require two consecutive same-type candles; 4h/1d require one.
- Sends proposed entry, ATR-buffered structural stop loss, technical TP1/TP2, and a chart with EMA20/50/100/200, VWAP, and RSI(14). These indicators are visual only and do not affect signal generation.
- Every alert has three Telegram buttons: entered and follow, not entered, reject.
- Only a signal explicitly accepted with **entered and follow** is monitored. After pressing it, send your actual fill price as a number so risk and break-even calculations use your real entry.
- On TP1, the bot suggests moving the stop to entry and waits for approval/rejection.
- After meaningful favorable movement (at least 0.6R), it can suggest a tighter stop only after a post-entry higher-low/lower-high is confirmed by closed candles and local structure breaks. It never proposes loosening the stop.
- Stop suggestions have Telegram approve/reject buttons. Approval updates only the bot's advisory state; the user must manually change the exchange stop. One proposal can be pending per trade.
- On SL or TP2, it sends a notification and stops tracking that position.
- Stop loss is anchored beyond the full pattern extreme with an ATR volatility buffer. TP1/TP2 use the nearest confirmed swing support/resistance levels; when no valid pivot exists, ATR-based fallback levels are used. Fixed 1:1 or 1:2 targets are not forced.
- It never places, modifies, or closes exchange orders.

## GitHub setup
1. Keep repository secrets `TELEGRAM_TOKEN` and `TELEGRAM_CHAT_ID`.
2. Replace the project files with this archive's files.
3. Ensure GitHub Actions has read/write access to repository contents.
4. Run the workflow manually once, then check the Telegram connection.

## Important limitations
- The GitHub Actions schedule checks approximately every five minutes; button presses are processed on the next run, not instantly.
- Position monitoring also runs on that schedule and uses the latest returned candle price/close, not a guaranteed live tick feed. Price can cross a level between checks.
- The bot cannot verify that an approved stop suggestion was actually applied on the exchange. It monitors the stop level stored in its own state; keep it synchronized with your real exchange order manually.
- The proposed entry is the pattern candle close. When you accept a signal, the bot asks for your actual fill price; R and break-even calculations use that price. The original TP levels remain the technical levels generated with the signal.
- TP1/TP2 are technical estimates from confirmed swing levels, with ATR fallback when no nearby pivot exists; they are not guaranteed targets.
- Pattern recognition is heuristic and is not a prediction or guarantee of profitability. Backtest and paper-trade before risking capital.
- The requested Toobit symbols/contracts must exist and return usable candles; unavailable instruments are logged by the workflow.


## Chart indicators
- EMA 20 (yellow), EMA 50 (blue), EMA 100 (purple), EMA 200 (orange)
- VWAP (pink; UTC-day session reset)
- RSI(14) in a separate lower panel with 30/50/70 guides
- These overlays are display-only; signal generation remains based only on the requested candle pattern and prior trend.


## BTC-first market context (added in Superstar)

- BTCUSDT is scanned first, before the remaining instruments.
- A separate BTC briefing is sent at most once per hour and covers 15m, 1h, 4h, and 1d using closed Toobit USDT-M candles.
- The briefing reports EMA20/50/100/200, RSI(14), nearest confirmed pivot support/resistance, and a descriptive EMA-based bias.
- The daily (1d) bias is explicitly included.
- This context is informational only: it never confirms, blocks, or changes Hammer/Shooting Star signals for BTC or any other market.
- This release does not fetch order-book flow or identify whale wallets; no whale claims are made.
- The scheduled workflow runs every five minutes, so alerts and monitoring are not tick-by-tick.
