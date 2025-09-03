#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
EURUSD — Extracción 5m desde 2025-08-18 y KPIs diarios para modelo 5m
---------------------------------------------------------------------
- Descarga velas 5m de EURUSD desde 2025-08-18 00:00:00 UTC hasta ahora.
- CSV de velas.
- KPIs por día (tendencia, volatilidad, momentum/mean-reversion, sesiones).
- Mini backtest intradía EMA(9/21)+confirmación, expiración 1 y 2 velas.

Requisitos:
    pip install iqoptionapi python-dateutil

Credenciales:
    Exporta estas variables antes de correr:
      set IQ_EMAIL="tu_email"
      set IQ_PASSWORD="tu_password"
    (en Linux/macOS usa 'export' en lugar de 'set')
"""

import os
import csv
import time
import math
import statistics as stats
from datetime import datetime, timezone, timedelta
from collections import defaultdict

START_ISO_UTC = "2025-08-18 00:00:00"
SYMBOL = "EURUSD"
TIMEFRAME = 300  # 5 minutos
CSV_DIR = "eurusd_data"
os.makedirs(CSV_DIR, exist_ok=True)

EMAIL = os.getenv("IQ_EMAIL") or ""
PASSWORD = os.getenv("IQ_PASSWORD") or ""

# ------------------- Helpers de tiempo -------------------

def to_utc_ts(iso_str):
    dt = datetime.strptime(iso_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return int(dt.timestamp())

def ts_to_iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

START_TS = to_utc_ts(START_ISO_UTC)
NOW_TS = int(datetime.now(timezone.utc).timestamp())

# ------------------- Indicadores -------------------

def ema(values, period):
    if period <= 0 or not values:
        return []
    k = 2 / (period + 1.0)
    out = []
    prev = None
    for i, v in enumerate(values):
        prev = v if i == 0 else (v * k + prev * (1 - k))
        out.append(prev)
    return out

def atr(high, low, close, period=14):
    if len(close) < period + 1:
        return []
    trs = []
    for i in range(1, len(close)):
        tr = max(
            high[i] - low[i],
            abs(high[i] - close[i-1]),
            abs(low[i] - close[i-1])
        )
        trs.append(tr)
    return ema(trs, period)

def percentile(p, arr):
    if not arr:
        return None
    a = sorted(arr)
    k = (len(a)-1) * (p/100)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return a[int(k)]
    return a[f] + (a[c]-a[f]) * (k-f)

def ema_slope(series, lookback=3):
    if len(series) <= lookback:
        return 0.0
    return series[-1] - series[-1 - lookback]

# Cruces EMA(9/21) + confirmación 1 vela
def ema_signals(closes, times, fast=9, slow=21, confirm=1):
    if len(closes) < slow + confirm + 2:
        return []

    ef = ema(closes, fast)
    es = ema(closes, slow)
    sigs = []
    for i in range(1, len(closes) - confirm):
        f_prev, f_now = ef[i-1], ef[i]
        s_prev, s_now = es[i-1], es[i]
        direction = None
        if f_prev <= s_prev and f_now > s_now:
            direction = "call"
        elif f_prev >= s_prev and f_now < s_now:
            direction = "put"
        if not direction:
            continue

        ci = i + confirm
        if ci >= len(closes):
            continue
        # Confirmación: cuerpo a favor
        if direction == "call" and closes[ci] <= closes[i]:
            continue
        if direction == "put" and closes[ci] >= closes[i]:
            continue

        sigs.append({"idx": ci, "ts": times[ci], "dir": direction})
    return sigs

def mini_backtest_day(closes, times, exp_bars=1):
    """
    Backtest intradía:
      - Señales: EMA(9/21)+confirmación 1 vela (en 5m)
      - Expiración: exp_bars (1=5m, 2=10m)
    Devuelve: dict con n, wins, wr, mejores_horas (top3 por WR si hay datos).
    """
    sigs = ema_signals(closes, times, fast=9, slow=21, confirm=1)
    wins = 0
    per_hour = defaultdict(lambda: {"n": 0, "w": 0})
    for s in sigs:
        i = s["idx"]
        j = i + exp_bars
        if j >= len(closes):
            continue
        entry = closes[i]
        exit_ = closes[j]
        win = (exit_ > entry) if s["dir"] == "call" else (exit_ < entry)
        wins += 1 if win else 0
        hour_utc = datetime.fromtimestamp(times[i], tz=timezone.utc).hour
        per_hour[hour_utc]["n"] += 1
        per_hour[hour_utc]["w"] += 1 if win else 0

    n = len(sigs)
    wr = (wins / n) if n > 0 else 0.0
    # mejores horas por tasa de acierto, mínimo 3 señales para considerar
    ranking = []
    for h, x in per_hour.items():
        if x["n"] >= 3:
            ranking.append((h, x["w"] / x["n"], x["n"]))
    ranking.sort(key=lambda t: t[1], reverse=True)
    top3 = ranking[:3]
    return {"n": n, "wins": wins, "wr": wr, "top_hours": top3}

# ------------------- IQ Option: descarga de velas -------------------

def get_candles_since(iq, symbol, timeframe, start_ts, end_ts=None):
    """
    Descarga hacia atrás con get_candles (máx 1000 por batch),
    hasta cubrir start_ts (UTC).
    """
    end_from_time = int(end_ts or time.time())
    out = []
    while True:
        batch = iq.get_candles(symbol, timeframe, 1000, end_from_time)
        if not batch:
            break
        batch = sorted(batch, key=lambda x: x["from"])  # asc
        out = batch + out
        first_ts = batch[0]["from"]
        if first_ts <= start_ts:
            break
        end_from_time = first_ts - 1
        # cortes de seguridad para no ciclarnos
        if len(out) > 200000:
            break
        time.sleep(0.2)  # ser amable con la API
    # recorta estrictamente al rango solicitado
    out = [b for b in out if b["from"] >= start_ts]
    return out

# ------------------- KPIs diarios -------------------

def day_key(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")

def session_of(ts):
    hour = datetime.fromtimestamp(ts, tz=timezone.utc).hour
    # Sesiones amplias (UTC):
    # Londres: 07–16 | Nueva York: 12–21
    if 7 <= hour < 16:
        return "London"
    if 12 <= hour < 21:
        return "NewYork"
    return "Other"

def compute_daily_insights(candles):
    """
    candles: lista de dicts IQOption {from, open, close, min, max}
    Devuelve: lista de dicts con KPIs por día.
    """
    by_day = defaultdict(list)
    for c in candles:
        by_day[day_key(c["from"])].append(c)

    results = []

    for d, arr in sorted(by_day.items(), key=lambda x: x[0]):
        arr = sorted(arr, key=lambda x: x["from"])
        t = [c["from"] for c in arr]
        o = [c["open"] for c in arr]
        h = [c["max"]  for c in arr]
        l = [c["min"]  for c in arr]
        c_ = [c["close"] for c in arr]

        # Volatilidad
        ranges = [h[i] - l[i] for i in range(len(arr))]
        atr14 = atr(h, l, c_, period=14)
        atr14_vals = atr14[-len(ranges):] if atr14 else []
        atr_mean = stats.mean(atr14_vals) if atr14_vals else None

        # Tendencia: pendiente EMA20 diaria (últimos 4 pasos ~ 20 min)
        ema20 = ema(c_, 20)
        trend_slope = ema_slope(ema20, lookback=4) if ema20 else 0.0
        trend_bias = "UP" if trend_slope > 0 else "DOWN" if trend_slope < 0 else "FLAT"

        # Momentum: vela “fuerte” (cuerpo > 1.5x mediana); ¿continúa próxima?
        bodies = [abs(c_[i] - o[i]) for i in range(len(arr))]
        body_med = stats.median(bodies) if bodies else 0.0
        cont_hits = 0
        cont_tot = 0
        for i in range(len(arr)-1):
            body = c_[i] - o[i]
            if abs(body) >= 1.5 * body_med and body_med > 0:
                cont_tot += 1
                cont = (c_[i+1] > c_[i]) if body > 0 else (c_[i+1] < c_[i])
                cont_hits += 1 if cont else 0
        cont_rate = (cont_hits / cont_tot) if cont_tot > 0 else None

        # Mean reversion: desvío > 1 ATR y retorno a EMA20 en ≤3 velas
        ema20_full = ema(c_, 20)
        mr_hits = 0
        mr_tot = 0
        if atr14_vals and ema20_full and len(ema20_full) == len(c_):
            for i in range(1, len(c_)):
                if i-1 >= len(atr14_vals):
                    continue
                dev = abs(c_[i] - ema20_full[i])
                atr1 = atr14_vals[i-1] if i-1 < len(atr14_vals) else None
                if atr1 and dev > atr1:
                    mr_tot += 1
                    returned = False
                    for k in range(1, 4):
                        j = i + k
                        if j >= len(c_):
                            break
                        if abs(c_[j] - ema20_full[j]) <= 0.25 * atr1:
                            returned = True
                            break
                    mr_hits += 1 if returned else 0
        mr_rate = (mr_hits / mr_tot) if mr_tot > 0 else None

        # Breakouts Donchian(20)
        don_breakouts = 0
        window = 20
        for i in range(window, len(arr)):
            hh = max(h[i-window:i])
            ll = min(l[i-window:i])
            if c_[i] > hh or c_[i] < ll:
                don_breakouts += 1

        # Sesiones
        ses_ranges = defaultdict(list)
        ses_hits_1 = defaultdict(lambda: {"n": 0, "w": 0})
        ses_hits_2 = defaultdict(lambda: {"n": 0, "w": 0})
        for i in range(len(arr)):
            ses_ranges[session_of(t[i])].append(ranges[i])

        # Mini backtests (1 y 2 velas)
        mb1 = mini_backtest_day(c_, t, exp_bars=1)
        mb2 = mini_backtest_day(c_, t, exp_bars=2)

        # Hit rate por sesión (usando señales del día)
        # Tomamos las señales de mini_backtest_day y contabilizamos por hora-sesión.
        def session_hits(exp_bars):
            sigs = ema_signals(c_, t, 9, 21, 1)
            sess = defaultdict(lambda: {"n": 0, "w": 0})
            for s in sigs:
                i = s["idx"]
                j = i + exp_bars
                if j >= len(c_):
                    continue
                win = (c_[j] > c_[i]) if s["dir"] == "call" else (c_[j] < c_[i])
                sess[session_of(t[i])]["n"] += 1
                sess[session_of(t[i])]["w"] += 1 if win else 0
            out = {}
            for k, v in sess.items():
                out[k] = (v["w"] / v["n"]) if v["n"] > 0 else None
            return out

        ses_wr_1 = session_hits(1)
        ses_wr_2 = session_hits(2)

        # Ensamble de KPIs
        row = {
            "date_utc": d,
            "n_candles": len(arr),
            "trend_bias": trend_bias,
            "trend_slope": round(trend_slope, 6),
            "atr14_mean": round(atr_mean, 6) if atr_mean else None,
            "range_p25": round(percentile(25, ranges), 6) if ranges else None,
            "range_p50": round(percentile(50, ranges), 6) if ranges else None,
            "range_p75": round(percentile(75, ranges), 6) if ranges else None,
            "donchian20_breakouts": don_breakouts,
            "momentum_cont_rate": round(cont_rate, 4) if cont_rate is not None else None,
            "mean_reversion_rate": round(mr_rate, 4) if mr_rate is not None else None,
            "miniBT_5m_n": mb1["n"],
            "miniBT_5m_wr": round(mb1["wr"], 4) if mb1["n"]>0 else None,
            "miniBT_10m_n": mb2["n"],
            "miniBT_10m_wr": round(mb2["wr"], 4) if mb2["n"]>0 else None,
            "top_hours_5m": ";".join([f"{h}:{round(wr*100):02d}% (n={n})" for h,wr,n in mb1["top_hours"]]) if mb1["top_hours"] else "",
            "London_ATR_mean": round(stats.mean(ses_ranges["London"]), 6) if ses_ranges["London"] else None,
            "NewYork_ATR_mean": round(stats.mean(ses_ranges["NewYork"]), 6) if ses_ranges["NewYork"] else None,
            "London_WR_5m": round(ses_wr_1.get("London", 0), 4) if ses_wr_1.get("London") is not None else None,
            "NewYork_WR_5m": round(ses_wr_1.get("NewYork", 0), 4) if ses_wr_1.get("NewYork") is not None else None,
            "London_WR_10m": round(ses_wr_2.get("London", 0), 4) if ses_wr_2.get("London") is not None else None,
            "NewYork_WR_10m": round(ses_wr_2.get("NewYork", 0), 4) if ses_wr_2.get("NewYork") is not None else None,
        }
        results.append(row)

    return results

# ------------------- CSV -------------------

def save_candles_csv(path, candles):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["time_utc","timestamp","open","high","low","close"])
        for c in candles:
            w.writerow([ts_to_iso(c["from"]), c["from"], c["open"], c["max"], c["min"], c["close"]])

def save_daily_summary_csv(path, rows):
    fieldnames = [
        "date_utc","n_candles","trend_bias","trend_slope",
        "atr14_mean","range_p25","range_p50","range_p75",
        "donchian20_breakouts","momentum_cont_rate","mean_reversion_rate",
        "miniBT_5m_n","miniBT_5m_wr","miniBT_10m_n","miniBT_10m_wr",
        "top_hours_5m",
        "London_ATR_mean","NewYork_ATR_mean","London_WR_5m","NewYork_WR_5m","London_WR_10m","NewYork_WR_10m"
    ]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow(r)

# ------------------- Main -------------------

def main():
    try:
        from iqoptionapi.stable_api import IQ_Option
    except Exception as e:
        print("Instala primero la librería iqoptionapi (pip install iqoptionapi).")
        raise

    if not EMAIL or not PASSWORD:
        raise RuntimeError("Configura IQ_EMAIL e IQ_PASSWORD en variables de entorno.")

    print("[*] Conectando a IQ Option (PRACTICE)…")
    iq = IQ_Option(EMAIL, PASSWORD)
    iq.connect()
    iq.change_balance("PRACTICE")

    print(f"[*] Descargando EURUSD 5m desde {START_ISO_UTC} UTC hasta ahora…")
    candles = get_candles_since(iq, SYMBOL, TIMEFRAME, START_TS, NOW_TS)
    if not candles:
        raise RuntimeError("No se obtuvieron velas. Verifica credenciales y símbolo.")

    # Guarda CSV de velas
    candles_csv = os.path.join(CSV_DIR, f"eurusd_5m_{datetime.utcnow().strftime('%Y%m%dT%H%M%SZ')}.csv")
    save_candles_csv(candles_csv, candles)
    print(f"[✓] CSV de velas: {candles_csv}")

    # KPIs diarios
    daily = compute_daily_insights(candles)
    daily_csv = os.path.join(CSV_DIR, "eurusd_daily_summary.csv")
    save_daily_summary_csv(daily_csv, daily)
    print(f"[✓] CSV de KPIs diarios: {daily_csv}\n")

    # Resumen “accionable” por día
    print("====== INSIGHTS DIARIOS (lo más valioso) ======")
    for r in daily:
        date = r["date_utc"]
        bias = r["trend_bias"]
        wr5  = r["miniBT_5m_wr"]
        wr10 = r["miniBT_10m_wr"]
        atrm = r["atr14_mean"]
        cont = r["momentum_cont_rate"]
        mrev = r["mean_reversion_rate"]
        top  = r["top_hours_5m"]
        lon_wr5 = r["London_WR_5m"]
        ny_wr5  = r["NewYork_WR_5m"]

        msg = [
            f"{date} | Tendencia: {bias}",
            f"ATR14≈{atrm:.5f}" if atrm else "ATR14=N/A",
            f"WR 5m={wr5:.2%}" if wr5 is not None else "WR 5m=N/A",
            f"WR 10m={wr10:.2%}" if wr10 is not None else "WR 10m=N/A",
            f"Momentum→continuación={cont:.2%}" if cont is not None else "Momentum→continuación=N/A",
            f"MeanReversion={mrev:.2%}" if mrev is not None else "MeanReversion=N/A",
            f"Horas top (5m): {top}" if top else "Horas top (5m): N/A",
            f"London WR5m={lon_wr5:.2%}" if lon_wr5 is not None else "London WR5m=N/A",
            f"NY WR5m={ny_wr5:.2%}" if ny_wr5 is not None else "NY WR5m=N/A",
        ]
        print(" - " + " | ".join(msg))

    try:
        iq.close()
    except Exception:
        pass

if __name__ == "__main__":
    main()
