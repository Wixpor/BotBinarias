#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
IQ Option Bot — v4.0.1 (fire-and-exit 5m)
- Escanea hasta encontrar UNA señal válida.
- En cuanto abre la operación, termina el programa (no espera resultado).
- Cierre seguro (no asume iq.close()).
"""

import os, time, math, random
from datetime import datetime, UTC

# ========= CONFIG BÁSICA =========
BALANCE_MODE = os.getenv("IQ_MODE", "REAL").upper()  # "PRACTICE" o "REAL"
EMAIL = os.getenv("IQ_EMAIL", "")
PASSWORD = os.getenv("IQ_PASSWORD", "")

BASE_SYMBOLS = ["EURUSD","GBPUSD","USDJPY","AUDUSD","USDCAD",
                "USDCHF","EURJPY","GBPJPY","NZDUSD","EURGBP"]
SCAN_OTC = True

TIMEFRAME   = 300   # 5m velas
EXPIRATION_MIN = 5  # expiración de operación en minutos

FAST_EMA    = 9
SLOW_EMA    = 21
RSI_PERIOD  = 14
ATR_PERIOD  = 14

MIN_PAYOUT_REQ = 0.70   # si quieres desactivar el filtro, pon None
STAKE_MODE   = "percent"
STAKE_FIXED  = 1.0
STAKE_PCT    = 0.02
MIN_STAKE_ABS = 1.0
MAX_STAKE_ABS = 50.0

# ========= INDICADORES =========
def ema(vals,period):
    if period<=0 or not vals: return []
    k=2/(period+1.0); out=[]; prev=None
    for i,v in enumerate(vals):
        prev = v if i==0 else v*k+prev*(1-k); out.append(prev)
    return out

def rsi(vals,period):
    if len(vals)<period+1: return []
    gains=[]; losses=[]
    for i in range(1,period+1):
        ch=vals[i]-vals[i-1]; gains.append(max(ch,0.0)); losses.append(abs(min(ch,0.0)))
    ag=sum(gains)/period; al=sum(losses)/period
    out=[None]*period; rs=(ag/al) if al!=0 else float('inf')
    out.append(100 - (100/(1+rs)))
    for i in range(period+1,len(vals)):
        ch=vals[i]-vals[i-1]; g=max(ch,0.0); l=abs(min(ch,0.0))
        ag=(ag*(period-1)+g)/period; al=(al*(period-1)+l)/period
        rs=(ag/al) if al!=0 else float('inf')
        out.append(100 - (100/(1+rs)))
    return out

def atr(h,l,c,period):
    if len(c)<period+1: return []
    trs=[]
    for i in range(1,len(c)):
        tr = max(h[i]-l[i], abs(h[i]-c[i-1]), abs(l[i]-c[i-1]))
        trs.append(tr)
    return ema(trs,period)

def ema_slope(series,lookback=3):
    if len(series)<=lookback: return 0.0
    return series[-1]-series[-1-lookback]

def last_crosses(fast,slow):
    sigs=[]
    for i in range(1,len(fast)):
        f0,f1=fast[i-1],fast[i]; s0,s1=slow[i-1],slow[i]
        if f0<=s0 and f1>s1: sigs.append({"i":i,"signal":"call"})
        elif f0>=s0 and f1<s1: sigs.append({"i":i,"signal":"put"})
    return sigs

# ========= IQ wrappers =========
def get_balance(iq):
    try: return iq.get_balance_v2() if hasattr(iq,"get_balance_v2") else iq.get_balance()
    except: return None

def compute_stake(iq):
    if STAKE_MODE=="fixed": return max(MIN_STAKE_ABS,float(STAKE_FIXED))
    bal=get_balance(iq)
    if not bal: return MIN_STAKE_ABS
    raw=float(bal)*float(STAKE_PCT)
    return min(max(MIN_STAKE_ABS, round(raw,2)), MAX_STAKE_ABS)

def _turbo_like(exp_min:int)->bool: return 1 <= int(exp_min) <= 5
def _binary_like(exp_min:int)->bool: return int(exp_min) >= 15

def _get_payout(iq, symbol, exp_min):
    try:
        if hasattr(iq, "get_all_profit"):
            p = iq.get_all_profit()
            if symbol in p:
                if _turbo_like(exp_min) and isinstance(p[symbol], dict):
                    return float(p[symbol].get('turbo', p[symbol].get('binary', 0)))
                if _binary_like(exp_min) and isinstance(p[symbol], dict):
                    return float(p[symbol].get('binary', p[symbol].get('turbo', 0)))
                if isinstance(p[symbol], (int,float)): return float(p[symbol])
    except:
        pass
    return None

def safe_buy(iq, amount, symbol, direction, expiration):
    # Filtro payout opcional
    if MIN_PAYOUT_REQ is not None:
        pay = _get_payout(iq, symbol, expiration)
        if pay is not None and pay < float(MIN_PAYOUT_REQ):
            sym_otc = f"{symbol}-OTC"
            pay_otc = _get_payout(iq, sym_otc, expiration)
            if pay_otc is None or pay_otc < float(MIN_PAYOUT_REQ):
                print(f"[i] Payout bajo: {symbol}={pay}, {sym_otc}={pay_otc}. Saltando.")
                return False, None, None, symbol
            try:
                ok, oid = iq.buy(amount, sym_otc, direction, expiration)
                if ok:
                    print(f"[i] Ruta OTC usada → {sym_otc}")
                    return True, oid, "otc", sym_otc
            except: pass
            return False, None, None, symbol
    # Normal
    try:
        ok, oid = iq.buy(amount, symbol, direction, expiration)
        if ok: return True, oid, "turbo/binary", symbol
    except: pass
    # OTC fallback
    try:
        sym_otc = f"{symbol}-OTC"
        ok, oid = iq.buy(amount, sym_otc, direction, expiration)
        if ok:
            print(f"[i] Ruta OTC usada → {sym_otc}")
            return True, oid, "otc", sym_otc
    except: pass
    return False, None, None, symbol

def safe_close(iq):
    # Cierra si existe algún método de cierre; si no, solo retorna.
    for attr in ("close", "disconnect"):
        if hasattr(iq, attr):
            try: getattr(iq, attr)()
            except: pass
    if hasattr(iq, "api"):
        for attr in ("close", "close_connect", "close_connection", "close_session", "disconnect"):
            if hasattr(iq.api, attr):
                try: getattr(iq.api, attr)()
                except: pass

# ========= Señal =========
def find_signal(iq,sym):
    ohlc = iq.get_candles(sym,TIMEFRAME,200,time.time())
    if not ohlc: return None
    c=[d["close"] for d in ohlc]
    h=[d["max"] for d in ohlc]; l=[d["min"] for d in ohlc]
    ef,es = ema(c,FAST_EMA), ema(c,SLOW_EMA)
    r = rsi(c,RSI_PERIOD); a = atr(h,l,c,ATR_PERIOD)
    sigs = last_crosses(ef,es)
    for sig in reversed(sigs):
        i=sig["i"]; ci=i+1
        if ci>=len(c): continue
        if sig["signal"]=="call" and c[ci]<=c[i]: continue
        if sig["signal"]=="put"  and c[ci]>=c[i]: continue
        rsi_i = r[i] if i<len(r) else None
        atr_i = a[i-1] if i>0 and i-1<len(a) else None
        slope = ema_slope(es[:i+1],3)
        if (rsi_i is None) or (atr_i is None): continue
        return {"symbol": sym,"direction":sig["signal"],
                "rsi":rsi_i,"atr":atr_i,"slope":slope,"entry":c[i]}
    return None

# ========= MAIN =========
def main():
    from iqoptionapi.stable_api import IQ_Option
    SYMBOLS = list(BASE_SYMBOLS)
    if SCAN_OTC: SYMBOLS += [f"{s}-OTC" for s in BASE_SYMBOLS]

    iq=IQ_Option(EMAIL,PASSWORD)
    iq.connect()
    try:
        iq.change_balance(BALANCE_MODE)
    except: pass

    print("[*] Escaneando hasta primera señal…")
    while True:
        for sym in random.sample(SYMBOLS, len(SYMBOLS)):
            sig = find_signal(iq,sym)
            if not sig: continue
            stake=compute_stake(iq)
            print(f"[*] Señal encontrada en {sym}: {sig['direction'].upper()} "
                  f"(RSI={sig['rsi']:.2f}, ATR={sig['atr']:.5f}, slope={sig['slope']:.5f}) "
                  f"stake={stake}")
            ok,order_id,route,used_symbol = safe_buy(iq, stake, sym, sig["direction"], EXPIRATION_MIN)
            print(f"   → Orden enviada ok={ok}, id={order_id}, route={route}, used={used_symbol}")
            print("[*] Bot deteniéndose inmediatamente tras enviar la orden.")
            safe_close(iq)   # <- ahora es seguro en cualquier versión
            return
        time.sleep(1.5)

if __name__=="__main__":
    main()
