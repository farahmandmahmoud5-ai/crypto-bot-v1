"""
ربات سیگنال‌دهی + Paper Trading خودکار — BTC/USDT
استراتژی: ADX + شکست ساختار با حجم قوی + R:R=3 + Trailing
وضعیت پوزیشن‌ها در paper_state.json ذخیره می‌شود
گزارش معاملات در paper_trades.jsonl ثبت می‌شود

اجرا: python run_no_ccxt.py
"""
import sys, json, time
from datetime import datetime
from pathlib import Path

print("🚀 شروع اسکریپت...")

try:
    import requests
except ImportError:
    print("❌ requests نصب نیست.")
    sys.exit(1)

import pandas as pd
import numpy as np

# ===== پارامترها (همان نسخه سودده 02:41) =====
SYMBOL = "BTC/USDT"
BINANCE_TF = {"1h": "1h", "4h": "4h"}

EMA_FAST, EMA_MID, EMA_SLOW = 20, 50, 200
RSI_P, ATR_P, ADX_P, VOL_MA = 14, 14, 14, 20
STRUCT_LOOKBACK = 20
ADX_MIN = 22
VOL_CONFIRM = 1.6
VOL_FILTER = 0.15
MIN_SCORE = 3

SL_ATR_MULT = 1.2
TP_R_MULT = 3.0

RISK_TRADE = 0.010
MAX_DAILY_LOSS = 0.04
FEE, SLIP = 0.001, 0.0005
CAPITAL = 10000.0

BARS_4H = 3000
BARS_1H = 6000
TRAIN_RATIO = 0.7

REPORT_DIR = Path("reports")
REPORT_DIR.mkdir(exist_ok=True)
STATE_FILE = REPORT_DIR / "paper_state.json"
TRADES_LOG = REPORT_DIR / "paper_trades.jsonl"
SIGNALS_LOG = REPORT_DIR / "paper_trading_log.jsonl"


# ===== دریافت داده =====
def fetch_ohlcv(symbol, tf, total_bars):
    url = "https://api.binance.com/api/v3/klines"
    sym = symbol.replace("/", "")
    all_data = []
    end_time = None
    while len(all_data) < total_bars:
        params = {"symbol": sym, "interval": BINANCE_TF[tf], "limit": 1000}
        if end_time: params["endTime"] = end_time
        r = requests.get(url, params=params, timeout=20)
        if r.status_code != 200:
            if all_data: break
            raise RuntimeError(f"HTTP {r.status_code}")
        data = r.json()
        if not data: break
        all_data = data + all_data
        end_time = data[0][0] - 1
        time.sleep(0.25)
    if len(all_data) < 300:
        raise RuntimeError(f"داده کافی نیست ({len(all_data)})")
    df = pd.DataFrame(all_data, columns=[
        "t","open","high","low","close","volume","ct","qv","n","taker_base","taker_quote","ig"
    ])
    df["t"] = pd.to_datetime(df["t"], unit="ms")
    df.set_index("t", inplace=True)
    for c in ["open","high","low","close","volume","taker_base"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df[["open","high","low","close","volume","taker_base"]].dropna().iloc[:-1]


# ===== اندیکاتورها =====
def ema(s, n): return s.ewm(span=n, adjust=False).mean()

def rsi(s, n=14):
    d = s.diff()
    g = d.where(d > 0, 0).ewm(alpha=1/n, adjust=False).mean()
    l = (-d.where(d < 0, 0)).ewm(alpha=1/n, adjust=False).mean()
    return 100 - 100 / (1 + g / l.replace(0, np.nan))

def atr(h, l, c, n=14):
    tr = pd.concat([h-l, (h-c.shift()).abs(), (l-c.shift()).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1/n, adjust=False).mean()

def adx(h, l, c, n=14):
    up = h.diff(); down = -l.diff()
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    tr = pd.concat([h-l, (h-c.shift()).abs(), (l-c.shift()).abs()], axis=1).max(axis=1)
    atr_v = tr.ewm(alpha=1/n, adjust=False).mean()
    plus_di = 100 * pd.Series(plus_dm, index=h.index).ewm(alpha=1/n, adjust=False).mean() / atr_v
    minus_di = 100 * pd.Series(minus_dm, index=h.index).ewm(alpha=1/n, adjust=False).mean() / atr_v
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    return dx.ewm(alpha=1/n, adjust=False).mean()

def add_ind(df):
    df = df.copy()
    df["ema_20"] = ema(df["close"], EMA_FAST)
    df["ema_50"] = ema(df["close"], EMA_MID)
    df["ema_200"] = ema(df["close"], EMA_SLOW)
    df["rsi"] = rsi(df["close"], RSI_P)
    df["atr"] = atr(df["high"], df["low"], df["close"], ATR_P)
    df["adx"] = adx(df["high"], df["low"], df["close"], ADX_P)
    df["vol_ma"] = df["volume"].rolling(VOL_MA).mean()
    df["vol_ratio"] = df["volume"] / df["vol_ma"]
    df["buy_ratio"] = (df["taker_base"] / df["volume"]).clip(0, 1)
    df["swing_high"] = df["high"].rolling(STRUCT_LOOKBACK).max().shift(1)
    df["swing_low"] = df["low"].rolling(STRUCT_LOOKBACK).min().shift(1)
    return df


# ===== رژیم بازار =====
def market_regime(df):
    if len(df) < 210: return "RANGE"
    r = df.iloc[-1]
    if pd.isna(r["ema_200"]) or pd.isna(r["adx"]): return "RANGE"
    if r["adx"] < ADX_MIN: return "RANGE"
    slope = (r["ema_200"] - df["ema_200"].iloc[-10]) / r["ema_200"]
    if r["close"] > r["ema_200"] and slope > 0: return "UP"
    if r["close"] < r["ema_200"] and slope < 0: return "DOWN"
    return "RANGE"


# ===== تأیید 1h =====
def confirm_1h(df1, direction):
    if df1 is None or len(df1) < 50:
        return True, "داده 1h کم"
    r = df1.iloc[-1]; p = df1.iloc[-2]; c = r["close"]
    if direction == "BUY":
        ok = c > p["close"] and (pd.isna(r["ema_20"]) or c >= r["ema_20"])
        return bool(ok), "1h تایید صعودی" if ok else "1h رد"
    else:
        ok = c < p["close"] and (pd.isna(r["ema_20"]) or c <= r["ema_20"])
        return bool(ok), "1h تایید نزولی" if ok else "1h رد"


# ===== امتیازدهی =====
def score_signal(df4, df1):
    if len(df4) < 210:
        return {"action": "HOLD", "score": 0, "reasons": ["داده کم"], "filtered": True}
    r = df4.iloc[-1]
    c = r["close"]

    if pd.notna(r["atr"]) and c > 0 and r["atr"]/c > VOL_FILTER:
        return {"action": "HOLD", "score": 0, "reasons": ["نوسان شدید"], "filtered": True}

    reg = market_regime(df4)
    if reg == "RANGE":
        return {"action": "HOLD", "score": 0, "reasons": ["رژیم رنج/ضعیف"], "filtered": True}

    direction = "BUY" if reg == "UP" else "SELL"

    vol_ok = pd.notna(r["vol_ratio"]) and r["vol_ratio"] >= VOL_CONFIRM
    if direction == "BUY":
        breakout = vol_ok and pd.notna(r["swing_high"]) and c > r["swing_high"]
    else:
        breakout = vol_ok and pd.notna(r["swing_low"]) and c < r["swing_low"]

    if not breakout:
        return {"action": "HOLD", "score": 0, "reasons": ["شکست ساختار با حجم کافی رخ نداد"], "filtered": True}

    score = 2
    reasons = ["شکست ساختار با حجم"]

    ok1h, msg1h = confirm_1h(df1, direction)
    if ok1h:
        score += 1; reasons.append(msg1h)

    if pd.notna(r["rsi"]):
        if direction == "BUY" and 45 <= r["rsi"] <= 70:
            score += 1; reasons.append(f"RSI={r['rsi']:.1f}")
        elif direction == "SELL" and 30 <= r["rsi"] <= 55:
            score += 1; reasons.append(f"RSI={r['rsi']:.1f}")

    if direction == "BUY" and pd.notna(r["buy_ratio"]) and r["buy_ratio"] >= 0.55:
        score += 1; reasons.append(f"فشار خرید {r['buy_ratio']:.0%}")
    if direction == "SELL" and pd.notna(r["buy_ratio"]) and r["buy_ratio"] <= 0.45:
        score += 1; reasons.append(f"فروش {1-r['buy_ratio']:.0%}")

    if score < MIN_SCORE:
        return {"action": "HOLD", "score": score, "reasons": reasons + ["امتیاز کم"], "filtered": False}
    return {"action": direction, "score": score, "reasons": reasons, "filtered": False}


# ===== Paper Trading State =====
def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "capital": CAPITAL,
        "equity": CAPITAL,
        "peak_equity": CAPITAL,
        "position": None,
        "daily_loss": 0.0,
        "current_date": None,
        "total_trades": 0,
        "wins": 0,
        "losses": 0,
        "last_signal": None,
    }

def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False, default=str), encoding="utf-8")

def append_trade(trade):
    with open(TRADES_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(trade, ensure_ascii=False) + "\n")


# ===== Paper Trading Engine =====
def paper_trading_tick(df4, df1):
    """هر بار اجرا: بررسی پوزیشن‌های باز، خروج، ورود جدید، گزارش"""
    state = load_state()
    r = df4.iloc[-1]
    hi, lo, cl = r["high"], r["low"], r["close"]
    now = datetime.now().isoformat()
    today = str(pd.Timestamp.now().date())

    # ریست ضرر روزانه
    if state["current_date"] != today:
        state["current_date"] = today
        state["daily_loss"] = 0.0

    # ---- بررسی پوزیشن باز ----
    if state["position"] is not None:
        pos = state["position"]
        ex = why = None

        # Trailing بعد از 1.5R
        if pos["trail_active"]:
            if pos["side"] == "BUY":
                pos["sl"] = max(pos["sl"], cl - 1.5 * r["atr"])
            else:
                pos["sl"] = min(pos["sl"], cl + 1.5 * r["atr"])

        # چک خروج
        if pos["side"] == "BUY":
            if lo <= pos["sl"]: ex, why = pos["sl"], "SL/Trail"
            elif hi >= pos["tp"]: ex, why = pos["tp"], "TP"
        else:
            if hi >= pos["sl"]: ex, why = pos["sl"], "SL/Trail"
            elif lo <= pos["tp"]: ex, why = pos["tp"], "TP"

        # فعال‌سازی Trailing
        if not pos["trail_active"]:
            if pos["side"] == "BUY" and hi >= pos["entry"] + 1.5 * pos["risk"]:
                pos["trail_active"] = True
            elif pos["side"] == "SELL" and lo <= pos["entry"] - 1.5 * pos["risk"]:
                pos["trail_active"] = True

        if ex:
            gross = (ex - pos["entry"]) * pos["size"] if pos["side"] == "BUY" \
                    else (pos["entry"] - ex) * pos["size"]
            pnl = gross - (pos["entry"] + ex) * pos["size"] * (FEE + SLIP)
            state["equity"] += pnl
            state["daily_loss"] += abs(min(pnl, 0))
            state["total_trades"] += 1
            if pnl > 0:
                state["wins"] += 1
            else:
                state["losses"] += 1
            if state["equity"] > state["peak_equity"]:
                state["peak_equity"] = state["equity"]

            trade = {
                "time": now,
                "side": pos["side"],
                "entry": pos["entry"],
                "exit": ex,
                "size": pos["size"],
                "pnl": pnl,
                "reason": why,
                "equity_after": state["equity"],
            }
            append_trade(trade)
            state["position"] = None
            print(f"\n  🚪 پوزیشن بسته شد: {pos['side']} @ {ex:,.2f} — {why}")
            print(f"     PnL: {pnl:+,.2f} USDT | سرمایه: {state['equity']:,.2f}")

    # ---- سیگنال جدید (اگر پوزیشن باز نیست) ----
    if state["position"] is None:
        sc = score_signal(df4, df1)

        # جلوگیری از سیگنال تکراری
        duplicate = False
        if state.get("last_signal"):
            ls = state["last_signal"]
            if ls.get("action") == sc["action"] and sc["action"] in ("BUY", "SELL"):
                price_diff = abs(cl - ls.get("price", 0)) / max(ls.get("price", 1), 1)
                if price_diff < 0.005:
                    duplicate = True

        if not duplicate and not sc["filtered"] and sc["action"] in ("BUY", "SELL"):
            a = r["atr"]
            if pd.notna(a) and a > 0:
                side = sc["action"]
                entry = cl
                if side == "BUY":
                    sl = entry - SL_ATR_MULT * a
                    risk = entry - sl
                    tp = entry + TP_R_MULT * risk
                else:
                    sl = entry + SL_ATR_MULT * a
                    risk = sl - entry
                    tp = entry - TP_R_MULT * risk

                if 0 < risk <= entry * 0.10:
                    risk_pct = RISK_TRADE
                    size = (state["equity"] * risk_pct) / risk
                    if size * entry > state["equity"] * 0.95:
                        size = (state["equity"] * 0.95) / entry

                    state["position"] = {
                        "side": side, "entry": entry, "size": size,
                        "sl": sl, "tp": tp, "risk": risk,
                        "trail_active": False,
                        "opened_at": now,
                        "score": sc["score"],
                        "reasons": sc["reasons"],
                    }
                    state["last_signal"] = {
                        "action": side, "price": entry,
                        "time": now, "score": sc["score"],
                    }
                    # ثبت سیگنال
                    sig = {
                        "time": now, "symbol": SYMBOL, "tf": "4h+1h",
                        "action": side, "price": float(entry),
                        "sl": float(sl), "tp": float(tp),
                        "size": float(size), "score": sc["score"],
                        "volume_ratio": float(r["vol_ratio"]),
                        "buy_ratio": float(r["buy_ratio"]),
                        "reasons": sc["reasons"],
                    }
                    with open(SIGNALS_LOG, "a", encoding="utf-8") as f:
                        f.write(json.dumps(sig, ensure_ascii=False) + "\n")

                    print(f"\n  🆕 پوزیشن جدید باز شد:")
                    print(f"     {side} @ {entry:,.2f} | Size: {size:.6f}")
                    print(f"     SL: {sl:,.2f} | TP: {tp:,.2f}")
                    print(f"     R:R: {abs(tp-entry)/abs(entry-sl):.2f} | امتیاز: {sc['score']}")
                    print(f"     دلایل: {'; '.join(sc['reasons'])}")
        else:
            if sc["filtered"]:
                print(f"\n  ⚪ سیگنال: HOLD — {sc['reasons'][0] if sc['reasons'] else ''}")

    save_state(state)
    return state


# ===== گزارش Paper Trading =====
def print_paper_report(state):
    print("\n" + "═"*68)
    print("  📋 گزارش Paper Trading (تجمعی)")
    print("═"*68)
    equity = state["equity"]
    peak = state["peak_equity"]
    dd = (peak - equity) / peak if peak > 0 else 0
    total_trades = state["total_trades"]
    wins = state["wins"]
    losses = state["losses"]
    win_rate = wins / total_trades if total_trades > 0 else 0
    ret = (equity - CAPITAL) / CAPITAL

    print(f"  💰 سرمایه اولیه:  {CAPITAL:,.2f} USDT")
    print(f"  💵 سرمایه فعلی:   {equity:,.2f} USDT")
    print(f"  📈 بازده کل:      {ret:+.2%}")
    print(f"  📉 حداکثر افت:    {dd:.2%}")
    print(f"  📊 تعداد معاملات: {total_trades}")
    print(f"  🎯 برد/باخت:      {wins} / {losses}")
    print(f"  🎯 نرخ برد:       {win_rate:.1%}" if total_trades > 0 else "  🎯 نرخ برد:       N/A")

    if state["position"] is not None:
        pos = state["position"]
        print(f"\n  🔵 پوزیشن باز فعلی:")
        print(f"     {pos['side']} @ {pos['entry']:,.2f}")
        print(f"     SL: {pos['sl']:,.2f} | TP: {pos['tp']:,.2f}")
        print(f"     Trailing: {'فعال' if pos['trail_active'] else 'غیرفعال'}")
        print(f"     باز شده در: {pos['opened_at']}")
    else:
        print(f"\n  ⚪ پوزیشن بازی وجود ندارد")

    print("═"*68)


# ===== بک‌تست (برای مقایسه) =====
def backtest(df4_e, df1_e):
    df4 = add_ind(df4_e)
    df1 = add_ind(df1_e)
    trades = []; pos = None; eq = CAPITAL; curve = [eq]
    d_loss, cur_d = 0.0, None

    for i in range(210, len(df4)):
        r = df4.iloc[i]; hi, lo, cl = r["high"], r["low"], r["close"]; t = df4.index[i]
        if cur_d != t.date(): cur_d = t.date(); d_loss = 0.0

        if pos:
            ex = why = None
            if pos["trail_active"]:
                if pos["side"] == "BUY":
                    pos["sl"] = max(pos["sl"], cl - 1.5 * r["atr"])
                else:
                    pos["sl"] = min(pos["sl"], cl + 1.5 * r["atr"])
            if pos["side"] == "BUY":
                if lo <= pos["sl"]: ex, why = pos["sl"], "SL/Trail"
                elif hi >= pos["tp"]: ex, why = pos["tp"], "TP"
            else:
                if hi >= pos["sl"]: ex, why = pos["sl"], "SL/Trail"
                elif lo <= pos["tp"]: ex, why = pos["tp"], "TP"
            if ex:
                gross = (ex - pos["entry"]) * pos["size"] if pos["side"] == "BUY" \
                        else (pos["entry"] - ex) * pos["size"]
                pnl = gross - (pos["entry"] + ex) * pos["size"] * (FEE + SLIP)
                eq += pnl; d_loss += abs(min(pnl, 0))
                trades.append({"pnl": pnl, "why": why})
                pos = None

        if pos and not pos["trail_active"]:
            if pos["side"] == "BUY" and hi >= pos["entry"] + 1.5 * pos["risk"]:
                pos["trail_active"] = True
            elif pos["side"] == "SELL" and lo <= pos["entry"] - 1.5 * pos["risk"]:
                pos["trail_active"] = True

        if d_loss >= CAPITAL * MAX_DAILY_LOSS:
            curve.append(eq); continue

        if not pos:
            sc = score_signal(df4.iloc[:i+1], df1[df1.index <= t])
            if sc["filtered"] or sc["action"] == "HOLD":
                curve.append(eq); continue
            a = r["atr"]
            if pd.isna(a) or a <= 0: curve.append(eq); continue
            side = sc["action"]; entry = cl
            if side == "BUY":
                sl = entry - SL_ATR_MULT * a; risk = entry - sl; tp = entry + TP_R_MULT * risk
            else:
                sl = entry + SL_ATR_MULT * a; risk = sl - entry; tp = entry - TP_R_MULT * risk
            if risk <= 0 or risk > entry * 0.10: curve.append(eq); continue
            size = (eq * RISK_TRADE) / risk
            if size * entry > eq * 0.95: size = (eq * 0.95) / entry
            pos = {"side": side, "entry": entry, "size": size, "sl": sl, "tp": tp,
                   "risk": risk, "trail_active": False}
        curve.append(eq)

    if not trades: return {"trades": 0}
    pnls = [t["pnl"] for t in trades]
    wins = [p for p in pnls if p > 0]; losses = [p for p in pnls if p <= 0]
    gp, gl = sum(wins), abs(sum(losses))
    peak = curve[0]; mdd = 0.0
    for e in curve:
        peak = max(peak, e)
        if peak > 0: mdd = max(mdd, (peak - e) / peak)
    return {
        "trades": len(trades), "wins": len(wins), "losses": len(losses),
        "win_rate": len(wins)/len(trades), "total_pnl": sum(pnls),
        "return_pct": (eq - CAPITAL)/CAPITAL, "max_dd": mdd,
        "pf": gp/gl if gl > 0 else None, "final_equity": eq,
    }


def main():
    print("="*70)
    print("🤖 ربات سیگنال‌دهی + Paper Trading خودکار — BTC/USDT")
    print("="*70)
    print(f"⏰ شروع: {datetime.now():%Y-%m-%d %H:%M:%S}\n")

    print("🔌 تست اتصال...")
    try:
        test = fetch_ohlcv(SYMBOL, "4h", 100)
        print(f"✅ قیمت آخر: {test['close'].iloc[-1]:,.2f} USDT")
    except Exception as e:
        print(f"❌ خطا: {e}"); return

    print("📥 دریافت داده 4h و 1h...")
    try:
        df_4h = fetch_ohlcv(SYMBOL, "4h", BARS_4H)
        df_1h = fetch_ohlcv(SYMBOL, "1h", BARS_1H)
    except Exception as e:
        print(f"❌ خطا: {e}"); return
    print(f"✅ داده 4h: {len(df_4h)} | 1h: {len(df_1h)}\n")

    # ---- Paper Trading ----
    df4 = add_ind(df_4h)
    df1 = add_ind(df_1h)
    state = paper_trading_tick(df4, df1)
    print_paper_report(state)

    # ---- خلاصه بک‌تست (یک‌بار) ----
    print("\n  📊 مقایسه با بک‌تست (برای مرجع):")
    res = backtest(df_4h, df_1h)
    if res["trades"] > 0:
        pf_s = "∞" if res["pf"] is None else f"{res['pf']:.2f}"
        print(f"     معاملات: {res['trades']} | برد: {res['win_rate']:.1%} | "
              f"بازده: {res['return_pct']:+.2%} | PF: {pf_s} | DD: {res['max_dd']:.2%}")
    else:
        print("     ⚪ معامله‌ای در بک‌تست انجام نشد")

    print(f"\n  📁 فایل‌ها:")
    print(f"     • وضعیت پوزیشن: {STATE_FILE}")
    print(f"     • تاریخچه معاملات: {TRADES_LOG}")
    print(f"     • سیگنال‌ها: {SIGNALS_LOG}")
    print("═"*68)


if __name__ == "__main__":
    main()