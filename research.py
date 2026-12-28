#!/usr/bin/env python3
"""
Gold (XAU/USD) strategy research.
Downloads M5 history, builds M15/H4 from it, replays several strategy ideas candle by candle
(no look-ahead, spread/slippage cost included) and reports in-sample vs out-of-sample results.
Needs bot.py in the same folder (reuses the SMC logic).

Usage:  python research.py            (real data, needs TD_API_KEY)
        python research.py --selftest (synthetic data, no internet)
"""
import csv
import math
import os
import random
import statistics
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import bot

UTC = timezone.utc
DAYS = int(os.environ.get("DAYS") or "180")
COST = float(os.environ.get("COST") or "0.5")  # spread + slippage, in price points, per trade
MAX_BARS = 48                                    # SMC / random trades: max hold = 48 M5 candles (4h)
CFG = dict(bot.DEFAULTS)


# ------------------------------------------------------------------ data
def parse_rows(values):
    out = []
    for v in values:
        s = v["datetime"]
        if len(s) == 10:
            s += " 00:00:00"
        t = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
        out.append({"t": t, "o": float(v["open"]), "h": float(v["high"]),
                    "l": float(v["low"]), "c": float(v["close"])})
    return out


def fetch_history(symbol, key, days, now):
    got, end = {}, now
    target = now - timedelta(days=days)
    for _ in range(40):
        q = urllib.parse.urlencode({
            "symbol": symbol, "interval": "5min", "outputsize": 5000, "apikey": key,
            "timezone": "UTC", "order": "asc", "end_date": end.strftime("%Y-%m-%d %H:%M:%S"),
        })
        try:
            d = bot.http_get("https://api.twelvedata.com/time_series?" + q)
        except Exception as e:
            print("fetch error:", e)
            break
        if d.get("status") == "error" or "values" not in d:
            print("API message:", d.get("message", d))
            break
        rows = parse_rows(d["values"])
        if not rows:
            break
        new = 0
        for r in rows:
            if r["t"] not in got:
                got[r["t"]] = r
                new += 1
        earliest = min(r["t"] for r in rows)
        print(f"fetched {len(rows)} candles, back to {earliest}")
        if new == 0 or earliest <= target:
            break
        end = earliest - timedelta(seconds=1)
        time.sleep(8)  # free plan: 8 requests / minute
    candles = sorted(got.values(), key=lambda x: x["t"])
    return [c for c in candles if c["t"] >= target and c["t"] + timedelta(minutes=5) <= now]


def resample(m5, minutes):
    out, cur, step = [], None, minutes * 60
    for c in m5:
        b = int(c["t"].timestamp()) // step * step
        if cur is None or cur["b"] != b:
            if cur:
                out.append(cur)
            cur = {"b": b, "t": datetime.fromtimestamp(b, UTC),
                   "o": c["o"], "h": c["h"], "l": c["l"], "c": c["c"]}
        else:
            cur["h"] = max(cur["h"], c["h"])
            cur["l"] = min(cur["l"], c["l"])
            cur["c"] = c["c"]
    if cur:
        out.append(cur)
    return out


def synthetic_m5(days=120, seed=3):
    rnd = random.Random(seed)
    t = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
    end = t + timedelta(days=days)
    p, vol, out = 3000.0, 0.9, []
    while t < end:
        if t.weekday() < 5:
            vol = max(0.3, min(3.0, vol + rnd.uniform(-0.05, 0.05)))
            o = p
            c = o + rnd.gauss(0, vol)
            h = max(o, c) + abs(rnd.gauss(0, vol / 2))
            l = min(o, c) - abs(rnd.gauss(0, vol / 2))
            out.append({"t": t, "o": o, "h": h, "l": l, "c": c})
            p = c
        t += timedelta(minutes=5)
    return out


# ------------------------------------------------------------------ simulation
def simulate(m5, i_entry, side, sl, tp, max_bars):
    """Enter at the open of candle i_entry. SL checked first if both are hit in one candle."""
    entry = m5[i_entry]["o"]
    long_ = side == "bull"
    if long_ and not (sl < entry < tp):
        return None
    if (not long_) and not (tp < entry < sl):
        return None
    risk = abs(entry - sl)
    if risk <= 0:
        return None
    last = min(len(m5) - 1, i_entry + max_bars)
    exit_idx, exit_px = last, m5[last]["c"]
    for k in range(i_entry, last + 1):
        c = m5[k]
        hit_sl = c["l"] <= sl if long_ else c["h"] >= sl
        hit_tp = c["h"] >= tp if long_ else c["l"] <= tp
        if hit_sl:
            exit_idx, exit_px = k, sl
            break
        if hit_tp:
            exit_idx, exit_px = k, tp
            break
    pts = (exit_px - entry) if long_ else (entry - exit_px)
    pts -= COST
    return {"t": m5[i_entry]["t"], "side": side, "entry": entry, "sl": sl, "tp": tp,
            "risk": risk, "pts": pts, "R": pts / risk, "exit_idx": exit_idx}


def in_session(t, cfg):
    return cfg["hours_utc"][0] <= t.hour < cfg["hours_utc"][1]


# ------------------------------------------------------------------ strategies
def run_smc(m5, m15, h4, cfg):
    trades, state, busy = [], {}, -1
    j15 = j4 = 0
    for i in range(150, len(m5) - 1):
        t_close = m5[i]["t"] + timedelta(minutes=5)
        while j15 < len(m15) and m15[j15]["t"] + timedelta(minutes=15) <= t_close:
            j15 += 1
        while j4 < len(h4) and h4[j4]["t"] + timedelta(minutes=240) <= t_close:
            j4 += 1
        if i <= busy or j15 < 60 or j4 < 30 or not in_session(t_close, cfg):
            continue
        # cheap pre-check (same rule evaluate() applies): last candle must be a displacement candle
        c = m5[i]
        ab = sum(abs(x["c"] - x["o"]) for x in m5[i - 20:i]) / 20
        if abs(c["c"] - c["o"]) < cfg["disp_mult"] * ab:
            continue
        sig, _ = bot.evaluate(h4[max(0, j4 - 120):j4], m15[max(0, j15 - 150):j15],
                              m5[i - 149:i + 1], t_close, cfg, state)
        if not sig:
            continue
        day = t_close.strftime("%Y-%m-%d")
        cnt = state.get("count", 0) if state.get("day") == day else 0
        state.update({"last_alert": c["t"].isoformat(), "day": day, "count": cnt + 1})
        tr = simulate(m5, i + 1, sig["side"], sig["sl"], sig["tp"], MAX_BARS)
        if tr:
            trades.append(tr)
            busy = tr["exit_idx"]
    return trades


def run_orb(m5, start_h, start_m, rng_min, end_h, rr, vol_filter, cfg):
    by_day = {}
    for idx, c in enumerate(m5):
        by_day.setdefault(c["t"].date(), []).append(idx)
    widths, trades = [], []
    for day in sorted(by_day):
        if day.weekday() >= 5:
            continue
        idxs = by_day[day]
        t0 = datetime(day.year, day.month, day.day, start_h, start_m, tzinfo=UTC)
        t1 = t0 + timedelta(minutes=rng_min)
        tend = datetime(day.year, day.month, day.day, end_h, 0, tzinfo=UTC)
        rng = [i for i in idxs if t0 <= m5[i]["t"] < t1]
        if len(rng) < rng_min // 5 - 1:
            continue
        hi, lo = max(m5[i]["h"] for i in rng), min(m5[i]["l"] for i in rng)
        w = hi - lo
        prev = widths[-20:]
        widths.append(w)
        if w < 3 or w > cfg["max_risk_points"]:
            continue
        if vol_filter and len(prev) >= 10 and w > statistics.median(prev):
            continue
        for i in idxs:
            t = m5[i]["t"]
            if t < t1 or t >= tend or i + 1 >= len(m5):
                continue
            c = m5[i]["c"]
            if c > hi:
                side = "bull"
            elif c < lo:
                side = "bear"
            else:
                continue
            if bot.in_news(t + timedelta(minutes=5), cfg):
                break
            entry = m5[i + 1]["o"]
            sl = lo if side == "bull" else hi
            risk = abs(entry - sl)
            if risk <= 0 or risk > cfg["max_risk_points"]:
                break
            tp = entry + rr * risk if side == "bull" else entry - rr * risk
            bars = int((tend - t).total_seconds() // 300)
            tr = simulate(m5, i + 1, side, sl, tp, max(1, bars))
            if tr:
                trades.append(tr)
            break
    return trades


def run_random(m5, cfg, seed=7, per_day=2.0, sl_pts=10.0, rr=2.0):
    rnd = random.Random(seed)
    trades, busy = [], -1
    p = per_day / 156.0
    for i in range(150, len(m5) - 1):
        t_close = m5[i]["t"] + timedelta(minutes=5)
        if i <= busy or not in_session(t_close, cfg) or rnd.random() > p:
            continue
        side = rnd.choice(["bull", "bear"])
        entry = m5[i + 1]["o"]
        sl = entry - sl_pts if side == "bull" else entry + sl_pts
        tp = entry + sl_pts * rr if side == "bull" else entry - sl_pts * rr
        tr = simulate(m5, i + 1, side, sl, tp, MAX_BARS)
        if tr:
            trades.append(tr)
            busy = tr["exit_idx"]
    return trades


# ------------------------------------------------------------------ statistics
def stats(tr):
    n = len(tr)
    if n == 0:
        return {"n": 0, "win": 0.0, "exp": 0.0, "pf": 0.0, "total": 0.0, "dd": 0.0, "t": 0.0, "avgR": 0.0}
    pts = [x["pts"] for x in tr]
    rs = [x["R"] for x in tr]
    wins = [p for p in pts if p > 0]
    loss = [-p for p in pts if p <= 0]
    eq = peak = dd = 0.0
    for p in pts:
        eq += p
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    sd = statistics.pstdev(rs) if n > 1 else 0.0
    t = (statistics.mean(rs) / (sd / math.sqrt(n))) if sd > 0 else 0.0
    return {"n": n, "win": 100.0 * len(wins) / n, "exp": sum(pts) / n,
            "pf": (sum(wins) / sum(loss)) if loss and sum(loss) > 0 else float("inf"),
            "total": sum(pts), "dd": dd, "t": t, "avgR": statistics.mean(rs)}


def verdict(s_all, s_is, s_oos):
    if s_all["n"] < 30:
        return "kam trades, natija bharosemand nahi"
    if s_oos["n"] < 15:
        return "out-of-sample me trades kam, pakka nahi"
    if s_is["exp"] > 0 and s_oos["exp"] > 0 and s_oos["t"] > 0.5:
        return "POSSIBLE EDGE (abhi bhi demo par aur test karo)"
    return "koi edge nahi"


def fmt(name, tr, cutoff):
    a = stats(tr)
    i = stats([x for x in tr if x["t"] < cutoff])
    o = stats([x for x in tr if x["t"] >= cutoff])
    pf = "inf" if a["pf"] == float("inf") else f"{a['pf']:.2f}"
    line = (f"{name}\n  trades {a['n']} | jeet {a['win']:.0f}% | avg R {a['avgR']:+.2f} | "
            f"net {a['exp']:+.2f} pts/trade | PF {pf}\n"
            f"  total {a['total']:+.0f} pts | max drawdown {a['dd']:.0f} pts\n"
            f"  pehla 2/3: {i['exp']:+.2f} (n={i['n']}) | baaki 1/3 (naya data): {o['exp']:+.2f} (n={o['n']})\n"
            f"  => {verdict(a, i, o)}")
    return line


def save_trades(all_trades):
    with open("trades.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["strategy", "time_utc", "side", "entry", "sl", "tp", "pts_net", "R"])
        for name, tr in all_trades.items():
            for x in tr:
                w.writerow([name, x["t"].isoformat(), x["side"], f"{x['entry']:.2f}",
                            f"{x['sl']:.2f}", f"{x['tp']:.2f}", f"{x['pts']:.2f}", f"{x['R']:.2f}"])


# ------------------------------------------------------------------ main
def main():
    selftest = "--selftest" in sys.argv
    now = datetime.now(UTC)
    if selftest:
        m5 = synthetic_m5()
    else:
        key = os.environ["TD_API_KEY"]
        m5 = fetch_history(CFG["symbol"], key, DAYS, now)
    if len(m5) < 3000:
        msg = f"Research ruka: sirf {len(m5)} M5 candles mile (kam az kam ~3000 chahiye). Data source ya plan ki limit check karo."
        print(msg)
        if not selftest:
            try:
                bot.telegram(msg)
            except Exception:
                pass
        sys.exit(1)

    m15, h4 = resample(m5, 15), resample(m5, 240)
    t_start, t_end = m5[0]["t"], m5[-1]["t"]
    cutoff = t_start + (t_end - t_start) * 2 / 3
    print(f"data: {t_start} -> {t_end}, M5={len(m5)}, M15={len(m15)}, H4={len(h4)}")

    variants = {
        "SMC_full": {},
        "SMC_bina_premium_discount": {"buy_max_pos": 1.0, "sell_min_pos": 0.0},
        "SMC_har_ghante": {"hours_utc": [0, 24]},
        "SMC_RR_1.5": {"min_rr": 1.5},
    }
    all_trades = {}
    for name, over in variants.items():
        cfg = dict(CFG)
        cfg.update(over)
        t0 = time.time()
        all_trades[name] = run_smc(m5, m15, h4, cfg)
        print(f"{name}: {len(all_trades[name])} trades ({time.time() - t0:.0f}s)")
    all_trades["ORB_London_07:00"] = run_orb(m5, 7, 0, 30, 12, 2.0, False, CFG)
    all_trades["ORB_London_chhoti_range"] = run_orb(m5, 7, 0, 30, 12, 2.0, True, CFG)
    all_trades["ORB_NewYork_13:30"] = run_orb(m5, 13, 30, 30, 18, 2.0, False, CFG)
    all_trades["RANDOM_control"] = run_random(m5, CFG)

    head = (f"GOLD RESEARCH\nData: {t_start:%Y-%m-%d} se {t_end:%Y-%m-%d} ({len(m5)} M5 candles)\n"
            f"Kharcha: {COST} pts/trade (spread+slippage). Entry agli candle ke open par.\n"
            f"Naya data = {cutoff:%Y-%m-%d} ke baad ka hissa.\n")
    body = "\n\n".join(fmt(n, t, cutoff) for n, t in all_trades.items())
    foot = ("\n\nDhyan rakho:\n"
            "- RANDOM_control andhadhund entry hai. Jo idea isse behtar nahi, uska koi matlab nahi.\n"
            "- 8 ideas test hue hain, to 1-2 ka achha dikhna ittefaq bhi ho sakta hai. "
            "Sirf wo idea maano jo naye data par bhi positive ho, aur phir demo par dekho.\n"
            "- Ye guarantee nahi hai.")
    report = head + "\n" + body + foot
    print(report)
    with open("research_results.txt", "w", encoding="utf-8") as f:
        f.write(report)
    save_trades(all_trades)
    if not selftest:
        try:
            bot.telegram(report[:4000])
        except Exception as e:
            print("telegram failed:", e)


if __name__ == "__main__":
    main()
