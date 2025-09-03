#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Bot IQ Option en tiempo real — 1 trade por proba (sin filtros)
--------------------------------------------------------------
- Carga pack .pkl: {"model": pipeline_sklearn, "features": [...]}
  o entrena desde CSV si no hay .pkl.
- Descarga velas 5m recientes y calcula features en vivo.
- Decide CALL/PUT por la probabilidad más alta (sin filtros).
- Opcional: umbral mínimo de confianza (--min-proba), si no se cumple, no opera.
- Loguea cada ejecución en logs/bot_realtime_log.csv.

Requisitos:
  pip install iqoptionapi pandas scikit-learn lightgbm joblib

Variables de entorno:
  IQ_EMAIL, IQ_PASSWORD
"""

import os
import time
import argparse
from datetime import datetime, timezone, UTC
from typing import List, Optional, Tuple
import numpy as np
import pandas as pd

# =============== Indicadores ==================
def ema(values, period):
    if period <= 0 or not values:
        return [None] * len(values)
    k = 2 / (period + 1.0)
    out = []
    prev = None
    for i, v in enumerate(values):
        prev = v if i == 0 else (v * k + prev * (1 - k))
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
    em = ema(trs, period)  # len = n-1
    return [None] + em

def donchian_breakout(close, high, low, window=20):
    n = len(close); out = [0]*n
    for i in range(window, n):
        hh = max(high[i-window:i])
        ll = min(low[i-window:i])
        if close[i] > hh or close[i] < ll:
            out[i] = 1
    return out

def session_of(ts):
    hour = datetime.fromtimestamp(ts, tz=timezone.utc).hour
    if 7 <= hour < 16:  # London
        return "London"
    if 12 <= hour < 21: # New York
        return "NewYork"
    return "Other"

# =============== IQ Option helpers ===============
def fetch_last_candles(iq, symbol="EURUSD", timeframe=300, n=60):
    """
    Devuelve últimas n velas en orden cronológico ASC (vieja->nueva).
    timeframe=300 => 5m
    """
    end_from_time = int(time.time())
    candles = []
    while len(candles) < n:
        batch = min(1000, n - len(candles))
        data = iq.get_candles(symbol, timeframe, batch, end_from_time)
        if not data:
            break
        data = sorted(data, key=lambda x: x["from"])
        candles = data + candles
        end_from_time = data[0]["from"] - 1
        time.sleep(0.1)
    return candles[-n:]

def features_from_candles(candles: list, feature_list: List[str]) -> pd.DataFrame:
    arr = sorted(candles, key=lambda x: x["from"])
    ts = [c["from"] for c in arr]
    o  = [c["open"]  for c in arr]
    h  = [c["max"]   for c in arr]
    l  = [c["min"]   for c in arr]
    c_ = [c["close"] for c in arr]

    ema20 = ema(c_, 20)
    ema50 = ema(c_, 50)
    rsi14 = rsi(c_, 14)
    atr14 = atr(h, l, c_, 14)
    dbr   = donchian_breakout(c_, h, l, 20)

    # slope 3 velas
    slope = None
    if len(ema20) >= 4 and all(x is not None for x in ema20[-4:]):
        slope = ema20[-1] - ema20[-4]

    # distancia en ATR
    dist_price_ema20 = [abs(ci - e) if e is not None else None for ci, e in zip(c_, ema20)]
    dist_in_atr = []
    for d, a in zip(dist_price_ema20, atr14):
        if d is None:
            dist_in_atr.append(None)
        else:
            aa = a if (a not in (None, 0)) else 1e-9
            dist_in_atr.append(d / aa)

    hour = datetime.fromtimestamp(ts[-1], tz=timezone.utc).hour
    dow  = datetime.fromtimestamp(ts[-1], tz=timezone.utc).weekday()
    ses  = session_of(ts[-1])

    row = {
        'open': o[-1],
        'high': h[-1],
        'low': l[-1],
        'close': c_[-1],
        'ema20': ema20[-1],
        'ema50': ema50[-1],
        'ema20_slope': slope,
        'rsi14': rsi14[-1],
        'atr14': atr14[-1],
        'dist_to_ema20_in_atr': dist_in_atr[-1],
        'donchian20_breakout': dbr[-1],
        'hour_utc': hour,
        'dow': dow,
        'session_London': 1 if ses == "London" else 0,
        'session_NewYork': 1 if ses == "NewYork" else 0,
    }
    aligned = {k: row.get(k, 0) for k in feature_list}
    df = pd.DataFrame([aligned])
    df.replace([np.inf, -np.inf], np.nan, inplace=True)
    return df

# =============== Modelo ===========================
from sklearn.pipeline import Pipeline
from sklearn.impute import SimpleImputer
from sklearn.ensemble import HistGradientBoostingClassifier
try:
    import joblib
except:
    joblib = None

def make_model_default():
    # HGB robusto para tabular + imputación
    return Pipeline([
        ('imputer', SimpleImputer(strategy='median')),
        ('clf', HistGradientBoostingClassifier(random_state=42))
    ])

def build_features_list_from_df(df: pd.DataFrame) -> List[str]:
    session_cols = [c for c in df.columns if c.startswith('session_')]
    feats = [
        'open','high','low','close',
        'ema20','ema50','ema20_slope',
        'rsi14','atr14','dist_to_ema20_in_atr',
        'donchian20_breakout',
        'hour_utc','dow'
    ] + session_cols
    missing = [c for c in feats if c not in df.columns]
    if missing:
        raise RuntimeError(f"Faltan columnas para features: {missing}")
    return feats

def load_or_train_model(model_pkl: Optional[str], csv_path: Optional[str], target="y_5m"):
    """
    Carga pack .pkl ({"model":..., "features":[...]}) o entrena desde CSV histórico.
    Devuelve (model, features)
    """
    if model_pkl and joblib is not None and os.path.exists(model_pkl):
        pack = joblib.load(model_pkl)
        return pack["model"], pack["features"]

    if not csv_path:
        raise RuntimeError("No hay --model-pkl ni --csv para entrenar un modelo.")

    df = pd.read_csv(csv_path)
    if 'time_utc' not in df.columns:
        raise RuntimeError("CSV histórico sin 'time_utc' (usa el del ETL).")
    df['time_utc'] = pd.to_datetime(df['time_utc'])
    df.replace([np.inf, -np.inf], np.nan, inplace=True)
    if not any(c.startswith('session_') for c in df.columns):
        if 'session' in df.columns:
            df = pd.get_dummies(df, columns=['session'], drop_first=True)
        else:
            df['session_London'] = 0
            df['session_NewYork'] = 0

    FEATURES = build_features_list_from_df(df)
    if target not in df.columns:
        raise RuntimeError(f"El CSV no tiene etiqueta '{target}'.")

    # filtros suaves para entrenar
    if 'atr14' in df.columns:
        df = df[df['atr14'] >= 0.00000]  # sin umbral real; entrenamos con todo
    df = df.dropna(subset=[target]).reset_index(drop=True)
    df['target'] = df[target].astype(int)

    X = df[FEATURES].copy()
    y = df['target'].copy()

    model = make_model_default()
    model.fit(X, y)
    return model, FEATURES

# =============== Trading ===========================
def place_trade(balance_mode, asset, amount, direction, expiry_min) -> Tuple[Optional[str], str]:
    from iqoptionapi.stable_api import IQ_Option
    EMAIL = os.getenv("IQ_EMAIL"); PASSWORD = os.getenv("IQ_PASSWORD")
    if not EMAIL or not PASSWORD:
        raise RuntimeError("Define IQ_EMAIL e IQ_PASSWORD en variables de entorno.")

    iq = IQ_Option(EMAIL, PASSWORD)
    print("[*] Conectando a IQ Option…")
    iq.connect()
    iq.change_balance(balance_mode)

    print(f"[*] DIGITAL {asset} {direction.upper()} {amount} USD exp={expiry_min}m ({balance_mode})")
    ok, tid = iq.buy_digital_spot(asset, float(amount), direction, int(expiry_min))
    if not ok:
        print("[!] DIGITAL no disponible. Probando BINARY…")
        ok2, oid = iq.buy(float(amount), asset, direction, int(expiry_min))
        try: iq.close()
        except Exception: pass
        return (str(oid) if ok2 else None), ("BINARY" if ok2 else "NONE")

    print(f"[✓] Enviada DIGITAL id={tid}. Esperando resultado…")
    # Espera resultado
    while True:
        done, profit = iq.check_win_digital_v2(tid)
        if done:
            break
        time.sleep(2)
    result = "WIN" if profit > 0 else "LOSS" if profit < 0 else "DRAW"
    print(f"[=] Resultado DIGITAL: {result} (PnL={profit:+.2f} USD)")
    try: iq.close()
    except Exception: pass
    return str(tid), f"DIGITAL:{result}"

# =============== Logging ===========================
def append_log(log_path: str, payload: dict):
    import csv, os
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    write_header = not os.path.exists(log_path)
    with open(log_path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(payload.keys()))
        if write_header:
            w.writeheader()
        w.writerow(payload)

# =============== CLI / Main ========================
def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--balance", type=str, default="PRACTICE", choices=["PRACTICE","REAL"])
    ap.add_argument("--amount", type=float, default=1.0)
    ap.add_argument("--asset", type=str, default="EURUSD")
    ap.add_argument("--expiry", type=int, default=5)
    ap.add_argument("--model-pkl", type=str, default="eurusd_hgb_model.pkl", help="Pack .pkl {'model','features'}")
    ap.add_argument("--csv", type=str, default=None, help="CSV histórico si no hay .pkl")
    ap.add_argument("--min-proba", type=float, default=0.0, help="Confianza mínima (0..1). Si 0, siempre opera.")
    ap.add_argument("--dry-run", action="store_true", help="No envía orden; sólo muestra y loguea.")
    ap.add_argument("--log", type=str, default="logs/bot_realtime_log.csv")
    ap.add_argument("--n-candles", type=int, default=60)
    return ap.parse_args()

def main():
    args = parse_args()

    # 1) Cargar o entrenar modelo
    model, FEATURES = load_or_train_model(args.model_pkl, args.csv, target="y_5m")

    # 2) Conectar para velas
    from iqoptionapi.stable_api import IQ_Option
    EMAIL = os.getenv("IQ_EMAIL"); PASSWORD = os.getenv("IQ_PASSWORD")
    if not EMAIL or not PASSWORD:
        raise RuntimeError("Define IQ_EMAIL e IQ_PASSWORD en variables de entorno.")
    iq = IQ_Option(EMAIL, PASSWORD)
    print("[*] Conectando a IQ Option para descargar velas…")
    iq.connect(); iq.change_balance(args.balance)

    print(f"[*] Descargando últimas {args.n_candles} velas 5m de {args.asset}…")
    candles = fetch_last_candles(iq, symbol=args.asset, timeframe=300, n=args.n_candles)
    try: iq.close()
    except Exception: pass

    if not candles or len(candles) < 30:
        raise RuntimeError("No se obtuvieron suficientes velas (>=30).")

    # 3) Features live
    xlive = features_from_candles(candles, FEATURES)
    xlive_in = xlive.copy()  # el pipeline imputará NaN en caso de necesitar

    # 4) Predicción por probas
    proba = None
    direction = None
    if hasattr(model, "predict_proba"):
        pp = model.predict_proba(xlive_in)[0].tolist()  # [P(0=PUT), P(1=CALL)]
        proba = pp
        direction = "call" if pp[1] >= pp[0] else "put"
        conf = max(pp)
    else:
        # fallback si el modelo no soporta proba
        yhat = int(model.predict(xlive_in)[0])
        direction = "call" if yhat == 1 else "put"
        conf = 1.0  # sin proba real
        proba = None

    now_iso = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[INFO] {now_iso} | Dirección: {direction.upper()} | proba={proba} | conf={conf:.3f}")

    # 5) Umbral de confianza
    if conf < args.min_proba:
        print(f"[SKIP] Confianza {conf:.3f} < min_proba {args.min_proba:.3f}. No se envía orden.")
        append_log(args.log, {
            "time_utc": now_iso, "asset": args.asset, "balance": args.balance,
            "amount": args.amount, "prediction": direction, "proba": proba,
            "filters_go": 0, "trade_type": "NONE", "trade_id": "NA", "trade_result": "LOW_CONF"
        })
        return

    # 6) Enviar orden (a menos que sea dry-run)
    if args.dry_run:
        print("[DRY] No se envía orden por --dry-run.")
        append_log(args.log, {
            "time_utc": now_iso, "asset": args.asset, "balance": args.balance,
            "amount": args.amount, "prediction": direction, "proba": proba,
            "filters_go": 1, "trade_type": "NONE", "trade_id": "NA", "trade_result": "DRY_RUN"
        })
        return

    tid, ttype = place_trade(args.balance, args.asset, args.amount, direction, args.expiry)
    append_log(args.log, {
        "time_utc": now_iso, "asset": args.asset, "balance": args.balance,
        "amount": args.amount, "prediction": direction, "proba": proba,
        "filters_go": 1, "trade_type": ttype, "trade_id": tid, "trade_result": "SENT" if tid else "FAILED"
    })
    print(f"[END] type={ttype} id={tid} (log → {args.log})")

if __name__ == "__main__":
    main()
