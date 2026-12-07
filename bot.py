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
MBB_LENGTH = 34
MBB_MULT = 2.0

# התאמת רמות לקו 3 שבגרף (למשל -0.63 או -23.5)
LEVEL_OFFSET_PCT = float(os.getenv("LEVEL_OFFSET_PCT", "0.0"))
LEVEL_OFFSET_ABS = float(os.getenv("LEVEL_OFFSET_ABS", "0.0"))

# נקודת מפתח: 0.01% מהרמה או חציית הרמה עצמה
ON_POINT_PCT = float(os.getenv("ON_POINT_PCT", "0.01"))
RESET_PCT = float(os.getenv("RESET_PCT", "0.35"))
CHECK_INTERVAL = max(15, int(os.getenv("CHECK_INTERVAL_SECONDS", "120")))

# מצב בדיקה ויישור רמות לטלגרם
INSPECT_ONLY_MODE = os.getenv("INSPECT_ONLY_MODE", "false").strip().lower() in ("1", "true", "yes", "on")
SEND_LEVELS_SNAPSHOT = os.getenv("SEND_LEVELS_SNAPSHOT", "true").strip().lower() in ("1", "true", "yes", "on")
L3_ONLY_SNAPSHOT = os.getenv("L3_ONLY_SNAPSHOT", "false").strip().lower() in ("1", "true", "yes", "on")
INSPECT_TFS = [
    tf.strip()
    for tf in os.getenv("INSPECT_TFS", "8H,4H,1H,30m,15m").split(",")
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

triggered_state = {}
prev_spot_price = None
last_snapshot_sig = None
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


def fetch_closed_series(tf: str):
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

        if len(series) <= MBB_LENGTH:
            return None, None

        closed_series = series.iloc[:-1].astype(float)
        if len(closed_series) >= MBB_LENGTH:
            last_closed_ts = closed_series.index[-1].strftime("%Y-%m-%d %H:%M UTC")
            return closed_series, last_closed_ts
    except Exception as e:
        log(f"Chart error ({tf}): {e}")
    return None, None


def apply_alignment(val: float) -> float:
    adjusted = val * (1.0 + LEVEL_OFFSET_PCT / 100.0) + LEVEL_OFFSET_ABS
    return float(adjusted)


def build_five_mbb_levels(closed_closes: pd.Series):
    last_34 = closed_closes.iloc[-MBB_LENGTH:]
    mid = float(last_34.mean())
    sd = float(last_34.std(ddof=1))
    if not np.isfinite(mid) or not np.isfinite(sd) or mid <= 0:
        return None
    lower = mid - (MBB_MULT * sd)
    upper = mid + (MBB_MULT * sd)
    step = (upper - lower) / 4.0
    raw_levels = [
        ("תחתון", lower),
        ("רמה 2", lower + step),
        ("אמצע (SMA 34)", mid),
        ("רמה 4", mid + step),
        ("עליון", upper),
    ]
    adjusted_levels = [(label, apply_alignment(val)) for label, val in raw_levels]
    return sorted(adjusted_levels, key=lambda x: x[1])


def send_levels_snapshot(spot_price: float, tf_data_map: dict):
    global last_snapshot_sig
    target_tfs = [tf for tf in INSPECT_TFS if tf in tf_data_map]
    if not target_tfs:
        return

    sig = tuple(
        (tf, tuple(round(val, 3) for _, val in tf_data_map[tf]["levels"]))
        for tf in target_tfs
    )
    if sig == last_snapshot_sig:
        return
    last_snapshot_sig = sig

    lines = [
        "📐 <b>בדיקת קו 3 (אמצע) ורמות MBB (34, 2)</b>",
        f"• נכס: <b>XAUUSD</b> | מחיר חי: <code>{spot_price:.3f}</code>",
        f"• התאמה: <code>{LEVEL_OFFSET_PCT:+.3f}%</code> | <code>{LEVEL_OFFSET_ABS:+.3f}</code>",
        "",
    ]
    for tf in target_tfs:
        levels = tf_data_map[tf]["levels"]
        last_ts = tf_data_map[tf]["last_ts"]
        mid_val = levels[2][1]
        mid_dist = abs(spot_price - mid_val) / mid_val * 100.0
        lines.append(f"<b>נר {tf}</b> (נר סגור אחרון: <code>{last_ts}</code>)")
        lines.append(f"  ★ <b>קו 3 (אמצע):</b> <code>{mid_val:.3f}</code> (מרחק <code>{mid_dist:.3f}%</code>)")
        if not L3_ONLY_SNAPSHOT:
            for idx, (label, val) in enumerate(levels, start=1):
                if idx == 3:
                    continue
                dist_pct = abs(spot_price - val) / val * 100.0
                lines.append(f"  קו {idx} ({label}): <code>{val:.3f}</code> ({dist_pct:.3f}%)")
        lines.append("")

    send("\n".join(lines).strip())


def crossed_level(prev_price: float | None, curr_price: float, level_val: float) -> bool:
    if prev_price is None or prev_price <= 0:
        return False
    return (prev_price - level_val) * (curr_price - level_val) <= 0.0


def check_all_timeframes(spot_price: float | None):
    global prev_spot_price, cycle_num
    cycle_num += 1

    if spot_price is None or not np.isfinite(spot_price) or spot_price <= 0:
        log(f"[Cycle {cycle_num}] No valid spot price")
        return

    hits = []
    checked_tfs = []
    tf_data_map = {}

    for tf in TIMEFRAMES:
        closed_closes, last_ts = fetch_closed_series(tf)
        if closed_closes is None or closed_closes.empty:
            continue
        levels = build_five_mbb_levels(closed_closes)
        if not levels:
            continue

        tf_data_map[tf] = {"levels": levels, "last_ts": last_ts}
        checked_tfs.append(tf)

        if tf in INSPECT_TFS:
            mid_val = levels[2][1]
            summary = " | ".join(f"L{i}={v:.3f}" for i, (_, v) in enumerate(levels, start=1))
            log(f"[Cycle {cycle_num}][{tf}][last={last_ts}] L3={mid_val:.3f} || {summary}")

        if INSPECT_ONLY_MODE:
            continue

        for idx, (label, level_val) in enumerate(levels, start=1):
            if level_val is None or not np.isfinite(level_val) or level_val <= 0:
                continue
            dist_pct = abs(spot_price - level_val) / level_val * 100.0
            is_key_hit = dist_pct <= ON_POINT_PCT or crossed_level(
                prev_spot_price, spot_price, level_val
            )

            key = f"XAUUSD:{tf}:L{idx}"
            currently_triggered = bool(triggered_state.get(key, False))

            if is_key_hit and not currently_triggered:
                triggered_state[key] = True
                hits.append((tf, f"קו {idx} ({label})", level_val, dist_pct))
            elif dist_pct > RESET_PCT and currently_triggered:
                triggered_state[key] = False

    log(
        f"[Cycle {cycle_num}] Spot={spot_price:.3f} | TFs={len(checked_tfs)}/{len(TIMEFRAMES)} | "
        f"Mode={'INSPECT' if INSPECT_ONLY_MODE else 'KEY_ALERTS'} | Hits={len(hits)}"
    )
    prev_spot_price = spot_price

    if SEND_LEVELS_SNAPSHOT or INSPECT_ONLY_MODE:
        send_levels_snapshot(spot_price, tf_data_map)

    if INSPECT_ONLY_MODE or not hits:
        return

    distinct_tfs = sorted(
        {h[0] for h in hits},
        key=lambda x: TIMEFRAMES.index(x) if x in TIMEFRAMES else 99,
    )
    is_confluence = len(distinct_tfs) >= 2
    header = (
        "🔥 <b>קונפלואנס בנקודת מפתח MBB (34, 2)</b>"
        if is_confluence
        else "🎯 <b>התראת נקודת מפתח MBB (34, 2)</b>"
    )
    lines = [
        header,
        f"• נכס: <b>XAUUSD</b> | מחיר נוכחי: <code>{spot_price:.3f}</code>",
        f"• סף נקודה: <b>{ON_POINT_PCT:.2f}%</b> או חצייה | איפוס: <b>{RESET_PCT:.2f}%</b>",
    ]
    if is_confluence:
        lines.append(f"• טיימפריימים במקביל: <b>{', '.join(distinct_tfs)}</b>")
    lines.append("")
    for tf, level_name, level_val, dist_pct in hits:
        lines.append(
            f"▸ <b>{tf}</b> — {level_name}: <code>{level_val:.3f}</code> (סטייה <b>{dist_pct:.3f}%</b>)"
        )
    send("\n".join(lines))


def main():
    threading.Thread(target=start_web, daemon=True).start()
    log("Starting XAUUSD MBB key-level bot...")
    send(
        "🟢 <b>XAUUSD MBB Bot Started</b>\n"
        f"טיימפריימים: <b>{', '.join(TIMEFRAMES)}</b>\n"
        f"התאמה: <code>{LEVEL_OFFSET_PCT:+.3f}%</code> | <code>{LEVEL_OFFSET_ABS:+.3f}</code>"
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
