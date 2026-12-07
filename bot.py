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

# מצב בדיקה: שולח רק את 5 הרמות לטלגרם כדי להשוות מול הגרף לפני הפעלת התראות
INSPECT_ONLY_MODE = os.getenv("INSPECT_ONLY_MODE", "true").strip().lower() in ("1", "true", "yes", "on")
INSPECT_TFS = [
    tf.strip()
    for tf in os.getenv("INSPECT_TFS", "8H,4H,1H").split(",")
    if tf.strip()
]

ON_POINT_PCT = float(os.getenv("ON_POINT_PCT", "0.01"))
RESET_PCT = float(os.getenv("RESET_PCT", "0.35"))
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL_SECONDS", "120"))

CHART_CONFIG = {
    "1M": {"interval": "1mo", "range": "10y"},
    "1W": {"interval": "1wk", "range": "5y"},
    "1D": {"interval": "1d", "range": "2y"},
    "12H": {"interval": "1h", "range": "60d", "resample": "12h"},
    "8H": {"interval": "1h", "range": "60d", "resample": "8h"},
    "6H": {"interval": "1h", "range": "60d", "resample": "6h"},
    "4H": {"interval": "1h", "range": "60d", "resample": "4h"},
    "2H": {"interval": "1h", "range": "60d", "resample": "2h"},
    "1H": {"interval": "1h", "range": "60d"},
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}

triggered_state = {}
prev_spot_price = None
last_snapshot_sig = None


def log(msg: str):
    print(msg, flush=True)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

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
        (
            "https://data-asg.goldprice.org/dbXRates/USD",
            lambda d: float(d["items"][0]["xauPrice"])
            if d.get("items") and "xauPrice" in d["items"][0]
            else None,
        ),
    ]
    for url, parser in endpoints:
        try:
            r = requests.get(url, headers=HEADERS, timeout=12)
            r.raise_for_status()
            val = parser(r.json())
            if val and val > 0:
                return val
        except Exception as e:
            log(f"Spot error ({url}): {e}")
    return None


def fetch_closed_series(tf: str):
    cfg = CHART_CONFIG.get(tf)
    if not cfg:
        return None

    try:
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/GC%3DF"
            f"?interval={cfg['interval']}&range={cfg['range']}"
        )
        r = requests.get(url, headers=HEADERS, timeout=12)
        r.raise_for_status()
        payload = r.json()
        result_list = payload.get("chart", {}).get("result") or []
        if not result_list:
            return None

        res = result_list[0]
        timestamps = res.get("timestamp") or []
        quotes = (res.get("indicators", {}).get("quote") or [{}])[0]
        raw_closes = quotes.get("close") or []

        if not timestamps or not raw_closes:
            return None

        df = pd.DataFrame(
            {
                "dt": pd.to_datetime(timestamps, unit="s", utc=True),
                "Close": raw_closes,
            }
        ).dropna(subset=["Close"])

        df["Close"] = df["Close"].astype(float)
        df = df[df["Close"] > 0]
        if df.empty:
            return None

        df = df.set_index("dt")
        if "resample" in cfg:
            series = df["Close"].resample(cfg["resample"], origin="epoch").last().dropna()
        else:
            series = df["Close"]

        closed_series = series.iloc[:-1].astype(float)
        if len(closed_series) >= MBB_LENGTH:
            return closed_series
    except Exception as e:
        log(f"Chart error ({tf}): {e}")

    return None


def build_five_mbb_levels(closed_closes: pd.Series):
    last_34 = closed_closes.iloc[-MBB_LENGTH:]
    mid = float(last_34.mean())
    sd = float(last_34.std(ddof=1))
    if np.isnan(mid) or np.isnan(sd) or mid <= 0:
        return None
    lower = mid - (MBB_MULT * sd)
    upper = mid + (MBB_MULT * sd)
    step = (upper - lower) / 4.0
    levels = [
        ("קו 1 (תחתון)", lower),
        ("קו 2", lower + step),
        ("קו 3 (אמצע)", mid),
        ("קו 4", mid + step),
        ("קו 5 (עליון)", upper),
    ]
    return sorted(levels, key=lambda x: x[1])


def send_levels_for_inspection(spot_price: float, tf_levels_map: dict):
    global last_snapshot_sig
    target_tfs = [tf for tf in INSPECT_TFS if tf in tf_levels_map]
    if not target_tfs:
        return

    sig = tuple(
        (tf, tuple(round(val, 3) for _, val in tf_levels_map[tf]))
        for tf in target_tfs
    )
    if sig == last_snapshot_sig:
        return
    last_snapshot_sig = sig

    lines = [
        "📐 <b>בדיקת 5 מיקומי MBB (34, 2) לפני התראות</b>",
        f"• מחיר נוכחי: <code>{spot_price:.3f}</code> (חישוב על 34 נרות סגורים)",
        "",
    ]
    for tf in target_tfs:
        lines.append(f"<b>נר {tf}</b>")
        for idx, (label, val) in enumerate(tf_levels_map[tf], start=1):
            lines.append(f"  קו {idx} — {label}: <code>{val:.3f}</code>")
        lines.append("")

    send("\n".join(lines).strip())


def crossed_level(prev_price: float | None, curr_price: float, level_val: float) -> bool:
    if prev_price is None or prev_price <= 0:
        return False
    return (prev_price - level_val) * (curr_price - level_val) <= 0.0


def check_all_timeframes(spot_price: float | None):
    global prev_spot_price
    if not spot_price or spot_price <= 0:
        log("No spot price in cycle")
        return

    hits = []
    checked_tfs = []
    tf_levels_map = {}

    for tf in TIMEFRAMES:
        closed_closes = fetch_closed_series(tf)
        if closed_closes is None or closed_closes.empty:
            continue
        levels = build_five_mbb_levels(closed_closes)
        if not levels:
            continue

        tf_levels_map[tf] = levels
        checked_tfs.append(tf)

        if tf in INSPECT_TFS:
            summary = " | ".join(f"L{i}={v:.3f}" for i, (_, v) in enumerate(levels, start=1))
            log(f"[Inspect {tf}] {summary}")

        if INSPECT_ONLY_MODE:
            continue

        for label, level_val in levels:
            if level_val is None or level_val <= 0:
                continue
            dist_pct = abs(spot_price - level_val) / level_val * 100.0
            is_on_point = dist_pct <= ON_POINT_PCT or crossed_level(prev_spot_price, spot_price, level_val)

            key = f"XAUUSD:{tf}:{label}"
            currently_triggered = bool(triggered_state.get(key, False))

            if is_on_point and not currently_triggered:
                triggered_state[key] = True
                hits.append((tf, label, level_val, dist_pct))
            elif dist_pct > RESET_PCT and currently_triggered:
                triggered_state[key] = False

    log(f"Spot={spot_price:.3f} | Checked TFs={','.join(checked_tfs)} | Mode={'INSPECT' if INSPECT_ONLY_MODE else 'ALERTS'} | Hits={len(hits)}")
    prev_spot_price = spot_price

    if INSPECT_ONLY_MODE:
        send_levels_for_inspection(spot_price, tf_levels_map)
        return

    if not hits:
        return

    distinct_tfs = sorted(
        {h[0] for h in hits},
        key=lambda x: TIMEFRAMES.index(x) if x in TIMEFRAMES else 99,
    )
    is_confluence = len(distinct_tfs) >= 2
    header = (
        "🔥 <b>קונפלואנס בנקודת MBB (34, 2)</b>"
        if is_confluence
        else "🎯 <b>פגיעה / חצייה בנקודת MBB (34, 2)</b>"
    )
    lines = [
        header,
        f"• נכס: <b>XAUUSD</b> | מחיר נוכחי: <code>{spot_price:.3f}</code>",
        f"• סף נקודה: <b>{ON_POINT_PCT:.2f}%</b> או חציית רמה | איפוס: <b>{RESET_PCT:.2f}%</b>",
    ]
    if is_confluence:
        lines.append(f"• טיימפריימים במקביל: <b>{', '.join(distinct_tfs)}</b>")
    lines.append("")
    for tf, label, level_val, dist_pct in hits:
        lines.append(
            f"▸ <b>{tf}</b> — {label}: <code>{level_val:.3f}</code> (סטייה <b>{dist_pct:.3f}%</b>)"
        )
    send("\n".join(lines))


def main():
    threading.Thread(target=start_web, daemon=True).start()
    log("Starting XAUUSD MBB bot...")
    send(
        "🟢 <b>XAUUSD MBB Bot Started</b>\n"
        f"מצב: {'בדיקת 5 רמות בלבד (ללא התראות)' if INSPECT_ONLY_MODE else 'התראות פעילות'}\n"
        f"נרות לבדיקה: {', '.join(INSPECT_TFS)} | MBB: {MBB_LENGTH}, {MBB_MULT}"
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
