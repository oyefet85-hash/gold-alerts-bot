import os
import time
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import requests
import pandas as pd
import numpy as np

TOKEN = os.getenv("BOT_TOKEN", "9165708008:AAEUbHBa3DD5MGg9HwYCOdcHT_tFZa-fT2c")
CHAT_ID = os.getenv("CHAT_ID", "8795009653")

TIMEFRAMES = ["1M", "1W", "1D", "12H", "8H", "6H", "4H", "2H", "1H", "30m", "15m"]
MAJOR_TFS = {"1M", "1W", "1D"}
MBB_LENGTH = 34
MBB_MULT = 2.0

# התאמה אופציונלית של קו 3 (למשל -0.60 או 0.0)
LEVEL_OFFSET_PCT = float(os.getenv("LEVEL_OFFSET_PCT", "0.0"))
LEVEL_OFFSET_ABS = float(os.getenv("LEVEL_OFFSET_ABS", "0.0"))

# הכללת מחיר חי בנר האחרון (רלוונטי בעיקר לנרות קצרים/שעתיים; 1M/1W משתמשים בסדרה המלאה)
INCLUDE_LIVE_CANDLE = os.getenv("INCLUDE_LIVE_CANDLE", "false").strip().lower() in ("1", "true", "yes", "on")

# התראת נקודת מפתח: בתוך ON_POINT_PCT או חצייה של קו 3
ON_POINT_PCT = float(os.getenv("ON_POINT_PCT", "0.01"))
RESET_PCT = float(os.getenv("RESET_PCT", "0.35"))
CHECK_INTERVAL = max(15, int(os.getenv("CHECK_INTERVAL_SECONDS", "120")))

# ברירת מחדל: התראות בלבד (ללא מפת קו 3 בכל מחזור). אפשר להדליק זמנית לבדיקה עם SEND_L3_SNAPSHOT=true
SEND_L3_SNAPSHOT = os.getenv("SEND_L3_SNAPSHOT", "false").strip().lower() in ("1", "true", "yes", "on")
INSPECT_ONLY_MODE = os.getenv("INSPECT_ONLY_MODE", "false").strip().lower() in ("1", "true", "yes", "on")
INSPECT_TFS = [
    tf.strip()
    for tf in os.getenv("INSPECT_TFS", "1M,1W,1D,12H,8H,4H,2H,1H,30m,15m").split(",")
    if tf.strip()
]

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
    "30m": {"interval": "30m", "range": "30d"},
    "15m": {"interval": "15m", "range": "15d"},
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}

triggered_l3_state = {}
prev_spot_price = None
last_l3_snapshot_sig = None
cycle_num = 0


def log(msg: str):
    print(msg, flush=True)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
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
    log(f"HTTP server listening on port {port}")
    server.serve_forever()


def send_chunk(text: str):
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML"},
            timeout=15,
        )
        log(f"TG status: {r.status_code}")
    except Exception as e:
        log(f"TG error: {e}")


def send(msg: str):
    if not msg:
        return
    if len(msg) <= 3900:
        send_chunk(msg)
        return

    chunk = []
    cur_len = 0
    for line in msg.splitlines():
        if cur_len + len(line) + 1 > 3800 and chunk:
            send_chunk("\n".join(chunk))
            chunk = [line]
            cur_len = len(line)
        else:
            chunk.append(line)
            cur_len += len(line) + 1
    if chunk:
        send_chunk("\n".join(chunk))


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
            if val is not None and np.isfinite(val) and val > 0:
                return float(val)
        except Exception as e:
            log(f"Spot error ({url}): {e}")
    return None


def fetch_series_for_l3(tf: str, spot_price: float | None):
    cfg = CHART_CONFIG.get(tf)
    if not cfg:
        return None, None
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
            return None, None

        res = result_list[0]
        timestamps = res.get("timestamp") or []
        quotes = (res.get("indicators", {}).get("quote") or [{}])[0]
        raw_closes = quotes.get("close") or []
        if not timestamps or not raw_closes:
            return None, None

        df = pd.DataFrame(
            {
                "dt": pd.to_datetime(timestamps, unit="s", utc=True),
                "Close": pd.to_numeric(raw_closes, errors="coerce"),
            }
        ).dropna(subset=["Close"])

        df = df[df["Close"] > 0]
        if df.empty:
            return None, None

        df = df.set_index("dt").sort_index()
        if "resample" in cfg:
            series = df["Close"].resample(cfg["resample"], origin="epoch").last().dropna()
        else:
            series = df["Close"]

        if len(series) < MBB_LENGTH:
            return None, None

        # לנרות גדולים (1M, 1W) שומרים על הסדרה המלאה עד הנר האחרון כדי לא להזיז את חלון 34 הנרות אחורה
        if tf in ("1M", "1W"):
            full_series = series.astype(float)
            last_ts = full_series.index[-1].strftime("%Y-%m-%d")
            return full_series, last_ts

        if len(series) <= MBB_LENGTH:
            return None, None

        closed_series = series.iloc[:-1].astype(float)
        if len(closed_series) < MBB_LENGTH:
            return None, None

        if INCLUDE_LIVE_CANDLE and spot_price is not None and np.isfinite(spot_price) and spot_price > 0:
            live_series = pd.concat(
                [closed_series.iloc[-(MBB_LENGTH - 1):], pd.Series([float(spot_price)])],
                ignore_index=True,
            )
            return live_series, "LIVE+CLOSED"

        last_closed_ts = closed_series.index[-1].strftime("%Y-%m-%d %H:%M UTC")
        return closed_series, last_closed_ts
    except Exception as e:
        log(f"Chart error ({tf}): {e}")
    return None, None


def apply_alignment(val: float) -> float:
    return float(val * (1.0 + LEVEL_OFFSET_PCT / 100.0) + LEVEL_OFFSET_ABS)


def calc_l3_line3(closes: pd.Series):
    last_34 = closes.iloc[-MBB_LENGTH:]
    mid = float(last_34.mean())
    sd = float(last_34.std(ddof=1))
    if not np.isfinite(mid) or not np.isfinite(sd) or mid <= 0:
        return None
    aligned_mid = apply_alignment(mid)
    lower = apply_alignment(mid - (MBB_MULT * sd))
    upper = apply_alignment(mid + (MBB_MULT * sd))
    return {
        "l3": aligned_mid,
        "lower": lower,
        "upper": upper,
    }


def crossed_level(prev_price: float | None, curr_price: float, level_val: float) -> bool:
    if prev_price is None or prev_price <= 0:
        return False
    return (prev_price - level_val) * (curr_price - level_val) <= 0.0


def send_l3_snapshot(spot_price: float, tf_l3_map: dict):
    global last_l3_snapshot_sig
    target_tfs = [tf for tf in INSPECT_TFS if tf in tf_l3_map]
    if not target_tfs:
        return

    sig = tuple((tf, round(tf_l3_map[tf]["l3"], 3)) for tf in target_tfs)
    if sig == last_l3_snapshot_sig:
        return
    last_l3_snapshot_sig = sig

    lines = [
        "🎯 <b>מפת קו 3 (אמצע MBB 34) בכל הנרות</b>",
        f"• נכס: <b>XAUUSD</b> | מחיר חי: <code>{spot_price:.3f}</code>",
        f"• התאמה: <code>{LEVEL_OFFSET_PCT:+.3f}%</code> | <code>{LEVEL_OFFSET_ABS:+.3f}</code> | נר חי: <code>{'ON' if INCLUDE_LIVE_CANDLE else 'OFF'}</code>",
        "",
    ]
    for tf in target_tfs:
        info = tf_l3_map[tf]
        l3_val = info["l3"]
        dist_pct = abs(spot_price - l3_val) / l3_val * 100.0
        tag = " 👑" if tf in MAJOR_TFS else ""
        lines.append(
            f"• <b>{tf}{tag}:</b> קו 3 = <code>{l3_val:.3f}</code> "
            f"(מרחק <code>{dist_pct:.3f}%</code> | <code>{info['ref']}</code>)"
        )

    send("\n".join(lines).strip())


def check_all_timeframes(spot_price: float | None):
    global prev_spot_price, cycle_num
    cycle_num += 1

    if spot_price is None or not np.isfinite(spot_price) or spot_price <= 0:
        log(f"[Cycle {cycle_num}] No valid spot price")
        return

    l3_hits = []
    checked_tfs = []
    tf_l3_map = {}

    for tf in TIMEFRAMES:
        series, ref_label = fetch_series_for_l3(tf, spot_price)
        if series is None or series.empty:
            continue
        l3_info = calc_l3_line3(series)
        if not l3_info:
            continue

        l3_val = l3_info["l3"]
        tf_l3_map[tf] = {
            "l3": l3_val,
            "lower": l3_info["lower"],
            "upper": l3_info["upper"],
            "ref": ref_label,
        }
        checked_tfs.append(tf)

        if tf in INSPECT_TFS:
            dist = abs(spot_price - l3_val) / l3_val * 100.0
            log(f"[Cycle {cycle_num}][{tf}][{ref_label}] L3={l3_val:.3f} (dist={dist:.3f}%)")

        if INSPECT_ONLY_MODE:
            continue

        dist_pct = abs(spot_price - l3_val) / l3_val * 100.0
        is_hit = dist_pct <= ON_POINT_PCT or crossed_level(prev_spot_price, spot_price, l3_val)

        key = f"XAUUSD:{tf}:L3"
        active = bool(triggered_l3_state.get(key, False))

        if is_hit and not active:
            triggered_l3_state[key] = True
            l3_hits.append((tf, l3_val, dist_pct, tf in MAJOR_TFS))
        elif dist_pct > RESET_PCT and active:
            triggered_l3_state[key] = False

    log(
        f"[Cycle {cycle_num}] Spot={spot_price:.3f} | TFs={len(checked_tfs)}/{len(TIMEFRAMES)} | "
        f"Mode={'INSPECT' if INSPECT_ONLY_MODE else 'L3_KEY_ALERTS'} | Hits={len(l3_hits)}"
    )
    prev_spot_price = spot_price

    if SEND_L3_SNAPSHOT or INSPECT_ONLY_MODE:
        send_l3_snapshot(spot_price, tf_l3_map)

    if INSPECT_ONLY_MODE or not l3_hits:
        return

    has_major = any(h[3] for h in l3_hits)
    is_confluence = len(l3_hits) >= 2
    if has_major:
        header = "👑🚨 <b>התראת נקודת מפתח — קו 3 בנר גדול (1M/1W/1D)</b>"
    elif is_confluence:
        header = "🔥 <b>קונפלואנס בקו 3 — כמה טיימפריימים במקביל</b>"
    else:
        header = "🎯 <b>התראת נקודת מפתח — קו 3 (אמצע MBB 34)</b>"

    lines = [
        header,
        f"• נכס: <b>XAUUSD</b> | מחיר חי: <code>{spot_price:.3f}</code>",
        f"• סף נקודה: <b>{ON_POINT_PCT:.2f}%</b> או חצייה | איפוס: <b>{RESET_PCT:.2f}%</b>",
        "",
    ]
    for tf, l3_val, dist_pct, is_major in l3_hits:
        badge = " [נר גדול 👑]" if is_major else ""
        lines.append(
            f"▸ <b>{tf}{badge}</b> — קו 3: <code>{l3_val:.3f}</code> (סטייה <b>{dist_pct:.3f}%</b>)"
        )

    send("\n".join(lines))


def main():
    threading.Thread(target=start_web, daemon=True).start()
    log("Starting XAUUSD L3 Key-Level Bot...")
    send(
        "🟢 <b>XAUUSD L3 Key-Level Bot Started</b>\n"
        f"נרות: <b>{', '.join(TIMEFRAMES)}</b>\n"
        f"סף נקודה: <b>{ON_POINT_PCT:.2f}%</b> או חצייה | איפוס: <b>{RESET_PCT:.2f}%</b>"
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
