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
medios = leer(f"{user}/media", fields="id,caption,timestamp,permalink,media_type,comments_count", limit=15)
for m in medios.get("data", []):
    m["comentarios"] = leer(f"{m['id']}/comments", limit=50,
                            fields="id,text,username,timestamp,replies{id,text,username,timestamp}")
    m["comentarios"].pop("paging", None)
medios.pop("paging", None)   # lleva el token
texto = json.dumps(medios).replace(os.environ["IG_TOKEN"].strip(), "***")
c = subprocess.run(["openssl", "smime", "-encrypt", "-aes256", "-binary", "-outform", "PEM", "comentario/c.pem"],
                   input=texto.encode(), capture_output=True, check=True)
print(c.stdout.decode())
