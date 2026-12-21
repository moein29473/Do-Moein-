#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Doji -> Full-body candle scanner (15m) for a fixed list of 40 coins.
Sends Telegram alerts (text + small chart) with an EMA based support / resistance.

Usage:
    python scanner.py              # normal run (used by GitHub Actions)
    python scanner.py --dry-run    # print alerts, do not send, do not save state
    python scanner.py --ping       # send a test message to Telegram
    python scanner.py --selftest   # offline test with synthetic candles
"""
from __future__ import annotations

import argparse
import io
import json
import os
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

# --------------------------------------------------------------------------
# Settings (change here if you want)
# --------------------------------------------------------------------------
TF_SEC = 900                 # 15 minutes
TF_LABEL = "M15"
DOJI_MAX = 0.01              # doji: body <= 1% of the candle range (high-low)
FULL_MIN = 0.80              # full body: body >= 80% of the candle range
EMA_LENGTHS = (20, 50, 100, 200)   # support/resistance = nearest EMA below / above price
LOOKBACK_BARS = 2            # also check the previous closed candle (protects against delayed runs)
TREND_EMA = 200              # trend = price above / below this EMA
TREND_ONLY = os.environ.get("TREND_ONLY", "0") == "1"   # 1 = send only signals that agree with the trend
HTF_PERIODS = (("1H", 3600), ("4H", 14400))             # direction of the last closed higher-TF candles
RSI_LEN = 14
CHART_BARS = 60              # candles drawn in the chart image
SEND_CHART = True
STATE_FILE = Path(__file__).with_name("state.json")
TEHRAN = timezone(timedelta(hours=3, minutes=30))

# Top 40 of CoinMarketCap (snapshot Dec 2026), stablecoins and gold tokens removed.
# (ticker aliases separated by |, reference price used only as a sanity check
#  so that a same-named but different coin on an exchange is not picked by mistake)
COINS = [
    ("BTC", 45500), ("ETH", 1500), ("BNB", 445), ("XRP", 0.77), ("SOL", 59),
    ("TRX", 0.28), ("HYPE", 67), ("ZEC", 660), ("LEO", 8.9), ("DOGE", 0.048),
    ("XMR", 372), ("LINK", 7.8), ("ADA", 0.13), ("XLM", 0.11), ("BCH", 181),
    ("LTC", 43), ("CC", 0.08), ("NEAR", 2.3), ("UNI", 4.4), ("AVAX", 5.9),
    ("SUI", 0.58), ("TON|GRAM", 0.76), ("HBAR", 0.047), ("TAO", 169), ("SHIB", 0.0000032),
    ("CRO", 0.033), ("ENA", 0.126), ("OKB", 79), ("PEPE", 0.0000040), ("VVV", 31),
    ("QNT", 122), ("AAVE", 94), ("M", 0.55), ("JST", 0.16), ("PUMP", None),
    ("MORPHO", 1.66), ("PIEVERSE", 3.7), ("ASTER", 0.39), ("SKY", 0.04), ("DOT", 0.58),
]

# --------------------------------------------------------------------------
# Market data (free public APIs, no key needed). Each returns ascending rows:
# (open_time_sec, open, high, low, close)
# --------------------------------------------------------------------------
UA = {"User-Agent": "Mozilla/5.0 (compatible; doji-scanner/1.0)"}


def _get(url, params=None):
    r = requests.get(url, params=params, headers=UA, timeout=15)
    r.raise_for_status()
    return r.json()


def _klines_binance_style(url, base):
    d = _get(url, {"symbol": f"{base}USDT", "interval": "15m", "limit": 500})
    return [(int(k[0]) // 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4])) for k in d]


def fetch_binance(base):  # data-api.binance.vision works from US servers too
    return _klines_binance_style("https://data-api.binance.vision/api/v3/klines", base)


def fetch_okx(base):
    d = _get("https://www.okx.com/api/v5/market/candles",
             {"instId": f"{base}-USDT", "bar": "15m", "limit": 300})
    if d.get("code") != "0":
        raise ValueError(d)
    return sorted((int(k[0]) // 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4]))
                  for k in d["data"])


def fetch_gate(base):
    d = _get("https://api.gateio.ws/api/v4/spot/candlesticks",
             {"currency_pair": f"{base}_USDT", "interval": "15m", "limit": 500})
    # [t, quote_vol, close, high, low, open, ...]
    return sorted((int(k[0]), float(k[5]), float(k[3]), float(k[4]), float(k[2])) for k in d)


def fetch_kucoin(base):
    d = _get("https://api.kucoin.com/api/v1/market/candles",
             {"symbol": f"{base}-USDT", "type": "15min"})
    if d.get("code") != "200000":
        raise ValueError(d)
    # [time, open, close, high, low, ...]
    return sorted((int(k[0]), float(k[1]), float(k[3]), float(k[4]), float(k[2]))
                  for k in d["data"])


def fetch_mexc(base):
    return _klines_binance_style("https://api.mexc.com/api/v3/klines", base)


SOURCES = [("Binance", fetch_binance), ("OKX", fetch_okx), ("Gate", fetch_gate),
           ("KuCoin", fetch_kucoin), ("MEXC", fetch_mexc)]


def fetch_coin(spec):
    names, ref = spec
    now = time.time()
    for alias in names.split("|"):
        for src, fn in SOURCES:
            try:
                rows = fn(alias)
            except Exception:
                continue
            if len(rows) < 60 or now - rows[-1][0] > 3 * 3600:
                continue  # too little data or dead market
            last = rows[-1][4]
            if ref and not (ref / 3 <= last <= ref * 3):
                continue  # probably a different coin with the same ticker
            return {"coin": alias, "source": src, "candles": rows}
    return None


# --------------------------------------------------------------------------
# Logic
# --------------------------------------------------------------------------
def body_ratio(c):
    _, o, h, l, cl = c
    rng = h - l
    return abs(cl - o) / rng if rng > 0 else None


def ema_series(values, n):
    out = [None] * len(values)
    if len(values) < n:
        return out
    e = sum(values[:n]) / n
    out[n - 1] = e
    k = 2.0 / (n + 1)
    for i in range(n, len(values)):
        e = values[i] * k + e * (1 - k)
        out[i] = e
    return out


def rsi_series(values, n=RSI_LEN):
    out = [None] * len(values)
    if len(values) <= n:
        return out
    gains = [max(values[i] - values[i - 1], 0) for i in range(1, n + 1)]
    losses = [max(values[i - 1] - values[i], 0) for i in range(1, n + 1)]
    ag, al = sum(gains) / n, sum(losses) / n
    out[n] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    for i in range(n + 1, len(values)):
        d = values[i] - values[i - 1]
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def htf_direction(closed, period, ref_ts):
    """+1 / -1 = last fully closed higher-TF candle (ended at or before ref_ts) was up / down; 0 = unknown."""
    need = period // TF_SEC
    buckets = {}
    for c in closed:
        buckets.setdefault(c[0] // period * period, []).append(c)
    ok = [s for s, rows in buckets.items() if s + period <= ref_ts and len(rows) == need]
    if not ok:
        return 0
    rows = sorted(buckets[max(ok)])
    o, c = rows[0][1], rows[-1][4]
    return 1 if c > o else -1 if c < o else 0


def find_signals(candles, now=None):
    """Return signals found on the last LOOKBACK_BARS closed candles (oldest first)."""
    now = now or time.time()
    closed = [c for c in candles if c[0] + TF_SEC <= now]
    if len(closed) < 3:
        return [], closed, {}
    closes = [c[4] for c in closed]
    emas = {n: ema_series(closes, n) for n in EMA_LENGTHS}
    emas.setdefault(TREND_EMA, ema_series(closes, TREND_EMA))
    rsi = rsi_series(closes)
    signals = []
    for off in range(LOOKBACK_BARS - 1, -1, -1):
        i = len(closed) - 1 - off
        if i < 1:
            continue
        prev, last = closed[i - 1], closed[i]
        pr, lr = body_ratio(prev), body_ratio(last)
        if pr is None or lr is None or pr > DOJI_MAX or lr < FULL_MIN:
            continue
        price = last[4]
        sup = res = None  # (ema_len, value)
        for n in EMA_LENGTHS:
            v = emas[n][i]
            if v is None:
                continue
            if v < price and (sup is None or v > sup[1]):
                sup = (n, v)
            if v > price and (res is None or v < res[1]):
                res = (n, v)
        up = last[4] > last[1]
        te = emas[TREND_EMA][i]
        trend = None if te is None else ("with" if (up and price > te) or (not up and price < te) else "counter")
        if TREND_ONLY and trend != "with":
            continue
        htf = {name: htf_direction(closed, per, last[0]) for name, per in HTF_PERIODS}
        signals.append({"idx": i, "ts": last[0], "up": up, "close": price,
                        "body_pct": lr * 100, "doji_pct": pr * 100,
                        "support": sup, "resistance": res,
                        "trend": trend, "htf": htf, "rsi": rsi[i]})
    return signals, closed, emas


def fmt(p):
    if p is None:
        return "-"
    if p >= 100:
        return f"{p:,.2f}"
    if p >= 1:
        return f"{p:.4f}"
    if p >= 0.01:
        return f"{p:.6f}".rstrip("0")
    return f"{p:.10f}".rstrip("0")


def tehran(ts):
    return datetime.fromtimestamp(ts, TEHRAN).strftime("%H:%M")


def build_message(sig, coin, source):
    icon, kind = ("🟢", "صعودی") if sig["up"] else ("🔴", "نزولی")
    sup, res = sig["support"], sig["resistance"]
    sup_t = f"🛡 حمایت (EMA{sup[0]}): <code>{fmt(sup[1])}</code>" if sup else "🛡 حمایت: هیچ EMA زیر قیمت نیست"
    res_t = f"🚧 مقاومت (EMA{res[0]}): <code>{fmt(res[1])}</code>" if res else "🚧 مقاومت: هیچ EMA بالای قیمت نیست"
    closed_at = tehran(sig["ts"] + TF_SEC)
    trend_t = {"with": f"✅ هم‌جهت با روند (EMA{TREND_EMA})",
               "counter": f"⚠️ خلاف روند (EMA{TREND_EMA})"}.get(sig["trend"], "روند: نامشخص")
    arrow = {1: "▲", -1: "▼", 0: "؟"}
    htf_t = "  ".join(f"{name} {arrow[d]}" for name, d in sig["htf"].items())
    rsi_t = f"RSI: {sig['rsi']:.0f}" if sig.get("rsi") is not None else "RSI: -"
    return "\n".join([
        f"{icon} <b>{coin}/USDT</b> · {TF_LABEL}",
        f"دوجی ← کندل فول‌بادی {kind}",
        f"بدنه کندل: {sig['body_pct']:.0f}٪ | بدنه دوجی: {sig['doji_pct']:.2f}٪",
        f"قیمت بسته‌شدن: <code>{fmt(sig['close'])}</code>",
        trend_t,
        f"تایم بالاتر (آخرین کندل بسته‌شده): {htf_t}",
        sup_t,
        res_t,
        f"{rsi_t}",
        f"⏰ بسته شدن کندل: {closed_at} (وقت تهران) · منبع: {source}",
    ])


def make_chart(coin, closed, emas, sig):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle

    start = max(0, len(closed) - CHART_BARS)
    win = closed[start:]
    lo = min(c[3] for c in win)
    hi = max(c[2] for c in win)
    pad = (hi - lo) * 0.08 or hi * 0.01
    min_body = (hi - lo) * 0.003

    bg, fg = "#131722", "#d1d4dc"
    fig, (ax, axr) = plt.subplots(2, 1, figsize=(8, 6), dpi=110, sharex=True,
                                  gridspec_kw={"height_ratios": [3.2, 1], "hspace": 0.05})
    fig.patch.set_facecolor(bg)
    ax.set_facecolor(bg)
    axr.set_facecolor(bg)
    for x, (ts, o, h, l, c) in enumerate(win):
        col = "#26a69a" if c >= o else "#ef5350"
        ax.vlines(x, l, h, color=col, linewidth=1)
        ax.add_patch(Rectangle((x - 0.32, min(o, c)), 0.64, max(abs(c - o), min_body),
                               facecolor=col, edgecolor=col))
    palette = {20: "#f7c948", 50: "#42a5f5", 100: "#ab47bc", 200: "#ffffff"}
    for n in EMA_LENGTHS:
        ys = emas[n][start:]
        pts = [(x, y) for x, y in enumerate(ys) if y is not None]
        if pts:
            ax.plot([p[0] for p in pts], [p[1] for p in pts], color=palette.get(n, "#999"),
                    linewidth=1, alpha=0.8, label=f"EMA{n}")
    sx = sig["idx"] - start
    if sx >= 1:
        ax.axvspan(sx - 1.5, sx + 0.5, color="#ffeb3b", alpha=0.10)
    for lvl, col, name in ((sig["support"], "#00e676", "S"), (sig["resistance"], "#ff5252", "R")):
        if lvl:
            ax.axhline(lvl[1], color=col, linestyle="--", linewidth=1.1)
            ax.text(len(win) - 0.5, lvl[1], f" {name} EMA{lvl[0]}  {fmt(lvl[1])}", color=col,
                    va="bottom", ha="right", fontsize=8)
    ax.set_xlim(-1, len(win) + 0.5)
    ax.set_ylim(lo - pad, hi + pad)
    # RSI panel
    rs = rsi_series([c[4] for c in closed])[start:]
    pts = [(x, y) for x, y in enumerate(rs) if y is not None]
    if pts:
        axr.plot([p[0] for p in pts], [p[1] for p in pts], color="#b39ddb", linewidth=1.2)
    for lvl in (30, 70):
        axr.axhline(lvl, color="#787b86", linestyle=":", linewidth=0.8)
    if sx >= 1:
        axr.axvspan(sx - 1.5, sx + 0.5, color="#ffeb3b", alpha=0.10)
    axr.set_ylim(0, 100)
    axr.set_yticks([30, 50, 70])
    axr.text(0.5, 92, f"RSI {RSI_LEN}", color=fg, fontsize=8, va="top")
    ticks = list(range(0, len(win), 10))
    axr.set_xticks(ticks)
    axr.set_xticklabels([tehran(win[t][0]) for t in ticks], color=fg, fontsize=8)
    for a in (ax, axr):
        a.tick_params(axis="y", colors=fg, labelsize=8)
        a.yaxis.tick_right()
        a.grid(color="#2a2e39", linewidth=0.5)
        for s in a.spines.values():
            s.set_color("#2a2e39")
    ax.tick_params(axis="x", labelbottom=False)
    ax.set_title(f"{coin}/USDT  {TF_LABEL}   (Tehran time)", color=fg, fontsize=11, loc="left")
    leg = ax.legend(loc="upper left", fontsize=7, facecolor=bg, edgecolor="#2a2e39")
    for t in leg.get_texts():
        t.set_color(fg)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=bg, bbox_inches="tight")
    plt.close(fig)
    return buf.getvalue()


def tg_send(token, chat_id, text, photo=None):
    base = f"https://api.telegram.org/bot{token}"
    if photo:
        r = requests.post(f"{base}/sendPhoto",
                          data={"chat_id": chat_id, "caption": text, "parse_mode": "HTML"},
                          files={"photo": ("chart.png", photo, "image/png")}, timeout=30)
        if r.ok:
            return True
        print("sendPhoto failed, falling back to text:", r.text[:200])
    r = requests.post(f"{base}/sendMessage",
                      data={"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                            "disable_web_page_preview": True}, timeout=30)
    if not r.ok:
        print("sendMessage failed:", r.text[:200])
    return r.ok


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def run(dry=False):
    token = os.environ.get("TELEGRAM_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not dry and not (token and chat_id):
        sys.exit("TELEGRAM_TOKEN / TELEGRAM_CHAT_ID are not set (use --dry-run to test).")

    state = load_state()
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(fetch_coin, COINS))

    missing, sent = [], 0
    now = time.time()
    for spec, res in zip(COINS, results):
        if res is None:
            missing.append(spec[0])
            continue
        coin = res["coin"]
        signals, closed, emas = find_signals(res["candles"], now)
        for sig in signals:
            if state.get(coin, 0) >= sig["ts"]:
                continue  # already alerted
            text = build_message(sig, coin, res["source"])
            if dry:
                print(text, "\n" + "-" * 30)
                continue
            photo = None
            if SEND_CHART:
                try:
                    photo = make_chart(coin, closed, emas, sig)
                except Exception as e:  # chart is optional
                    print("chart failed:", e)
            if tg_send(token, chat_id, text, photo):
                state[coin] = sig["ts"]
                sent += 1
    if not dry:
        STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True))
    print(f"coins ok: {len(COINS) - len(missing)}/{len(COINS)} | alerts sent: {sent}")
    if missing:
        print("no data for:", ", ".join(missing))


# --------------------------------------------------------------------------
# Offline self test
# --------------------------------------------------------------------------
def selftest():
    random.seed(7)
    now = 1_800_000_000 - (1_800_000_000 % TF_SEC) + 30  # 30s after a candle closes
    rows, price, t = [], 100.0, now - TF_SEC * 400
    while t + TF_SEC <= now - 2 * TF_SEC:
        o = price
        c = o * (1 + random.uniform(-0.004, 0.004))
        h = max(o, c) * (1 + random.uniform(0, 0.003))
        l = min(o, c) * (1 - random.uniform(0, 0.003))
        rows.append((t, o, h, l, c))
        price, t = c, t + TF_SEC
    # doji: body = 0.5% of range ; then bullish full body 90% of range
    o = price
    rows.append((t, o, o * 1.01, o * 0.99, o * 1.0001)); t += TF_SEC      # range 2%, body 0.01% -> 0.5%
    o2 = rows[-1][4]
    rows.append((t, o2, o2 * 1.03, o2 * 0.9995, o2 * 1.0285)); t += TF_SEC  # body ~ 96% of range
    rows.append((t, rows[-1][4], rows[-1][4] * 1.001, rows[-1][4] * 0.999, rows[-1][4]))  # unfinished candle
    assert rows[-1][0] + TF_SEC > now

    # 1) exact boundaries
    assert abs(body_ratio((0, 100, 110, 100, 108)) - 0.8) < 1e-9
    assert abs(body_ratio((0, 100, 102, 98, 100.04)) - 0.01) < 1e-9
    # 2) EMA sanity
    e = ema_series([1.0] * 30, 20)
    assert e[19] == 1.0 and abs(e[-1] - 1.0) < 1e-12 and e[18] is None
    # 3) signal found, with S/R
    sigs, closed, emas = find_signals(rows, now)
    assert len(sigs) == 1, sigs
    s = sigs[0]
    assert s["up"] and s["body_pct"] >= 80 and s["doji_pct"] <= 1
    assert s["support"] is None or s["support"][1] < s["close"]
    assert s["resistance"] is None or s["resistance"][1] > s["close"]
    assert s["trend"] in ("with", "counter") and s["rsi"] is not None and set(s["htf"]) == {"1H", "4H"}
    # htf direction: 4 closed 15m candles inside one hour, all rising -> +1
    base = 3600 * 1000
    hr = [(base + i * TF_SEC, 10 + i, 11 + i, 9 + i, 10.5 + i) for i in range(4)]
    assert htf_direction(hr + [(base + 3600, 1, 1, 1, 1)], 3600, base + 3600) == 1
    assert htf_direction(hr, 3600, base + 3000) == 0   # bucket not finished yet
    # RSI: strictly rising series -> 100
    assert rsi_series([float(i) for i in range(40)])[-1] == 100.0
    print(build_message(s, "TEST", "Selftest"))
    # 4) a bearish version and a non-signal
    bad = rows[:-2] + [(rows[-3][0] + TF_SEC, rows[-3][4], rows[-3][4] * 1.02, rows[-3][4] * 0.98, rows[-3][4] * 1.01), rows[-1]]
    assert find_signals(bad, now)[0] == []
    # 5) chart renders
    png = make_chart("TEST", closed, emas, s)
    Path("selftest_chart.png").write_bytes(png)
    print(f"\nSELFTEST OK  (chart bytes: {len(png)})")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--ping", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        selftest()
    elif a.ping:
        ok = tg_send(os.environ["TELEGRAM_TOKEN"], os.environ["TELEGRAM_CHAT_ID"],
                     "✅ ربات اسکنر دوجی/فول‌بادی وصل است.")
        print("sent" if ok else "failed")
    else:
        run(dry=a.dry_run)
