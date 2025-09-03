#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
EURUSD — Baseline Walk-Forward (Logística / LightGBM / HGB) con limpieza robusta
-------------------------------------------------------------------------------
- Lee data/features_eurusd_5m.csv (generado por etl_eurusd_features.py).
- Limpia inf/-inf -> NaN y hace imputación en el pipeline.
- One-hot de 'session' si no existe.
- Splits walk-forward por día: entrena días previos, prueba día siguiente.
- Modelos: LogisticRegression, LightGBM (si disponible), HistGradientBoosting.
- Reporta métricas globales y por hora/sesión.

Uso:
    python baseline_walkforward.py --csv "data/features_eurusd_5m.csv" --target y_5m
"""

import argparse
import numpy as np
import pandas as pd
from collections import defaultdict

# ===== Args =====
def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--csv", type=str, default="data/features_eurusd_5m.csv", help="Ruta al CSV de features")
    p.add_argument("--target", type=str, default="y_5m", choices=["y_5m", "y_10m"], help="Etiqueta a predecir")
    return p.parse_args()

# ===== Modelos / Pipeline =====
from sklearn.pipeline import Pipeline
from sklearn.impute import SimpleImputer
from sklearn.preprocessing import StandardScaler
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, precision_recall_fscore_support

# LightGBM opcional
try:
    import lightgbm as lgb
    HAS_LGB = True
except Exception:
    HAS_LGB = False

# HistGradientBoosting (acepta NaN nativamente)
from sklearn.ensemble import HistGradientBoostingClassifier


def make_logit():
    return Pipeline([
        ('imputer', SimpleImputer(strategy='median')),
        ('scaler', StandardScaler(with_mean=False)),
        ('clf', LogisticRegression(max_iter=300))
    ])

def make_lgb():
    if not HAS_LGB:
        return None
    return Pipeline([
        ('imputer', SimpleImputer(strategy='median')),
        ('clf', lgb.LGBMClassifier(
            n_estimators=300, learning_rate=0.05,
            subsample=0.8, colsample_bytree=0.8,
            random_state=42
        ))
    ])

def make_hgb():
    # Aunque HGB soporta NaN, mantenemos imputación para consistencia
    return Pipeline([
        ('imputer', SimpleImputer(strategy='median')),
        ('clf', HistGradientBoostingClassifier(random_state=42))
    ])

# ===== Utilidades =====
def build_splits_by_day(df_dates):
    dates = sorted(df_dates.unique())
    splits = []
    # Entrena 2+ días, evalúa día siguiente
    for i in range(2, len(dates)):
        train_days = dates[:i]
        test_day = dates[i]
        splits.append((train_days, test_day))
    return splits

def evaluate_model(df, splits, FEATURES, model_name, model_factory):
    all_preds = []
    all_trues = []
    per_hour = defaultdict(lambda: {'y': [], 'p': []})
    per_session = defaultdict(lambda: {'y': [], 'p': []})

    for train_days, test_day in splits:
        m_train = df['date'].isin(train_days)
        m_test = (df['date'] == test_day)

        X_train = df.loc[m_train, FEATURES].copy()
        y_train = df.loc[m_train, 'target'].copy()
        X_test  = df.loc[m_test, FEATURES].copy()
        y_test  = df.loc[m_test, 'target'].copy()

        if len(X_train) == 0 or len(X_test) == 0:
            continue

        # Limpieza final por fold: inf -> NaN (imputer se encarga luego)
        X_train = X_train.replace([np.inf, -np.inf], np.nan)
        X_test  = X_test.replace([np.inf, -np.inf], np.nan)

        model = model_factory()
        model.fit(X_train, y_train)
        p = model.predict(X_test)

        all_preds.extend(p.tolist())
        all_trues.extend(y_test.tolist())

        # Agregados por hora / sesión
        sub = df.loc[m_test, ['hour_utc','target'] + [c for c in df.columns if c.startswith('session_')]].copy()
        sub = sub.assign(pred=p)
        for h in sorted(sub['hour_utc'].unique()):
            mask_h = (sub['hour_utc'] == h)
            per_hour[h]['y'].extend(sub.loc[mask_h, 'target'].tolist())
            per_hour[h]['p'].extend(sub.loc[mask_h, 'pred'].tolist())
        for s in [c for c in df.columns if c.startswith('session_')]:
            mask_s = (sub[s] == 1)
            key = s.replace('session_', '')
            per_session[key]['y'].extend(sub.loc[mask_s, 'target'].tolist())
            per_session[key]['p'].extend(sub.loc[mask_s, 'pred'].tolist())

    # Métricas globales
    if not all_trues:
        return {
            'name': model_name, 'acc': np.nan, 'precision': np.nan, 'recall': np.nan, 'f1': np.nan,
            'by_hour': [], 'by_session': []
        }

    acc = accuracy_score(all_trues, all_preds)
    pr, rc, f1, _ = precision_recall_fscore_support(all_trues, all_preds, average='binary', zero_division=0)

    # Rankings por hora y por sesión
    hour_table = []
    for h, d in per_hour.items():
        if d['y']:
            hour_table.append((int(h), accuracy_score(d['y'], d['p']), len(d['y'])))
    hour_table.sort(key=lambda x: x[1], reverse=True)

    ses_table = []
    for s, d in per_session.items():
        if d['y']:
            ses_table.append((s, accuracy_score(d['y'], d['p']), len(d['y'])))
    ses_table.sort(key=lambda x: x[1], reverse=True)

    return {
        'name': model_name,
        'acc': acc, 'precision': pr, 'recall': rc, 'f1': f1,
        'by_hour': hour_table[:10],
        'by_session': ses_table
    }

# ===== Main =====
def main():
    args = parse_args()

    # Carga CSV
    df = pd.read_csv(args.csv)
    if 'time_utc' not in df.columns:
        raise RuntimeError("El CSV no tiene columna 'time_utc'. ¿Seguro que es el generado por el ETL?")

    # Tiempos
    df['time_utc'] = pd.to_datetime(df['time_utc'])
    df['date'] = df['time_utc'].dt.date

    # Limpieza inf -> NaN
    df.replace([np.inf, -np.inf], np.nan, inplace=True)

    # One-hot de session si no existe
    if not any(c.startswith('session_') for c in df.columns):
        if 'session' in df.columns:
            df = pd.get_dummies(df, columns=['session'], drop_first=True)
        else:
            # En caso extremo: crea columnas vacías
            df['session_London'] = 0
            df['session_NewYork'] = 0

    # Target
    if args.target not in df.columns:
        raise RuntimeError(f"El CSV no contiene la etiqueta '{args.target}'.")
    df['target'] = df[args.target].astype(int)

    # Features
    session_cols = [c for c in df.columns if c.startswith('session_')]
    FEATURES = [
        'open','high','low','close',
        'ema20','ema50','ema20_slope',
        'rsi14','atr14','dist_to_ema20_in_atr',
        'donchian20_breakout',
        'hour_utc','dow'
    ] + session_cols

    # Elimina filas sin target o features clave (debería ser mínimo si el ETL filtró)
    df = df.dropna(subset=['target']).reset_index(drop=True)

    # Splits por día
    splits = build_splits_by_day(df['date'])

    # Modelos a evaluar
    results = []

    results.append(evaluate_model(df, splits, FEATURES, "LogisticRegression", make_logit))

    if HAS_LGB:
        results.append(evaluate_model(df, splits, FEATURES, "LightGBM", make_lgb))
    else:
        print("LightGBM no está disponible. (pip install lightgbm)")

    # HGB (suele ir bien con datos tabulares y maneja NaN)
    results.append(evaluate_model(df, splits, FEATURES, "HistGradientBoosting", make_hgb))

    # Reporte
    for r in results:
        print(f"\n=== {r['name']} ===")
        print(f"ACC={r['acc']:.3f}  P={r['precision']:.3f}  R={r['recall']:.3f}  F1={r['f1']:.3f}")
        print("Top horas (acc, n):", r['by_hour'])
        print("Por sesión (acc, n):", r['by_session'])

if __name__ == "__main__":
    main()
