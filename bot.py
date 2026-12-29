"""
tweet2insta v2

1) Tweets: le mandas el enlace a tu bot de Telegram -> tarjeta con el texto -> te la propone.
2) Fuentes web (RSS, páginas vigiladas o cuentas de X, en sources.json): el bot detecta novedades,
   genera una tarjeta y te la propone por Telegram con botones Publicar / Descartar.

Lo que no descartes en 2 horas se publica solo. De 21:00 a 8:00 espera a la mañana,
salvo las emergencias del Centro de Crisis.

Se ejecuta en GitHub Actions. Cada vez revisa las fuentes, atiende Telegram unos minutos
y termina. El siguiente arranque lo programa .github/workflows/reloj.yml.
"""
import os, re, json, time, html, base64, hashlib, pathlib, subprocess
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import requests
import feedparser
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

import resumen
import traductor

# ---------------------------------------------------------------- configuración
TG_TOKEN = os.environ["TG_TOKEN"]
ALLOWED_CHAT = str(os.environ["TG_CHAT_ID"])    # solo acepta mensajes tuyos
IG_TOKEN = os.environ["IG_TOKEN"]
IG_USER = os.environ["IG_USER_ID"]
REPO = os.environ["GITHUB_REPOSITORY"]          # lo pone GitHub: usuario/repo
IG_API = "https://graph.instagram.com/v22.0"    # sube la versión si Meta la retira

DISCLAIMER = (
    "\n\nℹ️ Cuenta no oficial. Contenido compartido de fuentes oficiales; "
    "no nos responsabilizamos de cambios o información desactualizada. "
    "Confirma siempre en los canales oficiales."
)
WATERMARK = "Compartido por @espana.bxl · Se recomienda consultar canales oficiales"
LISTEN_MINUTES = 4            # cuánto tiempo escucha Telegram cada ejecución
ACTIVE_MINUTES = 10           # si le escribes o pulsas un botón, sigue escuchando este tiempo más
MAX_MINUTES = 25              # tope de cada ejecución
MAX_PROPOSALS_PER_RUN = 5       # como mucho 5 propuestas nuevas por ejecución
AUTO_HOURS = 2                  # lo que no se descarte en este tiempo se publica solo
QUIET_FROM, QUIET_TO = 21, 8    # de noche no sale nada solo (hora de Bruselas). El botón Publicar sí funciona
MORNING_GAP = 30                # minutos entre los avisos que esperan a la mañana
QUEUE_HOURS = 4                 # tiempo entre dos publicaciones de la cola
AUTO_LATE_HOURS = 24            # si el bot ha estado parado tanto tiempo, vuelve a avisar antes de publicar
AUTO_TRIES = 3                  # intentos de publicación automática de cada propuesta
REPEAT_DAYS = 14                # no repite un titular igual en estos días, aunque venga de otra fuente
TIMEZONE = ZoneInfo("Europe/Brussels")
PENDING_DAYS = 30               # una propuesta sin contestar caduca a los 30 días
PENDING_DAYS_STIB = 2           # los avisos de transporte sin fecha caducan antes
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; avisos-bot/1.0)"}

STATE = pathlib.Path("state.json")
SOURCES = json.loads(pathlib.Path("sources.json").read_text(encoding="utf-8"))
LINKS = pathlib.Path("enlaces.json")   # enlaces de las publicaciones, los lee index.html (página de la bio)
NEWS = pathlib.Path("noticias.json")    # noticias de los resúmenes publicados, las lee index.html
NEWS_DAYS = 30
QUEUE = pathlib.Path("cola.json")      # publicaciones preparadas que salen de una en una. El bot solo lo lee
MAX_LINKS = 50
BIO_RE = re.compile(r"\b(?:enlace|link)\s+en\s+(?:la\s+)?bio\b", re.I)
URL_RE = re.compile(r"https?://[^\s<>\"]+")
IMG_DIR = pathlib.Path("images")
IMG_DIR.mkdir(exist_ok=True)
TWEET_RE = re.compile(r"(?<![\w.])(?:https?://)?(?:www\.|mobile\.)?(?:twitter|x)\.com/(?:i/web|\w+)/status/(\d+)\S*")


# ---------------------------------------------------------------- utilidades
def tg(method, files=None, **params):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/{method}"
    if files:
        r = requests.post(url, data=params, files=files, timeout=60)
    else:
        r = requests.post(url, json=params, timeout=60)
    r.raise_for_status()
    return r.json()


def say(text, **extra):
    tg("sendMessage", chat_id=ALLOWED_CHAT, text=text[:4000], **extra)


def explain(e):
    """Un error en palabras normales, para Telegram. El detalle técnico queda en el registro de Actions."""
    detail = f"{type(e).__name__}: {e}"
    for secret in (IG_TOKEN, TG_TOKEN, ALLOWED_CHAT):
        detail = detail.replace(secret, "***")   # el registro es público
    print(f"[error] {detail}")
    info = e.args[0] if e.args else ""
    if isinstance(e, requests.RequestException):
        return "Una web no responde o ha rechazado la conexión."
    if isinstance(info, dict):   # respuesta de Instagram
        code = (info.get("error") or {}).get("code") if isinstance(info.get("error"), dict) else None
        if code == 190:
            return "Instagram ya no acepta la clave de acceso (IG_TOKEN). Hay que renovarla."
        if code in (4, 9, 17, 32, 613):
            return "Instagram no admite más publicaciones por ahora."
        return "Instagram la ha rechazado."
    if type(e) is RuntimeError:   # los escribe este archivo, ya en español
        return str(info)
    return "Ha fallado un paso del propio bot. Hay que revisar el código."


def git_push(message):
    subprocess.run(["git", "add", "-A"], check=True)
    if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 0:
        return
    subprocess.run(["git", "commit", "-m", message], check=True)
    for attempt in range(3):
        # se sincroniza con lo último del repositorio; si hay choque, ganan los cambios del bot
        subprocess.run(["git", "pull", "--rebase", "-X", "theirs"])
        if subprocess.run(["git", "push"]).returncode == 0:
            return
        time.sleep(5)
    raise RuntimeError("No se pudo subir al repositorio. Revisa los permisos de Actions (Read and write).")


def image_url(name):
    """URL pública de la imagen, servida por GitHub Pages."""
    owner, repo = REPO.split("/")
    host = f"{owner.lower()}.github.io"
    base = host if repo.lower() == host else f"{host}/{repo}"   # el repositorio usuario.github.io va en la raíz
    return f"https://{base}/images/{name}.jpg"


def wait_until_online(url, timeout=300):
    """Espera a que GitHub Pages publique la imagen (suele tardar 1-2 minutos)."""
    end = time.time() + timeout
    while time.time() < end:
        try:
            r = requests.head(url, timeout=15)
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
                return
        except requests.RequestException:
            pass
        time.sleep(10)
    raise RuntimeError(f"La imagen no está disponible en {url}. ¿Está activado GitHub Pages?")


def load_state():
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    state.setdefault("offset", 0)
    state.setdefault("seen", {})
    state.setdefault("pending", {})
    state.setdefault("titles", {})    # titulares propuestos hace poco, para no repetirlos
    state.setdefault("published", []) # propuestas ya publicadas
    state.setdefault("queue_done", [])  # publicaciones de cola.json ya hechas o abandonadas
    for old in ("x_read", "x_down", "x_last"):  # de versiones anteriores
        state.pop(old, None)
    for item in state["pending"].values():
        item["caption"] = drop_copy_link(item["caption"])
    state.setdefault("last", {})      # última propuesta de cada fuente con min_days
    return state


# ---------------------------------------------------------------- caducidad de las propuestas
def last_date_in(text, created):
    """Última fecha día/mes que cita un aviso de la STIB ("22/11", "10-11/10"), o None."""
    dates = []
    for d, m in re.findall(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?![\d/])", text):
        options = []
        for year in (created.year - 1, created.year, created.year + 1):
            try:
                options.append(date(year, int(m), int(d)))
            except ValueError:
                pass
        if options:   # el aviso no dice el año: el más cercano al día en que se propuso
            dates.append(min(options, key=lambda x: abs(x - created)))
    return max(dates, default=None)


def expired(item, today):
    created = date.fromisoformat(item["date"])
    if "Fuente: STIB" in item["caption"]:
        last = last_date_in(item["caption"].split("\n")[0], created)
        return today > (last or created + timedelta(days=PENDING_DAYS_STIB))
    return today > created + timedelta(days=PENDING_DAYS)


def remove_buttons(message_id):
    try:
        tg("editMessageReplyMarkup", chat_id=ALLOWED_CHAT, message_id=message_id,
           reply_markup={"inline_keyboard": []})
    except Exception:
        pass


def drop_pending(state, pid):
    """Retira una propuesta. Su enlace sigue en "seen", así que no se vuelve a proponer."""
    item = state["pending"].pop(pid)
    (IMG_DIR / f"{pid}.jpg").unlink(missing_ok=True)
    if item.get("message_id"):
        remove_buttons(item["message_id"])


def purge_pending(state, today=None):
    today = today or date.today()
    old = [pid for pid in read_queue_file().get("descartadas", []) if pid in state["pending"]]
    for pid, item in state["pending"].items():
        if pid in old:
            continue
        if "date" not in item and "link" in item:
            item["date"] = today.isoformat()   # propuestas del 26 dic 2026, antes de guardar la fecha
        if "date" not in item or expired(item, today):   # sin fecha ni enlace: anteriores al 26 dic 2026
            old.append(pid)
    for pid in old:
        drop_pending(state, pid)
    if old:
        print(f"{len(old)} propuestas caducadas")


# ---------------------------------------------------------------- enlaces de la bio
def load_links():
    return json.loads(LINKS.read_text(encoding="utf-8")) if LINKS.exists() else []


def save_links(links):
    LINKS.write_text(json.dumps(links[:MAX_LINKS], ensure_ascii=False, indent=1), encoding="utf-8")


def add_link(title, url, source="", origin=""):
    """Pone un enlace el primero en la página de la bio. Si la dirección ya estaba, la sustituye.
    origin ("es" o "be") fija el color cuando la dirección no dice de qué país es la fuente."""
    title = " ".join(title.split())
    if len(title) > 120:
        title = title[:120].rsplit(" ", 1)[0].rstrip(" ,;:…")
        if not title.endswith((".", "!", "?")):   # si el corte cae al final de una frase, no lleva puntos suspensivos
            title += "…"
    links = [x for x in load_links() if x["url"] != url]
    entry = {"title": title, "url": url, "source": source, "date": datetime.now().strftime("%Y-%m-%d")}
    if origin:
        entry["origin"] = origin
    links.insert(0, entry)
    save_links(links)


def save_news(item):
    """Guarda las noticias del resumen publicado, el día más reciente primero. Las lee index.html."""
    days = json.loads(NEWS.read_text(encoding="utf-8")) if NEWS.exists() else []
    if isinstance(days, dict):   # formato antiguo: un solo día
        days = [days]
    days = [{"date": item["date"], "news": item["digest"]}] + [d for d in days if d["date"] != item["date"]]
    NEWS.write_text(json.dumps(days[:NEWS_DAYS], ensure_ascii=False, indent=1), encoding="utf-8")


def link_from_caption(caption):
    """Título, enlace y fuente de un aviso del bot, sacados del pie de foto. None si no es un aviso."""
    title = caption.split("\n")[0]
    m = re.search(r"(?:Más información|También puedes copiarlo de aquí): (\S+)\nFuente: (.+)", caption)
    if m:   # publicaciones hasta el 28 dic 2026, que llevaban la dirección en el texto
        return title, m.group(1), m.group(2)
    m = re.search(r"Enlace en la bio\.\nFuente: (.+)", caption)
    if not m:
        return None
    source = m.group(1).strip()
    for x in load_links():   # la dirección está en la página de la bio
        if x["source"] == source and " ".join(title.split()).startswith(x["title"].rstrip("…")):
            return title, x["url"], source
    for src in SOURCES:
        if src["name"] == source:
            return title, src.get("link") or src["url"], source
    return None


def drop_copy_link(caption):
    """Quita "También puedes copiarlo de aquí: ..." de los textos preparados antes del 28 dic 2026."""
    return re.sub(r" También puedes copiarlo de aquí: \S+", "", caption)


def clean_url(url):
    return url.rstrip(".,;:!?)")


def handle_bio(text):
    """Para publicaciones hechas a mano: 'bio <enlace> <título>' añade y 'bio quitar <enlace>' borra."""
    m = URL_RE.search(text)
    if not m:
        say("Escribe: bio <enlace> <título>\nPara borrarlo: bio quitar <enlace>")
        return
    url = clean_url(m.group(0))
    rest = " ".join((text[:m.start()] + " " + text[m.end():]).split())[3:].strip()   # sin "bio"
    if rest.lower() == "quitar":
        links = load_links()
        kept = [x for x in links if x["url"] != url]
        save_links(kept)
        say("🗑️ Enlace quitado de la bio" if len(kept) < len(links) else "Ese enlace no estaba en la bio")
        return
    domain = urlparse(url).netloc.removeprefix("www.")
    add_link(rest or domain, url, domain)
    say("🔗 Enlace añadido a la bio. Tarda 1-2 minutos en verse.")


# ---------------------------------------------------------------- imágenes
ACCOUNT = "@espana.bxl"

# Las fotos cuadradas o verticales van al lado del texto, y las apaisadas, debajo
TWEET_LAYOUT = """() => {
  const m = document.querySelector('.m');
  if (m && m.naturalWidth < 1.3 * m.naturalHeight) document.querySelector('.w').classList.add('side');
}"""

CARD_TEMPLATE = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<link href="https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@62..125,100..900&display=swap" rel="stylesheet">
<style>body { margin: 0; } .s:empty { display: none; }</style></head><body>
<div style="width: 1080px; height: 1350px; box-sizing: border-box; background: __BG__; color: #FFFFFF; font-family: Archivo, 'DejaVu Sans', sans-serif; display: flex; flex-direction: column">
<div class="f" style="flex: 1; min-height: 0; padding: 84px 80px 60px; display: flex; flex-direction: column; gap: 44px; overflow: hidden">
<svg viewBox="0 0 640 176" aria-hidden="true" width="300" height="83" style="flex: none; display: block"><path fill="#E3B23C" d="M0.0 50.8C57.6 18.0 115.2 0.0 179.2 0.0C281.6 0.0 358.4 82.0 460.8 82.0C524.8 82.0 582.4 64.0 640.0 31.2V125.2C582.4 158.0 524.8 176.0 460.8 176.0C358.4 176.0 281.6 94.0 179.2 94.0C115.2 94.0 57.6 112.0 0.0 144.8Z"/></svg>
<h1 class="t" style="margin: 0; font-size: 100px; font-weight: 800; font-stretch: 78%; letter-spacing: -0.012em; line-height: 1; text-wrap: balance; overflow-wrap: break-word">__TITLE__</h1>
<p class="s" style="margin: 0; font-size: 38px; line-height: 1.38; font-weight: 500">__SUMMARY__</p>
</div>
<div style="flex: none; background: #FFFFFF; color: #0F2341; padding: 44px 80px 40px; display: flex; flex-direction: column; gap: 34px">
<div style="display: flex; align-items: flex-end; justify-content: space-between; gap: 48px">
<div style="display: flex; flex-direction: column; gap: 8px">
<p style="margin: 0; font-size: 38px; line-height: 1.14; font-weight: 800; font-stretch: 80%">__SRC__</p>
<p style="margin: 0; font-size: 29px; line-height: 1.35; font-weight: 500">Aviso del __DATE__<br>Enlace en la bio, __DOMAIN__</p>
</div>
<svg viewBox="0 0 1648 932" role="img" aria-label="bxl con tilde" width="176" height="100" style="flex: none; display: block"><path fill="#0F2341" d="M380 932Q325 932 276 911Q228 890 195 842H187L171 920H0V0H211V445H218Q238 422 265 408Q291 394 322 387Q352 380 380 380Q454 380 511 410Q567 440 599 501Q631 562 631 655Q631 749 599 811Q567 872 511 902Q454 932 380 932ZM314 781Q352 781 375 767Q398 753 408 729Q419 705 419 674V638Q419 608 408 584Q398 560 375 546Q352 531 314 531Q286 531 266 541Q246 550 234 566Q221 581 215 602Q209 623 209 646V666Q209 697 220 724Q230 750 254 765Q277 781 314 781ZM653 920L884 640L675 392H933L1031 528H1036L1134 392H1376L1164 645L1390 920H1134L1018 758H1013L897 920ZM1437 920V0H1648V920Z"/><path fill="#8E1B2C" d="M273.0 91.6C372.2 36.4 471.4 6.0 581.6 6.0C757.9 6.0 890.1 144.0 1066.4 144.0C1176.6 144.0 1275.8 113.6 1375.0 58.4V224.4C1275.8 279.6 1176.6 310.0 1066.4 310.0C890.1 310.0 757.9 172.0 581.6 172.0C471.4 172.0 372.2 202.4 273.0 257.6Z"/></svg>
</div>
<p style="margin: 0; font-size: 22px; line-height: 1.3; font-weight: 500; font-stretch: 88%; white-space: nowrap; color: #4A5669">Cuenta no oficial. __WATERMARK__</p>
</div>
</div>
</body></html>"""

# Tarjeta de un tweet. Sin la foto de perfil de la cuenta, para que no parezca una publicación suya.
TWEET_TEMPLATE = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<link href="https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@62..125,100..900&display=swap" rel="stylesheet">
<style>body, p { margin: 0; } .t:empty, .n:empty { display: none; }
.t { overflow-wrap: break-word; }
.w { flex: 1 1 0; display: flex; flex-direction: column; gap: 36px; }
.w:not(:has(.m)) { flex: none; }
.m { flex: 1 1 0; min-height: 400px; object-fit: contain; object-position: left top; display: block; }
.side { flex-direction: row; } .side .t { flex: 1 1 0 !important; min-width: 0; } .side .m { flex: none; width: 480px; min-height: 0; max-height: 100%; }</style></head><body>
<div style="width: 1080px; height: 1350px; box-sizing: border-box; background: __BG__; color: #FFFFFF; font-family: Archivo, 'DejaVu Sans', 'Noto Color Emoji', sans-serif; display: flex; flex-direction: column">
<div class="f" style="flex: 1; min-height: 0; padding: 64px 80px 52px; display: flex; flex-direction: column; gap: 36px; overflow: hidden">
<div style="flex: none; display: flex; align-items: center; justify-content: space-between; gap: 40px">
<svg viewBox="0 0 640 176" aria-hidden="true" width="218" height="60" style="flex: none; display: block"><path fill="#E3B23C" d="M0.0 50.8C57.6 18.0 115.2 0.0 179.2 0.0C281.6 0.0 358.4 82.0 460.8 82.0C524.8 82.0 582.4 64.0 640.0 31.2V125.2C582.4 158.0 524.8 176.0 460.8 176.0C358.4 176.0 281.6 94.0 179.2 94.0C115.2 94.0 57.6 112.0 0.0 144.8Z"/></svg>
<p style="font-size: 36px; font-weight: 700; font-stretch: 84%; white-space: nowrap">Tweet de @__USER__</p>
</div>
<div class="w">
<p class="t" style="flex: none; font-weight: 700; font-stretch: 80%; letter-spacing: -0.006em; line-height: 1.12; white-space: pre-line">__TEXT__</p>
__PHOTO__
</div>
<p class="n" style="flex: none; font-size: 30px; line-height: 1.3; font-weight: 600; color: #F2CF73">__NOTE__</p>
</div>
<div style="flex: none; background: #FFFFFF; color: #0F2341; padding: 40px 80px 36px; display: flex; flex-direction: column; gap: 30px">
<div style="display: flex; align-items: flex-end; justify-content: space-between; gap: 48px">
<div style="display: flex; flex-direction: column; gap: 8px; min-width: 0">
<p style="font-size: 38px; line-height: 1.14; font-weight: 800; font-stretch: 80%">__NAME__</p>
<p style="font-size: 29px; line-height: 1.35; font-weight: 500">Tweet del __DATE__<br>Original en x.com, enlace en la bio</p>
</div>
<svg viewBox="0 0 1648 932" role="img" aria-label="bxl con tilde" width="176" height="100" style="flex: none; display: block"><path fill="#0F2341" d="M380 932Q325 932 276 911Q228 890 195 842H187L171 920H0V0H211V445H218Q238 422 265 408Q291 394 322 387Q352 380 380 380Q454 380 511 410Q567 440 599 501Q631 562 631 655Q631 749 599 811Q567 872 511 902Q454 932 380 932ZM314 781Q352 781 375 767Q398 753 408 729Q419 705 419 674V638Q419 608 408 584Q398 560 375 546Q352 531 314 531Q286 531 266 541Q246 550 234 566Q221 581 215 602Q209 623 209 646V666Q209 697 220 724Q230 750 254 765Q277 781 314 781ZM653 920L884 640L675 392H933L1031 528H1036L1134 392H1376L1164 645L1390 920H1134L1018 758H1013L897 920ZM1437 920V0H1648V920Z"/><path fill="#8E1B2C" d="M273.0 91.6C372.2 36.4 471.4 6.0 581.6 6.0C757.9 6.0 890.1 144.0 1066.4 144.0C1176.6 144.0 1275.8 113.6 1375.0 58.4V224.4C1275.8 279.6 1176.6 310.0 1066.4 310.0C890.1 310.0 757.9 172.0 581.6 172.0C471.4 172.0 372.2 202.4 273.0 257.6Z"/></svg>
</div>
<p style="font-size: 22px; line-height: 1.3; font-weight: 500; font-stretch: 88%; white-space: nowrap; color: #4A5669">Cuenta no oficial. __WATERMARK__</p>
</div>
</div>
</body></html>"""

# Color de fondo según el origen del aviso
CARD_RED, CARD_NAVY = "#8E1B2C", "#0F2341"   # granate: España, marino: Bélgica
MONTHS = ("enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre").split()

# Pone el titular al tamaño más grande que cabe en la tarjeta, entre los dos límites
FIT_TITLE = """(range) => {
  let [a, b] = range || [40, 172];   // sin argumento, Playwright manda null
  const box = document.querySelector('.f'), t = document.querySelector('.t');
  t.style.overflowWrap = 'normal';   // al medir, para que no parta una palabra por agrandar la letra
  while (b - a > 1) {
    const m = (a + b) >> 1;
    t.style.fontSize = m + 'px';
    (box.scrollHeight <= box.clientHeight && t.scrollWidth <= t.clientWidth) ? a = m : b = m;
  }
  t.style.fontSize = a + 'px';
  t.style.overflowWrap = 'break-word';
}"""


def origin(link):
    """Dominio de la fuente y color que le toca."""
    domain = urlparse(link).netloc.removeprefix("www.") or "la fuente oficial"
    belgian = domain.endswith(".be") or "stib" in domain
    return domain, CARD_NAVY if belgian else CARD_RED


def spanish_date(d):
    return f"{d.day} de {MONTHS[d.month - 1]} de {d.year}"


def render_card(source_name, title, out_jpg, tag="Aviso", summary="", link=""):
    paras = [x for x in summary.split("\n\n") if x]
    short = " ".join(paras[:2])
    if len(short) > 360:
        short = short[:360].rsplit(" ", 1)[0] + "…"
    domain, color = origin(link)
    today = datetime.now()
    page_html = (CARD_TEMPLATE
                 .replace("__BG__", color)
                 .replace("__WATERMARK__", html.escape(WATERMARK))
                 .replace("__SRC__", html.escape(source_name))
                 .replace("__TITLE__", html.escape(title))
                 .replace("__SUMMARY__", html.escape(short))
                 .replace("__DOMAIN__", html.escape(domain))
                 .replace("__DATE__", spanish_date(today)))
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1080, "height": 1350})
        page.set_content(page_html, wait_until="networkidle")   # espera a la tipografía
        page.wait_for_timeout(500)
        page.evaluate(FIT_TITLE)
        page.screenshot(path=str(out_jpg), type="jpeg", quality=92)
        browser.close()


def render_tweet(tweet, text, notes, color, out_jpg):
    photo = ""
    if tweet["photo"]:
        photo = f'<img class="m" alt="" src="data:image/jpeg;base64,{base64.b64encode(tweet["photo"]).decode()}">'
    fields = {"BG": color, "PHOTO": photo, "USER": html.escape(tweet["user"]), "NAME": html.escape(tweet["name"]),
              "DATE": spanish_date(tweet["date"]), "NOTE": "<br>".join(map(html.escape, notes)),
              "WATERMARK": html.escape(WATERMARK), "TEXT": re.sub(r"(?<=[a-z])/(?=[A-Za-z])", "/<wbr>", html.escape(text))}   # deja partir los enlaces
    # de una sola pasada: así un tweet que contenga "__NOTE__" no altera la plantilla
    page_html = re.sub(r"__([A-Z]+)__", lambda m: fields[m.group(1)], TWEET_TEMPLATE)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1080, "height": 1350})
        page.set_content(page_html, wait_until="networkidle")   # espera a la tipografía
        page.wait_for_timeout(500)
        if text:
            page.evaluate(TWEET_LAYOUT)
            page.evaluate(FIT_TITLE, [26, 104])
        page.screenshot(path=str(out_jpg), type="jpeg", quality=92)
        browser.close()


# ---------------------------------------------------------------- Instagram
def ig_get(path, fields):
    return requests.get(f"{IG_API}/{path}", params={"fields": fields, "access_token": IG_TOKEN}, timeout=30).json()


def check_token(state):
    """Avisa por Telegram, una vez al día, si Instagram ya no acepta la clave de acceso."""
    try:
        error = ig_get("me", "user_id").get("error") or {}
    except Exception:
        return   # un corte de red no dice nada de la clave
    today = datetime.now(TIMEZONE).date().isoformat()
    if error.get("code") != 190:
        state.pop("token_notice", None)
    elif state.get("token_notice") != today:
        say("⚠️ Instagram ya no acepta la clave de acceso, así que no se puede publicar nada. "
            "Genera un token nuevo en Meta y guárdalo en GitHub, en el secreto IG_TOKEN:\n"
            f"https://github.com/{REPO}/settings/secrets/actions/IG_TOKEN")
        state["token_notice"] = today


def create_container(image_url, caption="", **extra):
    """Prepara la publicación en Instagram sin publicarla todavía.
    Con media_type="STORIES" prepara una story, que no lleva texto."""
    c = requests.post(f"{IG_API}/{IG_USER}/media",
                      data={"image_url": image_url, "caption": caption, **extra, "access_token": IG_TOKEN},
                      timeout=60).json()
    if "id" not in c:
        raise RuntimeError(c)
    return c["id"]


def publish_container(cid):
    """Publica lo preparado. Se puede repetir con el mismo cid sin riesgo de publicar dos veces."""
    for _ in range(12):
        st = ig_get(cid, "status_code")
        status = st.get("status_code")
        if status == "PUBLISHED":
            return cid
        if status in ("ERROR", "EXPIRED"):
            raise ContainerLost(st)
        if status == "FINISHED":
            break
        time.sleep(5)
    else:
        raise RuntimeError("Instagram no ha terminado de preparar la imagen.")
    try:
        r = requests.post(f"{IG_API}/{IG_USER}/media_publish",
                          data={"creation_id": cid, "access_token": IG_TOKEN}, timeout=60).json()
    except (requests.RequestException, ValueError) as e:
        r = {"error": type(e).__name__}
    if "id" in r:
        return r["id"]
    if ig_get(cid, "status_code").get("status_code") == "PUBLISHED":   # salió aunque la respuesta fallara
        return cid
    raise RuntimeError(r)


class ContainerLost(RuntimeError):
    """Instagram ha descartado lo preparado sin publicarlo: hay que prepararlo otra vez."""


def quota_full():
    """True si se ha alcanzado el límite diario de publicaciones de Instagram."""
    try:
        d = ig_get(f"{IG_USER}/content_publishing_limit", "quota_usage,config")["data"][0]
        return d["quota_usage"] >= d["config"]["quota_total"]
    except Exception:
        return False   # si no se puede saber, se intenta: Instagram rechaza lo que se pase


# ---------------------------------------------------------------- stories
STORY_HOURS = 24       # no se llevan a stories publicaciones más antiguas
STORY_TRIES = 3        # intentos de cada story antes de avisar

# Las dos plantillas dejan libre lo que tapa la interfaz de Instagram: unos 250 px arriba y 340 px abajo.
# Esta es la de los avisos del bot.
STORY_NOTICE = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<link href="https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@62..125,100..900&display=swap" rel="stylesheet">
<style>body, p, h1 { margin: 0; } .a { position: absolute; left: 80px; right: 80px; }
.t, .b { font-weight: 800; font-stretch: 78%; letter-spacing: -0.012em; line-height: 1; }
.t p { font-size: .4em; line-height: 1.08; font-weight: 700; margin-top: .55em; }</style></head><body>
<div style="position: relative; width: 1080px; height: 1920px; overflow: hidden; background: #FFFFFF; color: #0F2341; font-family: Archivo, 'DejaVu Sans', sans-serif">
<svg viewBox="0 0 640 176" preserveAspectRatio="none" aria-hidden="true" style="position: absolute; left: 0; top: 130px; width: 1080px; height: 410px"><path fill="__COLOR__" d="M0.0 50.8C57.6 18.0 115.2 0.0 179.2 0.0C281.6 0.0 358.4 82.0 460.8 82.0C524.8 82.0 582.4 64.0 640.0 31.2V125.2C582.4 158.0 524.8 176.0 460.8 176.0C358.4 176.0 281.6 94.0 179.2 94.0C115.2 94.0 57.6 112.0 0.0 144.8Z"/></svg>
<div class="a f" style="top: 610px; height: 545px; overflow: hidden"><div class="t" style="text-wrap: balance">__TITLE__</div></div>
<div class="a" style="bottom: 340px; display: flex; flex-direction: column; gap: 34px">
<div style="display: flex; justify-content: space-between; align-items: flex-end; gap: 40px">
<div><p style="font-size: 38px; font-weight: 800; font-stretch: 80%; line-height: 1.14">__SRC__</p>
<p style="font-size: 30px; font-weight: 500; margin-top: 8px">__DOMAIN__</p></div>
<svg viewBox="0 0 1648 932" role="img" aria-label="bxl con tilde" width="176" height="100" style="flex: none; display: block"><path fill="#0F2341" d="M380 932Q325 932 276 911Q228 890 195 842H187L171 920H0V0H211V445H218Q238 422 265 408Q291 394 322 387Q352 380 380 380Q454 380 511 410Q567 440 599 501Q631 562 631 655Q631 749 599 811Q567 872 511 902Q454 932 380 932ZM314 781Q352 781 375 767Q398 753 408 729Q419 705 419 674V638Q419 608 408 584Q398 560 375 546Q352 531 314 531Q286 531 266 541Q246 550 234 566Q221 581 215 602Q209 623 209 646V666Q209 697 220 724Q230 750 254 765Q277 781 314 781ZM653 920L884 640L675 392H933L1031 528H1036L1134 392H1376L1164 645L1390 920H1134L1018 758H1013L897 920ZM1437 920V0H1648V920Z"/><path fill="#8E1B2C" d="M273.0 91.6C372.2 36.4 471.4 6.0 581.6 6.0C757.9 6.0 890.1 144.0 1066.4 144.0C1176.6 144.0 1275.8 113.6 1375.0 58.4V224.4C1275.8 279.6 1176.6 310.0 1066.4 310.0C890.1 310.0 757.9 172.0 581.6 172.0C471.4 172.0 372.2 202.4 273.0 257.6Z"/></svg>
</div>
<p class="b" style="background: __COLOR__; color: #FFFFFF; text-align: center; font-size: 76px; padding: 26px 34px 30px">Enlace en la bio</p>
<p style="font-size: 26px; font-weight: 500; color: #4A5669">Cuenta no oficial. Se recomienda consultar canales oficiales</p>
</div>
</div>
</body></html>"""

# Para lo que se sube a mano, que solo tiene la imagen
STORY_TEMPLATE = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<link href="https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@62..125,100..900&display=swap" rel="stylesheet">
<style>body, p { margin: 0; }</style></head><body>
<div style="position: relative; width: 1080px; height: 1920px; overflow: hidden; background: #FFFFFF; font-family: Archivo, 'DejaVu Sans', sans-serif">
<svg viewBox="0 0 640 176" preserveAspectRatio="none" aria-hidden="true" style="position: absolute; left: 0; top: 70px; width: 1080px; height: 350px"><path fill="#8E1B2C" d="M0.0 50.8C57.6 18.0 115.2 0.0 179.2 0.0C281.6 0.0 358.4 82.0 460.8 82.0C524.8 82.0 582.4 64.0 640.0 31.2V125.2C582.4 158.0 524.8 176.0 460.8 176.0C358.4 176.0 281.6 94.0 179.2 94.0C115.2 94.0 57.6 112.0 0.0 144.8Z"/></svg>
<div style="position: absolute; left: 80px; right: 80px; top: 460px; bottom: 340px; display: flex; flex-direction: column; align-items: center; justify-content: space-between">
<img src="__IMG__" alt="" style="display: block; max-width: 920px; max-height: 950px">
<p style="align-self: stretch; box-sizing: border-box; background: #8E1B2C; color: #FFFFFF; text-align: center; font-size: 76px; font-weight: 800; font-stretch: 78%; letter-spacing: -0.012em; line-height: 1; padding: 26px 34px 30px">__TEXT__</p>
</div>
</div>
</body></html>"""


def story_text(caption):
    """Texto, fuente, detalle y color de la story, sacados del pie de foto. None si no lo ha escrito el bot."""
    notice = link_from_caption(caption)
    if notice:
        title, link, source = notice
        domain, color = origin(link)
        return html.escape(title), source, domain, color
    tweet = re.search(r"Enlace en la bio\. Tweet original: https://x\.com/(\w+)/status/\d+\nFuente: @", caption)
    if tweet:
        user, body = tweet.group(1), caption[:tweet.start()].strip()
        translated = re.search(r"(?:^|\n\n)Traducción automática:\n(.*?)(?=\n\nTexto original:\n|$)", body, re.S)
        text = " ".join(URL_RE.sub("", translated.group(1) if translated else body).split())
        if not re.search(r"\w", text):   # solo lleva foto
            return None
        belgian = not SPANISH_X.search(user) and (BELGIAN_X.search(user) or translated)
        return (html.escape(cut_text(text, 280)), f"@{user} en X",
                "Traducción automática del tweet" if translated else "Tweet", CARD_NAVY if belgian else CARD_RED)
    if caption.startswith("Noticias de hoy en Bruselas y Bélgica, "):
        blocks = [x.split("\n") for x in caption.split("\n\n")]
        news = [x[0] for x in blocks if len(x) > 1 and re.search(r": https?://\S+$", x[-1])]
        day = blocks[0][0].split(", ", 1)[1]
        return ("Noticias de hoy" + "".join(f"<p>{html.escape(n)}</p>" for n in news),
                f"Bruselas y Bélgica, {day}", "Titulares traducidos automáticamente", CARD_RED)
    return None


def render_story(post, out_jpg):
    """Story vertical (9:16) de una publicación del feed."""
    caption = post.get("caption") or ""
    text = story_text(caption)
    if text:
        fields = dict(zip(("TITLE", "SRC", "DOMAIN", "COLOR"), (text[0], *map(html.escape, text[1:]))))
        # de una sola pasada: así un tweet que contenga "__SRC__" no altera la plantilla
        page_html = re.sub(r"__([A-Z]+)__", lambda m: fields[m.group(1)], STORY_NOTICE)
    else:
        page_html = (STORY_TEMPLATE
                     .replace("__TEXT__", "Enlace en la bio" if BIO_RE.search(caption) else "Nueva publicación")
                     .replace("__IMG__", "data:image/jpeg;base64," + base64.b64encode(post_image(post)).decode()))
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1080, "height": 1920})
        page.set_content(page_html, wait_until="networkidle")   # espera a la tipografía
        page.wait_for_timeout(500)
        if text:
            page.evaluate(FIT_TITLE)
        page.screenshot(path=str(out_jpg), type="jpeg", quality=92)
        browser.close()


def recent_posts():
    r = ig_get(f"{IG_USER}/media", "id,caption,timestamp,media_type,media_url,children{media_type,media_url}")
    if "data" not in r:
        raise RuntimeError(r)
    return r["data"]


def first_media(post):
    """La publicación o, si es un carrusel, su primera imagen o vídeo."""
    return ((post.get("children") or {}).get("data") or [post])[0]


def post_image(post):
    url = first_media(post).get("media_url")
    if not url:
        raise RuntimeError("Instagram no da la imagen de la publicación.")
    r = requests.get(url, timeout=60)
    r.raise_for_status()
    return r.content


def make_story(state, post, job):
    """Prepara y publica la story de una publicación. Se puede repetir sin que salga dos veces."""
    if "creation_id" not in job:
        name = f"story-{post['id']}"
        jpg = IMG_DIR / f"{name}.jpg"
        try:
            render_story(post, jpg)
            save_and_push(state, "imagen para stories")
            url_img = image_url(name)
            wait_until_online(url_img)
            job["creation_id"] = create_container(url_img, media_type="STORIES")
            save_and_push(state, "story preparada")   # si el bot se corta, el siguiente sabe si llegó a salir
        finally:
            jpg.unlink(missing_ok=True)   # se borra del repositorio en el siguiente guardado
    try:
        return publish_container(job["creation_id"])
    except ContainerLost:
        del job["creation_id"]
        raise


def share_stories(state):
    """Lleva a stories las imágenes nuevas del feed, las publique el bot o se suban desde el móvil.
    Los vídeos no: la API no deja compartir la publicación en sí, y una captura no sirve.
    Hace una story por llamada y devuelve True si ha salido. Nunca lanza errores: un fallo aquí
    no afecta a la publicación del feed."""
    try:
        posts = recent_posts()
    except Exception as e:   # se vuelve a mirar en la siguiente vuelta
        print(f"[stories] no se pudo leer el feed: {type(e).__name__}")   # el error puede llevar el token
        return False
    if "stories" not in state:   # primera vez: lo que ya estaba publicado no se comparte
        state["stories"] = [p["id"] for p in posts]
        return False
    jobs = state.setdefault("story_jobs", {})   # stories a medias
    oldest = datetime.now(timezone.utc) - timedelta(hours=STORY_HOURS)

    def done(*ids):
        state["stories"] = (state["stories"] + list(ids))[-200:]
        jobs.pop(ids[0], None)

    for post in reversed(posts):   # de la más antigua a la más nueva
        pid = post["id"]
        if pid in state["stories"]:
            continue
        if datetime.strptime(post["timestamp"], "%Y-%m-%dT%H:%M:%S%z") < oldest or first_media(post).get("media_type") == "VIDEO":
            done(pid)
            continue
        if quota_full():   # las stories también cuentan para el límite diario
            return False
        job = jobs.setdefault(pid, {"tries": 0})
        job["tries"] += 1
        try:
            story_id = make_story(state, post, job)
            done(pid, story_id)   # también el de la story, por si Instagram la devolviera en el feed
            ok, text = True, "✅ Compartido también en las stories"
        except Exception as e:
            if job["tries"] < STORY_TRIES:
                explain(e)   # deja el detalle en el registro
                return False   # se reintenta en la siguiente vuelta
            done(pid)
            ok = False
            text = f"⚠️ La publicación está en el feed, pero la story ha fallado. Súbela a mano si la quieres.\n{explain(e)}"
        try:
            save_and_push(state, "stories al día")
            say(text)
        except Exception as e:
            print(f"[stories] {type(e).__name__}")
        return ok
    return False


# ---------------------------------------------------------------- traducción
# Lo que el traductor no debe tocar: enlaces, @usuarios, #etiquetas y nombres propios (paradas, calles, lugares)
CAP = r"[A-ZÀ-ÖØ-Þ][\w'’-]*"
JOIN = r"(?:de la|de l['’]|des|du|de|la|le|les|van de|van den|van|den|d['’]|l['’])"
PLACE = (r"(?:[Gg]are|[Pp]lace|[Pp]orte|[Rr]ue|[Aa]venue|[Bb]oulevard|[Cc]haussée|[Pp]ont|[Pp]arc|[Bb]ois|[Qq]uai|"
         r"[Ss]quare|[Gg]alerie|[Rr]ond-point)")
LINK_LIKE = r"https?://\S+|\b[\w-]+(?:\.[\w-]+)*\.(?:be|brussels|es|eu|com|org|net)\b(?:/\S*)?"
KEEP_RE = re.compile(rf"{LINK_LIKE}|[@#]\w+"
                     rf"|\b{PLACE}\s+(?:{JOIN}\s*)?{CAP}(?:\s+(?:{JOIN}\s*)?{CAP})*"
                     rf"|\b{CAP}(?:\s+(?:{JOIN}\s*)?{CAP})*")
# Palabras con mayúscula que sí se traducen
COMMON = set("""monday tuesday wednesday thursday friday saturday sunday january february march april may june july
august september october november december i we the grève greve métro metro tram trams bus train trains info infos
alerte alert attention travaux works staking strike let op nouveau new nieuw urgent important""".split())
# Lugares con nombre en español. Solo si van sueltos: "Bruxelles" cambia, "Bruxelles-Midi" no
EXONYMS = {"Bruxelles": "Bruselas", "Brussel": "Bruselas", "Brussels": "Bruselas", "Belgique": "Bélgica",
           "België": "Bélgica", "Belgium": "Bélgica", "Anvers": "Amberes", "Antwerpen": "Amberes",
           "Antwerp": "Amberes", "Gand": "Gante", "Gent": "Gante", "Ghent": "Gante", "Liège": "Lieja",
           "Luik": "Lieja", "Bruges": "Brujas", "Brugge": "Brujas", "Louvain": "Lovaina", "Leuven": "Lovaina",
           "Espagne": "España", "Spanje": "España", "Spain": "España"}


def split_kept(text, src_lang):
    """Parte el texto en trozos (texto, se_traduce)."""
    parts, pos = [], 0
    for m in KEEP_RE.finditer(text):
        start, word = m.start(), m.group(0)
        if word[0] not in "@#" and not re.fullmatch(LINK_LIKE, word) and not re.match(PLACE + r"\s", word):
            if src_lang == "de":   # en alemán todos los nombres comunes llevan mayúscula
                continue
            first = re.split(r"\s", word)[0]
            opening = not re.search(r"[\w,;)\"»’'-]\s*$", text[:start])   # empieza frase: puede ser una palabra normal
            acronym = first.isupper() and 2 <= len(first) <= 5
            if (opening and not acronym and first not in EXONYMS) or first.lower() in COMMON:
                rest = re.match(rf"\S+\s+(?:{JOIN}\s*)?", word)   # el nombre propio puede venir justo detrás
                if not rest or rest.end() >= len(word):
                    continue
                start, word = start + rest.end(), word[rest.end():]
                if word.lower() in COMMON:
                    continue
            if all(w.isupper() and len(w) > 5 for w in word.split()):   # frases escritas en mayúsculas
                continue
        parts += [(text[pos:start], True), (EXONYMS.get(word, word), False)]
        pos = m.end()
    return parts + [(text[pos:], True)]


def ask_translator(text, src_lang, dest):
    """Una consulta a MyMemory (gratis, sin clave). None si falla."""
    try:
        r = requests.get("https://api.mymemory.translated.net/get",
                         params={"q": text, "langpair": f"{src_lang}|{dest}"}, timeout=30).json()
        piece = (r.get("responseData") or {}).get("translatedText")
    except Exception:
        return None
    if str(r.get("responseStatus")) != "200" or not piece or "MYMEMORY WARNING" in piece:
        return None
    return html.unescape(piece)


def translate_chunk(text, src_lang, dest):
    parts = split_kept(text, src_lang)
    if not any(t and re.search(r"[^\W\d_]", s) for s, t in parts):   # no hay nada que traducir
        return "".join(s for s, _ in parts)
    kept = [s for s, t in parts if not t]
    marked, n = "", 0
    for s, t in parts:
        marked += s if t else f"QX{n}"   # sin corchetes: así acierta más con los artículos
        n += not t
    out = ask_translator(marked, src_lang, dest)
    if out is None:
        return None
    if sorted(re.findall(r"\bQX(\d+)\b", out)) == sorted(str(i) for i in range(n)):
        return re.sub(r"\bQX(\d+)\b", lambda m: kept[int(m.group(1))], out)
    done = []   # el traductor ha perdido alguna marca: se traduce lo que hay entre medias
    for s, t in parts:
        if t and re.search(r"[^\W\d_]", s):
            tr = ask_translator(s.strip(), src_lang, dest)
            if tr is None:
                return None
            s = s[:len(s) - len(s.lstrip())] + tr.strip() + s[len(s.rstrip()):]
        done.append(s)
    return "".join(done)


def translate(text, src_lang, dest="es"):
    """Traduce respetando los saltos de línea: con DeepL (traductor.py) y, si no puede, con MyMemory.
    Devuelve None si fallan los dos."""
    lines = []
    for line in text.split("\n"):
        done = traductor.deepl(line.strip(), src_lang, dest) if re.search(r"[^\W\d_]", line) else None
        if done:
            lines.append(done)
            continue
        chunks, current = [], ""
        for sentence in re.split(r"(?<=[.!?])\s+", line.strip()):   # trozos de menos de 450 bytes
            if len((current + " " + sentence).encode()) > 450 and current:
                chunks.append(current)
                current = sentence
            else:
                current = (current + " " + sentence).strip()
        if current:
            chunks.append(current)
        out = [translate_chunk(c, src_lang, dest) for c in chunks]
        if None in out:
            return None
        lines.append(" ".join(out))
    return "\n".join(lines)


# ---------------------------------------------------------------- tweets
LANGUAGES = {"fr": "francés", "nl": "neerlandés", "en": "inglés", "de": "alemán", "ca": "catalán",
             "gl": "gallego", "eu": "euskera", "it": "italiano", "pt": "portugués"}
SPANISH_X = re.compile(r"Esp|gob|[Ss]pain|MAEC|SEPE|DGT")
BELGIAN_X = re.compile(r"stib|mivb|sncb|nmbs|infrabel|belg|brux|bruss|bxl|be$", re.I)
CAPTION_MAX = 2200      # límite de Instagram
TRANSLATE_TRIES = 6     # arranques en los que se vuelve a probar un tweet sin traducir
X_MINUTES = 150         # entre dos lecturas de las cuentas de X. Weir atiende antes las cinco primeras del día
X_MAX_DAYS = 2          # no propone tweets más antiguos
X_DOWN_HOURS = 12       # tiempo sin poder leerlas antes de avisar


class TweetGone(Exception):
    """El tweet está borrado o la cuenta es privada."""


class NoTranslation(Exception):
    """El traductor no ha respondido."""


def tweet_oembed(tid):
    """Respuesta oficial de X para incrustar el tweet. Sirve también para saber si sigue publicado."""
    r = requests.get("https://publish.twitter.com/oembed",
                     params={"url": f"https://x.com/i/status/{tid}", "hide_thread": "true", "dnt": "true"}, timeout=30)
    if r.status_code in (403, 404):
        raise TweetGone(tid)
    r.raise_for_status()
    return r.json()


def embed_data(oembed_html):
    """Abre el tweet incrustado y recoge los datos que carga: texto completo, idioma y fotos. None si falla."""
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            try:
                page = browser.new_page(viewport={"width": 600, "height": 1400})
                with page.expect_response(lambda r: "/tweet-result" in r.url and r.request.method == "GET",
                                          timeout=30000) as info:
                    page.set_content(oembed_html)
                return info.value.json()
            finally:
                browser.close()
    except Exception as e:
        print(f"no se pudo abrir el tweet incrustado: {type(e).__name__}")
        return None


def fetch_tweet(tid):
    oembed = tweet_oembed(tid)
    data = embed_data(oembed["html"]) or {}
    if data.get("__typename") == "TweetTombstone":
        raise TweetGone(tid)
    if data.get("user") and data.get("created_at"):
        return parse_tweet(data)
    return parse_oembed(oembed, tid)   # tiene el texto, pero no las fotos


def tidy(text):
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+(?=\n|$)", "", text)).strip()


def parse_tweet(d):
    urls = (d.get("entities") or {}).get("urls", [])
    known = {u["url"] for u in urls}
    start = (d.get("display_text_range") or [0])[0]   # en las respuestas, X no enseña los @usuarios del principio
    # los demás enlaces acortados son los de la foto, el vídeo o el tweet citado
    short = full = re.sub(r"https?://t\.co/\w+", lambda m: m.group(0) if m.group(0) in known else "",
                          html.unescape(d.get("text", "")[start:]))
    for u in urls:
        short = short.replace(u["url"], u.get("display_url") or u["url"])
        full = full.replace(u["url"], u.get("expanded_url") or u["url"])
    media = d.get("mediaDetails") or []
    quoted = ((d.get("quoted_tweet") or {}).get("user") or {}).get("screen_name")
    more = bool(d.get("note_tweet"))   # tweets largos: X solo da el principio
    end = "…" if more else ""
    return {"id": d["id_str"], "user": d["user"]["screen_name"], "name": d["user"]["name"], "lang": d.get("lang"),
            "date": datetime.fromisoformat(d["created_at"].replace("Z", "+00:00")).astimezone(TIMEZONE),
            "text": tidy(short).rstrip("…") + end, "full": tidy(full).rstrip("…") + end, "more": more,
            "media": len(media), "photo_url": media[0].get("media_url_https") if media else None,
            "video": bool(media) and media[0].get("type") != "photo", "quoted": quoted, "photo": None}


def expand_link(url):
    """Dirección real de un enlace acortado de X."""
    try:
        return requests.head(url, timeout=15).headers.get("location") or url
    except requests.RequestException:
        return url


def parse_oembed(d, tid):
    """Lo mismo con la respuesta de oembed, que da el texto en HTML y no las fotos."""
    p = BeautifulSoup(d["html"], "html.parser").find("p")
    urls, media = [], []
    for a in p.find_all("a"):
        if a.get_text().startswith("pic."):
            media = [{"type": "photo"}]
            a.decompose()
        elif a.get_text().startswith("http"):
            short, real = a.get_text(), expand_link(a.get_text())
            if TWEET_RE.match(real):   # el tweet citado o la propia foto
                a.decompose()
                continue
            urls.append({"url": short, "expanded_url": real,
                         "display_url": cut_url(re.sub(r"^https?://(?:www\.)?", "", real))})
    for br in p.find_all("br"):
        br.replace_with("\n")
    text = p.get_text()
    return parse_tweet({"id_str": tid, "text": text, "lang": p.get("lang"), "mediaDetails": media,
                        "user": {"screen_name": d["author_url"].rstrip("/").rsplit("/", 1)[-1],
                                 "name": d["author_name"]},
                        "created_at": tweet_date(tid).isoformat(),
                        "entities": {"urls": urls}, "note_tweet": text.rstrip().endswith("…")})


def cut_url(url, size=32):
    return url if len(url) <= size else url[:size] + "…"


def download_photo(url):
    try:
        r = requests.get(url, params={"name": "large"}, headers=HEADERS, timeout=30)
        r.raise_for_status()
        return r.content if r.headers.get("content-type", "").startswith("image/") else None
    except requests.RequestException:
        return None


def tweet_origin(tweet):
    """"es" o "be". Por el nombre de la cuenta y, si no dice nada, por el idioma del tweet."""
    if SPANISH_X.search(tweet["user"]):
        return "es"
    return "be" if BELGIAN_X.search(tweet["user"]) or tweet["lang"] in ("fr", "nl", "de") else "es"


def tweet_notes(tweet, translated):
    """Avisos que van en la tarjeta debajo del texto."""
    notes = []
    if translated:
        source = LANGUAGES.get(tweet["lang"])
        notes.append("Traducción automática" + (f" del {source}" if source else ""))
    if tweet["more"]:
        notes.append("El texto sigue en el tweet original")
    if tweet["video"]:
        notes.append("El vídeo está en el tweet original")
    elif tweet["media"] and not tweet["photo"]:
        notes.append("El tweet original lleva imagen")
    elif tweet["media"] > 1:
        notes.append(f"El tweet original tiene {tweet['media']} fotos")
    if tweet["quoted"]:
        notes.append(f"Cita un tweet de @{tweet['quoted']}")
    return notes


def cut_text(text, size):
    return text if len(text) <= size else text[:size].rsplit(" ", 1)[0] + "…"


def tweet_caption(tweet, translation, extra):
    url = f"https://x.com/{tweet['user']}/status/{tweet['id']}"
    end = f"\n\nEnlace en la bio. Tweet original: {url}\nFuente: @{tweet['user']} en X" + DISCLAIMER
    blocks = [extra] if extra else []
    if translation:
        blocks += [f"Traducción automática:\n{translation}", f"Texto original:\n{tweet['full']}"]
    elif tweet["full"]:
        blocks.append(tweet["full"])
    return cut_text("\n\n".join(blocks), CAPTION_MAX - len(end)) + end


def propose_tweet(state, tweet, extra="", keep_language=False):
    """Hace la tarjeta de un tweet y la propone en Telegram, con el mismo plazo que los demás avisos."""
    tid, lang = tweet["id"], tweet["lang"] or "und"
    translated = card_text = ""
    foreign = lang not in ("es", "und", "zxx", "art") and not lang.startswith("q") and tweet["text"]
    if foreign and not keep_language:
        card_text = translate(tweet["text"], lang)
        translated = card_text if tweet["full"] == tweet["text"] else translate(tweet["full"], lang)
        if not card_text or not translated:
            raise NoTranslation(lang)
    if tweet["photo_url"]:
        tweet["photo"] = download_photo(tweet["photo_url"])
    url = f"https://x.com/{tweet['user']}/status/{tid}"
    where = tweet_origin(tweet)
    render_tweet(tweet, card_text or tweet["text"], tweet_notes(tweet, bool(card_text)),
                 CARD_NAVY if where == "be" else CARD_RED, IMG_DIR / f"{tid}.jpg")
    own = URL_RE.search(extra)   # si escribes un enlace, la web lleva a ese en vez de al tweet
    link = clean_url(own.group(0)) if own else url
    lines = (extra or translated or tweet["full"]).split("\n")   # en la web va la primera línea con texto
    title = next((t for t in (" ".join(URL_RE.sub("", x).split()) for x in lines) if len(words(t)) > 1),
                 f"Tweet de @{tweet['user']}")
    item = {"caption": tweet_caption(tweet, translated, extra), "tweet": tid,
            "link": [title, link, f"@{tweet['user']} en X", where], "date": date.today().isoformat()}
    old = state["pending"].get(tid)
    send_proposal(state, tid, item)
    if old:   # lo has mandado otra vez, quizá con otro texto: vale la última
        remove_buttons(old["message_id"])
    state["pending"][tid] = item
    if tid in state["published"]:
        state["published"].remove(tid)
    for src in SOURCES:   # si la cuenta está vigilada, no se propone otra vez
        if src["type"] == "x" and is_watched(src, tweet["user"]) and src["id"] in state["seen"]:
            state["seen"][src["id"]].append(url)


def handle_tweet(text, state, tries=0):
    """Tweet enviado por Telegram. El texto que acompañe al enlace va en el pie de foto."""
    m = TWEET_RE.search(text)
    if not m:
        return
    tid = m.group(1)
    extra = BIO_RE.sub("", TWEET_RE.sub("", text))   # el enlace a la bio va siempre
    extra, again = re.subn(r"\brepetir\b", "", extra, flags=re.I)
    extra, keep_language = re.subn(r"\bsin traducir\b", "", extra, flags=re.I)
    extra = re.sub(r"^[\s,;:.]+|[\s,;:]+\.?$", "", re.sub(r"[ \t]{2,}", " ", extra))
    if not re.search(r"\w", extra):
        extra = ""
    if tid in state["published"] and not again:
        say("Este tweet ya se publicó. Si quieres publicarlo otra vez, manda el enlace con la palabra repetir.")
        return
    if "creation_id" in state["pending"].get(tid, {}):
        say("Este tweet ya se está publicando.")
        return
    try:
        propose_tweet(state, fetch_tweet(tid), extra, keep_language)
    except TweetGone:
        say("Ese tweet no se puede leer. Está borrado o la cuenta es privada.")
    except NoTranslation:
        if tries == 0:
            say("El traductor no responde. Lo vuelvo a intentar en los próximos arranques. Si lo prefieres en su "
                "idioma, manda el enlace con las palabras sin traducir.")
        if tries < TRANSLATE_TRIES:
            state.setdefault("tweets_waiting", {})[tid] = [text, tries + 1]
            return
        say(f"No he podido traducir el tweet y lo dejo: https://x.com/i/status/{tid}")
    except Exception as e:
        say(f"❌ No he podido preparar el tweet {tid}.\n{explain(e)}")
    state.get("tweets_waiting", {}).pop(tid, None)


def retry_tweets(state):
    """Vuelve a probar los tweets que se quedaron sin traducir."""
    for text, tries in list(state.get("tweets_waiting", {}).values()):
        handle_tweet(text, state, tries)


# ---------------------------------------------------------------- cuentas de X vigiladas
def is_watched(src, user):
    return user.lower() in [u.lower() for u in src["users"]]


def tweet_date(tid):
    """El número del tweet lleva dentro la fecha y la hora."""
    return datetime.fromtimestamp(((int(tid) >> 22) + 1288834974657) / 1000, timezone.utc)


class WeirError(RuntimeError):
    """Weir no ha contestado. wait son los segundos que pide esperar."""
    def __init__(self, text, wait=0):
        super().__init__(text)
        self.wait = wait


def x_turn(state, src):
    """Unas cinco lecturas al día y ninguna de noche, que es lo que admite el plan gratuito. Sin clave no se consulta."""
    if not os.environ.get("WEIR_KEY", "").strip():
        print(f"[{src['id']}] falta la clave WEIR_KEY")
        return False
    if is_quiet() or time.time() < state.get("x_next", 0):
        return False
    state["x_next"] = int(time.time()) + X_MINUTES * 60
    return True


def fetch_x(src, since=None):
    """Tweets nuevos de las cuentas vigiladas, leídos con Weir (weirapp.io), un servicio no oficial.
    De aquí solo sale el número del tweet: el texto y el autor los da después X. Sin retuits ni respuestas.
    Cada consulta cuesta 1 crédito más 1 por tweet, y el plan gratuito da 2.000 al mes."""
    body = {"fromUsers": src["users"], "onlyOriginal": True, "sort": "latest", "limit": 25}
    if since:
        body["sinceId"] = since
    r = requests.post("https://api.weirapp.io/v1/x/search", json=body, timeout=30,
                      headers={"Authorization": f"Bearer {os.environ['WEIR_KEY'].strip()}"})
    if r.status_code != 200:
        reason = {401: "no acepta la clave o ha caducado", 402: "se han gastado los créditos del mes",
                  403: "la clave no tiene permiso para leer X",
                  429: "hay mucha demanda y el plan gratuito tiene que esperar"}.get(r.status_code, "inténtalo más tarde")
        wait = r.headers.get("retry-after", "")
        raise WeirError(f"Weir responde {r.status_code}: {reason}", int(wait) if wait.isdigit() else 0)
    items = []
    for post in r.json()["data"]:
        user = post["author"]["username"]
        if is_watched(src, user) and not post.get("inReplyToId") and not post.get("retweetedPost"):
            items.append({"title": post["text"], "link": f"https://x.com/{user}/status/{post['id']}"})
    return items


def x_mark_read(state, items):
    """La siguiente consulta pide solo lo posterior a esto. No se llama si algo ha quedado sin proponer."""
    if items:
        state["x_since"] = str(max(int(i["link"].rsplit("/", 1)[-1]) for i in items))


def x_health(state, src, error=None):
    """Avisa una vez si las cuentas llevan medio día sin poder leerse, o ya si falla la clave, y cuando vuelven."""
    down = state.get("x_error") or {"since": int(time.time()), "told": False}
    if error is None:
        if down["told"]:
            say("Ya vuelvo a leer los tweets de las cuentas vigiladas.")
        state["x_error"] = None
        return
    state["x_error"] = down
    bad_key = re.search(r"\b40[13]\b", str(error))
    if not down["told"] and (bad_key or time.time() - down["since"] > X_DOWN_HOURS * 3600):
        say(f"⚠️ No puedo leer los tweets de {', '.join('@' + u for u in src['users'])}. "
            f"Mientras tanto, mándame tú los enlaces.\n{error}")
        down["told"] = True


def words(text):
    return set(re.findall(r"\w{4,}", URL_RE.sub("", text).lower()))


def already_notified(tweet, state):
    """True si el tweet cuenta un aviso que el bot ya ha sacado de una web."""
    since = (date.today() - timedelta(days=REPEAT_DAYS)).isoformat()
    text = words(tweet["full"])
    for title in [t for t, day in state["titles"].items() if day >= since]:
        w = words(title)
        if len(w) >= 3 and len(w & text) >= 0.75 * len(w):
            return True
    notices = {x["url"] for x in load_links() if x["date"] >= since}
    notices |= {v["link"][1] for v in state["pending"].values() if "link" in v}
    linked = {clean_url(u).split("#")[0] for u in URL_RE.findall(tweet["full"])}
    return any(urlparse(u).path.strip("/") for u in linked & notices)


def propose_from_x(src, item, state):
    tid = item["link"].rsplit("/", 1)[-1]
    if tid in state["pending"] or tid in state["published"]:
        return False
    if datetime.now(timezone.utc) - tweet_date(tid) > timedelta(days=X_MAX_DAYS):   # tras un parón, no saca lo atrasado
        return False
    try:
        tweet = fetch_tweet(tid)
    except TweetGone:   # X no lo confirma: no se propone
        return False
    if not is_watched(src, tweet["user"]):
        return False
    if already_notified(tweet, state):
        print(f"[{src['id']}] ya salió como aviso: {item['link']}")
        return False
    propose_tweet(state, tweet)
    return True


# ---------------------------------------------------------------- Telegram: mensajes y botones
def publish_item(state, pid):
    """Publica una propuesta, por botón o sola. Devuelve el texto del resultado o lanza el error."""
    item = state["pending"][pid]
    if "creation_id" not in item:
        url_img = image_url(item.get("image", pid))
        wait_until_online(url_img)
        item["creation_id"] = create_container(url_img, item["caption"])
        # se guarda antes de publicar: si el bot se corta, el siguiente sabe si llegó a salir
        save_and_push(state, "publicación preparada")
    try:
        post_id = publish_container(item["creation_id"])
    except ContainerLost:
        del item["creation_id"]
        raise
    del state["pending"][pid]
    state["published"] = (state["published"] + [pid])[-300:]
    result = f"✅ Publicado en Instagram (id {post_id})"
    try:   # si esto falla, la publicación ya está hecha y no hay que repetirla
        link = item.get("link") or link_from_caption(item["caption"])
        if "digest" in item:
            save_news(item)
            result += "\n🔗 Noticias añadidas a la página de la bio"
        elif link:
            add_link(*link)
            result += "\n🔗 Enlace añadido a la bio"
    except Exception as e:
        result += f"\n⚠️ No se pudo añadir el enlace a la bio. {explain(e)}"
    return result


def handle_callback(cq, state):
    msg = cq.get("message") or {}
    if str(msg.get("chat", {}).get("id")) != ALLOWED_CHAT:
        return
    action, _, pid = (cq.get("data") or "").partition(":")
    try:   # responde al momento para que Telegram deje de "pensar"
        tg("answerCallbackQuery", callback_query_id=cq["id"],
           text="⏳ Publicando… tarda 1-2 minutos" if action == "ok" else "Descartando…")
    except Exception:
        pass
    if pid in state["published"]:
        result = "Ya estaba publicada. Para quitarla, bórrala desde Instagram."
    elif pid not in state["pending"]:
        result = "Esta propuesta ya está procesada o ha caducado"
    elif action == "ok":
        try:
            result = publish_item(state, pid)
        except Exception as e:   # se queda pendiente para reintentar
            result = f"❌ No se pudo publicar. {explain(e)}"
    else:
        del state["pending"][pid]
        (IMG_DIR / f"{pid}.jpg").unlink(missing_ok=True)
        result = "🗑️ Descartado"

    if pid not in state["pending"]:   # quita los botones salvo si hay que reintentar
        remove_buttons(msg["message_id"])
    say(result, reply_to_message_id=msg.get("message_id"))


HELP = """No he entendido el mensaje y no he hecho nada. Solo entiendo esto:

Un enlace a un tweet, como https://x.com/usuario/status/123. Preparo la publicación y te la enseño antes. Puedes añadir texto para el pie, las palabras sin traducir o la palabra repetir.
bio <enlace> <título>, para añadir un enlace a la web.
bio quitar <enlace>, para borrarlo.

Las propuestas se publican o se descartan con sus botones."""


def get_updates(offset, wait):
    """Pide los mensajes nuevos. Leer dos veces no repite nada, así que un corte de red se reintenta."""
    for attempt in range(3):
        try:
            return tg("getUpdates", offset=offset, timeout=wait)["result"]
        except (requests.ConnectionError, requests.Timeout):
            if attempt == 2:
                raise
            time.sleep(5)


def handle_updates(state, wait=0):
    """Lee los mensajes y botones de Telegram. Con wait>0 espera hasta que llegue algo."""
    updates = get_updates(state["offset"], wait)
    for u in updates:
        state["offset"] = u["update_id"] + 1
        if "callback_query" in u:
            handle_callback(u["callback_query"], state)
        elif "message" in u:
            msg = u["message"]
            if str(msg.get("chat", {}).get("id")) == ALLOWED_CHAT:
                text = (msg.get("text") or msg.get("caption") or "").strip()
                if re.match(r"bio\b", text, re.I):
                    handle_bio(text)
                elif TWEET_RE.search(text):
                    handle_tweet(text, state)
                else:   # sin copiar el mensaje en el registro, que es público
                    say(HELP, disable_web_page_preview="true")
    return len(updates)


# ---------------------------------------------------------------- fuentes web
def fetch_rss(src):
    r = requests.get(src["url"], headers=HEADERS, timeout=30)
    r.raise_for_status()
    feed = feedparser.parse(r.content)
    items = []
    for e in feed.entries:
        if e.get("title") and e.get("link"):
            summary = BeautifulSoup(e.get("summary") or "", "html.parser").get_text(" ")
            items.append({"title": " ".join(e["title"].split()), "link": e["link"],
                          "summary": " ".join(summary.split())[:900]})
    return items


def fetch_page(src):
    """Devuelve los enlaces de la página. Los nuevos = novedades."""
    r = requests.get(src["url"], headers=HEADERS, timeout=30)
    r.raise_for_status()
    soup = BeautifulSoup(r.content, "html.parser")
    if src.get("pattern"):   # vigila un texto concreto (p. ej. la fecha de actualización)
        text = " ".join(soup.get_text(" ").split())
        m = re.search(src["pattern"], text)
        if not m:
            print(f"[{src['id']}] no aparece el texto vigilado: revisa 'pattern' en sources.json")
            return []
        found = m.group(0)
        tag = hashlib.sha1(found.encode()).hexdigest()[:8]
        return [{"title": f"{src['title']}: {found}", "link": f"{src['url']}#{tag}"}]
    root = soup.select_one(src.get("selector", "body")) or soup
    items, seen_links = [], set()
    for a in root.select("a[href]"):
        title = " ".join(a.get_text(" ").split())
        href = a["href"].strip()
        if len(title) < src.get("min_len", 15) or href.startswith(("mailto:", "javascript:", "#", "tel:")):
            continue
        link = urljoin(src["url"], href)
        if link not in seen_links:
            seen_links.add(link)
            items.append({"title": title, "link": link})
    return items


def article_summary(url, max_chars=900):
    """Primeros párrafos de la página enlazada, para dar contexto al aviso."""
    try:
        r = requests.get(url, headers=HEADERS, timeout=30)
        r.raise_for_status()
        if "html" not in r.headers.get("content-type", "text/html"):
            return ""   # p. ej. un PDF
        soup = BeautifulSoup(r.content, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer", "aside", "form", "noscript"]):
            tag.decompose()
        root = soup.find("article") or soup.find("main") or soup.body or soup
        paras, total = [], 0
        for el in root.find_all(["p", "li"]):
            t = " ".join(el.get_text(" ").split())
            low = t.lower()
            if len(t) < 60 or t in paras or "cookie" in low or "javascript" in low:
                continue
            paras.append(t)
            total += len(t)
            if total >= max_chars:
                break
        text = "\n\n".join(paras)
        if not text:
            meta = (soup.find("meta", attrs={"property": "og:description"})
                    or soup.find("meta", attrs={"name": "description"}))
            text = " ".join(((meta.get("content") if meta else "") or "").split())
        if len(text) > max_chars:
            text = text[:max_chars].rsplit(" ", 1)[0] + "…"
        return text
    except Exception:
        return ""


# Simulacros y pruebas, en francés, neerlandés, alemán, inglés y español. Palabras completas.
DRILL_RE = re.compile(
    r"\b(?:exercices?|simulations?|simulacres?|essais?|test(?:s|e|er|és?|ées?|en)?|"
    r"test(?:alarm|alert|bericht|dag|message|nachricht|sms|tag|warnung|melding)\w*|"
    r"\w*oefening(?:en)?|simulaties?|proef\w*|"
    r"\w*übung(?:en)?|probe(?:alarm|warnung)\w*|"
    r"exercises?|drills?|simulated|simulacros?|pruebas?|ensayos?|ejercicios?|simulación|simulaciones)\b", re.I)
NOT_DRILL_RE = re.compile(
    r"n['’]est pas un|pas d['’]un|geen (?:test|oefening)|not a (?:test|drill)|no es un|keine übung|kein test", re.I)


def page_text(url):
    """Todo el texto del comunicado, también las frases cortas. None si no se puede leer."""
    try:
        r = requests.get(url, headers=HEADERS, timeout=30)
        r.raise_for_status()
        if "html" not in r.headers.get("content-type", "text/html"):
            return None
        soup = BeautifulSoup(r.content, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer", "aside", "form", "noscript"]):
            tag.decompose()
        root = soup.find("article") or soup.find("main") or soup.body or soup
        return " ".join(root.get_text(" ").split()) or None
    except Exception:
        return None


def drill_check(title, url):
    """"si": el titular anuncia un simulacro o una prueba. "duda": lo menciona el texto, lo niega
    el titular o no se ha podido leer. "no": ni el titular ni el texto lo mencionan."""
    if DRILL_RE.search(title):
        return "duda" if NOT_DRILL_RE.search(title) else "si"
    text = page_text(url)
    return "duda" if text is None or DRILL_RE.search(text) else "no"


def fetch_stib(src):
    """Avisos de la STIB (API pública de datos abiertos, sin clave). Solo devuelve los importantes."""
    r = requests.get(src["url"], headers=HEADERS, timeout=30)
    r.raise_for_status()
    records = r.json().get("results", [])

    keywords = [k.lower() for k in src.get("keywords", [])]
    items, seen_texts = [], set()
    for rec in records:
        try:
            texts = json.loads(rec.get("content") or "[]")[0]["text"][0]
            points = json.loads(rec.get("points") or "[]")
        except (ValueError, KeyError, IndexError, TypeError):
            continue
        text = " ".join((texts.get("fr") or texts.get("en") or texts.get("nl") or "").split())
        low = text.lower()
        important = any(k in low for k in keywords) or (
            "métro" in low and len(points) >= src.get("min_points_metro", 8))
        key = hashlib.sha1(low.encode()).hexdigest()[:10]   # mismo texto en varias paradas = 1 aviso
        if not text or not important or key in seen_texts:
            continue
        seen_texts.add(key)
        items.append({"title": text, "link": f"{src['link']}#{key}"})
    return items


def propose(src, item, state):
    pid = hashlib.sha1(item["link"].encode()).hexdigest()[:12]
    if pid in read_queue_file().get("descartadas", []):
        return
    if pid in state["pending"] or pid in state["published"]:   # mismo enlace aparecido en otra fuente
        return
    drill = drill_check(item["title"], item["link"].split("#")[0]) if src.get("skip_drills") else "no"
    if drill == "si":
        print(f"[{src['id']}] simulacro o prueba, no se propone: {item['title']}")
        return
    jpg = IMG_DIR / f"{pid}.jpg"
    title, original = item["title"], ""
    if src.get("translate_from"):
        tr = translate(item["title"], src["translate_from"])
        if not tr:   # nunca se propone en francés: se reintenta en la siguiente ejecución
            raise RuntimeError("no se pudo traducir al español, se reintentará")
        title = tr
        original = f"\n\n🇪🇸 Traducción automática. Texto original: {item['title']}"
    title_key = " ".join(title.lower().split())
    state["titles"] = {k: v for k, v in state["titles"].items()
                       if date.today() <= date.fromisoformat(v) + timedelta(days=REPEAT_DAYS)}
    if title_key in state["titles"]:
        print(f"titular repetido: {title}")
        return
    link = item["link"].split("#")[0]
    summary = item.get("summary", "")
    if not summary and src["type"] == "page" and not src.get("pattern"):
        summary = article_summary(link)
        if summary and src.get("translate_from"):   # si no se puede traducir, va solo el titular
            parts = [translate(x, src["translate_from"]) for x in summary.split("\n\n")]
            summary = "\n\n".join(parts) if all(parts) else ""
    if src.get("pattern"):   # la página es la misma: la propuesta nueva sustituye a la anterior
        for old in [k for k, v in state["pending"].items() if v.get("link", ["", ""])[1] == link]:
            drop_pending(state, old)
    render_card(src["name"], title, jpg, src.get("tag", "Aviso"), summary, link)
    body = f"\n\n{summary}" if summary else ""
    caption = f"{title}{body}{original}\n\nEnlace en la bio.\nFuente: {src['name']}" + DISCLAIMER
    new = {"caption": caption, "link": [title, link, src["name"]], "date": date.today().isoformat(),
           "src": src["id"], "key": item["link"]}
    if is_urgent(src, item["title"]):
        new["urgent"] = True
    if src.get("skip_drills"):
        new["original"] = item["title"]   # para volver a mirarlo justo antes de publicar
    if drill == "duda":
        new["manual"] = True
    send_proposal(state, pid, new)
    state["pending"][pid] = new
    state["titles"][title_key] = date.today().isoformat()


def is_quiet(when=None):
    """True durante la pausa nocturna."""
    hour = (when or datetime.now(timezone.utc)).astimezone(TIMEZONE).hour
    return hour >= QUIET_FROM or hour < QUIET_TO


def after_quiet(when):
    """La misma hora o, si cae en la pausa, el final de la pausa."""
    if not is_quiet(when):
        return when
    local = when.astimezone(TIMEZONE)
    day = local.date() + timedelta(days=local.hour >= QUIET_FROM)
    return datetime(day.year, day.month, day.day, QUIET_TO, tzinfo=TIMEZONE).astimezone(timezone.utc)


def is_urgent(src, title):
    """True si parece una emergencia: también sale de noche. Solo en fuentes con night_keywords."""
    low = title.lower().replace("’", "'")
    return any(k in low for k in src.get("night_keywords", []))


def auto_time(state, when, urgent=False):
    """Hora de salida de un aviso. Lo que se retrasa por la noche sale repartido por la mañana."""
    if urgent or not is_quiet(when) and not is_quiet():
        return when
    slot, gap = after_quiet(when), timedelta(minutes=MORNING_GAP)
    taken = [datetime.fromisoformat(v["auto_at"]) for v in state["pending"].values() if "auto_at" in v]
    while any(abs(slot - t) < gap for t in taken):
        slot = after_quiet(slot + gap)
    return slot


DRILL_ASK = ("Puede ser un simulacro o una prueba, o no se ha podido leer el comunicado. "
             "No se publicará sola. ¿Es real? Si lo es, pulsa Publicar.")


def send_proposal(state, pid, item, auto_at=None):
    """Envía la propuesta a Telegram. Sin auto_at, el plazo para publicarse sola cuenta desde este mensaje.
    Las que llevan "manual" no tienen plazo: solo salen con el botón."""
    auto_at = auto_at or auto_time(state, datetime.now(timezone.utc) + timedelta(hours=AUTO_HOURS),
                                   item.get("urgent", False))
    local = auto_at.astimezone(TIMEZONE)
    when = (f"Se publicará sola el {local.day}/{local.month} a partir de las {local:%H:%M} "
            "si no la descartas.")
    if "digest" in item and not item.get("reviewed"):
        when = f"Saldrá solo a las {local:%H:%M} si no lo descartas y ya se han comparado los titulares con su fuente."
    text = f"{DRILL_ASK if item.get('manual') else when}\n\n{item['caption']}"
    keyboard = {"inline_keyboard": [[
        {"text": "✅ Publicar ya", "callback_data": f"ok:{pid}"},
        {"text": "❌ Descartar", "callback_data": f"no:{pid}"},
    ]]}
    with open(IMG_DIR / f"{item.get('image', pid)}.jpg", "rb") as f:
        sent = tg("sendPhoto", files={"photo": f}, chat_id=ALLOWED_CHAT,
                  caption=text[:1000], reply_markup=json.dumps(keyboard))
    if item.get("message_id"):
        remove_buttons(item["message_id"])
    item["message_id"] = sent["result"]["message_id"]
    if not item.get("manual"):
        item["auto_at"] = auto_at.isoformat(timespec="seconds")


def check_sources(state):
    """Propone las novedades. Devuelve los avisos que cada fuente muestra ahora: {fuente: enlaces}."""
    proposals, live = 0, {}
    for src in SOURCES:
        if not src.get("enabled", True):
            continue
        if src["type"] == "x" and not x_turn(state, src):
            continue
        try:
            if src["type"] == "x":
                items = fetch_x(src, state.get("x_since"))
            else:
                items = {"rss": fetch_rss, "stib": fetch_stib}.get(src["type"], fetch_page)(src)
        except Exception as e:
            print(f"[{src['id']}] no se pudo leer: {e}")
            if src["type"] == "x":
                x_health(state, src, e)
                state["x_next"] = int(time.time()) + getattr(e, "wait", 0)   # se prueba otra vez pasada la espera
            continue
        if src["type"] == "x":
            x_health(state, src)
        live[src["id"]] = {i["link"] for i in items}

        keywords = [k.lower() for k in src.get("keywords", [])]
        if keywords and src["type"] != "stib":   # la STIB ya filtra dentro de fetch_stib
            items = [i for i in items if any(k in i["title"].lower() for k in keywords)]

        seen = state["seen"].get(src["id"])
        if seen is None and src.get("propose_on_first_run"):
            seen = []   # fuente con pocos avisos filtrados: se proponen ya los actuales
        if seen is None:
            # Primera vez que se mira esta fuente: memoriza lo que hay sin proponer nada,
            # para no recibir de golpe todo el contenido antiguo.
            state["seen"][src["id"]] = [i["link"] for i in items][-500:]
            print(f"[{src['id']}] inicializada con {len(items)} elementos")
            if src["type"] == "x":
                x_mark_read(state, items)
            continue

        last = state["last"].get(src["id"])
        if last and date.today() < date.fromisoformat(last) + timedelta(days=src.get("min_days", 0)):
            continue   # ya se propuso hace poco: lo nuevo espera, sin marcarse como visto

        seen_set = set(seen)
        for item in items:
            if item["link"] in seen_set:
                continue
            if proposals >= MAX_PROPOSALS_PER_RUN:
                break   # lo que quede se propone en la siguiente ejecución
            try:
                if src["type"] == "x":
                    proposals += propose_from_x(src, item, state)
                else:
                    propose(src, item, state)
                    proposals += 1
                if src.get("min_days"):
                    state["last"][src["id"]] = date.today().isoformat()
            except Exception as e:
                print(f"[{src['id']}] error al proponer {item['link']}: {e}")
                continue   # no se marca como visto: se reintenta en la siguiente ejecución
            seen.append(item["link"])
            seen_set.add(item["link"])
        state["seen"][src["id"]] = seen[-500:]
        if src["type"] == "x" and all(i["link"] in seen_set for i in items):
            x_mark_read(state, items)
    return live


# ---------------------------------------------------------------- publicación automática
FAILED_NOW = set()   # un solo intento por ejecución


def announce_pending(state):
    """Vuelve a enviar lo pendiente que aún no tiene plazo o lo tiene muy pasado (el bot estuvo parado)."""
    late = datetime.now(timezone.utc) - timedelta(hours=AUTO_LATE_HOURS)
    for pid, item in list(state["pending"].items()):
        if in_queue(state, item) or item.get("manual"):
            continue
        waiting = item.get("fails") or item.get("quota_wait")   # ya avisadas: siguen su curso
        if waiting or ("auto_at" in item and datetime.fromisoformat(item["auto_at"]) > late):
            continue
        item.pop("auto_at", None)   # la hora antigua no debe ocupar un hueco
        try:
            send_proposal(state, pid, item)
        except Exception as e:
            print(f"no se pudo reenviar {pid}: {type(e).__name__}")


def already_out(item):
    """True si el bot se cortó después de publicarla y solo falta anotarlo."""
    try:
        return ("creation_id" in item
                and ig_get(item["creation_id"], "status_code").get("status_code") == "PUBLISHED")
    except Exception:
        return False


def is_due(item):
    return ("auto_at" in item and item.get("fails", 0) < AUTO_TRIES
            and datetime.fromisoformat(item["auto_at"]) <= datetime.now(timezone.utc))


def still_valid(item, live):
    """False si el aviso ya no vale. None si no se puede saber ahora."""
    if expired(item, datetime.now(TIMEZONE).date()):
        return False
    undated_stib = ("Fuente: STIB" in item["caption"]
                    and not last_date_in(item["caption"].split("\n")[0], date.fromisoformat(item["date"])))
    if undated_stib:   # incidencias del momento: solo mientras la STIB las siga mostrando
        if item.get("src") not in live:
            return None
        return item["key"] in live[item["src"]]
    if "tweet" in item:   # si lo han borrado, no se publica
        try:
            tweet_oembed(item["tweet"])
        except TweetGone:
            return False
        except Exception:
            return None
    return True


def read_all_updates(state):
    while handle_updates(state):
        save_and_push(state, "mensajes de Telegram procesados")


def defer_to_morning(state):
    """De noche, lo que ya ha cumplido el plazo pasa a la mañana y se avisa de la hora nueva."""
    for pid, item in list(state["pending"].items()):
        if not is_due(item) or in_queue(state, item) or item.get("urgent"):
            continue
        del item["auto_at"]
        slot = auto_time(state, datetime.now(timezone.utc))
        item["auto_at"] = slot.isoformat(timespec="seconds")
        local = slot.astimezone(TIMEZONE)
        save_and_push(state, "aviso aplazado a la mañana")
        say(f"De noche no se publica. Este aviso saldrá el {local.day}/{local.month} a partir de las "
            f"{local:%H:%M} si no lo descartas.", reply_to_message_id=item["message_id"])


def auto_publish(state, live, limit):
    """Publica lo que ha cumplido el plazo sin que lo descartes. Devuelve cuántos avisos han salido."""
    if is_quiet():
        read_all_updates(state)
        defer_to_morning(state)
    count = 0
    for pid in [k for k, v in state["pending"].items()
                if is_due(v) and k not in FAILED_NOW and not in_queue(state, v)]:
        if time.time() > limit:
            return count
        read_all_updates(state)   # un Descartar pulsado a tiempo cuenta aunque se lea ahora
        item = state["pending"].get(pid)
        if item is None or not is_due(item) or is_quiet() and not item.get("urgent"):
            continue
        valid = True if already_out(item) else still_valid(item, live)
        if valid is None:
            continue
        if not valid:
            drop_pending(state, pid)
            save_and_push(state, "propuesta caducada")
            if "tweet" in item:
                say("No se publica: el tweet ya no está en X.", reply_to_message_id=item["message_id"])
            continue
        if "original" in item and not already_out(item) and \
                drill_check(item["original"], item["key"].split("#")[0]) != "no":
            item["manual"] = True   # el comunicado ha cambiado desde que se propuso, o no se puede leer
            del item["auto_at"]
            save_and_push(state, "aviso retenido por si es un simulacro")
            say(DRILL_ASK, reply_to_message_id=item["message_id"])
            continue
        if quota_full():
            if not item.get("quota_wait"):
                item["quota_wait"] = True
                say("Instagram no admite más publicaciones por ahora. Esta saldrá cuando vuelva a dejar.",
                    reply_to_message_id=item["message_id"])
            save_and_push(state, "a la espera de Instagram")
            return count
        try:
            result = publish_item(state, pid)
        except Exception as e:
            item["fails"] = item.get("fails", 0) + 1
            if item["fails"] >= AUTO_TRIES:
                result = f"❌ No se pudo publicar tras {AUTO_TRIES} intentos. Pulsa Publicar para probar otra vez.\n{explain(e)}"
            else:
                result = f"❌ No se pudo publicar. Se volverá a intentar en el próximo arranque.\n{explain(e)}"
            save_and_push(state, "publicación fallida")
            say(result, reply_to_message_id=item["message_id"])
            FAILED_NOW.add(pid)
        else:
            count += 1
            save_and_push(state, "publicación automática")
            remove_buttons(item["message_id"])
            say(result, reply_to_message_id=item["message_id"])
    return count


# ---------------------------------------------------------------- cola de publicaciones
# cola.json: {"activa": true, "publicaciones": [{"id", "titulo", "texto", "enlace", "fuente"}, ...]}
# La imagen de cada una es images/<id>.jpg. "enlace" y "fuente" son opcionales.
# "descartadas" lleva los identificadores de propuestas que no deben salir por su cuenta.
def read_queue_file():
    return json.loads(QUEUE.read_text(encoding="utf-8")) if QUEUE.exists() else {}


def load_queue(state):
    """Publicaciones que faltan, en orden, y si la cola está en marcha."""
    q = read_queue_file()
    return [x for x in q.get("publicaciones", []) if x["id"] not in state["queue_done"]], q.get("activa", False)


def in_queue(state, item):
    """True si es el resumen de noticias o de la cola, o su enlace saldrá por la cola: tiene su propia hora."""
    link = (item.get("link") or ["", ""])[1]
    return "queue" in item or "digest" in item or bool(link) and link in [x.get("enlace") for x in load_queue(state)[0]]


def publish_queue(state):
    """Publica la siguiente de la cola si han pasado QUEUE_HOURS desde la anterior."""
    left, active = load_queue(state)
    last = state.get("queue_last")
    if not active or not left or left[0]["id"] in FAILED_NOW or is_quiet():
        return
    if "stories" not in state:   # sin el repaso inicial de share_stories, esta se quedaría sin story
        return
    if last and datetime.now(timezone.utc) < datetime.fromisoformat(last) + timedelta(hours=QUEUE_HOURS):
        return
    entry = left[0]
    pid = entry["id"]
    if quota_full():
        return
    if pid not in state["pending"]:
        new = {"caption": entry["texto"], "date": date.today().isoformat(), "queue": True}
        if entry.get("enlace"):
            new["link"] = [entry["titulo"], entry["enlace"], entry.get("fuente", "")]
        state["pending"][pid] = new
    item = state["pending"][pid]
    try:
        result = publish_item(state, pid)
    except Exception as e:
        FAILED_NOW.add(pid)
        item["fails"] = item.get("fails", 0) + 1
        result = f"❌ Cola: no se pudo publicar «{entry['titulo']}». "
        if item["fails"] >= AUTO_TRIES:
            state["queue_done"].append(pid)
            del state["pending"][pid]
            result += f"Se deja fuera tras {AUTO_TRIES} intentos y se pasa a la siguiente.\n{explain(e)}"
        else:
            result += f"Se volverá a intentar en el próximo arranque.\n{explain(e)}"
    else:
        now = datetime.now(timezone.utc)
        state["queue_done"].append(pid)
        state["queue_last"] = now.isoformat(timespec="seconds")
        for old in [k for k, v in state["pending"].items()
                    if entry.get("enlace") and v.get("link", ["", ""])[1] == entry["enlace"]]:
            drop_pending(state, old)   # la propuesta que esperaba en Telegram ya no hace falta
        result = f"Cola: «{entry['titulo']}». {result}"
        if len(left) > 1:
            following = after_quiet(now + timedelta(hours=QUEUE_HOURS)).astimezone(TIMEZONE)
            result += f"\nQuedan {len(left) - 1}. La siguiente es «{left[1]['titulo']}», el {following.day}/{following.month} a partir de las {following:%H:%M}."
        else:
            result += "\nEra la última de la cola."
    save_and_push(state, "cola de publicaciones")
    say(result)


# ---------------------------------------------------------------- resumen de noticias
def digest(state):
    """Prepara el resumen del día, lo enseña en Telegram y lo publica a su hora si no se descarta."""
    cfg = resumen.config()
    if not cfg.get("activo"):
        return
    now = datetime.now(TIMEZONE)
    today, clock = now.date().isoformat(), f"{now:%H:%M}"
    pid = f"resumen-{today}"
    for old in [k for k, v in state["pending"].items() if "digest" in v and (k != pid or clock >= cfg["tope"])]:
        if already_out(state["pending"][old]):
            publish_item(state, old)   # salió y solo faltaba anotarlo
        else:
            drop_pending(state, old)   # las noticias de ayer ya no salen
        save_and_push(state, "resumen cerrado")

    if cfg["preparar"] <= clock < cfg["tope"] and state.get("digest_last") != today:
        try:
            prepare_digest(state, cfg, now, pid)
        except Exception as e:   # se reintenta en el siguiente arranque
            print(f"[resumen] no se pudo preparar: {type(e).__name__}")
            return

    if pid not in state["pending"] or pid in FAILED_NOW:
        return
    try:
        reviewed = not cfg.get("revision") or already_out(state["pending"][pid]) or apply_review(state, pid)
    except Exception as e:   # se reintenta en el siguiente arranque
        print(f"[resumen] no se pudo aplicar la revisión: {type(e).__name__}")
        reviewed = False
    if pid not in state["pending"] or not is_due(state["pending"][pid]):
        return
    read_all_updates(state)   # un Descartar pulsado a tiempo cuenta aunque se lea ahora
    item = state["pending"].get(pid)
    if item is None or quota_full():
        return
    if not reviewed:
        if not item.get("warned"):
            item["warned"] = True
            save_and_push(state, "resumen sin revisar")
            say("El resumen no ha salido: falta comparar los titulares con su fuente. Si llega la revisión antes de las "
                f"{cfg['tope']}, sale solo. También puedes publicarlo tú con el botón.", reply_to_message_id=item["message_id"])
        return
    try:
        result = publish_item(state, pid)
        remove_buttons(item["message_id"])
    except Exception as e:
        FAILED_NOW.add(pid)
        item["fails"] = item.get("fails", 0) + 1
        result = f"❌ No se pudo publicar el resumen.\n{explain(e)}"
    save_and_push(state, "resumen de noticias")
    say(result, reply_to_message_id=item["message_id"])


def read_review():
    """La última revisión subida a main (revision.json, la escribe revisar.yml), o {}."""
    subprocess.run(["git", "fetch", "-q", "origin", "main"], check=True)
    r = subprocess.run(["git", "show", "origin/main:revision.json"], capture_output=True, text=True)
    return json.loads(r.stdout) if r.returncode == 0 else {}


def apply_review(state, pid):
    """Aplica al resumen la revisión de hoy: titulares corregidos y noticias quitadas. False si aún no hay revisión.
    Solo vale si se han revisado todas las noticias que lleva."""
    item = state["pending"][pid]
    if item.get("reviewed"):
        return True
    review = read_review()
    if review.get("date") != item["date"] or not {n["url"] for n in item["digest"]} <= set(review["reviewed"]):
        return False
    before = item["digest"]
    news = [{**n, **review["changes"].get(n["url"], {})} for n in before if n["url"] not in review["remove"]]
    if len(news) < 2:
        drop_pending(state, pid)
        save_and_push(state, "resumen retirado en la revisión")
        say("Hoy no hay resumen de noticias: tras revisarlo quedaban menos de dos.")
        return True
    item["reviewed"] = True
    if news != before:
        rows = [{"es": n["title"], "phrase_es": n["text"], "source": n["source"], "link": n["url"]} for n in news]
        day = date.fromisoformat(item["date"])
        image = f"{pid}-revisado"   # otro nombre: con el mismo, Instagram podría recibir la imagen anterior
        resumen.render(rows, day, IMG_DIR / f"{image}.jpg")
        item.update(digest=news, caption=resumen.caption(rows, day), image=image)
        send_proposal(state, pid, item, datetime.fromisoformat(item["auto_at"]))
    save_and_push(state, "resumen revisado")
    return True


def prepare_digest(state, cfg, now, pid):
    """Elige las noticias, hace la tarjeta y la manda a Telegram con la hora a la que saldrá."""
    today = now.date().isoformat()
    news = resumen.choose(cfg, now.date())
    if len(news) < 2:
        if f"{now:%H:%M}" >= cfg["publicar"]:   # antes de esa hora se vuelve a mirar en el siguiente arranque
            state["digest_last"] = today
            save_and_push(state, "sin resumen")
            say("Hoy no hay resumen de noticias: no se han encontrado o traducido suficientes.")
        return
    resumen.render(news, now.date(), IMG_DIR / f"{pid}.jpg")
    hour, minute = map(int, cfg["publicar"].split(":"))
    auto_at = max(now.replace(hour=hour, minute=minute, second=0, microsecond=0), now + timedelta(minutes=30))
    item = {"caption": resumen.caption(news, now.date()), "date": today,
            "digest": [{"title": n["es"], "text": n["phrase_es"] or "", "source": n["source"],
                        "lang": n["lang"], "url": n["link"]} for n in news],
            "original": {n["link"]: {"title": n["title"], "lead": (n.get("lead") or n["phrase"] or "")[:600]} for n in news}}
    send_proposal(state, pid, item, auto_at)
    state["pending"][pid] = item
    state["digest_last"] = today
    save_and_push(state, "resumen preparado")


def digest_time(state):
    """Momento en que toca publicar el resumen preparado, o 0. Sirve para seguir escuchando hasta esa hora."""
    times = [datetime.fromisoformat(v["auto_at"]).timestamp() for v in state["pending"].values()
             if "digest" in v and "auto_at" in v]
    return max(times, default=0)


# ---------------------------------------------------------------- principal
def save_and_push(state, message):
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    git_push(message)


def main():
    """Atiende Telegram, revisa las fuentes, publica lo que ha cumplido el plazo y sigue escuchando
    unos minutos. Si hay actividad, alarga la escucha para que los botones respondan al momento."""
    limit = time.time() + MAX_MINUTES * 60
    state = load_state()
    check_token(state)
    share_stories(state)
    read_all_updates(state)
    purge_pending(state)
    retry_tweets(state)
    live = check_sources(state)
    announce_pending(state)
    save_and_push(state, "fuentes revisadas")
    if not auto_publish(state, live, limit):   # si acaba de salir un aviso, la cola espera al próximo arranque
        publish_queue(state)
    digest(state)
    end = time.time() + LISTEN_MINUTES * 60
    if end < digest_time(state) < limit:   # el resumen sale a su hora, sin esperar al siguiente arranque
        end = digest_time(state) + 1
    while time.time() < min(end, limit):
        wait = int(max(1, min(45, end - time.time())))
        try:
            active = handle_updates(state, wait)
        except (requests.ConnectionError, requests.Timeout) as e:   # un corte de red no tumba el arranque
            print(f"Telegram no responde: {type(e).__name__}")
            time.sleep(5)
            continue
        if active:
            save_and_push(state, "mensajes de Telegram procesados")
            end = max(end, time.time() + ACTIVE_MINUTES * 60)
        share_stories(state)
    auto_publish(state, live, limit)   # lo que haya cumplido el plazo mientras escuchaba
    digest(state)
    while time.time() < limit and share_stories(state):   # si quedan stories, salen en el siguiente arranque
        pass
    save_and_push(state, "stories al día")


if __name__ == "__main__":
    main()
