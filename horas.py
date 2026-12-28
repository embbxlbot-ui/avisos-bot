"""Análisis puntual de horarios. Manda las cifras por Telegram; el registro, que es público, no lleva ninguna."""
import statistics
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import estadisticas as e

DIAS = "lunes martes miércoles jueves viernes sábado domingo".split()
FRANJAS = [(0, 8), (8, 11), (11, 14), (14, 17), (17, 20), (20, 24)]


def conectados(ahora):
    """Media de seguidores conectados por hora de Bruselas. Las horas se cuentan desde el inicio del día de Meta."""
    horas = defaultdict(list)
    hasta = ahora.replace(hour=0, minute=0, second=0, microsecond=0)
    filas = e.instagram(f"{e.USER}/insights", metric="online_followers", period="lifetime",
                        since=int((hasta - timedelta(days=28)).timestamp()), until=int(hasta.timestamp())).get("data") or []
    for v in (filas[0].get("values") if filas else None) or []:
        fin = datetime.strptime(v["end_time"], "%Y-%m-%dT%H:%M:%S%z")
        for h, n in (v.get("value") or {}).items():
            horas[(fin - timedelta(hours=24) + timedelta(hours=int(h))).astimezone(e.ZONA).hour].append(n)
    return {h: statistics.mean(x) for h, x in horas.items()}


def grupo(filas, clave):
    g = defaultdict(list)
    for f in filas:
        g[f[clave]].append(f["views"])
    return [f"{k}: mediana {e.numero(round(statistics.median(v)))} (de {len(v)})"
            for k, v in sorted(g.items(), key=lambda x: -statistics.median(x[1]))]


def main():
    ahora = datetime.now(e.ZONA)
    try:
        online = conectados(ahora)
        print("online_followers:", "con datos" if online else "vacío")
    except e.Fallo as f:
        online = {}
        print("online_followers:", f)
    media = e.instagram(f"{e.USER}/media", fields="id,caption,timestamp,media_type,media_product_type", limit=100).get("data") or []

    def una(m):
        d = datetime.strptime(m["timestamp"], "%Y-%m-%dT%H:%M:%S%z").astimezone(e.ZONA)
        datos = e.datos_publicacion(m)
        a, b = next(f for f in FRANJAS if f[0] <= d.hour < f[1])
        return {"fecha": d, "titulo": e.titular(m)[:45], "franja": f"{a} a {b} h", "dia": DIAS[d.weekday()],
                "formato": {"IMAGE": "imagen", "CAROUSEL_ALBUM": "carrusel", "VIDEO": "vídeo"}.get(m["media_type"], m["media_type"]),
                "views": datos.get("views"), "reach": datos.get("reach")}

    with ThreadPoolExecutor(4) as p:
        todas = list(p.map(una, media))
    # solo datos que ya son públicos en el perfil: cuándo y en qué formato se publicó
    print("publicaciones:", len(todas))
    for clave in ("franja", "dia", "formato"):
        print(clave, dict(Counter(f[clave] for f in todas)))
    print("por mes", dict(Counter(f"{f['fecha']:%Y-%m}" for f in todas)))
    filas = [f for f in todas if f["views"] is not None]
    print("todas con datos:", len(filas) == len(todas))

    t = ["Horarios de publicación en @espana.bxl", ""]
    if online:
        t.append("Seguidores conectados de media por hora (hora de Bruselas, últimas 4 semanas):")
        t += [f"{h:02d} h: {e.numero(round(online[h]))}" for h in sorted(online)]
    else:
        t.append("Instagram no da las horas de conexión de los seguidores.")
    for titulo, clave in (("franja", "franja"), ("día", "dia"), ("formato", "formato")):
        t += ["", f"Visualizaciones por {titulo}:"] + grupo(filas, clave)
    t += ["", "Últimas publicaciones:"]
    t += [f"{f['fecha']:%d/%m %H:%M} {f['titulo']}: {e.numero(f['views'])} visualizaciones, "
          f"{e.numero(f['reach'] or 0)} cuentas" for f in filas[:15]]
    e.telegram("\n".join(t))
    print("Enviado.")


if __name__ == "__main__":
    try:
        main()
    except e.Fallo as f:
        raise SystemExit(f"Error: {f}")
    except Exception as x:   # el texto podría llevar cifras o claves
        raise SystemExit(f"Error: {type(x).__name__}") from None
