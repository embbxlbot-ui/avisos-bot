"""Manda por Telegram las estadísticas semanales de la cuenta. Solo lee de Instagram.

El repositorio y sus registros son públicos: aquí no se imprime ninguna cifra, ninguna respuesta
de Instagram ni el texto de las excepciones, que pueden llevar el token.

  python estadisticas.py               manda el resumen
  python estadisticas.py --comprobar   prueba qué datos da Instagram y solo dice si los acepta
"""
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

IG = "https://graph.instagram.com/v22.0"
TOKEN = os.environ.get("IG_TOKEN", "").strip()
USER = os.environ.get("IG_USER_ID", "").strip()
ZONA = ZoneInfo("Europe/Brussels")
MESES = ("enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre").split()
FORMATOS = {"POST": "publicaciones", "FEED": "publicaciones", "CAROUSEL_CONTAINER": "publicaciones",
            "STORY": "stories", "REEL": "reels", "REELS": "reels", "AD": "anuncios"}
CUENTA = [("views", "Visualizaciones"), ("reach", "Cuentas alcanzadas"),
          ("profile_views", "Visitas al perfil"), ("total_interactions", "Interacciones"), ("profile_links_taps", "Toques en los botones de contacto")]
POR_PUBLICACION = ["views", "reach", "likes", "comments", "saved", "shares", "profile_visits"]


class Fallo(Exception):
    """Error con un texto que se puede enseñar."""

    def __init__(self, texto, codigo=None):
        super().__init__(texto)
        self.codigo = codigo


def instagram(ruta, **params):
    for intento in range(3):
        try:
            r = requests.get(f"{IG}/{ruta}", params={**params, "access_token": TOKEN}, timeout=30)
            datos = r.json()
        except (requests.RequestException, ValueError) as e:
            fallo = Fallo(f"no se pudo hablar con Instagram ({type(e).__name__})")
        else:
            if r.ok and "error" not in datos:
                return datos
            codigo = (datos.get("error") or {}).get("code")
            fallo = Fallo(f"Instagram respondió con el error {r.status_code}, código {codigo}", codigo)
            if r.status_code < 500:
                break
        if intento < 2:
            time.sleep(10 * (intento + 1))
    raise fallo


def dato_cuenta(metrica, desde, hasta, desglose=None):
    """(total, {valor del desglose: cifra}). El total es None si Instagram no da el dato."""
    extra = {"breakdown": desglose} if desglose else {}
    filas = instagram(f"{USER}/insights", metric=metrica, period="day", metric_type="total_value",
                      since=int(desde.timestamp()), until=int(hasta.timestamp()), **extra).get("data") or []
    if not filas:
        return None, {}
    total = filas[0].get("total_value") or {}
    partes = {r["dimension_values"][0]: r["value"]
              for b in total.get("breakdowns") or [] for r in b.get("results") or []}
    return total.get("value"), partes


def dato_opcional(*args, **kwargs):
    """Como dato_cuenta, pero un dato que Instagram no da no estropea el resumen entero."""
    try:
        return dato_cuenta(*args, **kwargs)
    except Fallo as e:
        if e.codigo == 190:   # el token no vale: fallarían todos
            raise
        return None, {}


def datos_publicacion(media):
    datos = {}
    for metrica in POR_PUBLICACION:   # de una en una: si se piden juntas y falla una, fallan todas
        try:
            filas = instagram(f"{media['id']}/insights", metric=metrica).get("data") or []
        except Fallo:
            continue
        if filas and filas[0].get("values"):
            datos[metrica] = filas[0]["values"][0].get("value")
    return datos


def publicaciones(desde, hasta):
    lista = instagram(f"{USER}/media", fields="id,caption,timestamp,permalink", limit=100).get("data") or []
    return [m for m in lista
            if desde <= datetime.strptime(m["timestamp"], "%Y-%m-%dT%H:%M:%S%z") < hasta]


def fecha(d):
    return f"{d.day} de {MESES[d.month - 1]}"


def numero(n):
    return f"{n:,}".replace(",", ".")


def cuantos(n, uno, varios):
    return f"{numero(n)} {uno if n == 1 else varios}"


def comparado(ahora, antes):
    if antes is None:
        return ""
    if ahora == antes:
        return " (igual que la semana anterior)"
    return f" ({numero(antes)} la semana anterior)"


def titular(media):
    primera = next((x.strip() for x in (media.get("caption") or "").splitlines() if x.strip()), "Sin texto")
    return primera if len(primera) <= 90 else primera[:89].rsplit(" ", 1)[0] + "…"


def linea_seguidores(total, guardado):
    """guardado es "2026-12-20 41", la cifra del resumen anterior."""
    texto = f"Seguidores: {numero(total)}"
    try:
        dia, antes = guardado.split()
        dia, cambio = datetime.strptime(dia, "%Y-%m-%d"), total - int(antes)
    except ValueError:
        return texto
    if cambio == 0:
        return f"{texto} (los mismos que el {fecha(dia)})"
    return f"{texto} ({numero(abs(cambio))} {'más' if cambio > 0 else 'menos'} que el {fecha(dia)})"


def resumen(ahora, guardado=""):
    """Devuelve (texto del mensaje, seguidores)."""
    hasta = ahora.replace(hour=0, minute=0, second=0, microsecond=0)
    desde, previa = hasta - timedelta(days=7), hasta - timedelta(days=14)
    seguidores = instagram("me", fields="followers_count").get("followers_count")

    lineas = [f"Estadísticas de @espana.bxl, del {fecha(desde)} al {fecha(hasta - timedelta(days=1))}", ""]
    if seguidores is not None:
        lineas.append(linea_seguidores(seguidores, guardado))
    altas = dato_opcional("follows_and_unfollows", desde, hasta, "follow_type")[1]
    if altas:
        lineas.append(f"Han empezado a seguirla: {numero(altas.get('FOLLOWER', 0))}. "
                      f"La han dejado: {numero(altas.get('NON_FOLLOWER', 0))}")

    hay, visitas_perfil = False, None
    for metrica, nombre in CUENTA:
        valor = dato_opcional(metrica, desde, hasta)[0]
        if valor is None:
            continue
        if metrica == "profile_views":   # Meta ya no la documenta: un 0 puede ser que no la cuente
            if not valor:
                continue
            visitas_perfil = valor
        hay = True
        lineas.append(f"{nombre}: {numero(valor)}{comparado(valor, dato_opcional(metrica, previa, desde)[0])}")
        if metrica == "views" and valor:
            suma = {}
            for tipo, n in dato_opcional("views", desde, hasta, "media_product_type")[1].items():
                clave = FORMATOS.get(tipo, "otros")
                suma[clave] = suma.get(clave, 0) + n
            if suma:
                orden = sorted(suma.items(), key=lambda x: -x[1])
                lineas.append("  Por formato: " + ", ".join(f"{k} {numero(n)}" for k, n in orden))

    subidas = publicaciones(desde, hasta)
    con_datos = [(m, datos_publicacion(m)) for m in subidas]
    visitas = [d["profile_visits"] for _, d in con_datos if d.get("profile_visits") is not None]
    if visitas and visitas_perfil is None:
        lineas.append(f"Visitas al perfil desde las publicaciones de la semana: {numero(sum(visitas))}")
    if not hay:
        lineas.append("Instagram no ha dado los datos generales de esta semana.")

    lineas.append("")
    mejores = sorted((x for x in con_datos if x[1].get("views") is not None), key=lambda x: -x[1]["views"])[:3]
    if not subidas:
        lineas.append("Esta semana no hubo publicaciones en el feed.")
    elif not mejores:
        lineas.append(f"Publicaciones de la semana: {len(subidas)}. Instagram aún no da sus datos.")
    else:
        lineas.append(f"Publicaciones de la semana: {len(subidas)}. Las más vistas:")
        for i, (m, d) in enumerate(mejores, 1):
            detalle = [cuantos(d["views"], "visualización", "visualizaciones")]
            for clave, uno, varios in (("likes", "me gusta", "me gusta"), ("comments", "comentario", "comentarios"),
                                       ("saved", "guardado", "guardados"), ("shares", "compartido", "compartidos")):
                if d.get(clave):
                    detalle.append(cuantos(d[clave], uno, varios))
            lineas += ["", f"{i}. {titular(m)}", ", ".join(detalle), m.get("permalink", "")]

    lineas += ["", "Instagram puede tardar hasta 48 horas en contarlo todo, así que las cifras de los "
                   "últimos días pueden subir."]
    return "\n".join(lineas), seguidores


def telegram(texto):
    try:
        requests.post(f"https://api.telegram.org/bot{os.environ['TG_TOKEN']}/sendMessage",
                      json={"chat_id": os.environ["TG_CHAT_ID"], "text": texto[:4000],
                            "link_preview_options": {"is_disabled": True}}, timeout=30).raise_for_status()
    except requests.RequestException as e:
        raise Fallo(f"no se pudo escribir por Telegram ({type(e).__name__})") from None


def guardar(seguidores, hoy):
    """La cifra va a un secreto porque los archivos del repositorio son públicos."""
    r = subprocess.run(["gh", "secret", "set", "IG_SEGUIDORES"], input=f"{hoy:%Y-%m-%d} {seguidores}",
                       text=True, capture_output=True)
    print("Seguidores guardados para comparar." if r.returncode == 0
          else "::warning::No se pudieron guardar los seguidores para la próxima comparación.")


def comprobar(ahora):
    """Dice qué datos acepta Instagram, sin cifras."""
    hasta = ahora.replace(hour=0, minute=0, second=0, microsecond=0)
    desde = hasta - timedelta(days=7)

    def prueba(nombre, f):
        try:
            f()
            print(f"{nombre}: aceptado")
            return True
        except Fallo as e:
            print(f"{nombre}: {e}")
            return False

    prueba("followers_count", lambda: instagram("me", fields="followers_count"))
    bien = [prueba(m, lambda: dato_cuenta(m, desde, hasta)) for m, _ in CUENTA]
    prueba("views por formato", lambda: dato_cuenta("views", desde, hasta, "media_product_type"))
    prueba("follows_and_unfollows", lambda: dato_cuenta("follows_and_unfollows", desde, hasta, "follow_type"))
    ultimas = instagram(f"{USER}/media", fields="id", limit=1).get("data") or []
    for m in POR_PUBLICACION if ultimas else []:
        prueba(f"publicación, {m}", lambda: instagram(f"{ultimas[0]['id']}/insights", metric=m))
    prueba("resumen completo", lambda: resumen(ahora))
    if not any(bien):
        sys.exit("El token no puede leer estadísticas.")


def main():
    ahora = datetime.now(ZONA)
    if "--comprobar" in sys.argv:
        return comprobar(ahora)
    try:
        guardado = os.environ.get("IG_SEGUIDORES", "")
        texto, seguidores = resumen(ahora, guardado)
        telegram(texto)
    except Fallo as e:
        try:
            telegram(f"No se pudieron preparar las estadísticas de Instagram: {e}.")
        except Fallo as otro:
            print(otro)
        sys.exit(f"Error: {e}")
    print("Resumen enviado.")
    # una prueba a mano no cambia la cifra con la que se compara el domingo
    if seguidores is not None and (os.environ.get("GITHUB_EVENT_NAME") == "schedule" or not guardado):
        guardar(seguidores, ahora)


if __name__ == "__main__":
    main()
