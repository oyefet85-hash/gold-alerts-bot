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

# התאמה אופציונלית של קו 3
LEVEL_OFFSET_PCT = float(os.getenv("LEVEL_OFFSET_PCT", "0.0"))
LEVEL_OFFSET_ABS = float(os.getenv("LEVEL_OFFSET_ABS", "0.0"))

# הכללת מחיר חי בנר האחרון (לנרות קצרים/שעתיים; 1M/1W משתמשים ביישור תאריכי)
INCLUDE_LIVE_CANDLE = os.getenv("INCLUDE_LIVE_CANDLE", "false").strip().lower() in ("1", "true", "yes", "on")

# התראת נקודת מפתח: בתוך ON_POINT_PCT או חצייה של קו 3
ON_POINT_PCT = float(os.getenv("ON_POINT_PCT", "0.01"))
RESET_PCT = float(os.getenv("RESET_PCT", "0.35"))
CHECK_INTERVAL = max(15, int(os.getenv("CHECK_INTERVAL_SECONDS", "120")))

# ברירת מחדל: התראות נקודות מפתח בלבד
SEND_L3_SNAPSHOT = os.getenv("SEND_L3_SNAPSHOT", "false").strip().lower() in ("1", "true", "yes", "on")
INSPECT_ONLY_MODE = os.getenv("INSPECT_ONLY_MODE", "false").strip().lower() in ("1", "true", "yes", "on")
INSPECT_TFS = [
    tf.strip()
    for tf in os.getenv("INSPECT_TFS", "1M,1W,1D,12H,8H,4H,2H,1H,30m,15m").split(",")
    if tf.strip()
]

CHART_CONFIG = {
    "1M": {"interval": "1mo", "range": "10y", "cal_resample": "ME"},
    "1W": {"interval": "1wk", "range": "5y", "cal_resample": "W-SUN"},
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
logged_cal_dates = set()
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


def build_ohlc_df(res: dict):
    timestamps = res.get("timestamp") or []
    quotes = (res.get("indicators", {}).get("quote") or [{}])[0]
    raw_closes = quotes.get("close") or []
    raw_highs = quotes.get("high") or raw_closes
    raw_lows = quotes.get("low") or raw_closes
    if not timestamps or not raw_closes:
        return None

    df = pd.DataFrame(
        {
            "dt": pd.to_datetime(timestamps, unit="s", utc=True),
            "Close": pd.to_numeric(raw_closes, errors="coerce"),
            "High": pd.to_numeric(raw_highs, errors="coerce"),
            "Low": pd.to_numeric(raw_lows, errors="coerce"),
        }
    ).dropna(subset=["Close"])

    df = df[df["Close"] > 0]
    if df.empty:
        return None

    df["High"] = df["High"].fillna(df["Close"])
    df["Low"] = df["Low"].fillna(df["Close"])
    return df.set_index("dt").sort_index()


def fetch_tf_data(tf: str, spot_price: float | None):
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

        df = build_ohlc_df(result_list[0])
        if df is None or df.empty:
            return None

        if "resample" in cfg:
            close_s = df["Close"].resample(cfg["resample"], origin="epoch").last().dropna()
            high_s = df["High"].resample(cfg["resample"], origin="epoch").max().dropna()
            low_s = df["Low"].resample(cfg["resample"], origin="epoch").min().dropna()
        elif "cal_resample" in cfg:
            rule = cfg["cal_resample"]
            close_s = df["Close"].resample(rule).last().dropna()
            high_s = df["High"].resample(rule).max().dropna()
            low_s = df["Low"].resample(rule).min().dropna()
            tail_dates = [d.strftime("%Y-%m-%d") for d in close_s.index[-3:]]
            log_key = f"{tf}:{tail_dates[-1]}" if tail_dates else tf
            if log_key not in logged_cal_dates:
                logged_cal_dates.add(log_key)
                log(f"[CAL {tf} ({rule})] last dates: {', '.join(tail_dates)}")
        else:
            close_s = df["Close"]
            high_s = df["High"]
            low_s = df["Low"]

        if len(close_s) < MBB_LENGTH:
            return None

        if tf in ("1M", "1W"):
            series = close_s.astype(float)
            ref_high = float(high_s.iloc[-1]) if len(high_s) else float(series.iloc[-1])
            ref_low = float(low_s.iloc[-1]) if len(low_s) else float(series.iloc[-1])
            ref_close = float(series.iloc[-1])
        else:
            if len(close_s) <= MBB_LENGTH:
                return None
            closed_closes = close_s.iloc[:-1].astype(float)
            closed_highs = high_s.iloc[:-1].astype(float)
            closed_lows = low_s.iloc[:-1].astype(float)
            if len(closed_closes) < MBB_LENGTH:
                return None

            ref_high = float(closed_highs.iloc[-1])
            ref_low = float(closed_lows.iloc[-1])
            ref_close = float(closed_closes.iloc[-1])

            if tf == "15m":
                log(f"[15m YH] last_closed={ref_close:.3f} (high={ref_high:.3f}, low={ref_low:.3f})")

            if INCLUDE_LIVE_CANDLE and spot_price is not None and np.isfinite(spot_price) and spot_price > 0:
                series = pd.concat(
                    [closed_closes.iloc[-(MBB_LENGTH - 1):], pd.Series([float(spot_price)])],
                    ignore_index=True,
                )
            else:
                series = closed_closes

        return {
            "closes": series,
            "ref_high": ref_high,
            "ref_low": ref_low,
            "ref_close": ref_close,
        }
    except Exception as e:
        log(f"Chart error ({tf}): {e}")
    return None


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


def describe_technical_position(
    spot_price: float, l3_val: float, ref_high: float, ref_low: float, is_cross: bool
) -> str:
    diff_pts = spot_price - l3_val
    side = "מעל קו 3" if diff_pts > 0 else ("מתחת לקו 3" if diff_pts < 0 else "על קו 3")
    cross_txt = " (חצייה פעילה)" if is_cross else ""

    if spot_price > ref_high:
        candle_pos = "מעל גבוה הנר הסגור האחרון"
    elif spot_price < ref_low:
        candle_pos = "מתחת לנמוך הנר הסגור האחרון"
    else:
        candle_pos = "בתוך טווח הנר הסגור האחרון"

    return f"{side}{cross_txt} (<code>{diff_pts:+.3f}</code>) | {candle_pos}"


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
        "🎯 <b>מיקום טכני לקו 3 (אמצע MBB 34) בכל הנרות</b>",
        f"• נכס: <b>XAUUSD</b> | ערך חי: <code>{spot_price:.3f}</code>",
        "",
    ]
    for tf in target_tfs:
        info = tf_l3_map[tf]
        l3_val = info["l3"]
        dist_pct = abs(spot_price - l3_val) / l3_val * 100.0
        pos_txt = describe_technical_position(
            spot_price, l3_val, info["ref_high"], info["ref_low"], False
        )
        tag = " 👑" if tf in MAJOR_TFS else ""
        lines.append(
            f"• <b>{tf}{tag}:</b> קו 3 = <code>{l3_val:.3f}</code> | מרחק <code>{dist_pct:.3f}%</code> | {pos_txt}"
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
        tf_data = fetch_tf_data(tf, spot_price)
        if not tf_data:
            continue
        l3_info = calc_l3_line3(tf_data["closes"])
        if not l3_info:
            continue

        l3_val = l3_info["l3"]
        tf_l3_map[tf] = {
            "l3": l3_val,
            "lower": l3_info["lower"],
            "upper": l3_info["upper"],
            "ref_high": tf_data["ref_high"],
            "ref_low": tf_data["ref_low"],
        }
        checked_tfs.append(tf)

        if tf in INSPECT_TFS:
            dist = abs(spot_price - l3_val) / l3_val * 100.0
            log(f"[Cycle {cycle_num}][{tf}] L3={l3_val:.3f} (dist={dist:.3f}%)")

        if INSPECT_ONLY_MODE:
            continue

        dist_pct = abs(spot_price - l3_val) / l3_val * 100.0
        did_cross = crossed_level(prev_spot_price, spot_price, l3_val)
        is_hit = dist_pct <= ON_POINT_PCT or did_cross

        key = f"XAUUSD:{tf}:L3"
        active = bool(triggered_l3_state.get(key, False))

        if is_hit and not active:
            triggered_l3_state[key] = True
            l3_hits.append(
                (
                    tf,
                    l3_val,
                    dist_pct,
                    tf in MAJOR_TFS,
                    did_cross,
                    tf_data["ref_high"],
                    tf_data["ref_low"],
                )
            )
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
        f"• נכס: <b>XAUUSD</b> | ערך חי: <code>{spot_price:.3f}</code>",
        f"• סף נקודה: <b>{ON_POINT_PCT:.2f}%</b> או חצייה | איפוס: <b>{RESET_PCT:.2f}%</b>",
        "",
    ]
    for tf, l3_val, dist_pct, is_major, did_cross, ref_high, ref_low in l3_hits:
        badge = " [נר גדול 👑]" if is_major else ""
        pos_txt = describe_technical_position(spot_price, l3_val, ref_high, ref_low, did_cross)
        lines.append(
            f"▸ <b>{tf}{badge}</b> — קו 3: <code>{l3_val:.3f}</code> (סטייה <b>{dist_pct:.3f}%</b>)\n"
            f"   מיקום טכני: {pos_txt}"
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
