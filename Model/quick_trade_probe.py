import os, time
from datetime import datetime, timezone
from iqoptionapi.stable_api import IQ_Option

EMAIL = os.getenv("IQ_EMAIL")
PASSWORD = os.getenv("IQ_PASSWORD")
if not EMAIL or not PASSWORD:
    raise SystemExit("Define IQ_EMAIL y IQ_PASSWORD en el entorno.")

BALANCE = "PRACTICE"   # o "REAL"
ASSET_PRIMARY = "EURUSD"
ASSET_FALLBACK = "EURUSD-OTC"   # por si EURUSD digital está cerrada
AMOUNT = 1
EXPIRY_MIN = 5

def check_open(iq, asset):
    ot = iq.get_all_open_time()
    ok_digital = ot.get("digital", {}).get(asset, {}).get("open", False)
    ok_forex   = ot.get("forex", {}).get(asset, {}).get("open", False)
    ok_binary  = ot.get("binary", {}).get(asset, {}).get("open", False)
    return ok_digital, ok_binary, ok_forex

def try_digital(iq, asset):
    print(f"[*] Probar DIGITAL {asset}...")
    ok, tid = iq.buy_digital_spot(asset, float(AMOUNT), "call", int(EXPIRY_MIN))
    print("    -> retorno:", ok, tid)
    return ok, tid

def try_binary(iq, asset):
    print(f"[*] Probar BINARY {asset}...")
    ok, oid = iq.buy(float(AMOUNT), asset, "call", int(EXPIRY_MIN))
    print("    -> retorno:", ok, oid)
    return ok, oid

def main():
    print("[*] Conectando…")
    iq = IQ_Option(EMAIL, PASSWORD)
    iq.connect()
    iq.change_balance(BALANCE)

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[i] Ahora UTC: {now}")

    for asset in [ASSET_PRIMARY, ASSET_FALLBACK]:
        od, ob, ofx = check_open(iq, asset)
        print(f"[OPEN] {asset}: digital={od} binary={ob} forex={ofx}")

    # Intento con EURUSD DIGITAL
    od, _, _ = check_open(iq, ASSET_PRIMARY)
    if od:
        ok, tid = try_digital(iq, ASSET_PRIMARY)
        if ok:
            print(f"[✓] DIGITAL enviada id={tid} (no esperamos resultado).")
            iq.close(); return
        else:
            print("[!] DIGITAL EURUSD no pudo enviarse. Probamos BINARY EURUSD…")
            ok2, oid = try_binary(iq, ASSET_PRIMARY)
            if ok2:
                print(f"[✓] BINARY enviada id={oid}.")
                iq.close(); return

    # Intento con EURUSD-OTC
    od2, ob2, _ = check_open(iq, ASSET_FALLBACK)
    if od2:
        ok, tid = try_digital(iq, ASSET_FALLBACK)
        if ok:
            print(f"[✓] DIGITAL OTC enviada id={tid}.")
            iq.close(); return
    if ob2:
        ok2, oid = try_binary(iq, ASSET_FALLBACK)
        if ok2:
            print(f"[✓] BINARY OTC enviada id={oid}.")
            iq.close(); return

    print("[x] Ningún canal aceptó la orden de prueba en este momento.")
    iq.close()

if __name__ == "__main__":
    main()
