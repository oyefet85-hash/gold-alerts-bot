import os
import json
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

# נרות שבהם קו 3 בבוט תאם לקו 4 בגרף -> מורידים מדרגה אחת (-1.0 * sd) מהאמצע
SHIFT_MINUS_ONE_SD_TFS = {"4H", "8H", "12H", "1D", "1W", "1M"}

# הפרש קבוע בנקודות לכל נר (גרף פחות בוט), ניתן לעדכון דרך TF_OFFSETS_ABS_JSON
DEFAULT_TF_OFFSET_ABS = {
    "1M": 1219.43,
    "1W": 266.03,
    "1D": 168.19,
    "12H": 94.41,
    "8H": 60.46,
    "6H": -19.96,
    "4H": 35.80,
    "2H": -20.68,
    "1H": -23.24,
    "30m": -24.11,
    "15m": -28.00,
}

DEFAULT_TF_OFFSET_PCT = {tf: 0.0 for tf in TIMEFRAMES}

# סף קרבה להתראה (באחוזים) לכל נר בנפרד — ניתן לעדכון דרך TF_ON_POINT_PCT_JSON
DEFAULT_TF_ON_POINT_PCT = {
    "1M": 0.25,
    "1W": 0.20,
    "1D": 0.15,
    "12H": 0.12,
    "8H": 0.10,
    "6H": 0.09,
    "4H": 0.08,
    "2H": 0.06,
    "1H": 0.05,
    "30m": 0.04,
    "15m": 0.03,
}

# סף איפוס נעילת התראה (באחוזים) לכל נר בנפרד — ניתן לעדכון דרך TF_RESET_PCT_JSON
DEFAULT_TF_RESET_PCT = {
    "1M": 1.50,
    "1W": 1.20,
    "1D": 0.90,
    "12H": 0.75,
    "8H": 0.65,
    "6H": 0.60,
    "4H": 0.55,
    "2H": 0.45,
    "1H": 0.40,
    "30m": 0.35,
    "15m": 0.30,
}

try:
    _abs_env = json.loads(os.getenv("TF_OFFSETS_ABS_JSON", "{}"))
    TF_OFFSET_ABS = {**DEFAULT_TF_OFFSET_ABS, **{k: float(v) for k, v in _abs_env.items()}}
except Exception:
    TF_OFFSET_ABS = DEFAULT_TF_OFFSET_ABS.copy()

try:
    _pct_env = json.loads(os.getenv("TF_OFFSETS_PCT_JSON", "{}"))
    TF_OFFSET_PCT = {**DEFAULT_TF_OFFSET_PCT, **{k: float(v) for k, v in _pct_env.items()}}
except Exception:
    TF_OFFSET_PCT = DEFAULT_TF_OFFSET_PCT.copy()

try:
    _on_env = json.loads(os.getenv("TF_ON_POINT_PCT_JSON", "{}"))
    TF_ON_POINT_PCT = {**DEFAULT_TF_ON_POINT_PCT, **{k: float(v) for k, v in _on_env.items()}}
except Exception:
    TF_ON_POINT_PCT = DEFAULT_TF_ON_POINT_PCT.copy()

try:
    _rst_env = json.loads(os.getenv("TF_RESET_PCT_JSON", "{}"))
    TF_RESET_PCT = {**DEFAULT_TF_RESET_PCT, **{k: float(v) for k, v in _rst_env.items()}}
except Exception:
    TF_RESET_PCT = DEFAULT_TF_RESET_PCT.copy()

INCLUDE_LIVE_CANDLE = os.getenv("INCLUDE_LIVE_CANDLE", "false").strip().lower() in ("1", "true", "yes", "on")
CHECK_INTERVAL = max(15, int(os.getenv("CHECK_INTERVAL_SECONDS", "120")))

SEND_INITIAL_PER_TF = os.getenv("SEND_INITIAL_PER_TF", "true").strip().lower() in ("1", "true", "yes", "on")
SEND_SNAPSHOT = os.getenv("SEND_SNAPSHOT", os.getenv("SEND_L3_SNAPSHOT", "false")).strip().lower() in ("1", "true", "yes", "on")
INSPECT_ONLY_MODE = os.getenv("INSPECT_ONLY_MODE", "false").strip().lower() in ("1", "true", "yes", "on")
INSPECT_TFS = [
    tf.strip()
    for tf in os.getenv("INSPECT_TFS", ",".join(TIMEFRAMES)).split(",")
    if tf.strip()
]

CHART_CONFIG = {
    "1M": {"interval": "1mo", "range": "15y", "cal_resample": "ME"},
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

triggered_state = {}
prev_spot_price = None
last_snapshot_sig = None
logged_cal_dates = set()
initial_report_sent = False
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


def apply_tf_offset(val: float, tf: str) -> float:
    pts = TF_OFFSET_ABS.get(tf, 0.0)
    pct = TF_OFFSET_PCT.get(tf, 0.0)
    return float(val * (1.0 + pct / 100.0) + pts)


def calc_five_lines(closes: pd.Series, tf: str):
    last_34 = closes.iloc[-MBB_LENGTH:]
    mid = float(last_34.mean())
    sd = float(last_34.std(ddof=1))
    if not np.isfinite(mid) or not np.isfinite(sd) or mid <= 0:
        return None

    base_mid = mid - sd if tf in SHIFT_MINUS_ONE_SD_TFS else mid
    half_mult = MBB_MULT / 2.0

    return [
        ("קו 1 (תחתון)", apply_tf_offset(base_mid - (MBB_MULT * sd), tf)),
        ("קו 2", apply_tf_offset(base_mid - (half_mult * sd), tf)),
        ("קו 3 (אמצע)", apply_tf_offset(base_mid, tf)),
        ("קו 4", apply_tf_offset(base_mid + (half_mult * sd), tf)),
        ("קו 5 (עליון)", apply_tf_offset(base_mid + (MBB_MULT * sd), tf)),
    ]


def crossed_level(prev_price: float | None, curr_price: float, level_val: float) -> bool:
    if prev_price is None or prev_price <= 0:
        return False
    return (prev_price - level_val) * (curr_price - level_val) <= 0.0


def describe_position(
    spot_price: float, line_label: str, line_val: float, ref_high: float, ref_low: float, is_cross: bool
) -> str:
    diff_pts = spot_price - line_val
    side = f"מעל {line_label}" if diff_pts > 0 else (f"מתחת ל-{line_label}" if diff_pts < 0 else f"על {line_label}")
    cross_txt = " (חצייה פעילה)" if is_cross else ""

    if spot_price > ref_high:
        candle_pos = "מעל גבוה הנר הסגור האחרון"
    elif spot_price < ref_low:
        candle_pos = "מתחת לנמוך הנר הסגור האחרון"
    else:
        candle_pos = "בתוך טווח הנר הסגור האחרון"

    return f"{side}{cross_txt} (<code>{diff_pts:+.3f}</code>) | {candle_pos}"


def format_all_five_lines_block(spot_price: float, lines_list: list[tuple[str, float]]) -> str:
    rows = []
    for lbl, val in lines_list:
        dist_pct = abs(spot_price - val) / val * 100.0
        rel = "מעל" if spot_price > val else ("מתחת" if spot_price < val else "על")
        rows.append(f"     • {lbl}: <code>{val:.3f}</code> ({rel}, מרחק <code>{dist_pct:.3f}%</code>)")
    return "\n".join(rows)


def send_initial_per_timeframe(spot_price: float, tf_lines_map: dict):
    global initial_report_sent
    if initial_report_sent or not SEND_INITIAL_PER_TF:
        return
    initial_report_sent = True

    for tf in TIMEFRAMES:
        info = tf_lines_map.get(tf)
        if not info:
            continue
        tag = " [נר גדול 👑]" if tf in MAJOR_TFS else ""
        off_pts = TF_OFFSET_ABS.get(tf, 0.0)
        on_pct = TF_ON_POINT_PCT.get(tf, 0.03)
        rst_pct = TF_RESET_PCT.get(tf, 0.35)
        shift_note = " | -1SD" if tf in SHIFT_MINUS_ONE_SD_TFS else ""
        lines_txt = []
        for lbl, val in info["lines"]:
            dist_pct = abs(spot_price - val) / val * 100.0
            rel = "מעל" if spot_price > val else ("מתחת" if spot_price < val else "על")
            lines_txt.append(f"• {lbl}: <code>{val:.3f}</code> ({rel}, מרחק <code>{dist_pct:.3f}%</code>)")

        msg = (
            f"📋 <b>בדיקה ראשונית — {tf}{tag} (כל 5 הרמות)</b>\n"
            f"• נכס: <b>XAUUSD</b> | ערך חי: <code>{spot_price:.3f}</code>\n"
            f"• הפרש קבוע: <code>{off_pts:+.2f}</code>{shift_note} | סף התראה: <b>{on_pct:.2f}%</b> | איפוס: <b>{rst_pct:.2f}%</b>\n"
            f"{chr(10).join(lines_txt)}"
        )
        send(msg)
        time.sleep(0.35)


def send_snapshot(spot_price: float, tf_lines_map: dict):
    global last_snapshot_sig
    target_tfs = [tf for tf in INSPECT_TFS if tf in tf_lines_map]
    if not target_tfs:
        return

    sig = tuple(
        (tf, tuple((lbl, round(val, 3)) for lbl, val in tf_lines_map[tf]["lines"]))
        for tf in target_tfs
    )
    if sig == last_snapshot_sig:
        return
    last_snapshot_sig = sig

    lines = [
        "📊 <b>מפת מצב מלאה — כל הנרות וכל 5 הרמות</b>",
        f"• נכס: <b>XAUUSD</b> | ערך חי: <code>{spot_price:.3f}</code>",
        "",
    ]
    for tf in target_tfs:
        info = tf_lines_map[tf]
        tag = " 👑" if tf in MAJOR_TFS else ""
        off_pts = TF_OFFSET_ABS.get(tf, 0.0)
        on_pct = TF_ON_POINT_PCT.get(tf, 0.03)
        lines.append(f"<b>{tf}{tag}</b> (הפרש <code>{off_pts:+.2f}</code> | סף <code>{on_pct:.2f}%</code>):")
        for lbl, val in info["lines"]:
            dist_pct = abs(spot_price - val) / val * 100.0
            pos_txt = describe_position(spot_price, lbl, val, info["ref_high"], info["ref_low"], False)
            lines.append(f"  • {lbl}: <code>{val:.3f}</code> (מרחק <code>{dist_pct:.3f}%</code>) | {pos_txt}")

    send("\n".join(lines).strip())


def check_all_timeframes(spot_price: float | None):
    global prev_spot_price, cycle_num
    cycle_num += 1

    if spot_price is None or not np.isfinite(spot_price) or spot_price <= 0:
        log(f"[Cycle {cycle_num}] No valid spot price")
        return

    hits = []
    checked_tfs = []
    tf_lines_map = {}

    for tf in TIMEFRAMES:
        tf_data = fetch_tf_data(tf, spot_price)
        if not tf_data:
            continue
        lines_list = calc_five_lines(tf_data["closes"], tf)
        if not lines_list:
            continue

        tf_lines_map[tf] = {
            "lines": lines_list,
            "ref_high": tf_data["ref_high"],
            "ref_low": tf_data["ref_low"],
        }
        checked_tfs.append(tf)

        l3_val = lines_list[2][1]
        if tf in INSPECT_TFS:
            dist_l3 = abs(spot_price - l3_val) / l3_val * 100.0
            log(f"[Cycle {cycle_num}][{tf}] L3={l3_val:.3f} (dist={dist_l3:.3f}%)")

        if INSPECT_ONLY_MODE:
            continue

        on_pct = TF_ON_POINT_PCT.get(tf, 0.03)
        rst_pct = TF_RESET_PCT.get(tf, 0.35)

        for line_label, line_val in lines_list:
            dist_pct = abs(spot_price - line_val) / line_val * 100.0
            did_cross = crossed_level(prev_spot_price, spot_price, line_val)
            is_hit = dist_pct <= on_pct or did_cross

            key = f"XAUUSD:{tf}:{line_label}"
            active = bool(triggered_state.get(key, False))

            if is_hit and not active:
                triggered_state[key] = True
                hits.append(
                    (
                        tf,
                        line_label,
                        line_val,
                        dist_pct,
                        tf in MAJOR_TFS,
                        did_cross,
                        tf_data["ref_high"],
                        tf_data["ref_low"],
                        lines_list,
                        on_pct,
                        rst_pct,
                    )
                )
            elif dist_pct > rst_pct and active:
                triggered_state[key] = False

    log(
        f"[Cycle {cycle_num}] Spot={spot_price:.3f} | TFs={len(checked_tfs)}/{len(TIMEFRAMES)} | "
        f"Mode={'INSPECT' if INSPECT_ONLY_MODE else 'PER_TF_THRESHOLDS'} | Hits={len(hits)}"
    )
    prev_spot_price = spot_price

    if SEND_INITIAL_PER_TF and not initial_report_sent:
        send_initial_per_timeframe(spot_price, tf_lines_map)

    if SEND_SNAPSHOT or INSPECT_ONLY_MODE:
        send_snapshot(spot_price, tf_lines_map)

    if INSPECT_ONLY_MODE or not hits:
        return

    for tf, line_label, line_val, dist_pct, is_major, did_cross, ref_high, ref_low, lines_list, on_pct, rst_pct in hits:
        badge = " [נר גדול 👑]" if is_major else ""
        stage_txt = "חצייה פעילה" if did_cross else "קרבה לנקודת מפתח"
        pos_txt = describe_position(spot_price, line_label, line_val, ref_high, ref_low, did_cross)
        all_five_txt = format_all_five_lines_block(spot_price, lines_list)
        off_pts = TF_OFFSET_ABS.get(tf, 0.0)

        msg = (
            f"🎯 <b>התראת נקודת מפתח — {tf}{badge}</b>\n"
            f"• נכס: <b>XAUUSD</b> | ערך חי: <code>{spot_price:.3f}</code>\n"
            f"• טריגר: <b>{line_label}</b> ב-<code>{line_val:.3f}</code> (סטייה <b>{dist_pct:.3f}%</b> | {stage_txt})\n"
            f"• מיקום טכני: {pos_txt}\n"
            f"• הפרש קבוע: <code>{off_pts:+.2f}</code> | סף הנר: <b>{on_pct:.2f}%</b> | איפוס: <b>{rst_pct:.2f}%</b>\n"
            f"• <b>כל 5 הרמות ב-{tf}:</b>\n"
            f"{all_five_txt}"
        )
        send(msg)


def main():
    threading.Thread(target=start_web, daemon=True).start()
    log("Starting XAUUSD 5-Lines Per-TF Threshold Bot...")
    send(
        "🟢 <b>XAUUSD 5-Lines Alert Bot Started</b>\n"
        f"נרות: <b>{', '.join(TIMEFRAMES)}</b>\n"
        "נר <code>1M</code> עודכן ל-<code>+1219.43</code> מול הגרף; כל שאר הנרות נשמרו ללא שינוי"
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
