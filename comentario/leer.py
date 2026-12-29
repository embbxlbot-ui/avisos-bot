"""Lee los comentarios de las últimas publicaciones. Todo lo leído se guarda cifrado: el registro es público."""
import json
import os
import subprocess

import requests

IG = "https://graph.instagram.com/v22.0"


def leer(ruta, **p):
    try:
        return requests.get(f"{IG}/{ruta}", params={**p, "access_token": os.environ["IG_TOKEN"].strip()}, timeout=30).json()
    except Exception as e:
        return {"fallo": type(e).__name__}


user = os.environ["IG_USER_ID"].strip()
M = "18345682129273715"
medios = {
    "expandido": leer(M, fields="comments_count,comments{id,text,username,from,timestamp,hidden,parent_id}"),
    "solo_id": leer(f"{M}/comments"),
    "borde": requests.get(f"{IG}/{M}/comments", params={"fields": "id,text,from", "access_token": os.environ["IG_TOKEN"].strip()}, timeout=30).headers.get("www-authenticate"),
    "yo": leer("me", fields="user_id,username,account_type"),
    "webhooks": leer(f"{user}/subscribed_apps"),
    "conversaciones": {k: v for k, v in leer(f"{user}/conversations", platform="instagram", limit=1).items() if k == "error"},
}
texto = json.dumps(medios).replace(os.environ["IG_TOKEN"].strip(), "***")
c = subprocess.run(["openssl", "smime", "-encrypt", "-aes256", "-binary", "-outform", "PEM", "comentario/c.pem"],
                   input=texto.encode(), capture_output=True, check=True)
print(c.stdout.decode())
