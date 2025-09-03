#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Backtest 25h — CONFIRM + EXP=2 + Stake porcentual (balance-evolutivo)
---------------------------------------------------------------------
Simula exactamente como el bot v3:
- Cruce EMA(9/21) + RSI/ATR/Slope + horario
- Confirmación 1 vela tras el cruce
- Expiración 2 velas (2m)
- Stake porcentual del balance con límites (min/cap)
- Mezcla señales de todos los símbolos en una sola línea de tiempo
- Usa balance PRACTICE actual como saldo inicial
- Exporta un CSV consolidado de la simulación

⚠️ Edu. Only. Solo PRACTICE para descargar velas.
"""

import os
import csv
import time
from datetime import datetime, UTC

# ====== CREDENCIALES (solo para descargar datos en PRACTICE) ======
EMAIL = "bohorquezvillamiljonathan@gmail.com"
PASSWORD = "Aknas!5.213sde"

# ====== CONFIG ======
SYMBOLS = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD"]

TIMEFRAME = 60
LOOKBACK = 1500        # ~25 horas (1m * 1500)
FAST_EMA = 9
SLOW_EMA = 21
RSI_PERIOD = 14
ATR_PERIOD = 14

# Thresholds (los “abiertos” que funcionaron mejor en CONFIRM+EXP=2)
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

# Payout fijo estimado (en real varía por símbolo/hora)
PAYOUT = 0.80
EXPIRATION_MIN = 2

# ====== STAKE / RIESGO (SIMULACIÓN) ======
# Modo de stake porcentual (igual que el bot v3)
STAKE_PCT           = 0.02   # 2% del balance actual
MIN_STAKE_ABS       = 1.0    # mínimo en USD
MAX_STAKE_PCT_CAP   = 0.05   # tope 5% del balance
MAX_STAKE_ABS       = 50.0   # tope duro en USD

# Si por cualquier motivo no se puede leer el balance de práctica,
# usa este fallback como saldo inicial:
FALLBACK_START_BALANCE = 8000.0

# ====== LOG A CSV ======
SAVE_CSV = True
CSV_DIR = "backtest_csv"
os.makedirs(CSV_DIR, exist_ok=True)

def run_csv_path():
    return os.path.join(
        CSV_DIR,
        f"BACKTEST_PCT_{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.csv"
    )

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

# ====== SEÑALES POR SÍMBOLO (con confirmación) ======
def generate_signals_for_symbol(iq, sym):
    """
    Devuelve una lista de señales ya filtradas y CONFIRMADAS:
    [
      {
        "ts": int, "time": iso, "symbol": str, "direction": "call"/"put",
        "entry": float, "exit": float, "rsi": float, "slope": float, "atr": float,
        "win": bool
      }, ...
    ]
    """
    o, h, l, c, ts = get_ohlc(iq, sym, TIMEFRAME, LOOKBACK)
    min_len = max(SLOW_EMA + 3, RSI_PERIOD + 3, ATR_PERIOD + 3)
    if len(c) < min_len:
        return []

    ema_fast = ema(c, FAST_EMA)
    ema_slow = ema(c, SLOW_EMA)
    rsi_vals = rsi(c, RSI_PERIOD)
    atr_vals = atr(h, l, c, ATR_PERIOD)
    sigs = last_crosses(ema_fast, ema_slow)

    out = []
    for sig in sigs:
        i = sig["i"]

        # Confirmación 1 vela
        confirm_idx = i + 1
        if confirm_idx >= len(c):
            continue
        if sig["signal"] == "call":
            if c[confirm_idx] <= c[i]:
                continue
        else:  # put
            if c[confirm_idx] >= c[i]:
                continue

        # Entrada en vela confirmada + expiración 2 velas
        i = confirm_idx
        j = i + EXPIRATION_MIN
        if j >= len(c):
            continue

        hour_utc = datetime.fromtimestamp(ts[i], UTC).hour
        if not (TRADE_UTC_START <= hour_utc < TRADE_UTC_END):
            continue

        rsi_i = rsi_vals[i] if i < len(rsi_vals) else None
        atr_i = atr_vals[i-1] if (i-1) < len(atr_vals) and i > 0 else None
        slope = ema_slope(ema_slow[:i+1], lookback=3)

        atr_min   = ATR_MIN_BY_SYMBOL.get(sym, 0.00025)
        slope_min = SLOPE_MIN_BY_SYMBOL.get(sym, 0.00003)

        ok = True
        if sig["signal"] == "call":
            if rsi_i is None or rsi_i <= RSI_HIGH: ok = False
            if slope < slope_min: ok = False
        else:
            if rsi_i is None or rsi_i >= RSI_LOW: ok = False
            if -slope < slope_min: ok = False
        if atr_i is None or atr_i < atr_min: ok = False
        if not ok:
            continue

        entry = c[i]
        exit_ = c[j]
        win = (exit_ > entry) if sig["signal"] == "call" else (exit_ < entry)

        out.append({
            "ts": ts[i],
            "time": datetime.fromtimestamp(ts[i], UTC).isoformat(),
            "symbol": sym,
            "direction": sig["signal"],
            "entry": entry,
            "exit": exit_,
            "rsi": round(rsi_i, 2) if rsi_i is not None else None,
            "slope": slope,
            "atr": atr_i,
            "win": win
        })

    return out

# ====== STAKE HELPERS (igual lógica que el bot v3) ======
def compute_stake_from_balance(balance):
    raw = float(balance) * float(STAKE_PCT)
    cap_pct = float(balance) * float(MAX_STAKE_PCT_CAP)
    capped = min(raw, cap_pct, MAX_STAKE_ABS)
    stake = max(MIN_STAKE_ABS, capped)
    return round(stake, 2)

# ====== CSV ======
def write_csv_header(path):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([
            "time_utc","symbol","direction","entry","exit","rsi","slope","atr",
            "stake","profit","balance_after","win"
        ])

def append_csv_row(path, row):
    with open(path, "a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(row)

# ====== MAIN ======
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

    # Saldo inicial (PRACTICE). Si falla, fallback.
    try:
        start_balance = iq.get_balance_v2() if hasattr(iq, "get_balance_v2") else iq.get_balance()
        if start_balance is None:
            start_balance = FALLBACK_START_BALANCE
    except Exception:
        start_balance = FALLBACK_START_BALANCE

    print(f"[*] Balance inicial (sim): {start_balance:.2f} USD")

    # 1) Generar señales por símbolo (confirmadas + filtradas)
    all_signals = []
    per_symbol_counts = {s: {"n":0} for s in SYMBOLS}

    for sym in SYMBOLS:
        print(f"[*] Generando señales {sym} (últimas {LOOKBACK} velas 1m)...")
        sigs = generate_signals_for_symbol(iq, sym)
        per_symbol_counts[sym]["n"] = len(sigs)
        all_signals.extend(sigs)

    # 2) Mezclar en orden temporal (como en real)
    all_signals.sort(key=lambda x: x["ts"])

    # 3) Simular evolución del balance con stake porcentual
    balance = float(start_balance)
    wins = 0
    losses = 0

    per_symbol_wl = {s: {"W":0,"L":0,"PnL":0.0} for s in SYMBOLS}

    csv_path = run_csv_path()
    if SAVE_CSV:
        write_csv_header(csv_path)

    for s in all_signals:
        stake = compute_stake_from_balance(balance)
        profit = (stake * PAYOUT) if s["win"] else (-stake)
        balance += profit

        if s["win"]:
            wins += 1
            per_symbol_wl[s["symbol"]]["W"] += 1
        else:
            losses += 1
            per_symbol_wl[s["symbol"]]["L"] += 1

        per_symbol_wl[s["symbol"]]["PnL"] += profit

        if SAVE_CSV:
            append_csv_row(csv_path, [
                s["time"], s["symbol"], s["direction"].upper(),
                f"{s['entry']:.5f}", f"{s['exit']:.5f}",
                s["rsi"], f"{s['slope']:.5f}", f"{s['atr']:.5f}" if s["atr"] is not None else None,
                f"{stake:.2f}", f"{profit:+.2f}", f"{balance:.2f}", "W" if s["win"] else "L"
            ])

    # 4) Resumen
    total_trades = wins + losses
    pnl_total = balance - start_balance

    print("\n====== RESUMEN 25h (stake porcentual) ======")
    print(f"Trades: {total_trades} | W={wins}  L={losses}")
    print(f"Balance inicial: {start_balance:.2f}  →  Balance final: {balance:.2f}")
    print(f"PNL total: {pnl_total:+.2f} USD")
    print("\nPor símbolo:")
    for sym in SYMBOLS:
        W = per_symbol_wl[sym]["W"]
        L = per_symbol_wl[sym]["L"]
        P = per_symbol_wl[sym]["PnL"]
        N = per_symbol_counts[sym]["n"]
        print(f"  - {sym}: señales={N}, W={W}, L={L}, PnL={P:+.2f}")

    if SAVE_CSV:
        print(f"\n↳ CSV consolidado: {csv_path}")

    try:
        iq.close()
    except Exception:
        pass


if __name__ == "__main__":
    main()
