#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Bot IQ Option — 1 trade (CALL/PUT) a 5m con stake fijo (default 1 USD)
Usa features desde un CSV (etl_eurusd_features.py) para entrenar un modelo rápido
y decidir la dirección en la última fila disponible.

Uso:
  python bot_trade_from_csv.py --csv "data/features_eurusd_5m.csv" --balance PRACTICE --amount 1 --asset EURUSD --expiry 5 --model hgb

Requisitos:
  pip install pandas scikit-learn iqoptionapi lightgbm

Credenciales (variables de entorno):
  IQ_EMAIL, IQ_PASSWORD
"""

import os
import time
import argparse
import numpy as np
import pandas as pd
from datetime import datetime, timezone, UTC

# ===== Modelos =====
from sklearn.pipeline import Pipeline
from sklearn.impute import SimpleImputer
from sklearn.preprocessing import StandardScaler
from sklearn.linear_model import LogisticRegression
from sklearn.ensemble import HistGradientBoostingClassifier

try:
    import lightgbm as lgb
    HAS_LGB = True
except Exception:
    HAS_LGB = False

def make_model(name: str):
    name = name.lower()
    if name == "logit":
        return Pipeline([
            ('imputer', SimpleImputer(strategy='median')),
            ('scaler', StandardScaler(with_mean=False)),
            ('clf', LogisticRegression(max_iter=1000, class_weight='balanced', solver='lbfgs'))
        ])
    if name == "lgb" and HAS_LGB:
        return Pipeline([
            ('imputer', SimpleImputer(strategy='median')),
            ('clf', lgb.LGBMClassifier(
                n_estimators=300, learning_rate=0.05,
                subsample=0.8, colsample_bytree=0.8,
                random_state=42
            ))
        ])
    # default → HGB (robusto para tabular)
    return Pipeline([
        ('imputer', SimpleImputer(strategy='median')),
        ('clf', HistGradientBoostingClassifier(random_state=42))
    ])

# ===== Core =====
def load_csv(csv_path: str):
    df = pd.read_csv(csv_path)
    if 'time_utc' not in df.columns:
        raise RuntimeError("CSV sin columna 'time_utc'. Usa el generado por etl_eurusd_features.py.")

    df['time_utc'] = pd.to_datetime(df['time_utc'])
    df['date'] = df['time_utc'].dt.date
    df.replace([np.inf, -np.inf], np.nan, inplace=True)

    # one-hot de session si hace falta
    if not any(c.startswith('session_') for c in df.columns):
        if 'session' in df.columns:
            df = pd.get_dummies(df, columns=['session'], drop_first=True)
        else:
            df['session_London'] = 0
            df['session_NewYork'] = 0

    return df

def build_feature_list(df):
    session_cols = [c for c in df.columns if c.startswith('session_')]
    FEATURES = [
        'open','high','low','close',
        'ema20','ema50','ema20_slope',
        'rsi14','atr14','dist_to_ema20_in_atr',
        'donchian20_breakout',
        'hour_utc','dow'
    ] + session_cols
    missing = [c for c in FEATURES if c not in df.columns]
    if missing:
        raise RuntimeError(f"Faltan columnas en CSV para features: {missing}")
    return FEATURES

def prepare_train_test(df, target='y_5m'):
    if target not in df.columns:
        raise RuntimeError(f"El CSV no contiene la etiqueta '{target}'.")
    df = df.dropna(subset=[target]).reset_index(drop=True)
    df['target'] = df[target].astype(int)

    # filtros suaves (evitar ruido extremo)
    if 'atr14' in df.columns:
        df = df[(df['atr14'] >= 0.00022)]
    if 'dist_to_ema20_in_atr' in df.columns:
        df = df[(df['dist_to_ema20_in_atr'].abs() <= 3)]
    df = df.reset_index(drop=True)

    # entrenar con todo MENOS el último día
    df = df.sort_values('time_utc').reset_index(drop=True)
    last_day = df['date'].iloc[-1]
    train_df = df[df['date'] < last_day].copy()
    test_row = df[df['date'] == last_day].iloc[-1].copy()  # última fila del último día como "situación actual"

    return train_df, test_row

def predict_direction(model, FEATURES, train_df, test_row):
    X = train_df[FEATURES].copy().replace([np.inf,-np.inf], np.nan)
    y = train_df['target'].copy()

    model.fit(X, y)

    # alinear test_row con FEATURES
    xr = pd.DataFrame([test_row[FEATURES]]).replace([np.inf,-np.inf], np.nan)
    yhat = int(model.predict(xr)[0])

    # probas si están disponibles
    proba = None
    try:
        if hasattr(model, "predict_proba"):
            proba = model.predict_proba(xr)[0].tolist()
    except Exception:
        proba = None

    direction = "call" if yhat == 1 else "put"
    return direction, proba, test_row['time_utc']

# ===== IQ Option trade =====
def place_trade(balance_mode, asset, amount, direction, expiry_min):
    from iqoptionapi.stable_api import IQ_Option
    EMAIL = os.getenv("IQ_EMAIL"); PASSWORD = os.getenv("IQ_PASSWORD")
    if not EMAIL or not PASSWORD:
        raise RuntimeError("Define IQ_EMAIL e IQ_PASSWORD en variables de entorno.")

    iq = IQ_Option(EMAIL, PASSWORD)
    print("[*] Conectando a IQ Option…")
    iq.connect()
    iq.change_balance(balance_mode)  # "PRACTICE" o "REAL"

    print(f"[*] Intentando DIGITAL {asset} {direction.upper()} {amount} USD, exp={expiry_min}m en {balance_mode}…")
    check, trade_id = iq.buy_digital_spot(asset, float(amount), direction, int(expiry_min))

    if not check:
        print("[!] DIGITAL no disponible. Intentando BINARY…")
        check2, order_id = iq.buy(float(amount), asset, direction, int(expiry_min))
        if not check2:
            print("[x] No se pudo colocar la orden en DIGITAL ni BINARY.")
            try:
                iq.close()
            except Exception:
                pass
            return None, None, "failed-both"

        print(f"[✓] BINARY orden id={order_id}. Esperando resultado…")
        time.sleep(expiry_min * 60 + 5)  # espera a expiración
        # El API clásico no siempre devuelve PnL; mostramos balance como referencia
        try:
            balance = iq.get_balance()
            print(f"Balance tras trade (ref): {balance}")
        except Exception:
            pass
        try:
            iq.close()
        except Exception:
            pass
        return order_id, "BINARY", "placed"

    # DIGITAL colocado; esperar resultado
    print(f"[✓] DIGITAL trade id={trade_id}. Esperando resultado…")
    while True:
        status, profit = iq.check_win_digital_v2(trade_id)
        if status:  # terminó
            break
        time.sleep(2)

    result = "WIN" if profit > 0 else "LOSS" if profit < 0 else "DRAW"
    print(f"[=] Resultado DIGITAL: {result} (PnL={profit:+.2f} USD)")

    try:
        iq.close()
    except Exception:
        pass
    return trade_id, "DIGITAL", result

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", type=str, required=True, help="Ruta al CSV de features (etl_eurusd_features.py)")
    ap.add_argument("--balance", type=str, default="PRACTICE", choices=["PRACTICE","REAL"], help="Cuenta a usar")
    ap.add_argument("--amount", type=float, default=1.0, help="Monto en USD (default 1)")
    ap.add_argument("--asset", type=str, default="EURUSD", help="Símbolo (EURUSD por defecto)")
    ap.add_argument("--expiry", type=int, default=5, help="Expiración en minutos (default 5)")
    ap.add_argument("--model", type=str, default="hgb", choices=["hgb","logit","lgb"], help="Modelo a usar")
    args = ap.parse_args()

    # 1) Cargar CSV y preparar datos
    df = load_csv(args.csv)
    FEATURES = build_feature_list(df)
    train_df, test_row = prepare_train_test(df, target="y_5m")

    # 2) Modelar y decidir
    model = make_model(args.model)
    direction, proba, trow_time = predict_direction(model, FEATURES, train_df, test_row)
    print(f"[INFO] Última fila: {trow_time} UTC | Señal → {direction.upper()}")
    if proba is not None:
        try:
            print(f"[INFO] Probabilidades (PUT, CALL): {proba}")
        except Exception:
            pass

    # 3) Enviar trade 1 USD
    trade_id, trade_type, status = place_trade(args.balance, args.asset, args.amount, direction, args.expiry)
    print(f"[END] type={trade_type} id={trade_id} status={status}")

if __name__ == "__main__":
    main()
