import os
import time
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import requests
import pandas as pd
import numpy as np

TOKEN = os.getenv("BOT_TOKEN", "9165708008:AAEUbHBa3DD5MGg9HwYCOdcHT_tFZa-fT2c")
CHAT_ID = os.getenv("CHAT_ID", "8795009653")

TIMEFRAMES = ["1M", "1W", "1D", "12H", "8H", "6H", "4H", "2H", "1H"]
YF_CHART_CFG = {
    "1M": {"interval": "1mo", "range": "10y", "resample": None},
    "1W": {"interval": "1wk", "range": "5y", "resample": None},
    "1D": {"interval": "1d", "range": "2y", "resample": None},
    "12H": {"interval": "60m", "range": "60d", "resample": "12h"},
    "8H": {"interval": "60m", "range": "60d", "resample": "8h"},
    "6H": {"interval": "60m", "range": "60d", "resample": "6h"},
    "4H": {"interval": "60m", "range": "60d", "resample": "4h"},
    "2H": {"interval": "60m", "range": "60d", "resample": "2h"},
    "1H": {"interval": "60m", "range": "60d", "resample": None},
}

MBB_LENGTH = 34
MBB_MULT = 2.0
BUFFER_PCT = 0.05
RESET_PCT = 0.50
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL_SECONDS", "120"))

triggered_state = {}


def log(msg: str):
    print(msg, flush=True)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, *args):
        pass


def start_web():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    log(f"HTTP health server listening on port {port}")
    server.serve_forever()


def send(msg: str):
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": msg, "parse_mode": "HTML"},
            timeout=15,
        )
        log(f"TG status: {r.status_code}")
    except Exception as e:
        log(f"TG error: {e}")


def fetch_spot_price():
    endpoints = [
        ("https://api.gold-api.com/price/XAU", lambda d: float(d["price"]) if "price" in d else None),
        ("https://data-asg.goldprice.org/dbXRates/USD", lambda d: float(d["items"][0]["xauPrice"]) if d.get("items") and "xauPrice" in d["items"][0] else None),
    ]
    for url, parser in endpoints:
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            r.raise_for_status()
            val = parser(r.json())
            if val and val > 0:
                return val
        except Exception as e:
            log(f"Spot error ({url}): {e}")
    return None


def fetch_closes_yahoo_api(tf: str):
    cfg = YF_CHART_CFG.get(tf)
    if not cfg:
        return None
    for symbol in ["GC=F", "XAUUSD=X"]:
        try:
            r = requests.get(
                f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
                params={"interval": cfg["interval"], "range": cfg["range"]},
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=15,
            )
            r.raise_for_status()
            data = r.json()
            result = ((data.get("chart") or {}).get("result") or [None])[0]
            if not result:
                continue
            ts = result.get("timestamp") or []
            closes_raw = (((result.get("indicators") or {}).get("quote") or [{}])[0]).get("close") or []
            if not ts or not closes_raw:
                continue
            df = pd.DataFrame({
                "dt": pd.to_datetime(ts, unit="s", utc=True),
                "close": closes_raw,
            }).dropna(subset=["close"])
            df = df.set_index("dt").sort_index()
            if cfg["resample"]:
                s = df["close"].resample(cfg["resample"]).last().dropna().astype(float)
            else:
                s = df["close"].astype(float)
            if len(s) >= MBB_LENGTH:
                return s
        except Exception as e:
            log(f"Chart error ({tf} / {symbol}): {e}")
    return None


def build_five_mbb_levels(closes: pd.Series):
    mbb_series = closes.rolling(window=MBB_LENGTH, min_periods=MBB_LENGTH).mean()
    std_series = closes.rolling(window=MBB_LENGTH, min_periods=MBB_LENGTH).std()
    mid = float(mbb_series.iloc[-1])
    sd = float(std_series.iloc[-1])
    if np.isnan(mid) or np.isnan(sd) or mid <= 0:
        return None
    lower = mid - (MBB_MULT * sd)
    upper = mid + (MBB_MULT * sd)
    step = (upper - lower) / 4.0
    return [
        ("קו 1 (תחתון)", lower),
        ("קו 2", lower + step),
        ("קו 3 (אמצע)", mid),
        ("קו 4", mid + step),
        ("קו 5 (עליון)", upper),
    ]


def check_all_timeframes(spot_price: float | None):
    if not spot_price or spot_price <= 0:
        log("No spot price in cycle")
        return

    hits = []
    checked_tfs = []

    for tf in TIMEFRAMES:
        closes = fetch_closes_yahoo_api(tf)
        if closes is None or closes.empty:
            continue
        levels = build_five_mbb_levels(closes)
        if not levels:
            continue

        checked_tfs.append(tf)
        for label, level_val in levels:
            if level_val is None or level_val <= 0:
                continue
            dist_pct = abs(spot_price - level_val) / level_val * 100.0
            key = f"XAUUSD:{tf}:{label}"
            if dist_pct <= BUFFER_PCT and not triggered_state.get(key, False):
                triggered_state[key] = True
                hits.append((tf, label, level_val, dist_pct))
            elif dist_pct > RESET_PCT:
                triggered_state[key] = False

    log(f"Spot={spot_price:.3f} | Checked TFs={','.join(checked_tfs)} | Hits={len(hits)}")

    if not hits:
        return

    distinct_tfs = sorted({h[0] for h in hits}, key=lambda x: TIMEFRAMES.index(x) if x in TIMEFRAMES else 99)
    is_confluence = len(distinct_tfs) >= 2
    header = (
        "🔥 <b>קונפלואנס רב-טיימפריים (MBB 34, 2)</b>"
        if is_confluence
        else "🚨 <b>התראת קרבה לנקודת MBB (34, 2)</b>"
    )
    lines = [
        header,
        f"• נכס: <b>XAUUSD</b> | מחיר נוכחי: <code>{spot_price:.3f}</code>",
        f"• סף התראה: <b>{BUFFER_PCT:.2f}%</b> | איפוס: <b>{RESET_PCT:.2f}%</b>",
    ]
    if is_confluence:
        lines.append(f"• טיימפריימים במקביל: <b>{', '.join(distinct_tfs)}</b>")
    lines.append("")
    for tf, label, level_val, dist_pct in hits:
        lines.append(
            f"▸ <b>{tf}</b> — {label}: <code>{level_val:.3f}</code> (מרחק <b>{dist_pct:.3f}%</b>)"
        )
    send("\n".join(lines))


def main():
    threading.Thread(target=start_web, daemon=True).start()
    log("Starting full XAUUSD MBB bot across all timeframes...")
    send(
        "🟢 <b>XAUUSD MBB Bot Started</b>\n"
        f"טיימפריימים: {', '.join(TIMEFRAMES)}\n"
        f"הגדרות MBB: Length={MBB_LENGTH}, Mult={MBB_MULT} | סף={BUFFER_PCT:.2f}% | איפוס={RESET_PCT:.2f}%"
    )
    while True:
        try:
            spot = fetch_spot_price()
            check_all_timeframes(spot)
        except Exception as e:
            log(f"Loop error: {e}")
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
