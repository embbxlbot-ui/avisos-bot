"""Prueba suelta: qué contesta la web de la embajada de Portugal a GitHub. No publica nada."""
import re, requests

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; avisos-bot/1.0)"}
r = requests.get("https://bruxelas.embaixadaportugal.mne.gov.pt/pt/a-embaixada/noticias", headers=HEADERS, timeout=30)
print("CODIGO", r.status_code, {k: v for k, v in r.headers.items() if k.lower() in ("server", "content-type", "cf-mitigated", "retry-after", "x-cdn")})
texto = re.sub(r"(?s)<(script|style).*?</\1>", "", r.text)
print("TEXTO", " ".join(re.sub(r"<[^>]+>", " ", texto).split())[:700])
