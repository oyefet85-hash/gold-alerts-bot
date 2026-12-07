import json
import os
import time
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import requests
import pandas as pd
import numpy as np
import yfinance as yf

TOKEN = os.getenv("BOT_TOKEN", "9165708008:AAEUbHBa3DD5MGg9HwYCOdcHT_tFZa-fT2c")
CHAT_ID = os.getenv("CHAT_ID", "8795009653")

TIMEFRAMES = ["1M", "1W", "1D", "12H", "8H", "6H", "4H", "2H", "1H"]
MBB_LENGTH = 34
MBB_MULT = 2.0
BUFFER_PCT = float(os.getenv("BUFFER_PCT", "0.05"))
RESET_PCT = float(os.getenv("RESET_PCT", "0.50"))
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL_SECONDS", "120"))
STATE_FILE = os.getenv("STATE_FILE", "triggered_state.json")

# Cache TTL (in seconds) so heavy historical intervals don't stall every 2-minute loop
TF_CACHE_TTL = {
    "1M": 3600,
    "1W": 1800,
    "1D": 900,
    "12H": 300,
    "8H": 300,
    "6H": 240,
    "4H": 180,
    "2H": 120,
    "1H": 110,
}

YF_MAP = {
    "1M": {"interval": "1mo", "period": "10y"},
    "1W": {"interval": "1wk", "period": "5y"},
    "1D": {"interval": "1d", "period": "2y"},
    "12H": {"interval": "1h", "period": "60d", "resample": "12h"},
    "8H": {"interval": "1h", "period": "60d", "resample": "8h"},
    "6H": {"interval": "1h", "period": "60d", "resample": "6h"},
    "4H": {"interval": "1h", "period": "60d", "resample": "4h"},
    "2H": {"interval": "1h", "period": "60d", "resample": "2h"},
    "1H": {"interval": "1h", "period": "60d"},
}

_closes_cache: dict[str, tuple[float, pd.Series]] = {}


def now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def log(msg: str):
    print(f"[{now_str()}] {msg}", flush=True)


def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception as e:
        log(f"State load error: {e}")
        return {}


def save_state(state: dict):
    try:
        tmp_path = f"{STATE_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, STATE_FILE)
    except Exception as e:
        log(f"State save error: {e}")


triggered_state = load_state()


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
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
            timeout=12,
        )
        log(f"TG status: {r.status_code}")
    except Exception as e:
        log(f"TG error: {e}")


def fetch_spot_price() -> float | None:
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
            r = requests.get(url, timeout=10)
            r.raise_for_status()
            val = parser(r.json())
            if val is not None and val > 0:
                return val
        except Exception as e:
            log(f"Spot error ({url}): {e}")
    return None


def _download_yf_closes(tf: str, cfg: dict) -> pd.Series | None:
    for ticker in ["GC=F", "XAUUSD=X"]:
        try:
            df = yf.download(
                ticker,
                interval=cfg["interval"],
                period=cfg["period"],
                progress=False,
                auto_adjust=False,
                timeout=15,
            )
            if df is None or df.empty:
                continue
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            df = df.dropna(subset=["Close"])
            if "resample" in cfg:
                df = df.resample(cfg["resample"]).agg({"Close": "last"}).dropna(subset=["Close"])
            closes = df["Close"].astype(float)
            if len(closes) >= MBB_LENGTH:
                return closes
        except Exception as e:
            log(f"YF error ({tf} / {ticker}): {e}")
    return None


def fetch_closes_yf(tf: str) -> pd.Series | None:
    cfg = YF_MAP.get(tf)
    if not cfg:
        return None

    now = time.monotonic()
    ttl = TF_CACHE_TTL.get(tf, 120)
    cached = _closes_cache.get(tf)
    if cached and (now - cached[0]) < ttl:
        return cached[1]

    fresh = _download_yf_closes(tf, cfg)
    if fresh is not None and not fresh.empty:
        _closes_cache[tf] = (now, fresh)
        return fresh

    if cached:
        log(f"Using stale cache for {tf}")
        return cached[1]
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
    levels = [
        ("קו 1 (תחתון)", lower),
        ("קו 2", lower + step),
        ("קו 3 (אמצע)", mid),
        ("קו 4", mid + step),
        ("קו 5 (עליון)", upper),
    ]
    return sorted(levels, key=lambda x: x[1])


def check_all_timeframes(spot_price: float | None):
    if not spot_price or spot_price <= 0:
        log("No spot price in cycle")
        return

    hits = []
    checked_tfs = []
    state_changed = False

    for tf in TIMEFRAMES:
        try:
            closes = fetch_closes_yf(tf)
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
                currently_triggered = bool(triggered_state.get(key, False))

                if dist_pct <= BUFFER_PCT and not currently_triggered:
                    triggered_state[key] = True
                    state_changed = True
                    hits.append((tf, label, level_val, dist_pct))
                elif dist_pct > RESET_PCT and currently_triggered:
                    triggered_state[key] = False
                    state_changed = True
        except Exception as e:
            log(f"TF error ({tf}): {e}")

    if state_changed:
        save_state(triggered_state)

    log(f"Spot={spot_price:.3f} | TFs={len(checked_tfs)}/{len(TIMEFRAMES)} | Hits={len(hits)}")

    if not hits:
        return

    distinct_tfs = sorted(
        {h[0] for h in hits},
        key=lambda x: TIMEFRAMES.index(x) if x in TIMEFRAMES else 99,
    )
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
    log("Starting XAUUSD MBB bot...")
    send(
        "🟢 <b>XAUUSD MBB Bot Started</b>\n"
        f"טיימפריימים: {', '.join(TIMEFRAMES)}\n"
        f"הגדרות MBB: Length={MBB_LENGTH}, Mult={MBB_MULT} | סף={BUFFER_PCT:.2f}% | איפוס={RESET_PCT:.2f}%"
    )
    while True:
        cycle_start = time.monotonic()
        try:
            spot = fetch_spot_price()
            check_all_timeframes(spot)
        except Exception as e:
            log(f"Loop error: {e}")
        elapsed = time.monotonic() - cycle_start
        sleep_for = max(5.0, CHECK_INTERVAL - elapsed)
        time.sleep(sleep_for)


if __name__ == "__main__":
    main()
