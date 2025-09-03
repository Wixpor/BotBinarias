#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Backtest con filtros — v3 CONFIRM + EXP=2
-----------------------------------------
- Igual base de filtros (RSI/ATR/Slope/horario)
- AÑADE confirmación de 1 vela después del cruce
- Cambia expiración a 2 velas (2m) para dar margen
- Exporta CSV por símbolo
"""

import time
import csv
import os
from datetime import datetime, UTC

# ====== CREDENCIALES (solo para descargar datos en PRACTICE) ======
EMAIL = "bohorquezvillamiljonathan@gmail.com"
PASSWORD = "Aknas!5.213sde"

# ====== CONFIG ======
SYMBOLS = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD"]

TIMEFRAME = 60
LOOKBACK = 1500
FAST_EMA = 9
SLOW_EMA = 21
RSI_PERIOD = 14
ATR_PERIOD = 14

# Usamos los thresholds previos (más abiertos) para no matar señales:
RSI_LOW  = 48.0
RSI_HIGH = 52.0

ATR_MIN_BY_SYMBOL = {
    "EURUSD": 0.00025,
    "GBPUSD": 0.00030,
    "USDJPY": 0.02000,
    "AUDUSD": 0.00018,
    "USDCAD": 0.00022,
}
SLOPE_MIN_BY_SYMBOL = {
    "EURUSD": 0.00003,
    "GBPUSD": 0.00004,
    "USDJPY": 0.00300,
    "AUDUSD": 0.000025,
    "USDCAD": 0.000025,
}

TRADE_UTC_START = 6
TRADE_UTC_END   = 21

STAKE = 2.0
PAYOUT = 0.80
EXPIRATION_MIN = 2        # ← 2 velas (2 minutos)

SHOW_LAST_SIGNALS = 10
SAVE_CSV = True
CSV_DIR = "backtest_csv"


# ====== INDICADORES ======
def ema(values, period):
    if period <= 0 or not values:
        return []
    k = 2 / (period + 1.0)
    out, prev = [], None
    for i, v in enumerate(values):
        prev = v if i == 0 else v * k + prev * (1 - k)
        out.append(prev)
    return out

def rsi(values, period):
    if len(values) < period + 1:
        return []
    gains, losses = [], []
    for i in range(1, period + 1):
        chg = values[i] - values[i-1]
        gains.append(max(chg, 0.0))
        losses.append(abs(min(chg, 0.0)))
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    out = [None] * period
    rs = (avg_gain / avg_loss) if avg_loss != 0 else float('inf')
    out.append(100 - (100 / (1 + rs)))
    for i in range(period + 1, len(values)):
        chg = values[i] - values[i-1]
        gain = max(chg, 0.0)
        loss = abs(min(chg, 0.0))
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        rs = (avg_gain / avg_loss) if avg_loss != 0 else float('inf')
        out.append(100 - (100 / (1 + rs)))
    return out

def atr(highs, lows, closes, period):
    if len(closes) < period + 1:
        return []
    trs = []
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i-1]),
            abs(lows[i] - closes[i-1])
        )
        trs.append(tr)
    return ema(trs, period)

def ema_slope(series, lookback=3):
    if len(series) <= lookback:
        return 0.0
    return series[-1] - series[-1 - lookback]

def last_crosses(fast, slow):
    sigs = []
    for i in range(1, len(fast)):
        f_prev, f_now = fast[i-1], fast[i]
        s_prev, s_now = slow[i-1], slow[i]
        if f_prev <= s_prev and f_now > s_now:
            sigs.append({"i": i, "signal": "call"})
        elif f_prev >= s_prev and f_now < s_now:
            sigs.append({"i": i, "signal": "put"})
    return sigs


# ====== DATA ======
def get_ohlc(iq, sym, timeframe, count):
    end_from_time = int(time.time())
    o = []; h = []; l = []; c = []; t = []
    remaining = count
    while remaining > 0:
        batch = min(remaining, 1000)
        data = iq.get_candles(sym, timeframe, batch, end_from_time)
        if not data:
            break
        data = sorted(data, key=lambda x: x["from"])
        o = [d["open"]  for d in data] + o
        h = [d["max"]   for d in data] + h
        l = [d["min"]   for d in data] + l
        c = [d["close"] for d in data] + c
        t = [d["from"]  for d in data] + t
        end_from_time = int(data[0]["from"]) - 1
        remaining -= batch
    return o[-count:], h[-count:], l[-count:], c[-count:], t[-count:]


# ====== BACKTEST ======
def simulate_symbol(iq, sym):
    o, h, l, c, ts = get_ohlc(iq, sym, TIMEFRAME, LOOKBACK)
    if len(c) < max(SLOW_EMA + 2, RSI_PERIOD + 2, ATR_PERIOD + 2):
        return {"symbol": sym, "signals": [], "pnl": 0.0, "wins": 0, "losses": 0}

    ema_fast = ema(c, FAST_EMA)
    ema_slow = ema(c, SLOW_EMA)
    rsi_vals = rsi(c, RSI_PERIOD)
    atr_vals = atr(h, l, c, ATR_PERIOD)

    sigs = last_crosses(ema_fast, ema_slow)

    wins = losses = 0
    pnl = 0.0
    detailed = []

    for sig in sigs:
        i = sig["i"]

        # --- Confirmación de 1 vela tras el cruce ---
        confirm_idx = i + 1
        if confirm_idx >= len(c):
            break
        if sig["signal"] == "call":
            if c[confirm_idx] <= c[i]:
                continue
        elif sig["signal"] == "put":
            if c[confirm_idx] >= c[i]:
                continue

        # mover entrada a la vela confirmada
        i = confirm_idx
        j = i + EXPIRATION_MIN
        if j >= len(c):
            break

        hour_utc = datetime.fromtimestamp(ts[i], UTC).hour
        if not (TRADE_UTC_START <= hour_utc < TRADE_UTC_END):
            continue

        rsi_i = rsi_vals[i] if i < len(rsi_vals) else None
        atr_i = atr_vals[i-1] if (i-1) < len(atr_vals) and i > 0 else None
        slope = ema_slope(ema_slow[:i+1], lookback=3)

        atr_min = ATR_MIN_BY_SYMBOL.get(sym, 0.00025)
        slope_min = SLOPE_MIN_BY_SYMBOL.get(sym, 0.00003)

        ok = True
        if sig["signal"] == "call":
            if rsi_i is None or rsi_i <= RSI_HIGH: ok = False
            if slope < slope_min: ok = False
        elif sig["signal"] == "put":
            if rsi_i is None or rsi_i >= RSI_LOW: ok = False
            if -slope < slope_min: ok = False

        if atr_i is None or atr_i < atr_min: ok = False
        if not ok:
            continue

        entry = c[i]
        exit_ = c[j]
        win = (exit_ > entry) if sig["signal"] == "call" else (exit_ < entry)
        result = +STAKE * PAYOUT if win else -STAKE
        pnl += result
        wins += 1 if win else 0
        losses += 0 if win else 1

        detailed.append({
            "time": datetime.fromtimestamp(ts[i], UTC).isoformat(),
            "signal": sig["signal"].upper(),
            "entry": entry,
            "exit": exit_,
            "rsi": round(rsi_i, 2) if rsi_i is not None else None,
            "slope": slope,
            "atr": atr_i,
            "result": result
        })

    return {"symbol": sym, "signals": detailed, "pnl": pnl, "wins": wins, "losses": losses}


def write_csv(symbol, signals):
    if not SAVE_CSV or not signals:
        return
    os.makedirs(CSV_DIR, exist_ok=True)
    fname = os.path.join(CSV_DIR, f"{symbol}_signals_{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.csv")
    with open(fname, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["time_utc", "symbol", "signal", "entry", "exit", "rsi", "slope", "atr", "result"])
        for s in signals:
            w.writerow([
                s["time"], symbol, s["signal"], f"{s['entry']:.5f}", f"{s['exit']:.5f}",
                s["rsi"], f"{s['slope']:.5f}", f"{s['atr']:.5f}" if s["atr"] is not None else None,
                f"{s['result']:+.2f}"
            ])
    print(f"    ↳ CSV guardado: {fname}")


def main():
    try:
        from iqoptionapi.stable_api import IQ_Option
    except Exception:
        print("Instala iqoptionapi (pip install .) antes de ejecutar este backtest.")
        raise

    iq = IQ_Option(EMAIL, PASSWORD)
    print("[*] Conectando...")
    iq.connect()
    iq.change_balance("PRACTICE")

    total_pnl = 0.0
    total_w = total_l = 0

    for sym in SYMBOLS:
        print(f"[*] Backtesteando {sym} (últimas {LOOKBACK} velas 1m) con CONFIRM+EXP=2...")
        r = simulate_symbol(iq, sym)
        total_pnl += r["pnl"]
        total_w += r["wins"]
        total_l += r["losses"]

        print(f"    {sym}: señales válidas={len(r['signals'])}, W={r['wins']}, L={r['losses']}, PnL={r['pnl']:+.2f}")
        for row in r["signals"][-SHOW_LAST_SIGNALS:]:
            print(f"      • {row['time']} | {sym} {row['signal']} | entry={row['entry']:.5f} -> exit={row['exit']:.5f} | "
                  f"RSI={row['rsi']} | slope={row['slope']:.5f} | ATR={row['atr']:.5f} | {row['result']:+.2f}")

        write_csv(sym, r["signals"])

    print(f"\n[*] Resumen total: W={total_w}, L={total_l}, PnL={total_pnl:+.2f}")
    try:
        iq.close()
    except:
        pass


if __name__ == "__main__":
    main()
