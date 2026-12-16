# ===== دریافت داده با fallback چند صرافی =====
def fetch_ohlcv(symbol, tf, total_bars):
    """
    دریافت OHLCV از چند صرافی به ترتیب اولویت:
    1) Binance  2) KuCoin  3) Coinbase
    ساختار خروجی همیشه: open, high, low, close, volume, taker_base
    """
    binance_tf = {"15m": "15m", "1h": "1h", "4h": "4h", "1d": "1d"}

    # ---------- 1) Binance ----------
    try:
        url = "https://api.binance.com/api/v3/klines"
        sym = symbol.replace("/", "")
        all_data = []
        end_time = None
        while len(all_data) < total_bars:
            params = {"symbol": sym, "interval": binance_tf[tf], "limit": 1000}
            if end_time: params["endTime"] = end_time
            r = requests.get(url, params=params, timeout=20)
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            data = r.json()
            if not data: break
            all_data = data + all_data
            end_time = data[0][0] - 1
            time.sleep(0.2)
        if len(all_data) >= 300:
            df = pd.DataFrame(all_data, columns=[
                "t","open","high","low","close","volume","ct","qv","n","taker_base","taker_quote","ig"
            ])
            df["t"] = pd.to_datetime(df["t"], unit="ms")
            df.set_index("t", inplace=True)
            for c in ["open","high","low","close","volume","taker_base"]:
                df[c] = pd.to_numeric(df[c], errors="coerce")
            print(f"   ✅ داده از Binance دریافت شد ({len(all_data)} کندل)")
            return df[["open","high","low","close","volume","taker_base"]].dropna().iloc[:-1]
    except Exception as e:
        print(f"   ⚠️ Binance ناموفق ({e}) — تلاش با KuCoin...")

    # ---------- 2) KuCoin ----------
    try:
        kucoin_tf = {"15m": "15min", "1h": "1hour", "4h": "4hour", "1d": "1day"}
        sym = symbol.replace("/", "-")  # BTC-USDT
        url = "https://api.kucoin.com/api/v1/market/candles"
        end_at = int(time.time())
        all_data = []
        while len(all_data) < total_bars:
            params = {
                "symbol": sym,
                "type": kucoin_tf[tf],
                "startAt": end_at - 1000 * (60 if tf=="1h" else 240 if tf=="4h" else 900 if tf=="15m" else 86400),
                "endAt": end_at,
            }
            r = requests.get(url, params=params, timeout=20)
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            data = r.json().get("data", [])
            if not data: break
            # KuCoin: [time, open, close, high, low, volume, turnover]  (زمان به ثانیه)
            for row in data:
                all_data.append([
                    int(row[0]) * 1000,
                    float(row[1]), float(row[3]), float(row[4]), float(row[2]),
                    float(row[5]), 0, 0, 0, float(row[5]) / 2, 0, 0
                ])
            all_data = sorted(all_data, key=lambda x: x[0])
            end_at = int(all_data[0][0] / 1000) - 1
            time.sleep(0.2)
            if end_at <= 0: break
        if len(all_data) >= 300:
            df = pd.DataFrame(all_data, columns=[
                "t","open","high","low","close","volume","ct","qv","n","taker_base","taker_quote","ig"
            ])
            df["t"] = pd.to_datetime(df["t"], unit="ms")
            df.set_index("t", inplace=True)
            df = df[~df.index.duplicated(keep="last")].sort_index()
            for c in ["open","high","low","close","volume","taker_base"]:
                df[c] = pd.to_numeric(df[c], errors="coerce")
            print(f"   ✅ داده از KuCoin دریافت شد ({len(df)} کندل)")
            return df[["open","high","low","close","volume","taker_base"]].dropna().iloc[:-1]
    except Exception as e:
        print(f"   ⚠️ KuCoin ناموفق ({e}) — تلاش با Coinbase...")

    # ---------- 3) Coinbase ----------
    try:
        cb_tf = {"15m": 900, "1h": 3600, "4h": 21600, "1d": 86400}
        sym = symbol.replace("/", "-")  # BTC-USDT
        url = f"https://api.exchange.coinbase.com/products/{sym}/candles"
        all_data = []
        end_iso = None
        while len(all_data) < total_bars:
            params = {"granularity": cb_tf[tf]}
            if end_iso: params["end"] = end_iso
            r = requests.get(url, params=params, timeout=20)
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            data = r.json()
            if not data: break
            # Coinbase: [time, low, high, open, close, volume] (زمان به ثانیه، نزولی)
            for row in data:
                all_data.append([
                    int(row[0]) * 1000,
                    float(row[3]), float(row[2]), float(row[1]), float(row[4]),
                    float(row[5]), 0, 0, 0, float(row[5]) / 2, 0, 0
                ])
            all_data = sorted(all_data, key=lambda x: x[0])
            end_iso = pd.to_datetime(int(all_data[0][0]), unit="ms").isoformat()
            time.sleep(0.25)
        if len(all_data) >= 300:
            df = pd.DataFrame(all_data, columns=[
                "t","open","high","low","close","volume","ct","qv","n","taker_base","taker_quote","ig"
            ])
            df["t"] = pd.to_datetime(df["t"], unit="ms")
            df.set_index("t", inplace=True)
            df = df[~df.index.duplicated(keep="last")].sort_index()
            for c in ["open","high","low","close","volume","taker_base"]:
                df[c] = pd.to_numeric(df[c], errors="coerce")
            print(f"   ✅ داده از Coinbase دریافت شد ({len(df)} کندل)")
            return df[["open","high","low","close","volume","taker_base"]].dropna().iloc[:-1]
    except Exception as e:
        print(f"   ⚠️ Coinbase ناموفق ({e})")

    raise RuntimeError("❌ هیچ صرافی در دسترس نبود (Binance/KuCoin/Coinbase)")
