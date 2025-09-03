
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
ETL de features por vela (EURUSD, 5m) + etiquetas y_5m / y_10m
----------------------------------------------------------------
- Descarga velas 5m desde una fecha de inicio (UTC).
- Calcula indicadores y contexto por vela.
- Genera etiquetas: subida a 5m y 10m.
- Guarda CSV listo para modelar.

Requisitos:
    pip install iqoptionapi python-dateutil pandas

Credenciales (variables de entorno):
    IQ_EMAIL, IQ_PASSWORD

Uso:
    python etl_eurusd_features.py --start "2025-08-18 00:00:00" --out data/features_eurusd_5m.csv
"""

import os
import time
import math
import argparse
import statistics as stats
from datetime import datetime, timezone, UTC
from collections import defaultdict

import pandas as pd

# ------------------- Parámetros por defecto -------------------
DEFAULT_START_ISO_UTC = "2025-08-18 00:00:00"
SYMBOL = "EURUSD"
TIMEFRAME = 300  # 5 minutos

# ------------------- Utilidades de tiempo -------------------
def to_utc_ts(iso_str):
    dt = datetime.strptime(iso_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return int(dt.timestamp())

def ts_to_iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

# ------------------- Indicadores -------------------
def ema(values, period):
    if period <= 0 or not values:
        return [None] * len(values)
    k = 2 / (period + 1.0)
    out, prev = [], None
    for i, v in enumerate(values):
        if v is None:
            # si hay None, repite el último valor válido para no romper
            v = prev if prev is not None else 0.0
        prev = v if i == 0 and prev is None else (v * k + prev * (1 - k))
        out.append(prev)
    return out

def rsi(values, period=14):
    v = list(values)
    n = len(v)
    out = [None]*n
    if n < period + 1:
        return out
    gains, losses = [], []
    for i in range(1, period + 1):
        chg = v[i] - v[i-1]
        gains.append(max(chg, 0.0))
        losses.append(abs(min(chg, 0.0)))
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    rs = (avg_gain / avg_loss) if avg_loss != 0 else float('inf')
    out[period] = 100 - (100 / (1 + rs))
    for i in range(period + 1, n):
        chg = v[i] - v[i-1]
        gain = max(chg, 0.0)
        loss = abs(min(chg, 0.0))
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        rs = (avg_gain / avg_loss) if avg_loss != 0 else float('inf')
        out[i] = 100 - (100 / (1 + rs))
    return out

def atr(high, low, close, period=14):
    n = len(close)
    if n < period + 1:
        return [None] * n
    trs = []
    for i in range(1, n):
        tr = max(
            high[i] - low[i],
            abs(high[i] - close[i-1]),
            abs(low[i] - close[i-1])
        )
        trs.append(tr)
    em = ema(trs, period)  # len = n-1, sin None internos
    return [None] + em     # anteponemos None para que len == n

def donchian_breakout(close, high, low, window=20):
    """
    Devuelve lista binaria: 1 si c[i] rompe HH/LL de las últimas 'window' velas previas.
    """
    n = len(close)
    out = [0]*n
    for i in range(window, n):
        hh = max(high[i-window:i])
        ll = min(low[i-window:i])
        if close[i] > hh or close[i] < ll:
            out[i] = 1
    return out

def ema_slope(series, lookback=3):
    if series is None or len(series) <= lookback:
        return [None]*len(series)
    out = [None]*len(series)
    for i in range(lookback, len(series)):
        out[i] = series[i] - series[i - lookback]
    return out

def dist_to(series_a, series_b):
    """
    Distancia absoluta entre dos series (a y b). None si falta dato.
    """
    out = []
    for a, b in zip(series_a, series_b):
        if a is None or b is None:
            out.append(None)
        else:
            out.append(abs(a - b))
    return out

def safe_div(a, b):
    if a is None or b in (None, 0):
        return None
    return a / b

# ------------------- Contexto temporal -------------------
def session_of(ts):
    hour = datetime.fromtimestamp(ts, tz=timezone.utc).hour
    # Sesiones amplias (UTC)
    if 7 <= hour < 16:
        return "London"
    if 12 <= hour < 21:
        return "NewYork"
    return "Other"

def is_weekend(ts):
    # 5 = Saturday, 6 = Sunday
    return datetime.fromtimestamp(ts, tz=timezone.utc).weekday() >= 5

# ------------------- IQ Option -------------------
def get_candles_since(iq, symbol, timeframe, start_ts, end_ts=None):
    end_from_time = int(end_ts or time.time())
    out = []
    while True:
        batch = iq.get_candles(symbol, timeframe, 1000, end_from_time)
        if not batch:
            break
        batch = sorted(batch, key=lambda x: x["from"])
        out = batch + out
        first_ts = batch[0]["from"]
        if first_ts <= start_ts:
            break
        end_from_time = first_ts - 1
        if len(out) > 400000:
            break
        time.sleep(0.2)
    out = [b for b in out if b["from"] >= start_ts]
    return out

# ------------------- ETIQUETAS -------------------
def future_move_label(closes, horizon=1):
    """
    y=1 si close[t+h] > close[t], y=0 si close[t+h] < close[t], None si empate o fuera de rango.
    """
    n = len(closes)
    out = [None]*n
    for i in range(n):
        j = i + horizon
        if j >= n:
            out[i] = None
            continue
        if closes[j] > closes[i]:
            out[i] = 1
        elif closes[j] < closes[i]:
            out[i] = 0
        else:
            out[i] = None
    return out

# ------------------- MAIN ETL -------------------
def build_features_df(candles, drop_weekends=True):
    # Ordena y extrae columnas
    arr = sorted(candles, key=lambda x: x["from"])
    ts = [c["from"] for c in arr]
    o = [c["open"] for c in arr]
    h = [c["max"]  for c in arr]
    l = [c["min"]  for c in arr]
    c_ = [c["close"] for c in arr]

    if drop_weekends:
        keep = [not is_weekend(t) for t in ts]
        ts = [t for t,k in zip(ts, keep) if k]
        o  = [v for v,k in zip(o, keep) if k]
        h  = [v for v,k in zip(h, keep) if k]
        l  = [v for v,k in zip(l, keep) if k]
        c_ = [v for v,k in zip(c_, keep) if k]

    # Indicadores
    ema20 = ema(c_, 20)
    ema50 = ema(c_, 50)
    ema20_s = ema_slope(ema20, lookback=3)
    rsi14 = rsi(c_, 14)
    atr14 = atr(h, l, c_, 14)
    d_break = donchian_breakout(c_, h, l, window=20)

    # Distancia a media en ATRs
    dist_price_ema20 = dist_to(c_, ema20)
    dist_in_atr = [safe_div(d, a) for d, a in zip(dist_price_ema20, atr14)]

    # Contexto
    hours = [datetime.fromtimestamp(t, tz=timezone.utc).hour for t in ts]
    dows  = [datetime.fromtimestamp(t, tz=timezone.utc).weekday() for t in ts]
    sess  = [session_of(t) for t in ts]

    # Etiquetas: 1 vela (5m) y 2 velas (10m)
    y_5m  = future_move_label(c_, horizon=1)
    y_10m = future_move_label(c_, horizon=2)

    df = pd.DataFrame({
        "time_utc": [ts_to_iso(t) for t in ts],
        "timestamp": ts,
        "open": o, "high": h, "low": l, "close": c_,
        "ema20": ema20, "ema50": ema50,
        "ema20_slope": ema20_s,
        "rsi14": rsi14, "atr14": atr14,
        "dist_to_ema20_in_atr": dist_in_atr,
        "donchian20_breakout": d_break,
        "hour_utc": hours, "dow": dows, "session": sess,
        "y_5m": y_5m, "y_10m": y_10m,
    })

    # Elimina filas sin etiquetas o sin indicadores clave
    df = df.dropna(subset=["y_5m", "y_10m", "atr14", "ema20", "ema20_slope"]).reset_index(drop=True)
    return df

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=str, default=DEFAULT_START_ISO_UTC, help='Fecha inicio UTC "YYYY-MM-DD HH:MM:SS"')
    parser.add_argument("--out", type=str, default="data/features_eurusd_5m.csv", help="Ruta CSV de salida")
    parser.add_argument("--keep-weekends", action="store_true", help="Conservar velas de fin de semana/OTC")
    args = parser.parse_args()

    EMAIL = os.getenv("IQ_EMAIL") or ""
    PASSWORD = os.getenv("IQ_PASSWORD") or ""
    if not EMAIL or not PASSWORD:
        raise RuntimeError("Configura IQ_EMAIL e IQ_PASSWORD en variables de entorno.")

    try:
        from iqoptionapi.stable_api import IQ_Option
    except Exception as e:
        print("Instala la librería: pip install iqoptionapi")
        raise

    os.makedirs(os.path.dirname(args.out), exist_ok=True)

    print(f"[*] Conectando a IQ Option (PRACTICE)…")
    iq = IQ_Option(EMAIL, PASSWORD)
    iq.connect()
    iq.change_balance("PRACTICE")

    start_ts = to_utc_ts(args.start)
    now_ts = int(datetime.now(UTC).timestamp())
    print(f"[*] Descargando {SYMBOL} 5m desde {args.start} UTC hasta ahora…")
    candles = get_candles_since(iq, SYMBOL, TIMEFRAME, start_ts, now_ts)
    if not candles:
        raise RuntimeError("No se obtuvieron velas. Verifica credenciales/símbolo/fecha.")

    print(f"[*] Generando features por vela… (n={len(candles)})")
    df = build_features_df(candles, drop_weekends=not args.keep_weekends)

    print(f"[✓] Guardando CSV: {args.out} (n={len(df)})")
    df.to_csv(args.out, index=False)

    try:
        iq.close()
    except Exception:
        pass

if __name__ == "__main__":
    main()
