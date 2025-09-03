from iqoptionapi.stable_api import IQ_Option

EMAIL = "bohorquezvillamiljonathan@gmail.com"
PASSWORD = "Aknas!5.213sde"

iq = IQ_Option(EMAIL, PASSWORD)
print("[*] Conectando...")
iq.connect()

# Cambiar a balance de práctica (demo)
iq.change_balance("PRACTICE")

try:
    balance = iq.get_balance()
    print(f"OK. Balance práctica: {balance}")
except Exception as e:
    print("Error al obtener balance:", e)

try:
    iq.close()
except:
    pass
