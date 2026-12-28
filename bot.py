#!/usr/bin/env python3
"""
Gold (XAU/USD) SMC alert bot.
H4 = direction, M15 = zone + sweep/CHoCH, M5 = entry trigger.
Sends a Telegram message only when ALL conditions match. Never places trades.
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc
MINUTES = {"5min": 5, "15min": 15, "4h": 240}

DEFAULTS = {
    "symbol": "XAU/USD",
    "hours_utc": [7, 20],          # alerts only inside this UTC window (skips thin Asian hours)
    "max_alerts_per_day": 2,
    "min_rr": 2.0,
    "max_risk_points": 20.0,       # skip if SL would be wider than this
    "sl_buffer": 1.0,              # extra points beyond the sweep wick
    "disp_mult": 1.5,              # displacement candle body >= this x average body
    "spike_mult": 3.0,             # skip if candle range > this x average range
    "h4_range_candles": 24,        # dealing range for premium/discount
    "buy_max_pos": 0.45,           # BUY only in discount (below 45% of range)
    "sell_min_pos": 0.55,          # SELL only in premium (above 55% of range)
    "m15_window": 16,              # M15 sweep+CHoCH must be within last N candles
    "m5_window": 12,               # M5 sweep+CHoCH must be within last N candles
    "news_window_min": 30,         # no alerts +/- this many minutes around news
    "news_utc": [],                # e.g. ["2026-12-10 13:30", "2026-12-16 19:00"]
}


# ---------------------------------------------------------------- helpers
def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def http_get(url):
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.loads(r.read().decode())


def telegram(text):
    tok = os.environ["TG_TOKEN"]
    chat = os.environ["TG_CHAT_ID"]
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    urllib.request.urlopen(
        f"https://api.telegram.org/bot{tok}/sendMessage", data=data, timeout=30
    )


def fetch(symbol, interval, n, key, now):
    q = urllib.parse.urlencode({
        "symbol": symbol, "interval": interval, "outputsize": n,
        "apikey": key, "timezone": "UTC", "order": "asc",
    })
    d = http_get("https://api.twelvedata.com/time_series?" + q)
    if d.get("status") == "error" or "values" not in d:
        raise RuntimeError(d.get("message", str(d)))
    out = []
    for v in d["values"]:
        s = v["datetime"]
        if len(s) == 10:
            s += " 00:00:00"
        t = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
        out.append({"t": t, "o": float(v["open"]), "h": float(v["high"]),
                    "l": float(v["low"]), "c": float(v["close"])})
    out.sort(key=lambda x: x["t"])
    # drop the still-forming candle: only closed candles are analysed
    return [c for c in out if c["t"] + timedelta(minutes=MINUTES[interval]) <= now]


# ---------------------------------------------------------------- SMC pieces
def swings(c, n=2):
    out = []
    for i in range(n, len(c) - n):
        hs = [c[j]["h"] for j in range(i - n, i + n + 1) if j != i]
        ls = [c[j]["l"] for j in range(i - n, i + n + 1) if j != i]
        if c[i]["h"] > max(hs):
            out.append((i, "H", c[i]["h"]))
        if c[i]["l"] < min(ls):
            out.append((i, "L", c[i]["l"]))
    return out


def h4_bias(c, n=2):
    """Direction of the latest break of structure (close beyond last swing)."""
    sw = swings(c, n)
    bias, lsh, lsl = None, None, None
    for i in range(len(c)):
        for (j, t, p) in sw:
            if j + n == i:
                if t == "H":
                    lsh = p
                else:
                    lsl = p
        if lsh is not None and c[i]["c"] > lsh:
            bias, lsh = "bull", None
        elif lsl is not None and c[i]["c"] < lsl:
            bias, lsl = "bear", None
    return bias


def avg_body(c, end, k=20):
    s = c[max(0, end - k):end]
    return sum(abs(x["c"] - x["o"]) for x in s) / max(1, len(s))


def avg_range(c, end, k=20):
    s = c[max(0, end - k):end]
    return sum(x["h"] - x["l"] for x in s) / max(1, len(s))


def find_zones(c, side, cfg, lookback=80):
    """Unmitigated order blocks / FVGs created by a displacement candle."""
    out, L, bull = [], len(c), side == "bull"
    for i in range(max(21, L - lookback), L - 1):
        x = c[i]
        body = abs(x["c"] - x["o"])
        if body < cfg["disp_mult"] * avg_body(c, i):
            continue
        if bull and x["c"] <= x["o"]:
            continue
        if (not bull) and x["c"] >= x["o"]:
            continue
        cand = []
        for k in range(i - 1, max(0, i - 4), -1):
            y = c[k]
            if (bull and y["c"] < y["o"]) or ((not bull) and y["c"] > y["o"]):
                cand.append(("OB", y["l"], y["h"]))
                break
        p, nx = c[i - 1], c[i + 1]
        if bull and nx["l"] > p["h"]:
            cand.append(("FVG", p["h"], nx["l"]))
        if (not bull) and nx["h"] < p["l"]:
            cand.append(("FVG", nx["h"], p["l"]))
        for name, lo, hi in cand:
            if bull:
                mit = any(c[k]["c"] < lo for k in range(i + 2, L))
            else:
                mit = any(c[k]["c"] > hi for k in range(i + 2, L))
            if not mit:
                out.append({"kind": name, "lo": lo, "hi": hi, "i": i})
    return out


def sweep_choch(c, side, window, n=2, look=40):
    """Wick sweeps a swing level, then a close breaks the local counter-structure."""
    L, bull, res = len(c), side == "bull", []
    sw = swings(c, n)
    for s in range(max(n * 2 + 1, L - window), L - 1):
        x, best = c[s], None
        for (j, t, p) in sw:
            if j + n >= s or j < s - look:
                continue
            if bull and t == "L" and x["l"] < p < x["c"]:
                if best is None or j > best[0]:
                    best = (j, p)
            if (not bull) and t == "H" and x["h"] > p > x["c"]:
                if best is None or j > best[0]:
                    best = (j, p)
        if best is None:
            continue
        if bull:
            ref = max(c[k]["h"] for k in range(max(0, s - 4), s + 1))
            for k in range(s + 1, L):
                if c[k]["c"] > ref:
                    ext = min(c[m]["l"] for m in range(s, k + 1))
                    if not any(c[m]["c"] < ext for m in range(k + 1, L)):
                        res.append({"level": best[1], "ext": ext, "choch": k, "s": s})
                    break
        else:
            ref = min(c[k]["l"] for k in range(max(0, s - 4), s + 1))
            for k in range(s + 1, L):
                if c[k]["c"] < ref:
                    ext = max(c[m]["h"] for m in range(s, k + 1))
                    if not any(c[m]["c"] > ext for m in range(k + 1, L)):
                        res.append({"level": best[1], "ext": ext, "choch": k, "s": s})
                    break
    return res


# ---------------------------------------------------------------- news filter
def first_friday_nfp(year, month):
    d = datetime(year, month, 1)
    while d.weekday() != 4:
        d += timedelta(days=1)
    ny = datetime(d.year, d.month, d.day, 8, 30, tzinfo=ZoneInfo("America/New_York"))
    return ny.astimezone(UTC)


def in_news(now, cfg):
    events = []
    for s in cfg["news_utc"]:
        try:
            events.append(datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=UTC))
        except ValueError:
            pass
    for dm in (-1, 0, 1):  # auto NFP for prev/this/next month
        y, m = now.year, now.month + dm
        if m == 0:
            y, m = y - 1, 12
        if m == 13:
            y, m = y + 1, 1
        events.append(first_friday_nfp(y, m))
    w = timedelta(minutes=cfg["news_window_min"])
    return any(abs(now - e) <= w for e in events)


# ---------------------------------------------------------------- decision
def evaluate(h4, m15, m5, now, cfg, state):
    why = []
    if len(h4) < 30 or len(m15) < 60 or len(m5) < 60:
        return None, ["not enough candles"]
    if not (cfg["hours_utc"][0] <= now.hour < cfg["hours_utc"][1]):
        return None, ["outside allowed session hours"]
    if in_news(now, cfg):
        return None, ["news window (no alerts)"]
    last = m5[-1]
    if state.get("last_alert") == last["t"].isoformat():
        return None, ["already alerted on this candle"]
    day = now.strftime("%Y-%m-%d")
    cnt = state.get("count", 0) if state.get("day") == day else 0
    if cnt >= cfg["max_alerts_per_day"]:
        return None, ["daily alert limit reached"]

    price = last["c"]
    bias = h4_bias(h4)
    if bias is None:
        return None, ["H4: no clear bias"]
    rng = h4[-cfg["h4_range_candles"]:]
    lo, hi = min(x["l"] for x in rng), max(x["h"] for x in rng)
    pos = (price - lo) / (hi - lo) if hi > lo else 0.5
    why.append(f"H4 bias {bias}, price at {pos*100:.0f}% of range")
    if bias == "bull" and pos > cfg["buy_max_pos"]:
        return None, why + ["H4: price is in premium, no BUY"]
    if bias == "bear" and pos < cfg["sell_min_pos"]:
        return None, why + ["H4: price is in discount, no SELL"]
    side = bias

    recent = m5[-cfg["m5_window"]:]
    rlo, rhi = min(x["l"] for x in recent), max(x["h"] for x in recent)
    zs = [z for z in find_zones(m15, side, cfg) if rlo <= z["hi"] and rhi >= z["lo"]]
    if not zs:
        return None, why + ["M15: price not in a valid zone"]
    zone = zs[-1]

    r15 = sweep_choch(m15, side, cfg["m15_window"])
    if not r15:
        return None, why + ["M15: no sweep + CHoCH in this direction"]

    r5 = [r for r in sweep_choch(m5, side, cfg["m5_window"]) if r["choch"] == len(m5) - 1]
    if not r5:
        return None, why + ["M5: no fresh sweep + CHoCH on the last closed candle"]
    r5 = r5[-1]

    body = abs(last["c"] - last["o"])
    if body < cfg["disp_mult"] * avg_body(m5, len(m5) - 1):
        return None, why + ["M5: CHoCH candle is not a displacement candle"]
    if (last["h"] - last["l"]) > cfg["spike_mult"] * avg_range(m5, len(m5) - 1):
        return None, why + ["M5: spike candle (trap risk)"]

    entry = price
    if side == "bull":
        sl = r5["ext"] - cfg["sl_buffer"]
        risk = entry - sl
        targets = sorted({p for (_, t, p) in swings(m15[-100:], 2) + swings(h4, 2)
                          if t == "H" and p > entry})
    else:
        sl = r5["ext"] + cfg["sl_buffer"]
        risk = sl - entry
        targets = sorted({p for (_, t, p) in swings(m15[-100:], 2) + swings(h4, 2)
                          if t == "L" and p < entry}, reverse=True)
    if risk <= 0 or risk > cfg["max_risk_points"]:
        return None, why + [f"SL too wide or invalid ({risk:.1f} pts)"]
    tp = next((p for p in targets if abs(p - entry) / risk >= cfg["min_rr"]), None)
    if tp is None:
        return None, why + [f"No liquidity target with RR >= {cfg['min_rr']}"]
    rr = abs(tp - entry) / risk
    sig = {
        "side": side, "entry": entry, "sl": sl, "tp": tp, "rr": rr, "pos": pos,
        "zone": zone, "sweep": r5["level"], "candle": last["t"],
    }
    return sig, why + ["ALL CONDITIONS MET"]


def format_msg(sig, symbol):
    em = "🟢 BUY" if sig["side"] == "bull" else "🔴 SELL"
    z = sig["zone"]
    return (
        f"{em} setup {symbol}\n"
        f"Entry: {sig['entry']:.2f}\n"
        f"SL: {sig['sl']:.2f}\n"
        f"TP: {sig['tp']:.2f}  (RR 1:{sig['rr']:.1f})\n\n"
        f"✓ H4 bias {sig['side']}, price at {sig['pos']*100:.0f}% of range\n"
        f"✓ M15 {z['kind']} zone {z['lo']:.2f}-{z['hi']:.2f} + sweep + CHoCH\n"
        f"✓ M5 sweep of {sig['sweep']:.2f} + CHoCH + displacement\n"
        f"Candle: {sig['candle'].strftime('%Y-%m-%d %H:%M')} UTC\n\n"
        "⚠ Price Twelve Data ka hai, MT5 se thoda alag ho sakta hai. "
        "Entry se pehle chart khud dekho. Ye signal guarantee nahi hai."
    )


# ---------------------------------------------------------------- main
def main():
    cfg = dict(DEFAULTS)
    cfg.update(load_json("config.json", {}))
    state = load_json("state.json", {})

    if os.environ.get("TEST_MSG") == "1":
        telegram("✅ Gold bot connected. Alerts isi chat me aayenge.")
        print("test message sent")
        return

    now = datetime.now(UTC)
    key = os.environ["TD_API_KEY"]
    h4 = fetch(cfg["symbol"], "4h", 120, key, now)
    time.sleep(1)
    m15 = fetch(cfg["symbol"], "15min", 150, key, now)
    time.sleep(1)
    m5 = fetch(cfg["symbol"], "5min", 150, key, now)

    sig, why = evaluate(h4, m15, m5, now, cfg, state)
    print(now.isoformat(), "|", " | ".join(why))
    if sig:
        telegram(format_msg(sig, cfg["symbol"]))
        day = now.strftime("%Y-%m-%d")
        cnt = state.get("count", 0) if state.get("day") == day else 0
        state.update({"last_alert": sig["candle"].isoformat(), "day": day, "count": cnt + 1})
        with open("state.json", "w", encoding="utf-8") as f:
            json.dump(state, f)
        print("alert sent")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # visible in Actions logs
        print("ERROR:", e)
        sys.exit(1)
