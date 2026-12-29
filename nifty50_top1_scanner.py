import os, time
import pandas as pd
import requests
import yfinance as yf

LEDGER_FILE = "nifty50_paper_ledger.csv"
MAX_LOWER_WICK_PCT = 0.0005
MIN_BODY_RATIO = 0.65
FLAT_MAX = 0.0020
MILD_GAP_UP_MAX = 0.0075
RR_RATIO = 1.5

NIFTY50 = [
    "ADANIENT.NS", "ADANIPORTS.NS", "APOLLOHOSP.NS", "ASIANPAINT.NS", "AXISBANK.NS",
    "BAJAJ-AUTO.NS", "BAJFINANCE.NS", "BAJAJFINSV.NS", "BEL.NS", "BHARTIARTL.NS",
    "CIPLA.NS", "COALINDIA.NS", "DRREDDY.NS", "EICHERMOT.NS", "ETERNAL.NS",
    "GRASIM.NS", "HCLTECH.NS", "HDFCBANK.NS", "HDFCLIFE.NS", "HINDALCO.NS",
    "HINDUNILVR.NS", "ICICIBANK.NS", "INDUSINDBK.NS", "INFY.NS", "ITC.NS",
    "JIOFIN.NS", "JSWSTEEL.NS", "KOTAKBANK.NS", "LT.NS", "M&M.NS",
    "MARUTI.NS", "NESTLEIND.NS", "NTPC.NS", "ONGC.NS", "POWERGRID.NS",
    "RELIANCE.NS", "SBILIFE.NS", "SBIN.NS", "SHRIRAMFIN.NS", "SUNPHARMA.NS",
    "TATACONSUM.NS", "TMPV.NS", "TCS.NS", "TECHM.NS", "TITAN.NS",
    "TRENT.NS", "ULTRACEMCO.NS", "WIPRO.NS",
]

def send_tg(text):
    token = os.environ["TG_BOT_TOKEN"]
    chat_id = os.environ["TG_CHAT_ID"]
    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": text},
        timeout=15,
    )
    print("TG:", r.status_code, r.text)

def score_symbol(sym):
    df = yf.download(sym, period="5d", interval="5m", progress=False, auto_adjust=False)
    if df is None or df.empty:
        return None
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df.reset_index()
    dt_col = "Datetime" if "Datetime" in df.columns else df.columns[0]
    ist = pd.to_datetime(df[dt_col])
    ist = ist.dt.tz_localize("UTC").dt.tz_convert("Asia/Kolkata") if ist.dt.tz is None else ist.dt.tz_convert("Asia/Kolkata")
    df["ist"] = ist
    df["date"] = df["ist"].dt.date

    days = sorted(df["date"].unique())
    if len(days) < 2:
        return None
    prev_df = df[df["date"] == days[-2]]
    day_df = df[df["date"] == days[-1]]
    first = day_df[day_df["ist"].dt.strftime("%H:%M") == "09:15"]
    if prev_df.empty or first.empty:
        return None

    prev_close = float(prev_df["Close"].iloc[-1])
    op, hi, lo, cl = map(float, [first["Open"].iloc[0], first["High"].iloc[0], first["Low"].iloc[0], first["Close"].iloc[0]])
    rng, body, lower_wick = hi - lo, cl - op, op - lo
    if rng <= 0 or cl <= op or prev_close <= 0:
        return None

    gap = (op - prev_close) / prev_close
    if not ((abs(gap) <= FLAT_MAX) or (FLAT_MAX < gap <= MILD_GAP_UP_MAX)):
        return None
    if lower_wick > op * MAX_LOWER_WICK_PCT:
        return None

    body_ratio = body / rng
    if body_ratio < MIN_BODY_RATIO:
        return None

    risk = hi - lo
    if risk <= 0:
        return None

    return {
        "date": str(days[-1]),
        "symbol": sym,
        "gap_pct": round(gap * 100.0, 2),
        "body_ratio": round(body_ratio, 2),
        "entry": round(hi, 2),
        "sl": round(lo, 2),
        "tp": round(hi + risk * RR_RATIO, 2),
        "score": body_ratio - (lower_wick / max(op, 1e-9)) * 100.0,
    }

def run_once(log_to_ledger=True):
    picks = [row for sym in NIFTY50 if (row := score_symbol(sym)) is not None and not time.sleep(0.15)]
    if not picks:
        msg = "[NIFTY50-OPENLOW] Aaj koi flat/mild gap-up Open=Low stock nahi mila (NO TRADE)."
        print(msg)
        send_tg(msg)
        return
    best = sorted(picks, key=lambda x: x["score"], reverse=True)[0]
    if log_to_ledger:
        pd.DataFrame([best]).to_csv(LEDGER_FILE, mode="a", header=not os.path.exists(LEDGER_FILE), index=False)
    msg = (
        f"[NIFTY50-OPENLOW | TOP-1]\n"
        f"{best['symbol']} ({best['date']}) | Gap: {best['gap_pct']}%\n"
        f"Entry: {best['entry']} | SL: {best['sl']} | 1.5R TP: {best['tp']}"
    )
    print(msg)
    send_tg(msg)

if __name__ == "__main__":
    run_once(log_to_ledger=True)
    
