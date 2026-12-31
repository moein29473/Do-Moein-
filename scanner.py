#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Hammer / Shooting Star reversal scanner for crypto + Toobit TradFi contracts.

Alerts are sent after pattern close. Only signals explicitly confirmed by the user are tracked; all other alerts remain standalone.
"""
from __future__ import annotations
import argparse, io, json, os, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from pathlib import Path
import requests

# ---- Configuration ---------------------------------------------------------
TIMEFRAMES = {
    "15m": {"interval": "15m", "seconds": 900, "count": 2},
    "1h":  {"interval": "1h",  "seconds": 3600, "count": 2},
    "4h":  {"interval": "4h",  "seconds": 14400, "count": 1},
    "1d":  {"interval": "1d",  "seconds": 86400, "count": 1},
}
# Top portion of the previous project's coin universe; lower-ranked tail removed.
# For broader coverage, edit this list. Binance spot symbols are used for crypto.
CRYPTO = [
    "BTC", "ETH", "BNB", "XRP", "SOL", "TRX", "HYPE", "ZEC", "LEO", "DOGE",
    "XMR", "LINK", "ADA", "XLM", "BCH", "LTC", "NEAR", "UNI", "AVAX", "SUI",
    "TON", "HBAR", "TAO", "SHIB", "CRO", "ENA", "OKB", "PEPE", "QNT", "AAVE",
]
# Exact requested symbols. Toobit USDT-M contract metadata is checked at runtime.
TRADFI = [
    ("XAUUSDT", "طلا"), ("XAGUSDT", "نقره"),
    ("OILBRENTUSDT", "نفت برنت"), ("OILWTIUSDT", "نفت WTI"),
]
BINANCE_BASES = ["https://data-api.binance.vision", "https://api.binance.com"]
TOOBIT_BASE = "https://api.toobit.com"
STATE_FILE = Path(__file__).with_name("state.json")
TEHRAN = timezone(timedelta(hours=3, minutes=30))
CHART_BARS = 55
BTC_REPORT_INTERVAL = 3600  # مستقل از سیگنال‌ها؛ حداکثر یک گزارش در ساعت
# Candle geometry: long shadow >= 2x body; body <=35% of range; opposite wick <=10%.
MAX_BODY_RATIO = 0.35
MIN_LONG_WICK_BODY = 2.0
MAX_OPPOSITE_WICK = 0.10
# Trend context: compare mean close of last 3 candles with prior 3 candles.
TREND_BARS = 3
# Technical risk model: ATR-buffered structural stop and nearest confirmed swing levels.
ATR_PERIOD = 14
STOP_ATR_BUFFER = 0.12
PIVOT_LEFT = 3
PIVOT_RIGHT = 3
EMA_PERIODS = (20, 50, 100, 200)
RSI_PERIOD = 14
UA = {"User-Agent": "Mozilla/5.0 (compatible; reversal-pattern-scanner/2.0)"}
SESSION = requests.Session()
SESSION.headers.update(UA)


def get_json(url, params=None):
    r = SESSION.get(url, params=params, timeout=18)
    r.raise_for_status()
    return r.json()


def fetch_binance(symbol: str, interval: str):
    last_err = None
    for base in BINANCE_BASES:
        try:
            data = get_json(base + "/api/v3/klines", {"symbol": symbol, "interval": interval, "limit": 100})
            return [(int(k[0]) // 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])) for k in data]
        except Exception as e:
            last_err = e
    raise RuntimeError(f"Binance {symbol} {interval}: {last_err}")


def toobit_contract_map():
    """Return active contract symbols keyed by normalized contract/index names."""
    data = get_json(TOOBIT_BASE + "/api/v1/exchangeInfo")
    contracts = data.get("contracts", []) if isinstance(data, dict) else []
    result = {}
    for c in contracts:
        if c.get("status") not in ("TRADING", "ONLINE"):
            continue
        for key in (c.get("symbol"), c.get("symbolName"), c.get("index"), c.get("underlying")):
            if key:
                result[str(key).upper().replace("-", "").replace("_", "")] = c.get("symbol")
    return result


def resolve_toobit_symbol(requested: str, contract_map: dict):
    key = requested.upper().replace("-", "").replace("_", "")
    return contract_map.get(key) or contract_map.get(key.replace("USDT", ""))


def fetch_toobit(symbol: str, interval: str, limit: int = 100):
    data = get_json(TOOBIT_BASE + "/quote/v1/klines", {"symbol": symbol, "interval": interval, "limit": limit})
    if isinstance(data, dict):
        data = data.get("data", [])
    # Toobit kline format: [openTime, open, high, low, close, volume, ...]
    rows = [(int(k[0]) // 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])) for k in data]
    return sorted(rows, key=lambda x: x[0])


def closed_candles(rows, seconds, now=None):
    now = now or time.time()
    return [r for r in rows if r[0] + seconds <= now]


def trend_direction(candles, idx):
    """-1 prior downtrend, +1 prior uptrend, 0 unclear; excludes pattern candles."""
    prior = candles[:idx]
    if len(prior) < TREND_BARS * 2:
        return 0
    older = [x[4] for x in prior[-TREND_BARS * 2:-TREND_BARS]]
    recent = [x[4] for x in prior[-TREND_BARS:]]
    a, b = sum(older) / len(older), sum(recent) / len(recent)
    if b < a * 0.999:
        return -1
    if b > a * 1.001:
        return 1
    return 0


def classify_candle(c):
    _, o, h, l, close, *_ = c
    rng = h - l
    if rng <= 0:
        return None
    body = abs(close - o)
    if body / rng > MAX_BODY_RATIO:
        return None
    # Avoid treating exact dojis as strong hammer/star signals.
    if body / rng < 0.015:
        return None
    upper = h - max(o, close)
    lower = min(o, close) - l
    if lower >= MIN_LONG_WICK_BODY * body and upper / rng <= MAX_OPPOSITE_WICK:
        return "HAMMER"
    if upper >= MIN_LONG_WICK_BODY * body and lower / rng <= MAX_OPPOSITE_WICK:
        return "SHOOTING_STAR"
    return None


def true_ranges(candles):
    out=[]
    for i,c in enumerate(candles):
        prev=candles[i-1][4] if i else c[4]
        out.append(max(c[2]-c[3], abs(c[2]-prev), abs(c[3]-prev)))
    return out


def atr_value(candles, period=ATR_PERIOD):
    trs=true_ranges(candles)
    sample=trs[-period:]
    return sum(sample)/len(sample) if sample else 0.0


def pivot_levels(candles, left=PIVOT_LEFT, right=PIVOT_RIGHT):
    highs,lows=[],[]
    for i in range(left, len(candles)-right):
        window=candles[i-left:i+right+1]
        if candles[i][2] >= max(x[2] for x in window): highs.append(candles[i][2])
        if candles[i][3] <= min(x[3] for x in window): lows.append(candles[i][3])
    return sorted(set(highs)),sorted(set(lows))


def technical_targets(candles, side, entry, stop):
    # Use only confirmed pivots before the final signal candle.
    highs,lows=pivot_levels(candles[:-1] if len(candles)>1 else candles)
    atr=max(atr_value(candles), entry*0.0005)
    min_gap=max(entry*0.0002, atr*0.10)
    if side=='LONG':
        levels=sorted(x for x in highs if x>entry+min_gap)
        tp1=levels[0] if levels else entry+max(atr,abs(entry-stop))
        tp2=levels[1] if len(levels)>1 else entry+max(1.8*atr,1.5*abs(entry-stop))
    else:
        levels=sorted((x for x in lows if x<entry-min_gap),reverse=True)
        tp1=levels[0] if levels else entry-max(atr,abs(entry-stop))
        tp2=levels[1] if len(levels)>1 else entry-max(1.8*atr,1.5*abs(entry-stop))
    if side=='LONG': tp2=max(tp2,tp1+max(atr*0.25,entry*0.0002))
    else: tp2=min(tp2,tp1-max(atr*0.25,entry*0.0002))
    return tp1,tp2,('پیوت‌های حمایت/مقاومت' if levels else 'برآورد ATR؛ پیوت معتبر نزدیک یافت نشد')


def ema_series(values, period):
    if not values: return []
    alpha=2.0/(period+1.0); out=[values[0]]
    for v in values[1:]: out.append(alpha*v+(1-alpha)*out[-1])
    return out


def rsi_series(values, period=RSI_PERIOD):
    result=[None]*len(values)
    if len(values)<=period: return result
    changes=[values[i]-values[i-1] for i in range(1,len(values))]
    gains=[max(x,0.0) for x in changes]; losses=[max(-x,0.0) for x in changes]
    ag=sum(gains[:period])/period; al=sum(losses[:period])/period
    result[period]=100.0 if al==0 else 100-100/(1+ag/al)
    for i in range(period+1,len(values)):
        ag=(ag*(period-1)+gains[i-1])/period; al=(al*(period-1)+losses[i-1])/period
        result[i]=100.0 if al==0 else 100-100/(1+ag/al)
    return result


def session_vwap(candles):
    vals=[]; day0=None; pv=vol=0.0
    for c in candles:
        day=datetime.fromtimestamp(c[0],timezone.utc).date()
        if day!=day0: day0=day; pv=vol=0.0
        typical=(c[2]+c[3]+c[4])/3.0; volume=max(c[5],0.0)
        pv+=typical*volume; vol+=volume
        vals.append(pv/vol if vol else typical)
    return vals


def detect_pattern(candles, tf, now=None):
    seconds = TIMEFRAMES[tf]["seconds"]
    closed = closed_candles(candles, seconds, now)
    need = TIMEFRAMES[tf]["count"]
    if len(closed) < max(need + TREND_BARS * 2, 8):
        return None, closed
    tail = closed[-need:]
    types = [classify_candle(c) for c in tail]
    if not all(t == types[0] for t in types) or types[0] is None:
        return None, closed
    first_idx = len(closed) - need
    trend = trend_direction(closed, first_idx)
    if types[0] == "HAMMER" and trend != -1:
        return None, closed
    if types[0] == "SHOOTING_STAR" and trend != 1:
        return None, closed
    # Entry = close of final pattern candle. SL beyond the full pattern extreme
    # with ATR volatility buffer; targets follow confirmed swing structure.
    entry=tail[-1][4]
    pattern_high=max(c[2] for c in tail); pattern_low=min(c[3] for c in tail)
    atr=max(atr_value(closed),entry*0.0005)
    if types[0]=="HAMMER":
        side="LONG"; stop=pattern_low-atr*STOP_ATR_BUFFER
    else:
        side="SHORT"; stop=pattern_high+atr*STOP_ATR_BUFFER
    if (side=="LONG" and stop>=entry) or (side=="SHORT" and stop<=entry): return None,closed
    tp1,tp2,target_basis=technical_targets(closed,side,entry,stop)
    return {"kind":types[0],"side":side,"tf":tf,"count":need,"ts":tail[-1][0],
            "entry":entry,"sl":stop,"tp1":tp1,"tp2":tp2,"pattern_high":pattern_high,
            "pattern_low":pattern_low,"trend":trend,"candles":tail,"atr":atr,
            "target_basis":target_basis},closed


def fmt(x):
    if x is None: return "-"
    if abs(x) >= 1000: return f"{x:,.2f}"
    if abs(x) >= 1: return f"{x:.5f}".rstrip("0").rstrip(".")
    if abs(x) >= 0.01: return f"{x:.7f}".rstrip("0").rstrip(".")
    return f"{x:.10f}".rstrip("0").rstrip(".")


def local_time(ts):
    return datetime.fromtimestamp(ts, TEHRAN).strftime("%Y-%m-%d %H:%M")


def btc_timeframe_snapshot(rows, tf, now=None):
    """Descriptive BTC context only; never participates in pattern filtering."""
    seconds = TIMEFRAMES[tf]["seconds"]
    candles = closed_candles(rows, seconds, now)
    if len(candles) < 205:
        raise RuntimeError(f"برای محاسبه قابل‌اتکاتر EMA200 در BTC/{tf} حداقل ۲۰۵ کندل بسته‌شده لازم است؛ دریافت‌شده: {len(candles)}")
    closes = [c[4] for c in candles]
    latest = closes[-1]
    ema = {n: ema_series(closes, n)[-1] for n in EMA_PERIODS}
    rsi_values = rsi_series(closes)
    rsi = rsi_values[-1]
    atr = atr_value(candles)
    highs, lows = pivot_levels(candles)
    supports = [x for x in lows if x < latest]
    resistances = [x for x in highs if x > latest]
    support = max(supports) if supports else None
    resistance = min(resistances) if resistances else None
    ema50_prev = ema_series(closes[:-5], 50)[-1] if len(closes) > 55 else ema[50]
    if latest > ema[50] and ema[50] > ema[200] and ema[50] >= ema50_prev:
        bias = "صعودی"
    elif latest < ema[50] and ema[50] < ema[200] and ema[50] <= ema50_prev:
        bias = "نزولی"
    else:
        bias = "خنثی / ترکیبی"
    if rsi is None:
        rsi_text = "نامشخص"
    else:
        rsi_text = f"{rsi:.1f}"
    return {
        "tf": tf, "close": latest, "bias": bias, "rsi": rsi_text,
        "ema20": ema[20], "ema50": ema[50], "ema100": ema[100], "ema200": ema[200],
        "atr": atr, "support": support, "resistance": resistance,
        "candle_ts": candles[-1][0],
    }


def build_btc_market_report(contract_map, now=None):
    """Four-timeframe BTC briefing. Deliberately isolated from signal generation."""
    symbol = resolve_toobit_symbol("BTCUSDT", contract_map)
    if not symbol:
        raise RuntimeError("قرارداد BTCUSDT در فهرست فعال Toobit پیدا نشد")
    snapshots = []
    for tf in ("15m", "1h", "4h", "1d"):
        rows = fetch_toobit(symbol, TIMEFRAMES[tf]["interval"], limit=300)
        snapshots.append(btc_timeframe_snapshot(rows, tf, now))
    daily = snapshots[-1]
    lines = [
        "₿ <b>گزارش اختصاصی Superstar | بیت‌کوین</b>",
        f"منبع: Toobit USDT-M | نماد: <code>{symbol}</code>",
        f"قیمت آخرین کندل بسته‌شده روزانه: <code>{fmt(daily['close'])}</code>",
        "━━━━━━━━━━━━━━",
    ]
    labels = {"15m": "۱۵ دقیقه", "1h": "۱ ساعت", "4h": "۴ ساعت", "1d": "روزانه"}
    for snap in snapshots:
        lines.append(
            f"<b>{labels[snap['tf']]}:</b> گرایش {snap['bias']} | RSI(14): {snap['rsi']}"
        )
        lines.append(
            f"EMA20: {fmt(snap['ema20'])} | EMA50: {fmt(snap['ema50'])} | "
            f"EMA100: {fmt(snap['ema100'])} | EMA200: {fmt(snap['ema200'])}"
        )
        lines.append(
            f"حمایت ساختاری نزدیک: {fmt(snap['support'])} | مقاومت ساختاری نزدیک: {fmt(snap['resistance'])}"
        )
    lines.extend([
        "━━━━━━━━━━━━━━",
        f"🧭 <b>جهت تایم‌فریم روزانه: {daily['bias']}</b>",
        "این گزارش صرفاً زمینه تحلیلی BTC است؛ سیگنال Hammer/Shooting Star را تأیید یا رد نمی‌کند.",
        "RSI، EMA و سطوح پیوت در این گزارش توصیفی‌اند؛ داده سفارشات/رفتار نهنگ‌ها در این نسخه دریافت نمی‌شود.",
        "⚠️ داده‌ها از آخرین کندل‌های بسته‌شده‌اند و پایش با فاصله اجرای GitHub Actions انجام می‌شود.",
    ])
    return "\n".join(lines)


def build_message(sig, label, symbol, source):
    hammer = sig["kind"] == "HAMMER"
    pattern_fa = "چکش صعودی" if hammer else "ستاره دنباله‌دار نزولی"
    side_fa = "خرید (LONG)" if hammer else "فروش (SHORT)"
    return "\n".join([
        f"{'🟢' if hammer else '🔴'} <b>سیگنال جدید {side_fa}</b>",
        f"دارایی: <b>{label}</b>  |  نماد: <code>{symbol}</code>",
        f"الگو: {pattern_fa} ({sig['count']} کندل متوالی)",
        f"تایم‌فریم: <b>{sig['tf']}</b>",
        "━━━━━━━━━━━━━━",
        f"🎯 ورود پیشنهادی: <code>{fmt(sig['entry'])}</code>",
        f"🛑 حد ضرر (SL): <code>{fmt(sig['sl'])}</code>",
        f"🥇 حد سود اول (نزدیک‌ترین سطح تکنیکال): <code>{fmt(sig['tp1'])}</code>",
        f"🥈 حد سود دوم (سطح تکنیکال بعدی/برآورد نوسان): <code>{fmt(sig['tp2'])}</code>",
        f"🧭 مبنای هدف‌ها: {sig.get('target_basis', 'ساختار بازار')}",
        "━━━━━━━━━━━━━━",
        f"📍 محدوده الگو: {fmt(sig['pattern_low'])} تا {fmt(sig['pattern_high'])}",
        f"🕒 بسته‌شدن الگو: {local_time(sig['ts'] + TIMEFRAMES[sig['tf']]['seconds'])} به وقت تهران",
        f"📡 منبع داده: {source}",
        "ℹ️ فقط با انتخاب «وارد معامله شدم» این پوزیشن پیگیری می‌شود؛ ربات سفارش واقعی ثبت نمی‌کند.",
    ])


def make_chart(candles, sig, title):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle
    win=candles[-CHART_BARS:]; offset=len(candles)-len(win)
    all_closes=[c[4] for c in candles]
    closes=[c[4] for c in win]; x=list(range(len(win)))
    lo=min(c[3] for c in win); hi=max(c[2] for c in win)
    pad=(hi-lo)*0.12 or max(hi*0.01,0.01)
    fig,(ax,rax)=plt.subplots(2,1,figsize=(10,7),dpi=130,sharex=True,
                              gridspec_kw={"height_ratios":[3.3,1]})
    bg,fg="#131722","#d1d4dc"; fig.patch.set_facecolor(bg)
    for axis in (ax,rax):
        axis.set_facecolor(bg); axis.tick_params(colors=fg,labelsize=8)
        axis.grid(color="#2a2e39",linewidth=.5)
        for sp in axis.spines.values(): sp.set_color("#2a2e39")
    for i,c in enumerate(win):
        _,o,h,l,cl,*_=c; col="#26a69a" if cl>=o else "#ef5350"
        ax.vlines(i,l,h,color=col,linewidth=1.15)
        ax.add_patch(Rectangle((i-.32,min(o,cl)),.64,max(abs(cl-o),(hi-lo)*.001),facecolor=col,edgecolor=col))
    colors={20:"#f5c542",50:"#42a5f5",100:"#ab80ff",200:"#ff8a65"}
    for period in EMA_PERIODS:
        full_ema=ema_series(all_closes,period)
        ax.plot(x,full_ema[-len(win):],color=colors[period],linewidth=1.05,label=f"EMA {period}")
    ax.plot(x,session_vwap(candles)[-len(win):],color="#f06292",linewidth=1.2,linestyle="-.",label="VWAP")
    first=len(candles)-sig["count"]-offset; last=len(candles)-1-offset
    ax.axvspan(first-.5,last+.5,color="#ffeb3b",alpha=.16)
    levels=[(sig["entry"],"ENTRY","#42a5f5"),(sig["sl"],"SL","#ff5252"),
            (sig["tp1"],"TP1","#00e676"),(sig["tp2"],"TP2","#69f0ae")]
    for y,name,color in levels:
        ax.axhline(y,color=color,linestyle="--",linewidth=.9)
        ax.text(len(win)-.35,y,f" {name} {fmt(y)}",color=color,fontsize=7,ha="right",va="bottom")
    ax.set_ylim(lo-pad,hi+pad); ax.set_xlim(-1,len(win)+.5)
    ax.set_title(f"{title} | {sig['tf']} | {sig['kind']}",color=fg,loc="left")
    ax.legend(loc="upper left",fontsize=7,ncol=3,facecolor=bg,edgecolor="#444",labelcolor=fg)
    rsi=rsi_series(all_closes)[-len(win):]
    rax.plot(x,[v if v is not None else float("nan") for v in rsi],color="#ffd54f",linewidth=1.15,label=f"RSI {RSI_PERIOD}")
    for y,col in [(70,"#ef5350"),(50,"#777777"),(30,"#26a69a")]: rax.axhline(y,color=col,linestyle="--" if y!=50 else ":",linewidth=.8)
    rax.set_ylim(0,100); rax.set_ylabel("RSI",color=fg,fontsize=8)
    rax.legend(loc="upper left",fontsize=7,facecolor=bg,edgecolor="#444",labelcolor=fg)
    fig.tight_layout(); buf=io.BytesIO(); fig.savefig(buf,format="png",facecolor=bg,bbox_inches="tight"); plt.close(fig)
    return buf.getvalue()

def tg_send(token, chat_id, text, photo=None, reply_markup=None):
    base=f"https://api.telegram.org/bot{token}"
    if photo:
        r=SESSION.post(base+"/sendPhoto", data={"chat_id":chat_id,"caption":text,"parse_mode":"HTML", **({"reply_markup": json.dumps(reply_markup, ensure_ascii=False)} if reply_markup else {})}, files={"photo":("signal.png",photo,"image/png")}, timeout=35)
        if r.ok: return True
        print("sendPhoto failed:", r.text[:250])
    r=SESSION.post(base+"/sendMessage", data={"chat_id":chat_id,"text":text,"parse_mode":"HTML","disable_web_page_preview":True, **({"reply_markup": json.dumps(reply_markup, ensure_ascii=False)} if reply_markup else {})}, timeout=25)
    if not r.ok: print("sendMessage failed:",r.text[:250])
    return r.ok


def load_state():
    try: return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception: return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def signal_keyboard(signal_id):
    return {"inline_keyboard": [
        [{"text": "✅ وارد معامله شدم؛ همراهی کن", "callback_data": f"enter|{signal_id}"}],
        [{"text": "⏸ وارد نشدم", "callback_data": f"skip|{signal_id}"},
         {"text": "❌ رد سیگنال", "callback_data": f"reject|{signal_id}"}],
    ]}


def tg_api(token, method, payload=None, timeout=20):
    r = SESSION.post(f"https://api.telegram.org/bot{token}/{method}", json=payload or {}, timeout=timeout)
    r.raise_for_status()
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method}: {data}")
    return data.get("result", [])


def stop_advice_keyboard(signal_id):
    return {"inline_keyboard": [[
        {"text": "✅ تأیید پیشنهاد استاپ", "callback_data": f"slok|{signal_id}"},
        {"text": "❌ رد پیشنهاد", "callback_data": f"slno|{signal_id}"},
    ]]}


def confirmed_swing(candles, side, entry_ts):
    """Return latest post-entry confirmed higher-low/lower-high structure, if any."""
    left = right = 2
    end = len(candles) - right
    candidates = []
    for i in range(max(left, 1), end):
        if candles[i][0] <= entry_ts:
            continue
        window = candles[i-left:i+right+1]
        if side == "LONG" and candles[i][3] <= min(x[3] for x in window):
            candidates.append((i, candles[i][3]))
        elif side == "SHORT" and candles[i][2] >= max(x[2] for x in window):
            candidates.append((i, candles[i][2]))
    if len(candidates) < 2:
        return None
    prev_i, prev_price = candidates[-2]
    cur_i, cur_price = candidates[-1]
    if side == "LONG" and cur_price <= prev_price:
        return None
    if side == "SHORT" and cur_price >= prev_price:
        return None
    # Require price to have broken the local structure after the new swing formed.
    after = candles[cur_i+right+1:]
    if len(after) < 1:
        return None
    before = candles[max(0, cur_i-3):cur_i]
    if not before:
        return None
    if side == "LONG" and max(x[2] for x in after) <= max(x[2] for x in before):
        return None
    if side == "SHORT" and min(x[3] for x in after) >= min(x[3] for x in before):
        return None
    return {"index": cur_i, "price": cur_price, "ts": candles[cur_i][0]}


def smart_stop_proposal(pos, rows):
    """Conservative, close-confirmed trailing proposal; never loosens an SL."""
    seconds = TIMEFRAMES[pos["tf"]]["seconds"]
    candles = closed_candles(rows, seconds)
    if len(candles) < 25:
        return None
    long = pos["side"] == "LONG"
    entry = float(pos.get("actual_entry", pos["entry"]))
    current_sl = float(pos["sl"])
    price = candles[-1][4]
    risk = abs(entry - float(pos["initial_sl"]))
    if risk <= 0:
        return None
    favorable = (price-entry) if long else (entry-price)
    # Do not trail a fresh trade. Wait for meaningful progress first.
    if favorable < 0.60 * risk:
        return None
    swing = confirmed_swing(candles, pos["side"], int(pos.get("created_at", 0)))
    if not swing:
        return None
    atr = max(atr_value(candles), entry * 0.0005)
    candidate = swing["price"] - 0.20*atr if long else swing["price"] + 0.20*atr
    improves = candidate > current_sl if long else candidate < current_sl
    safely_away = candidate < price - 0.10*atr if long else candidate > price + 0.10*atr
    if not (improves and safely_away):
        return None
    return {"sl": candidate, "price": price, "swing_ts": swing["ts"],
            "reason": "کف بالاترِ تأییدشده و شکست سقف ساختاری اخیر" if long else "سقف پایین‌ترِ تأییدشده و شکست کف ساختاری اخیر"}


def parse_user_price(value):
    """Parse a plain numeric entry price, including Persian/Arabic digits."""
    trans = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    cleaned = str(value).translate(trans).replace("٫", ".").replace(",", "").replace("٬", "").strip()
    try:
        price = float(cleaned)
        return price if price > 0 else None
    except (TypeError, ValueError):
        return None


def process_callbacks(token, chat_id, state):
    """Poll signal/stop buttons and actual-entry replies; never sends exchange orders."""
    offset = int(state.get("tg_offset", 0))
    try:
        updates = tg_api(token, "getUpdates", {"offset": offset, "timeout": 1,
                         "allowed_updates": ["callback_query", "message"]}, timeout=8)
    except Exception as e:
        print("Telegram update polling failed:", e)
        return
    pending = state.setdefault("pending", {})
    active = state.setdefault("active", {})
    advice = state.setdefault("pending_advice", {})
    awaiting = state.setdefault("awaiting_entry", {})
    for upd in updates:
        state["tg_offset"] = max(int(state.get("tg_offset", 0)), int(upd["update_id"]) + 1)
        # Actual fill price is captured in a separate text reply after the Enter button.
        message = upd.get("message") or {}
        if message:
            mchat = message.get("chat", {})
            chat_key = str(mchat.get("id", ""))
            sid_waiting = awaiting.get(chat_key)
            if chat_key == str(chat_id) and sid_waiting:
                price = parse_user_price(message.get("text", ""))
                item = awaiting.get("_items", {}).get(sid_waiting)
                if price is None:
                    tg_api(token, "sendMessage", {"chat_id": chat_id,
                        "text": "لطفاً فقط قیمت ورود واقعی را به شکل عددی بفرست؛ مثلاً 67250.5"})
                elif item:
                    active[sid_waiting] = {**item, "status": "active", "tp1_notified": False,
                        "created_at": int(time.time()), "initial_sl": item["sl"],
                        "actual_entry": price}
                    awaiting.pop(chat_key, None)
                    awaiting.get("_items", {}).pop(sid_waiting, None)
                    tg_send(token, chat_id,
                        f"✅ <b>معامله برای همراهی ثبت شد</b>\nقیمت ورود واقعی: <code>{fmt(price)}</code>\n"
                        f"استاپ اولیه: <code>{fmt(item['sl'])}</code>\nاز این لحظه فقط همین معامله را پایش می‌کنم. تغییر سفارش در صرافی با خودت است.")
                continue
        cq = upd.get("callback_query") or {}
        if not cq:
            continue
        msg = cq.get("message") or {}
        if str(msg.get("chat", {}).get("id", "")) != str(chat_id):
            continue
        try:
            action, sid = cq.get("data", "").split("|", 1)
        except ValueError:
            continue
        response = None
        if action in ("slok", "slno"):
            proposal = advice.get(sid)
            pos = active.get(sid)
            if not proposal or not pos:
                response = "این پیشنهاد دیگر فعال نیست."
            elif action == "slok":
                old_sl = float(pos["sl"]); new_sl = float(proposal["sl"])
                long = pos["side"] == "LONG"
                if (long and new_sl > old_sl) or ((not long) and new_sl < old_sl):
                    pos["sl"] = new_sl
                    pos["last_sl_update"] = int(time.time())
                    response = f"استاپ پیشنهادی در وضعیت مشاوره‌ای ربات ثبت شد: {fmt(new_sl)}. خودت آن را در صرافی اعمال کن؛ ربات سفارش را تغییر نمی‌دهد."
                else:
                    response = "پیشنهاد نسبت به استاپ فعلی بهبود ندارد؛ تغییری ثبت نشد."
                advice.pop(sid, None)
            else:
                advice.pop(sid, None)
                response = "پیشنهاد استاپ رد شد؛ استاپ قبلی بدون تغییر باقی ماند."
        else:
            item = pending.get(sid)
            if not item:
                response = "این سیگنال دیگر در انتظار انتخاب نیست."
            elif action == "enter":
                pending.pop(sid, None)
                awaiting[str(chat_id)] = sid
                awaiting.setdefault("_items", {})[sid] = item
                response = "برای محاسبه دقیق ریسک، قیمت ورود واقعی‌ات را به صورت یک عدد در پیام بعدی بفرست. اگر دقیقاً با ورود پیشنهادی یکی است، همان عدد را ارسال کن."
            elif action in ("skip", "reject"):
                pending.pop(sid, None)
                response = "ثبت شد؛ این سیگنال پیگیری نخواهد شد."
        if response:
            try:
                tg_api(token, "answerCallbackQuery", {"callback_query_id": cq["id"], "text": response[:190]})
                tg_api(token, "sendMessage", {"chat_id": chat_id, "text": response})
            except Exception as e:
                print("callback response failed:", e)


def monitor_confirmed_positions(token, chat_id, state):
    """Monitor only user-accepted positions and issue approval-based stop advice."""
    active = state.setdefault("active", {})
    advice = state.setdefault("pending_advice", {})
    for sid, pos in list(active.items()):
        try:
            rows = fetch_toobit(pos["source_symbol"], TIMEFRAMES[pos["tf"]]["interval"])
            if not rows:
                continue
            candles = closed_candles(rows, TIMEFRAMES[pos["tf"]]["seconds"])
            if not candles:
                continue
            price = candles[-1][4]
            long = pos["side"] == "LONG"
            sl, tp1, tp2 = float(pos["sl"]), float(pos["tp1"]), float(pos["tp2"])
            if (long and price <= sl) or ((not long) and price >= sl):
                tg_send(token, chat_id, f"🛑 <b>هشدار برخورد به حد ضرر ثبت‌شده</b>\n{pos['symbol']} | {pos['tf']}\nقیمت بسته‌شدن کندل: <code>{fmt(price)}</code>\nسطح SL: <code>{fmt(sl)}</code>\nوضعیت معامله را در صرافی بررسی کن؛ اجرای سفارش توسط ربات انجام نمی‌شود.")
                active.pop(sid, None); advice.pop(sid, None)
                continue
            if (long and price >= tp2) or ((not long) and price <= tp2):
                tg_send(token, chat_id, f"🏁 <b>قیمت به TP2 رسید</b>\n{pos['symbol']} | {pos['tf']}\nقیمت بسته‌شدن کندل: <code>{fmt(price)}</code>\nخروج را خودت در صرافی انجام بده؛ ربات سفارش نمی‌فرستد.")
                active.pop(sid, None); advice.pop(sid, None)
                continue
            if (not pos.get("tp1_notified")) and ((long and price >= tp1) or ((not long) and price <= tp1)):
                pos["tp1_notified"] = True
                be = float(pos.get("actual_entry", pos["entry"]))
                advice[sid] = {"sl": be, "price": price, "reason": "رسیدن قیمت به TP1؛ پیشنهاد انتقال استاپ به نقطه ورود برای حذف ریسک اولیه"}
                msg = (f"🎯 <b>قیمت به TP1 رسید</b>\n{pos['symbol']} | {pos['tf']}\nقیمت بسته‌شدن کندل: <code>{fmt(price)}</code>\n"
                       f"پیشنهاد استاپ جدید: <code>{fmt(be)}</code> (نقطه ورود)\nدلیل: رسیدن به هدف اول؛ برای حفظ سود و حذف ریسک اولیه.\n"
                       "فقط با تأیید دکمه زیر، این سطح در وضعیت مشاوره‌ای ربات ثبت می‌شود. خودت باید آن را در صرافی اعمال کنی.")
                tg_send(token, chat_id, msg, reply_markup=stop_advice_keyboard(sid))
                continue
            # One outstanding proposal at a time; no repeated alerts until user decides.
            if sid not in advice:
                proposal = smart_stop_proposal(pos, rows)
                if proposal and int(pos.get("last_advice_swing_ts", 0)) != int(proposal["swing_ts"]):
                    advice[sid] = proposal
                    pos["last_advice_swing_ts"] = int(proposal["swing_ts"])
                    msg = (f"🧭 <b>پیشنهاد هوشمند جابه‌جایی استاپ</b>\n{pos['symbol']} | {pos['tf']} | {pos['side']}\n"
                           f"قیمت بسته‌شدن کندل: <code>{fmt(proposal['price'])}</code>\nاستاپ فعلی: <code>{fmt(sl)}</code>\n"
                           f"استاپ پیشنهادی: <code>{fmt(proposal['sl'])}</code>\nدلیل تکنیکال: {proposal['reason']}؛ کف/سقف جدید پس از بسته‌شدن کندل‌ها تأیید شده و ساختار اخیر شکسته شده است.\n"
                           "این فقط پیشنهاد است؛ با تأیید، سطح در ربات ثبت می‌شود و اجرای آن در صرافی با خودت است.")
                    tg_send(token, chat_id, msg, reply_markup=stop_advice_keyboard(sid))
        except Exception as e:
            print(f"position monitor failed for {sid}: {e}")


def scan_one(symbol, label, source_kind, source_symbol, tf, now):
    if source_kind == "binance":
        rows = fetch_binance(source_symbol, TIMEFRAMES[tf]["interval"])
        source = "Binance Spot"
    else:
        rows = fetch_toobit(source_symbol, TIMEFRAMES[tf]["interval"])
        source = "Toobit USDT-M"
    sig, closed = detect_pattern(rows, tf, now)
    return symbol, label, tf, sig, closed, source, source_symbol


def run(dry=False):
    token=os.environ.get("TELEGRAM_TOKEN",""); chat_id=os.environ.get("TELEGRAM_CHAT_ID","")
    if not dry and not (token and chat_id): sys.exit("TELEGRAM_TOKEN / TELEGRAM_CHAT_ID are not set")
    now=time.time(); state=load_state(); jobs=[]; missing=[]
    if not dry:
        process_callbacks(token, chat_id, state)
        monitor_confirmed_positions(token, chat_id, state)
    try:
        cmap=toobit_contract_map()
        # Priority stage: BTC market context is prepared before the broad market scan.
        if not dry and now - float(state.get("btc_report_ts", 0)) >= BTC_REPORT_INTERVAL:
            try:
                report = build_btc_market_report(cmap, now)
                if tg_send(token, chat_id, report):
                    state["btc_report_ts"] = int(now)
            except Exception as e:
                missing.append(f"BTC market report: {str(e)[:160]}")
        # BTC signal scan runs first and completes before other instruments are submitted.
        btc_symbol = resolve_toobit_symbol("BTCUSDT", cmap)
        if btc_symbol:
            for tf in TIMEFRAMES:
                jobs.append(("BTCUSDT", "بیت‌کوین", "toobit", btc_symbol, tf))
        else:
            missing.append("BTCUSDT (قرارداد فعال در Toobit پیدا نشد)")
        other_jobs=[]
        for base in CRYPTO:
            if base == "BTC":
                continue
            requested = base + "USDT"
            resolved = resolve_toobit_symbol(requested, cmap)
            if not resolved:
                missing.append(f"{requested} (قرارداد فعال در Toobit پیدا نشد)")
                continue
            for tf in TIMEFRAMES:
                other_jobs.append((requested, base, "toobit", resolved, tf))
        for requested, fa in TRADFI:
            resolved=resolve_toobit_symbol(requested,cmap)
            if not resolved:
                missing.append(f"{requested} (در فهرست قراردادهای فعال Toobit پیدا نشد)")
                continue
            for tf in TIMEFRAMES:
                other_jobs.append((requested, fa, "toobit", resolved, tf))
    except Exception as e:
        missing.append(f"Toobit instruments: {e}")
        other_jobs=[]

    sent=0; checked=0
    def process_batch(batch):
        nonlocal sent, checked
        with ThreadPoolExecutor(max_workers=10) as pool:
            future_map={pool.submit(scan_one,*job,now):job for job in batch}
            for fut in as_completed(future_map):
                job=future_map[fut]
                try:
                    symbol,label,tf,sig,closed,source,source_symbol=fut.result(); checked+=1
                except Exception as e:
                    missing.append(f"{job[0]} {job[4]}: {str(e)[:120]}")
                    continue
                if not sig: continue
                key=f"{symbol}:{tf}"
                event_id=str(sig["ts"])
                if state.get(key)==event_id: continue
                text=build_message(sig,label,symbol,source)
                signal_id=f"{symbol}:{tf}:{sig['ts']}"
                if dry:
                    print(text, "\n"+"-"*36); continue
                photo=None
                try: photo=make_chart(closed,sig,f"{label} ({symbol})")
                except Exception as e: print("chart generation failed:",e)
                pending_item = {
                    "symbol": symbol, "label": label, "tf": tf,
                    "side": sig["side"], "kind": sig["kind"],
                    "entry": sig["entry"], "sl": sig["sl"],
                    "tp1": sig["tp1"], "tp2": sig["tp2"],
                    "source_symbol": source_symbol, "source": source,
                    "created_at": int(time.time()),
                }
                state.setdefault("pending", {})[signal_id] = pending_item
                if tg_send(token,chat_id,text,photo,signal_keyboard(signal_id)):
                    state[key]=event_id; sent+=1
                else:
                    state.setdefault("pending", {}).pop(signal_id, None)

    # Do not let a large market batch delay BTC signal processing.
    process_batch(jobs)
    process_batch(other_jobs)
    if not dry: save_state(state)
    print(f"checked: {checked}/{len(jobs)+len(other_jobs)} | alerts sent: {sent}")
    if missing: print("unavailable/errors:\n- "+"\n- ".join(missing[:50]))


def selftest():
    # Geometry checks.
    assert classify_candle((0,100,100.2,97,100.1,1)) == "HAMMER"
    assert classify_candle((0,100,103,99.8,100.1,1)) == "SHOOTING_STAR"
    assert classify_candle((0,100,101,99,100.8,1)) is None

    # Two consecutive hammers after a falling trend must create one LONG setup.
    rows=[]; t=1_800_000_000-30*900; price=120.0
    for _ in range(12):
        op=price; cl=price*0.99
        rows.append((t,op,max(op,cl)*1.001,min(op,cl)*0.999,cl,1000.0))
        price=cl; t+=900
    for _ in range(2):
        op=price; cl=price*1.001; lo=price*0.975; hi=cl*1.001
        rows.append((t,op,hi,lo,cl,1200.0)); price=cl; t+=900
    sig, closed=detect_pattern(rows,"15m",now=t)
    assert sig is not None and sig["kind"] == "HAMMER" and sig["side"] == "LONG"
    assert sig["count"] == 2 and sig["tp1"] > sig["entry"] > sig["sl"]
    assert sig["tp1"] > sig["entry"] and sig["tp2"] > sig["tp1"]
    assert sig["sl"] < sig["entry"] and sig.get("target_basis")

    # Two consecutive shooting stars after an uptrend must create one SHORT setup.
    rows=[]; t=1_800_000_000-30*3600; price=80.0
    for _ in range(12):
        op=price; cl=price*1.01
        rows.append((t,op,max(op,cl)*1.001,min(op,cl)*0.999,cl,1000.0))
        price=cl; t+=3600
    for _ in range(2):
        op=price; cl=price*0.999; hi=price*1.025; lo=cl*0.999
        rows.append((t,op,hi,lo,cl,1200.0)); price=cl; t+=3600
    sig, closed=detect_pattern(rows,"1h",now=t)
    assert sig is not None and sig["kind"] == "SHOOTING_STAR" and sig["side"] == "SHORT"
    assert sig["tp1"] < sig["entry"] < sig["sl"]
    # BTC context must produce a daily bias without affecting pattern detection.
    context_rows=[]; t=1_800_000_000-240*86400; price=50000.0
    for i in range(240):
        op=price; cl=price*(1.001 if i % 3 else 0.999)
        context_rows.append((t,op,max(op,cl)*1.001,min(op,cl)*0.999,cl,1000.0))
        price=cl; t+=86400
    snap=btc_timeframe_snapshot(context_rows, "1d", now=t)
    assert snap["tf"] == "1d" and snap["bias"] in ("صعودی", "نزولی", "خنثی / ترکیبی")
    assert snap["ema200"] > 0 and snap["close"] > 0
    print("SELFTEST OK: pattern geometry, trend, Entry/SL/TP, and isolated BTC 1D context")


if __name__=="__main__":
    p=argparse.ArgumentParser(); p.add_argument("--dry-run",action="store_true"); p.add_argument("--ping",action="store_true"); p.add_argument("--selftest",action="store_true")
    a=p.parse_args()
    if a.selftest: selftest()
    elif a.ping:
        tg_send(os.environ["TELEGRAM_TOKEN"],os.environ["TELEGRAM_CHAT_ID"],"✅ ربات جدید چکش و ستاره دنباله‌دار متصل است.")
    else: run(a.dry_run)
