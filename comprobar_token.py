"""Comprueba si Instagram acepta IG_TOKEN. Solo lee: no publica nada ni muestra claves."""
import os
import sys

import requests

IG_API = "https://graph.instagram.com/v22.0"
TOKEN = os.environ.get("IG_TOKEN", "").strip()
USER = os.environ.get("IG_USER_ID", "").strip()


def limpia(texto):
    for secreto in (TOKEN, USER):
        if secreto:
            texto = texto.replace(secreto, "***")
    return texto


def lee(ruta, campos):
    """Devuelve la respuesta de Instagram, o None si hay un fallo (que se imprime)."""
    try:
        r = requests.get(f"{IG_API}/{ruta}",
                         params={"fields": campos, "access_token": TOKEN}, timeout=30)
        datos = r.json()
    except (requests.RequestException, ValueError) as e:
        # el texto de la excepción puede llevar la dirección con el token
        print(f"  Fallo de conexión: {type(e).__name__}")
        return None
    if r.ok and "error" not in datos:
        return datos
    error = datos.get("error", {})
    print(limpia(f"  Error {r.status_code}, código {error.get('code')}: {error.get('message')}"))
    return None


def main():
    if not TOKEN or not USER:
        sys.exit("Falta IG_TOKEN o IG_USER_ID en los secretos.")

    print("1. Token")
    yo = lee("me", "user_id,username")
    if not yo:
        sys.exit("Instagram no acepta el token.")
    print(f"  Aceptado. Cuenta: @{yo.get('username')}")

    print("2. IG_USER_ID")
    cuenta = lee(USER, "username")
    if not cuenta or cuenta.get("username") != yo.get("username"):
        sys.exit("IG_USER_ID no corresponde a la cuenta del token.")
    print("  Corresponde a la misma cuenta.")

    print("3. Permiso para publicar")
    limite = lee(f"{USER}/content_publishing_limit", "quota_usage")
    if limite is None:
        sys.exit("El token no puede consultar el límite de publicación.")
    print("  Instagram responde a la consulta del límite de publicación.")


if __name__ == "__main__":
    main()
