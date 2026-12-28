"""Prueba suelta: ¿responden estas webs desde GitHub? Pocas visitas y espaciadas. No publica nada."""
import time, requests

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; avisos-bot/1.0)"}
URLS = ["https://www.gov.br/mre/pt-br/consulado-bruxelas/noticias-do-consulado",
        "https://bruxelas.embaixadaportugal.mne.gov.pt/pt/a-embaixada/noticias"]
for vuelta in range(3):
    for url in URLS:
        try:
            r = requests.get(url, headers=HEADERS, timeout=30)
            reto = "support id" in r.text.lower() or "what code is in the image" in r.text.lower()
            lista = "Encceja Exterior 2026" in r.text or "1º trimestre de 2027" in r.text
            print(vuelta + 1, r.status_code, len(r.content), "CONTROL" if reto else "sin control",
                  "con avisos" if lista else "SIN avisos", url, flush=True)
        except requests.RequestException as e:
            print(vuelta + 1, "FALLO", type(e).__name__, url, flush=True)
    time.sleep(60 if vuelta < 2 else 0)
