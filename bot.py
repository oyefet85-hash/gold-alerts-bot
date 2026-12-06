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

MBB_LENGTH = 34
MBB_MULT = 2.0
BUFFER_PCT = 0.15
RESET_PCT = 0.50
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL_SECONDS", "120"))

# אופציונלי: רמות ידניות מ-TradingView לפי טיימפריים, לדוגמה:
# MANUAL_LEVELS = {"1D": [3491.144, 3685.564, 3879.984, 4074.403, 4268.823]}
MANUAL_LEVELS = {}

triggered_state = {}


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, *args):
        pass


def start_web():
    port = int(os.environ.get("PORT", 10000))
    HTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()


def send(msg: str):
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": msg, "parse_mode": "HTML"},
            timeout=15,
        )
        print("TG status:", r.status_code)
    except Exception as e:
        print("TG error:", e)


def fetch_spot_price():
    endpoints = [
        ("https://api.gold-api.com/price/XAU", lambda d: float(d["price"]) if "price" in d else None),
        ("https://data-asg.goldprice.org/dbXRates/USD", lambda d: float(d["items"][0]["xauPrice"]) if d.get("items") and "xauPrice" in d["items"][0] else None),
    ]
    for url, parser in endpoints:
        try:
            r = requests.get(url, timeout=15)
            r.raise_for_status()
            val = parser(r.json())
            if val and val > 0:
                return val
        except Exception as e:
            print("Spot error:", url, e)
    return None


def fetch_candles_for_tf(timeframe: str):
    """
    מושך נרות היסטוריים לטיימפריים המבוקש (כשהמקור הציבורי תומך בטווח).
    מחזיר pandas Series של מחירי סגירה או None אם אין מספיק נרות.
    """
    binance_intervals = {
        "1M": ("1M", 120),
        "1W": ("1w", 120),
        "1D": ("1d", 120),
        "12H": ("12h", 120),
        "8H": ("8h", 120),
        "6H": ("6h", 120),
        "4H": ("4h", 120),
        "2H": ("2h", 120),
        "1H": ("1h", 120),
    }
    interval_info = binance_intervals.get(timeframe)
    if not interval_info:
        return None

    interval_str, limit = interval_info
    try:
        url = f"https://api.binance.com/api/v3/klines?symbol=PAXGUSDT&interval={interval_str}&limit={limit}"
        r = requests.get(url, timeout=15)
        r.raise_for_status()
        rows = r.json()
        if isinstance(rows, list) and len(rows) >= MBB_LENGTH:
            closes = [float(row[4]) for row in rows if len(row) > 4]
            if len(closes) >= MBB_LENGTH:
                return pd.Series(closes, dtype=float)
    except Exception as e:
        print("Candle fetch skip:", timeframe, e)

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


def get_levels_for_timeframe(timeframe: str):
    if timeframe in MANUAL_LEVELS and len(MANUAL_LEVELS[timeframe]) == 5:
        vals = MANUAL_LEVELS[timeframe]
        labels = ["קו 1 (תחתון)", "קו 2", "קו 3 (אמצע)", "קו 4", "קו 5 (עליון)"]
        return list(zip(labels, [float(v) for v in vals]))

    closes = fetch_candles_for_tf(timeframe)
    if closes is None or closes.empty:
        return None
    return build_five_mbb_levels(closes)


def check_all_timeframes(spot_price: float | None):
    if not spot_price or spot_price <= 0:
        return

    hits = []

    for tf in TIMEFRAMES:
        levels = get_levels_for_timeframe(tf)
        if not levels:
            continue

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
    send(
        "🟢 <b>XAUUSD MBB Bot Started</b>\n"
        f"טיימפריימים: {', '.join(TIMEFRAMES)}\n"
        f"הגדרות MBB: Length={MBB_LENGTH}, Mult={MBB_MULT} | סף={BUFFER_PCT:.2f}% | איפוס={RESET_PCT:.2f}%"
    )

    while True:
        spot = fetch_spot_price()
        check_all_timeframes(spot)
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
