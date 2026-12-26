"""Renueva IG_TOKEN y guarda el nuevo en los secretos del repositorio.

El repositorio y sus registros son públicos: aquí no se imprime ninguna respuesta de Instagram
ni el texto de las excepciones, porque pueden llevar el token.
"""
import os
import subprocess
import sys

import requests

IG = "https://graph.instagram.com"


class Fallo(Exception):
    """Error con un texto que se puede enseñar."""


def instagram(ruta, **params):
    try:
        r = requests.get(f"{IG}/{ruta}", params=params, timeout=30)
        datos = r.json()
    except (requests.RequestException, ValueError) as e:
        raise Fallo(f"no se pudo hablar con Instagram ({type(e).__name__})") from None
    if not r.ok or "error" in datos:
        codigo = (datos.get("error") or {}).get("code")
        raise Fallo(f"Instagram respondió con el error {r.status_code}, código {codigo}")
    return datos


def gh(*args, entrada=None):
    return subprocess.run(["gh", *args], input=entrada, text=True, capture_output=True).returncode == 0


def renovar():
    if not os.environ.get("GH_TOKEN"):
        raise Fallo("falta el secreto CLAVE_SECRETOS")
    # se comprueba antes de renovar que la clave sirve para guardar
    if not gh("api", f"repos/{os.environ['GH_REPO']}/actions/secrets/public-key"):
        raise Fallo("GitHub no acepta CLAVE_SECRETOS. Puede haber caducado o no tener el permiso Secrets")

    datos = instagram("refresh_access_token", grant_type="ig_refresh_token",
                      access_token=os.environ["IG_TOKEN"].strip())
    nuevo = datos.get("access_token")
    if not nuevo:
        raise Fallo("Instagram no devolvió un token")
    print(f"::add-mask::{nuevo}", flush=True)   # GitHub lo tapa en el registro desde aquí
    instagram("me", fields="user_id", access_token=nuevo)   # el nuevo funciona

    if not gh("secret", "set", "IG_TOKEN", entrada=nuevo):
        raise Fallo("no se pudo guardar el token nuevo en GitHub")
    print(f"Token renovado. Caduca dentro de {int(datos.get('expires_in', 0)) // 86400} días.")


def avisar(texto):
    try:
        requests.post(f"https://api.telegram.org/bot{os.environ['TG_TOKEN']}/sendMessage",
                      json={"chat_id": os.environ["TG_CHAT_ID"], "text": texto}, timeout=30).raise_for_status()
    except requests.RequestException as e:
        print(f"No se pudo avisar por Telegram ({type(e).__name__})")


if __name__ == "__main__":
    try:
        renovar()
    except Fallo as e:
        avisar(f"⚠️ No se pudo renovar el token de Instagram: {e}. "
               "Se volverá a intentar la semana que viene. Sin renovar, caduca a los 60 días.")
        sys.exit(f"Error: {e}")
