#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
IQ Option Bot — v3.9 (single-shot 5m)
- Opera UNA sola vez: encuentra 1 señal, ejecuta, espera resultado y se detiene.
- Marco temporal 5m (TIMEFRAME=300) y expiración 5m (EXPIRATION_MIN=5)
- EMA(9/21) + RSI/ATR/Slope + Confirmación
- Reconexión automática si el socket cae
- Filtro opcional de payout mínimo
- Enfriamiento por símbolo (por si falla una compra)
"""

import os, csv, time, math, random
from datetime import datetime, UTC
from collections import deque, defaultdict

# ========= MODO DE CUENTA =========
BALANCE_MODE = os.getenv("IQ_MODE", "REAL").upper()  # "PRACTICE" o "REAL"

# ========= DIGITAL (desactivado por estabilidad) =========
ENABLE_DIGITAL = False

# ========= CREDENCIALES =========
EMAIL = os.getenv("IQ_EMAIL", "")
PASSWORD = os.getenv("IQ_PASSWORD", "")

# ========= CONFIG =========
BASE_SYMBOLS = [
    "EURUSD","GBPUSD","USDJPY","AUDUSD","USDCAD",
    "USDCHF","EURJPY","GBPJPY","NZDUSD","EURGBP",
]
SCAN_OTC = True   # <- si True, también escanea "EURUSD-OTC", etc.

# *** 5 MINUTOS ***
TIMEFRAME   = 300          # 300s = 5m
EXPIRATION_MIN = 5         # expiración de la operación en minutos

# Indicadores
FAST_EMA    = 9
SLOW_EMA    = 21
RSI_PERIOD  = 14
ATR_PERIOD  = 14

# Tiempos
RESULT_GRACE_SEC = 6                  # margen extra antes de consultar resultado
SLEEP_BETWEEN_LOOPS = 1.2             # pausa del loop principal
COOLDOWN_PER_SYMBOL_SEC = 120         # enfriamiento por símbolo tras fallo

# Ventana horaria (UTC)
TRADE_UTC_START = 0
TRADE_UTC_END   = 24

# ========= RIESGO =========
PAYOUT = 0.80                          # referencial
MIN_PAYOUT_REQ = 0.70                  # filtro mínimo de payout (desactiva con None)
STAKE_MODE   = "percent"               # "fixed" o "percent"
STAKE_FIXED  = 1.0
STAKE_PCT           = 0.02
MIN_STAKE_ABS       = 1.0
MAX_STAKE_PCT_CAP   = 0.05
MAX_STAKE_ABS       = 50.0

MAX_DAILY_TRADES = 40
MAX_DAILY_LOSS   = 20.0
RUN_MINUTES      = 360  # tiempo máximo de escaneo antes de abandonar (seguridad)

# Stop por drawdown (relativo al balance inicial)
MAX_DRAWDOWN_PCT = 0.50  # 50%

# ========= FILTROS =========
# Nota: al pasar de 1m a 5m, la ATR crece. Ajusta si ves demasiados rechazos.
BASE_RSI_LOW  = 48.0
BASE_RSI_HIGH = 52.0
BASE_ATR_MIN = {
    "EURUSD": 0.00045,"GBPUSD": 0.00055,"USDJPY": 0.03500,
    "AUDUSD": 0.00032,"USDCAD": 0.00035,"USDCHF": 0.00035,
    "EURJPY": 0.04000,"GBPJPY": 0.05000,"NZDUSD": 0.00030,"EURGBP": 0.00032,
}
BASE_SLOPE_MIN = {
    "EURUSD": 0.00005,"GBPUSD": 0.00006,"USDJPY": 0.00450,
    "AUDUSD": 0.000045,"USDCAD": 0.000045,"USDCHF": 0.000045,
    "EURJPY": 0.00450,"GBPJPY": 0.00500,"NZDUSD": 0.000040,"EURGBP": 0.000040,
}

# Relajación dinámica (si tarda en dar señal)
RELAX_ENABLED   = True
RELAX_AFTER_MIN = 30
RELAX_EVERY_MIN = 20
RELAX_STEPS = [
    {"atr_mult": 0.9,  "slope_mult": 0.9,  "rsi_pad": 0.5},
    {"atr_mult": 0.8,  "slope_mult": 0.8,  "rsi_pad": 1.0},
    {"atr_mult": 0.7,  "slope_mult": 0.7,  "rsi_pad": 1.5},
]

# ========= LOG =========
LOG_DIR = "trades_log"; os.makedirs(LOG_DIR, exist_ok=True)
def csv_path():
    stamp = datetime.now(UTC).strftime("%Y%m%d")
    mode  = BALANCE_MODE.lower()
    return os.path.join(LOG_DIR, f"trades_{mode}_{stamp}.csv")

def ensure_csv_header(path):
    if not os.path.exists(path) or os.path.getsize(path)==0:
        with open(path,"w",newline="",encoding="utf-8") as f:
            csv.writer(f).writerow([
                "time_utc","symbol","direction","entry","exit",
                "rsi","slope","atr","stake","profit","pnl_cum","order_id","relax_level","route"
            ])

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

# ========= DATA =========
def get_ohlc(iq,sym,timeframe,count):
    end_from=int(time.time())
    o=[];h=[];l=[];c=[];ts=[]; rem=count
    while rem>0:
        batch=min(rem,1000)
        data=iq.get_candles(sym,timeframe,batch,end_from)
        if not data: break
        data=sorted(data,key=lambda x:x["from"])
        o=[d["open"] for d in data]+o
        h=[d["max"]  for d in data]+h
        l=[d["min"]  for d in data]+l
        c=[d["close"]for d in data]+c
        ts=[d["from"]for d in data]+ts
        end_from=int(data[0]["from"])-1
        rem-=batch
    return o[-count:],h[-count:],l[-count:],c[-count:],ts[-count:]

# ========= IQ wrappers =========
def ensure_connected(iq, email, password, max_tries=3):
    tries=0
    while tries<max_tries:
        try:
            if not iq.check_connect():
                iq.connect()
            if iq.check_connect():
                return True
        except:
            pass
        tries+=1
        time.sleep(1.5+tries)
    try:
        iq=type(iq)(email,password)  # recreate
        iq.connect()
        if iq.check_connect(): return True
    except:
        pass
    return False

def get_balance(iq):
    try:
        return iq.get_balance_v2() if hasattr(iq,"get_balance_v2") else iq.get_balance()
    except: return None

def compute_stake(iq):
    if STAKE_MODE=="fixed": return max(MIN_STAKE_ABS,float(STAKE_FIXED))
    bal=get_balance(iq)
    if bal is None: return max(MIN_STAKE_ABS,float(STAKE_FIXED))
    raw=float(bal)*float(STAKE_PCT)
    cap_pct=float(bal)*float(MAX_STAKE_PCT_CAP)
    stake=min(raw,cap_pct,MAX_STAKE_ABS)
    return max(MIN_STAKE_ABS, round(stake,2))

def _turbo_like(exp_min:int)->bool:
    return 1 <= int(exp_min) <= 5

def _binary_like(exp_min:int)->bool:
    return int(exp_min) >= 15

def _get_payout(iq, symbol, exp_min):
    """Payout estimado; depende de la API instalada. Si falla, retorna None."""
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
    """
    1) TURBO/BINARY normal
    2) TURBO/BINARY OTC (símbolo-OTC)
    Retorna: (ok, order_id, route, used_symbol)
    """
    # Filtro de payout mínimo (si disponible)
    if MIN_PAYOUT_REQ is not None:
        pay = _get_payout(iq, symbol, expiration)
        if pay is not None and pay < float(MIN_PAYOUT_REQ):
            print(f"[i] Payout bajo para {symbol}: {pay:.2f} < {float(MIN_PAYOUT_REQ):.2f}. Probando OTC…")
            sym_otc = f"{symbol}-OTC"
            pay_otc = _get_payout(iq, sym_otc, expiration)
            if pay_otc is not None and pay_otc >= float(MIN_PAYOUT_REQ):
                try:
                    ok, oid = iq.buy(amount, sym_otc, direction, expiration)
                    if ok:
                        print(f"[i] Ruta OTC usada por payout → {sym_otc}")
                        return True, oid, "otc", sym_otc
                except Exception as e:
                    print(f"[WARN] buy OTC fallo {sym_otc} {direction}: {e}")
            return False, None, None, symbol

    # Intento 1: normal
    try:
        ok, oid = iq.buy(amount, symbol, direction, expiration)
        if ok:
            return True, oid, "turbo/binary", symbol
    except Exception as e:
        print(f"[WARN] buy normal fallo {symbol} {direction}: {e}")

    # Intento 2: OTC
    try:
        sym_otc = f"{symbol}-OTC"
        ok, oid = iq.buy(amount, sym_otc, direction, expiration)
        if ok:
            print(f"[i] Ruta OTC usada para {symbol} → {sym_otc}")
            return True, oid, "otc", sym_otc
    except Exception as e:
        print(f"[WARN] buy OTC fallo {symbol} {direction}: {e}")

    if ENABLE_DIGITAL:
        print("[i] DIGITAL deshabilitado en esta versión por estabilidad.")
    return False, None, None, symbol

def wait_result_binary(iq, order_id):
    try:
        res=iq.check_win_v3(order_id)
        return float(res[0]) if isinstance(res,tuple) else float(res)
    except Exception as e:
        print(f"[WARN] check_win_v3 failed {order_id}: {e}")
        time.sleep(2.0)
        try:
            res=iq.check_win_v3(order_id)
            return float(res[0]) if isinstance(res,tuple) else float(res)
        except:
            return 0.0

# ========= RELAX =========
def current_filters_for(sym_base, relax_level):
    base = sym_base.replace("-OTC","")
    atr_min   = BASE_ATR_MIN.get(base,0.00045)
    slope_min = BASE_SLOPE_MIN.get(base,0.00005)
    rsi_low   = BASE_RSI_LOW
    rsi_high  = BASE_RSI_HIGH
    for k in range(min(relax_level, len(RELAX_STEPS))):
        step = RELAX_STEPS[k]
        atr_min   *= step["atr_mult"]
        slope_min *= step["slope_mult"]
        rsi_low   += step["rsi_pad"]
        rsi_high  -= step["rsi_pad"]
    return atr_min, slope_min, rsi_low, rsi_high

# ========= Señal =========
def bars_per_trade():
    # nº de velas a esperar para la "salida" según expiración en minutos
    return max(1, math.ceil((EXPIRATION_MIN*60)/TIMEFRAME))

def find_signal(iq,sym,relax_level, reject):
    o,h,l,c,ts = get_ohlc(iq,sym,TIMEFRAME,260)
    if len(c)<max(SLOW_EMA+4,RSI_PERIOD+4,ATR_PERIOD+4):
        reject["insuf_candles"]+=1; return None
    ef,es = ema(c,FAST_EMA), ema(c,SLOW_EMA)
    r = rsi(c,RSI_PERIOD); a = atr(h,l,c,ATR_PERIOD)
    sigs = last_crosses(ef,es)

    atr_min, slope_min, rsi_low, rsi_high = current_filters_for(sym, relax_level)
    bars_out = bars_per_trade()

    for sig in reversed(sigs):
        i=sig["i"]; ci=i+1
        if ci>=len(c): continue
        # Confirmación: siguiente vela debe continuar
        if sig["signal"]=="call" and c[ci]<=c[i]: reject["confirm"]+=1; continue
        if sig["signal"]=="put"  and c[ci]>=c[i]: reject["confirm"]+=1; continue
        i=ci; j=i+bars_out
        if j>=len(c): continue

        hour_utc = datetime.fromtimestamp(ts[i], UTC).hour
        if not (TRADE_UTC_START <= hour_utc < TRADE_UTC_END):
            reject["hora"]+=1; continue

        rsi_i = r[i] if i<len(r) else None
        atr_i = a[i-1] if (i-1)<len(a) and i>0 else None
        slope = ema_slope(es[:i+1],3)

        ok=True
        if sig["signal"]=="call":
            if rsi_i is None or rsi_i<=rsi_high: ok=False; reject["rsi"]+=1
            if slope < slope_min: ok=False; reject["slope"]+=1
        else:
            if rsi_i is None or rsi_i>=rsi_low: ok=False; reject["rsi"]+=1
            if -slope < slope_min: ok=False; reject["slope"]+=1
        if atr_i is None or atr_i<atr_min: ok=False; reject["atr"]+=1
        if not ok: continue

        return {
            "symbol": sym,
            "direction": sig["signal"],
            "time_utc": datetime.fromtimestamp(ts[i], UTC).isoformat(),
            "rsi": rsi_i, "atr": atr_i, "slope": slope,
            "entry": c[i], "exit_idx": j, "prices": c
        }
    return None

# ========= MAIN (Single-Shot) =========
def main():
    from iqoptionapi.stable_api import IQ_Option

    # Universo de símbolos a escanear (incluye OTC si SCAN_OTC=True)
    SYMBOLS = list(BASE_SYMBOLS)
    if SCAN_OTC:
        SYMBOLS += [f"{s}-OTC" for s in BASE_SYMBOLS]

    csvp = csv_path(); ensure_csv_header(csvp)

    print("[*] Connecting...")
    iq=IQ_Option(EMAIL,PASSWORD)
    iq.connect()

    if not ensure_connected(iq, EMAIL, PASSWORD):
        print("[!] No se pudo conectar/reconectar al broker. Saliendo.")
        return

    print(f"[*] Switching to {BALANCE_MODE}...")
    try:
        iq.change_balance(BALANCE_MODE)
    except Exception as e:
        print(f"[WARN] change_balance: {e}")

    # Info cuenta
    bal=get_balance(iq); cur = iq.get_currency() if hasattr(iq,"get_currency") else "USD"
    try:
        mode = iq.get_balance_mode()
        print(f"[*] Connected. Balance: {bal} {cur} | Mode={mode}")
    except:
        print(f"[*] Connected. Balance: {bal} {cur}")

    # Stop por drawdown
    start_balance = float(bal) if bal is not None else 0.0
    stop_loss_abs = start_balance * float(MAX_DRAWDOWN_PCT)
    print(f"[i] Start balance: {start_balance:.2f} {cur} | Stop-loss ({int(MAX_DRAWDOWN_PCT*100)}%): {stop_loss_abs:.2f} {cur}")

    pnl=0.0
    trades=0
    end_at=time.time()+RUN_MINUTES*60

    relax_level=0
    last_trade_time=time.time()
    next_relax_check= last_trade_time + RELAX_AFTER_MIN*60

    reject = {"insuf_candles":0,"confirm":0,"hora":0,"rsi":0,"slope":0,"atr":0}
    next_reject_report=time.time()+600

    # Cooldown por símbolo
    symbol_cooldown_until = defaultdict(float)

    # Precalcular nº velas por trade
    bars_out = bars_per_trade()
    print(f"[i] TIMEFRAME={TIMEFRAME}s (5m), EXPIRATION_MIN={EXPIRATION_MIN} → BARS_PER_TRADE={bars_out}")

    # -------- Escanear hasta encontrar UNA señal válida --------
    first_order = None  # dict con los datos de la orden tomada

    while time.time() < end_at and trades < 1:
        # Reconectar si cae
        if not iq.check_connect():
            print("[!] Conexión caída. Reintentando...")
            if not ensure_connected(iq, EMAIL, PASSWORD):
                print("[!] No se pudo reconectar. Esperando 5s...")
                time.sleep(5)
                continue
            try:
                iq.change_balance(BALANCE_MODE)
            except: pass

        # Relajación dinámica si no hay trades por un rato
        if RELAX_ENABLED and (
            (trades==0 and time.time()>=next_relax_check)
        ):
            if relax_level < len(RELAX_STEPS):
                relax_level+=1
                print(f"[+] Sin trades aún → Relajación nivel {relax_level}.")
            next_relax_check = time.time() + RELAX_EVERY_MIN*60

        any_signal=False
        scan_list = list(SYMBOLS)
        random.shuffle(scan_list)

        for sym in scan_list:
            if time.time() < symbol_cooldown_until[sym]:
                continue

            sig = find_signal(iq,sym,relax_level,reject)
            if not sig: continue
            any_signal=True

            stake=compute_stake(iq)
            curr_bal = get_balance(iq)
            if curr_bal is not None and stake > float(curr_bal):
                print(f"[!] Stake {stake:.2f} > balance {float(curr_bal):.2f}. Saltando señal en {sym}.")
                continue

            now_iso=datetime.now(UTC).isoformat()
            print(f"[*] {now_iso} — {sym} SIGNAL {sig['direction'].upper()} "
                  f"(RSI={sig['rsi']:.2f} ATR={sig['atr']:.5f} slope={sig['slope']:.5f}) "
                  f"stake={stake:.2f} relax={relax_level} → placing order...")

            ok,order_id,route,used_symbol = safe_buy(iq, stake, sym, sig["direction"], EXPIRATION_MIN)
            print(f"   buy() returned ok={ok}, order_id={order_id}, route={route}, used={used_symbol}")

            if ok and order_id is not None:
                trades += 1
                ready_at = time.time() + EXPIRATION_MIN*60 + RESULT_GRACE_SEC
                first_order = {
                    "order_id": order_id,
                    "route": route or "unknown",
                    "used_symbol": used_symbol,
                    "sig": sig,
                    "stake": stake,
                    "relax_level": relax_level,
                    "ready_at": ready_at,
                }
                break
            else:
                print(f"    → Order failed for {sym} (stake={stake:.2f}).")
                symbol_cooldown_until[sym] = time.time() + COOLDOWN_PER_SYMBOL_SEC

        if not any_signal:
            # Mensaje ligero para no spamear
            print(f"[*] {datetime.now(UTC).isoformat()} — Buscando 1ra señal válida…")
            if time.time() >= next_reject_report:
                print(f"[i] Rechazos últimos 10 min → insuf_candles={reject['insuf_candles']}, confirm={reject['confirm']}, hora={reject['hora']}, rsi={reject['rsi']}, slope={reject['slope']}, atr={reject['atr']}")
                for k in reject: reject[k]=0
                next_reject_report=time.time()+600

        # Pequeña pausa del loop
        time.sleep(SLEEP_BETWEEN_LOOPS)

    # Si no llegó ninguna orden, salir
    if not first_order:
        print("[*] No se ejecutó ninguna orden dentro de la ventana RUN_MINUTES. Saliendo.")
        try: iq.close()
        except: pass
        return

    # -------- Esperar el resultado de ESA única orden y cerrar --------
    delay = first_order["ready_at"] - time.time()
    if delay > 0:
        time.sleep(delay)

    profit = wait_result_binary(iq, first_order["order_id"])
    pnl = profit  # solo una operación

    exit_ = first_order["sig"]["prices"][first_order["sig"]["exit_idx"]]
    csvp = csv_path(); ensure_csv_header(csvp)
    with open(csvp,"a",newline="",encoding="utf-8") as f:
        csv.writer(f).writerow([
            first_order["sig"]["time_utc"], first_order["used_symbol"], first_order["sig"]["direction"].upper(),
            f"{first_order['sig']['entry']:.5f}", f"{exit_:.5f}",
            f"{first_order['sig']['rsi']:.2f}", f"{first_order['sig']['slope']:.5f}", f"{first_order['sig']['atr']:.5f}",
            f"{first_order['stake']:.2f}", f"{profit:+.2f}", f"{pnl:+.2f}", str(first_order["order_id"]),
            first_order["relax_level"], first_order["route"]
        ])

    print(f"    → Result {first_order['used_symbol']} order {first_order['order_id']}: {profit:+.2f} | P&L: {pnl:+.2f}")
    print("[*] Single-shot completado. Cerrando conexión.")
    try: iq.close()
    except: pass

if __name__=="__main__":
    main()
