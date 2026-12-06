import os, time, threading, requests, pandas as pd, numpy as np
from http.server import BaseHTTPRequestHandler, HTTPServer

TOKEN = "9165708008:AAEUbHBa3DD5MGg9HwYCOdcHT_tFZa-fT2c"
CHAT_ID = "8795009653"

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

def send(msg):
    try:
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage", json={"chat_id": CHAT_ID, "text": msg}, timeout=15)
        print("TG status:", r.status_code)
    except Exception as e:
        print("TG error:", e)

def get_price():
    for u in ["https://api.gold-api.com/price/XAU", "https://data-asg.goldprice.org/dbXRates/USD"]:
        try:
            d = requests.get(u, timeout=15).json()
            if "price" in d: return float(d["price"])
            if "items" in d and d["items"]: return float(d["items"][0]["xauPrice"])
        except Exception as e:
            print("Price error:", u, e)
    return None

def calc_rsi(s, n=14):
    diff = s.diff()
    up = diff.clip(lower=0).rolling(n).mean()
    dn = (-diff.clip(upper=0)).rolling(n).mean()
    return 100 - (100 / (1 + (up / dn.replace(0, np.nan))))

threading.Thread(target=start_web, daemon=True).start()
send("Bot XAUUSD MBB+RSI started")
prices, last = [], None

while True:
    p = get_price()
    if p:
        prices.append(p)
        prices = prices[-120:]
        if len(prices) >= 20:
            s = pd.Series(prices, dtype=float)
            mbb = s.rolling(20).mean().iloc[-1]
            std = s.rolling(20).std().iloc[-1]
            rsi = calc_rsi(s, 14).iloc[-1]
            sig = None
            if p <= mbb - 2*std and rsi <= 30: sig = "BUY CONFLUENCE"
            elif p >= mbb + 2*std and rsi >= 70: sig = "SELL CONFLUENCE"
            elif abs(p - mbb) / mbb <= 0.0012: sig = "MBB LEVEL"
            if sig and sig != last:
                send(f"XAUUSD {sig}\nPrice: {p:.2f}\nMBB: {mbb:.2f}\nRSI: {rsi:.1f}")
                last = sig
    time.sleep(300)
