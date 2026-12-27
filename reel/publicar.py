"""Publica un reel a una hora fija, una sola vez.

Lo prepara nada más arrancar, para que cualquier fallo se vea con tiempo, y espera. Cinco minutos
antes vuelve a leer plan.json y texto.txt de la rama: si el texto ha cambiado, lo prepara otra vez,
y si "estado" no es "publicar", no sale.
"""
import json, os, subprocess, sys, time
from datetime import datetime, timedelta

import requests

API = "https://graph.instagram.com/v22.0"
TOKEN, USER = os.environ["IG_TOKEN"], os.environ["IG_USER_ID"]
REPO, SHA, RAMA = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"], os.environ["GITHUB_REF_NAME"]


def ig(metodo, ruta, **datos):
    """Llama a Instagram. Los errores no llevan la dirección, porque incluye la clave y el registro es público."""
    datos["access_token"] = TOKEN
    try:
        r = requests.request(metodo, f"{API}/{ruta}", timeout=60, **{"params" if metodo == "GET" else "data": datos})
        return r.json()
    except (requests.RequestException, ValueError) as e:
        return {"error": {"message": type(e).__name__}}


def error(r):
    e = r.get("error") or {}
    return {k: e.get(k) for k in ("message", "code", "error_subcode", "error_user_msg")} if isinstance(e, dict) else str(e)


def leer():
    subprocess.run(["git", "fetch", "-q", "origin", RAMA], check=True)
    ver = lambda f: subprocess.run(["git", "show", f"FETCH_HEAD:reel/{f}"], check=True, capture_output=True, text=True).stdout
    return json.loads(ver("plan.json")), ver("texto.txt").strip()


def ya_publicado(texto):
    """Enlace si la publicación ya está en el perfil. Si no se puede saber, se para: mejor no salir que salir dos veces."""
    for _ in range(4):
        r = ig("GET", f"{USER}/media", fields="id,caption,permalink,media_type,timestamp", limit=15)
        if "data" in r:
            titulo = texto.split("\n")[0]
            return next((p["permalink"] for p in r["data"] if (p.get("caption") or "").split("\n")[0].strip() == titulo), None)
        time.sleep(10)
    sys.exit(f"No se puede leer el perfil: {error(r)}")


def preparar(plan, texto):
    url = f"https://cdn.jsdelivr.net/gh/{REPO}@{SHA}/reel/{plan['video']}"
    for intento in range(3):
        r = ig("POST", f"{USER}/media", media_type="REELS", video_url=url, caption=texto, share_to_feed="true", thumb_offset=plan["portada_ms"])
        if "id" in r:
            for _ in range(40):
                e = ig("GET", r["id"], fields="status_code,status")
                if e.get("status_code") == "FINISHED":
                    print("Reel preparado", flush=True)
                    return r["id"]
                if e.get("status_code") in ("ERROR", "EXPIRED"):
                    break
                time.sleep(8)
            print("Instagram no lo ha preparado:", e.get("status_code"), e.get("status"), flush=True)
        else:
            print("Instagram lo rechaza:", error(r), flush=True)
        time.sleep(20)
    sys.exit("No se ha podido preparar el reel.")


def esperar(hasta):
    print(f"Espera hasta las {hasta:%H:%M:%S}", flush=True)
    while (falta := (hasta - datetime.now(hasta.tzinfo)).total_seconds()) > 0:
        time.sleep(min(falta, 60))


plan, texto = leer()
cuando = datetime.fromisoformat(plan["cuando"])
if datetime.now(cuando.tzinfo) > cuando + timedelta(minutes=25):
    sys.exit("Ha pasado la hora: no se publica.")
if enlace := ya_publicado(texto):
    sys.exit(f"Ya estaba publicado: {enlace}")
cid = preparar(plan, texto)
esperar(cuando - timedelta(minutes=5))
plan, nuevo = leer()
if plan["estado"] != "publicar":
    sys.exit("Cancelado en plan.json: no se publica.")
if nuevo != texto:
    texto = nuevo
    print("El texto ha cambiado", flush=True)
    cid = preparar(plan, texto)
esperar(cuando)
if leer()[0]["estado"] != "publicar":
    sys.exit("Cancelado en plan.json: no se publica.")
if enlace := ya_publicado(texto):
    sys.exit(f"Ya estaba publicado: {enlace}")
for intento in range(4):
    r = ig("POST", f"{USER}/media_publish", creation_id=cid)
    if "id" in r:
        break
    print("Respuesta al publicar:", error(r), flush=True)
    time.sleep(15)
    if ig("GET", cid, fields="status_code").get("status_code") == "PUBLISHED":   # salió aunque la respuesta fallara
        break
else:
    sys.exit("No se ha publicado.")
print(f"Publicado a las {datetime.now(cuando.tzinfo):%H:%M:%S}", flush=True)
for _ in range(6):
    if enlace := ya_publicado(texto):
        print("Enlace:", enlace)
        break
    time.sleep(10)
