"""
tweet2insta v2

1) Tweets: le mandas el enlace a tu bot de Telegram -> captura -> se publica en Instagram.
2) Fuentes web (RSS o páginas vigiladas, en sources.json): el bot detecta novedades,
   genera una tarjeta y te la propone por Telegram con botones Publicar / Descartar.
   Si no la descartas en 2 horas, se publica sola. De 21:00 a 8:00 espera a la mañana,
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
from PIL import Image, ImageDraw, ImageFont

import resumen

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
QUEUE = pathlib.Path("cola.json")      # publicaciones preparadas que salen de una en una. El bot solo lo lee
MAX_LINKS = 50
BIO_RE = re.compile(r"\b(?:enlace|link)\s+en\s+(?:la\s+)?bio\b", re.I)
URL_RE = re.compile(r"https?://[^\s<>\"]+")
IMG_DIR = pathlib.Path("images")
IMG_DIR.mkdir(exist_ok=True)
TWEET_RE = re.compile(r"https?://(?:www\.|mobile\.)?(?:twitter|x)\.com/(\w+)/status/(\d+)\S*")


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


def add_link(title, url, source=""):
    """Pone un enlace el primero en la página de la bio. Si la dirección ya estaba, la sustituye."""
    title = " ".join(title.split())
    if len(title) > 120:
        title = title[:120].rsplit(" ", 1)[0] + "…"
    links = [x for x in load_links() if x["url"] != url]
    links.insert(0, {"title": title, "url": url, "source": source,
                     "date": datetime.now().strftime("%Y-%m-%d")})
    save_links(links)


def set_digest_links(news):
    """Pone en la bio las noticias del resumen y quita las del anterior, para que no tapen los avisos."""
    save_links([x for x in load_links() if not x.get("digest")])
    for title, url, source in reversed(news):
        add_link(title, url, source)
    urls = [url for _, url, _ in news]
    save_links([{**x, "digest": True} if x["url"] in urls else x for x in load_links()])


def link_from_caption(caption):
    """Título, enlace y fuente de un aviso del bot, sacados del pie de foto. None si no es un aviso."""
    m = re.search(r"(?:Más información|También puedes copiarlo de aquí): (\S+)\nFuente: (.+)", caption)
    return (caption.split("\n")[0], m.group(1), m.group(2)) if m else None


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
def capture_tweet(url, out_png):
    """Renderiza el tweet embebido oficial y le hace captura."""
    oembed = requests.get(
        "https://publish.twitter.com/oembed",
        params={"url": url, "hide_thread": "true", "dnt": "true"},
        timeout=30,
    ).json()
    page_html = (
        "<html><body style='margin:0;background:#fff;display:flex;justify-content:center'>"
        f"<div style='width:550px'>{oembed['html']}</div></body></html>"
    )
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(device_scale_factor=2, viewport={"width": 600, "height": 1400})
        page.set_content(page_html, wait_until="networkidle")
        frame = page.wait_for_selector("iframe", timeout=30000)
        page.wait_for_timeout(4000)
        frame.screenshot(path=str(out_png))
        browser.close()


def watermark_font(size):
    for path in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                 "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def add_watermark(jpg):
    """Marca de agua discreta en la esquina inferior derecha (capturas de tweets)."""
    im = Image.open(jpg).convert("RGBA")
    W, H = im.size
    size = 24
    while True:   # reduce la letra hasta que quepa
        font = watermark_font(size)
        x0, y0, x1, y1 = font.getbbox(WATERMARK)
        tw, th = x1 - x0, y1 - y0
        if tw + 40 <= W - 40 or size <= 14:
            break
        size -= 1
    pad_x, pad_y = 20, 10
    box_w, box_h = tw + 2 * pad_x, th + 2 * pad_y
    bx, by = W - box_w - 20, H - box_h - 14
    layer = Image.new("RGBA", im.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    draw.rounded_rectangle([bx, by, bx + box_w, by + box_h], radius=box_h // 2, fill=(15, 35, 65, 200))
    draw.text((bx + pad_x - x0, by + pad_y - y0), WATERMARK, font=font, fill=(255, 255, 255, 240))
    Image.alpha_composite(im, layer).convert("RGB").save(jpg, "JPEG", quality=92)


def to_instagram(png, jpg, W=1080, H=1350, margin=70):
    """Centra la captura en un lienzo 4:5. Instagram solo acepta JPEG."""
    im = Image.open(png).convert("RGB")
    scale = min((W - 2 * margin) / im.width, (H - 2 * margin) / im.height)
    im = im.resize((int(im.width * scale), int(im.height * scale)), Image.LANCZOS)
    canvas = Image.new("RGB", (W, H), (255, 255, 255))
    canvas.paste(im, ((W - im.width) // 2, (H - im.height) // 2))
    canvas.save(jpg, "JPEG", quality=92)


ACCOUNT = "@espana.bxl"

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

# Color de fondo según el origen del aviso
CARD_RED, CARD_NAVY = "#8E1B2C", "#0F2341"   # granate: España, marino: Bélgica
MONTHS = ("enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre").split()

# Pone el titular al tamaño más grande que cabe en la tarjeta
FIT_TITLE = """() => {
  const box = document.querySelector('.f'), t = document.querySelector('.t');
  t.style.overflowWrap = 'normal';   // al medir, para que no parta una palabra por agrandar la letra
  let a = 40, b = 172;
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
                 .replace("__DATE__", f"{today.day} de {MONTHS[today.month - 1]} de {today.year}"))
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1080, "height": 1350})
        page.set_content(page_html, wait_until="networkidle")   # espera a la tipografía
        page.wait_for_timeout(500)
        page.evaluate(FIT_TITLE)
        page.screenshot(path=str(out_jpg), type="jpeg", quality=92)
        browser.close()


# ---------------------------------------------------------------- Instagram
def ig_get(path, fields):
    return requests.get(f"{IG_API}/{path}", params={"fields": fields, "access_token": IG_TOKEN}, timeout=30).json()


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
        raise RuntimeError(f"Instagram no ha terminado de preparar la imagen: {st}")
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


def publish(image_url, caption):
    return publish_container(create_container(image_url, caption))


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
.t, .b { font-weight: 800; font-stretch: 78%; letter-spacing: -0.012em; line-height: 1; }</style></head><body>
<div style="position: relative; width: 1080px; height: 1920px; overflow: hidden; background: #FFFFFF; color: #0F2341; font-family: Archivo, 'DejaVu Sans', sans-serif">
<svg viewBox="0 0 640 176" preserveAspectRatio="none" aria-hidden="true" style="position: absolute; left: 0; top: 130px; width: 1080px; height: 410px"><path fill="__COLOR__" d="M0.0 50.8C57.6 18.0 115.2 0.0 179.2 0.0C281.6 0.0 358.4 82.0 460.8 82.0C524.8 82.0 582.4 64.0 640.0 31.2V125.2C582.4 158.0 524.8 176.0 460.8 176.0C358.4 176.0 281.6 94.0 179.2 94.0C115.2 94.0 57.6 112.0 0.0 144.8Z"/></svg>
<div class="a f" style="top: 610px; height: 545px; overflow: hidden"><h1 class="t" style="text-wrap: balance">__TITLE__</h1></div>
<div class="a" style="bottom: 340px; display: flex; flex-direction: column; gap: 34px">
<div style="display: flex; justify-content: space-between; align-items: flex-end; gap: 40px">
<div><p style="font-size: 38px; font-weight: 800; font-stretch: 80%; line-height: 1.14">__SRC__</p>
<p style="font-size: 30px; font-weight: 500; margin-top: 8px">__DOMAIN__</p></div>
<svg viewBox="0 0 1648 932" role="img" aria-label="bxl con tilde" width="176" height="100" style="flex: none; display: block"><path fill="#0F2341" d="M380 932Q325 932 276 911Q228 890 195 842H187L171 920H0V0H211V445H218Q238 422 265 408Q291 394 322 387Q352 380 380 380Q454 380 511 410Q567 440 599 501Q631 562 631 655Q631 749 599 811Q567 872 511 902Q454 932 380 932ZM314 781Q352 781 375 767Q398 753 408 729Q419 705 419 674V638Q419 608 408 584Q398 560 375 546Q352 531 314 531Q286 531 266 541Q246 550 234 566Q221 581 215 602Q209 623 209 646V666Q209 697 220 724Q230 750 254 765Q277 781 314 781ZM653 920L884 640L675 392H933L1031 528H1036L1134 392H1376L1164 645L1390 920H1134L1018 758H1013L897 920ZM1437 920V0H1648V920Z"/><path fill="#8E1B2C" d="M273.0 91.6C372.2 36.4 471.4 6.0 581.6 6.0C757.9 6.0 890.1 144.0 1066.4 144.0C1176.6 144.0 1275.8 113.6 1375.0 58.4V224.4C1275.8 279.6 1176.6 310.0 1066.4 310.0C890.1 310.0 757.9 172.0 581.6 172.0C471.4 172.0 372.2 202.4 273.0 257.6Z"/></svg>
</div>
<p class="b" style="background: __COLOR__; color: #FFFFFF; font-size: 76px; padding: 26px 34px 30px">Enlace en la bio</p>
<p style="font-size: 26px; font-weight: 500; color: #4A5669">Cuenta no oficial. Se recomienda consultar canales oficiales</p>
</div>
</div>
</body></html>"""

# Para tweets y publicaciones hechas a mano, que solo tienen la imagen
STORY_TEMPLATE = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<link href="https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@62..125,100..900&display=swap" rel="stylesheet">
<style>body { margin: 0; }</style></head><body>
<div style="width: 1080px; height: 1920px; box-sizing: border-box; padding: 250px 80px 340px; background: #E3B23C; color: #0F2341; font-family: Archivo, 'DejaVu Sans', sans-serif; display: flex; flex-direction: column; align-items: center; justify-content: space-between">
<img src="__IMG__" alt="" style="display: block; max-width: 920px; max-height: 1150px">
<p style="margin: 0; align-self: flex-start; font-size: 112px; font-weight: 800; font-stretch: 78%; letter-spacing: -0.012em; line-height: 1">__TEXT__</p>
</div>
</body></html>"""


def render_story(post, out_jpg):
    """Story vertical (9:16) de una publicación del feed."""
    caption = post.get("caption") or ""
    notice = link_from_caption(caption)
    if notice:
        title, link, source = notice
        domain, color = origin(link)
        page_html = (STORY_NOTICE
                     .replace("__COLOR__", color)
                     .replace("__DOMAIN__", html.escape(domain))
                     .replace("__SRC__", html.escape(source))
                     .replace("__TITLE__", html.escape(title)))
    else:
        page_html = (STORY_TEMPLATE
                     .replace("__TEXT__", "Enlace en la bio" if BIO_RE.search(caption) else "Nueva publicación")
                     .replace("__IMG__", "data:image/jpeg;base64," + base64.b64encode(post_image(post)).decode()))
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1080, "height": 1920})
        page.set_content(page_html, wait_until="networkidle")   # espera a la tipografía
        page.wait_for_timeout(500)
        if notice:
            page.evaluate(FIT_TITLE)
        page.screenshot(path=str(out_jpg), type="jpeg", quality=92)
        browser.close()


def recent_posts():
    r = ig_get(f"{IG_USER}/media", "id,caption,timestamp,media_type,media_url,thumbnail_url,"
                                   "children{media_type,media_url,thumbnail_url}")
    if "data" not in r:
        raise RuntimeError(r)
    return r["data"]


def post_image(post):
    """Imagen de una publicación: la primera si es un carrusel, la portada si es un vídeo."""
    first = ((post.get("children") or {}).get("data") or [post])[0]
    url = first.get("thumbnail_url") if first.get("media_type") == "VIDEO" else first.get("media_url")
    if not url:
        raise RuntimeError("Instagram no da la imagen de la publicación")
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
    """Lleva a stories lo que haya nuevo en el feed, lo publique el bot o se suba desde el móvil.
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
        if datetime.strptime(post["timestamp"], "%Y-%m-%dT%H:%M:%S%z") < oldest:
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
            print(f"[stories] error con {pid}: {type(e).__name__}")
            if job["tries"] < STORY_TRIES:
                return False   # se reintenta en la siguiente vuelta
            done(pid)
            reason = str(e).replace(IG_TOKEN, "***")
            ok = False
            text = f"⚠️ La publicación está en el feed, pero la story ha fallado. Súbela a mano si la quieres.\n{reason}"
        try:
            save_and_push(state, "stories al día")
            say(text)
        except Exception as e:
            print(f"[stories] {type(e).__name__}")
        return ok
    return False


# ---------------------------------------------------------------- Telegram: mensajes y botones
def tweet_info(url):
    """Texto e idioma del tweet, sacados del embed oficial de X."""
    try:
        oembed = requests.get("https://publish.twitter.com/oembed",
                              params={"url": url, "dnt": "true"}, timeout=30).json()
        p = BeautifulSoup(oembed["html"], "html.parser").find("p")
        if p is None:
            return "", None
        for a in p.find_all("a"):
            if a.get_text().startswith(("http", "pic.")):   # quita enlaces acortados
                a.decompose()
        return " ".join(p.get_text(" ").split()), p.get("lang")
    except Exception:
        return "", None


def translate(text, src_lang, dest="es"):
    """Traducción gratuita con MyMemory (sin clave). Devuelve None si falla."""
    chunks, current = [], ""
    for sentence in re.split(r"(?<=[.!?])\s+", text):   # trozos de menos de 450 bytes
        if len((current + " " + sentence).encode()) > 450 and current:
            chunks.append(current)
            current = sentence
        else:
            current = (current + " " + sentence).strip()
    if current:
        chunks.append(current)
    out = []
    for chunk in chunks:
        try:
            r = requests.get("https://api.mymemory.translated.net/get",
                             params={"q": chunk, "langpair": f"{src_lang}|{dest}"}, timeout=30).json()
            piece = (r.get("responseData") or {}).get("translatedText")
            if r.get("responseStatus") != 200 or not piece:
                return None
            out.append(html.unescape(piece))
        except Exception:
            return None
    return " ".join(out)


def handle_tweet(text):
    m = TWEET_RE.search(text)
    if not m:
        return
    user, tid = m.group(1), m.group(2)
    url = f"https://x.com/{user}/status/{tid}"
    extra = TWEET_RE.sub("", text).strip()   # texto junto al enlace = pie de foto

    translation = ""
    original, lang = tweet_info(url)
    if original and lang and lang not in ("es", "und", "zxx"):
        tr = translate(original, lang)
        if tr:
            translation = f"🇪🇸 Traducción automática:\n{tr}\n\n"
        else:
            say(f"⚠️ No se pudo traducir el tweet ({lang}). Se publica sin traducción.")

    caption = (extra + "\n\n" if extra else "") + translation + f"Fuente: @{user} en X" + DISCLAIMER
    try:
        png, jpg = IMG_DIR / f"{tid}.png", IMG_DIR / f"{tid}.jpg"
        capture_tweet(url, png)
        to_instagram(png, jpg)
        add_watermark(jpg)
        png.unlink()
        git_push(f"imagen {tid}")
        url_img = image_url(tid)
        wait_until_online(url_img)
        post_id = publish(url_img, caption)
        say(f"✅ Tweet publicado en Instagram (id {post_id})")
        if BIO_RE.search(extra):   # tu texto dice "enlace en la bio": va el que escribas o, si no, el tweet
            m = URL_RE.search(extra)
            link = clean_url(m.group(0)) if m else url
            title = " ".join(BIO_RE.sub("", URL_RE.sub("", extra)).split()).strip(" .,:;")
            add_link(title or original or f"Tweet de @{user}", link, f"@{user} en X")
    except Exception as e:
        say(f"❌ Error con {url}:\n{e}")


def publish_item(state, pid):
    """Publica una propuesta, por botón o sola. Devuelve el texto del resultado o lanza el error."""
    item = state["pending"][pid]
    if "creation_id" not in item:
        url_img = image_url(pid)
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
            set_digest_links(item["digest"])
            result += "\n🔗 Noticias añadidas a la bio"
        elif link:
            add_link(*link)
            result += "\n🔗 Enlace añadido a la bio"
    except Exception as e:
        result += f"\n⚠️ No se pudo añadir el enlace a la bio: {e}"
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
            result = f"❌ Error al publicar: {e}"
    else:
        del state["pending"][pid]
        (IMG_DIR / f"{pid}.jpg").unlink(missing_ok=True)
        result = "🗑️ Descartado"

    if pid not in state["pending"]:   # quita los botones salvo si hay que reintentar
        remove_buttons(msg["message_id"])
    say(result, reply_to_message_id=msg.get("message_id"))


def handle_updates(state, wait=0):
    """Lee los mensajes y botones de Telegram. Con wait>0 espera hasta que llegue algo."""
    updates = tg("getUpdates", offset=state["offset"], timeout=wait)["result"]
    for u in updates:
        state["offset"] = u["update_id"] + 1
        if "callback_query" in u:
            handle_callback(u["callback_query"], state)
        elif "message" in u:
            msg = u["message"]
            if str(msg.get("chat", {}).get("id")) == ALLOWED_CHAT:
                text = msg.get("text", "").strip()
                if re.match(r"bio\b", text, re.I):
                    handle_bio(text)
                else:
                    handle_tweet(text)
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
    caption = f"{title}{body}{original}\n\nEnlace en la bio. También puedes copiarlo de aquí: {link}\nFuente: {src['name']}" + DISCLAIMER
    new = {"caption": caption, "link": [title, link, src["name"]], "date": date.today().isoformat(),
           "src": src["id"], "key": item["link"]}
    if is_urgent(src, item["title"]):
        new["urgent"] = True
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


def send_proposal(state, pid, item, auto_at=None):
    """Envía la propuesta a Telegram. Sin auto_at, el plazo para publicarse sola cuenta desde este mensaje."""
    auto_at = auto_at or auto_time(state, datetime.now(timezone.utc) + timedelta(hours=AUTO_HOURS),
                                   item.get("urgent", False))
    local = auto_at.astimezone(TIMEZONE)
    text = (f"Se publicará sola el {local.day}/{local.month} a partir de las {local:%H:%M} "
            f"si no la descartas.\n\n{item['caption']}")
    keyboard = {"inline_keyboard": [[
        {"text": "✅ Publicar ya", "callback_data": f"ok:{pid}"},
        {"text": "❌ Descartar", "callback_data": f"no:{pid}"},
    ]]}
    with open(IMG_DIR / f"{pid}.jpg", "rb") as f:
        sent = tg("sendPhoto", files={"photo": f}, chat_id=ALLOWED_CHAT,
                  caption=text[:1000], reply_markup=json.dumps(keyboard))
    if item.get("message_id"):
        remove_buttons(item["message_id"])
    item["message_id"] = sent["result"]["message_id"]
    item["auto_at"] = auto_at.isoformat(timespec="seconds")


def check_sources(state):
    """Propone las novedades. Devuelve los avisos que cada fuente muestra ahora: {fuente: enlaces}."""
    proposals, live = 0, {}
    for src in SOURCES:
        if not src.get("enabled", True):
            continue
        try:
            fetch = {"rss": fetch_rss, "stib": fetch_stib}.get(src["type"], fetch_page)
            items = fetch(src)
        except Exception as e:
            print(f"[{src['id']}] no se pudo leer: {e}")
            continue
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
    return live


# ---------------------------------------------------------------- publicación automática
FAILED_NOW = set()   # un solo intento por ejecución


def announce_pending(state):
    """Vuelve a enviar lo pendiente que aún no tiene plazo o lo tiene muy pasado (el bot estuvo parado)."""
    late = datetime.now(timezone.utc) - timedelta(hours=AUTO_LATE_HOURS)
    for pid, item in list(state["pending"].items()):
        if in_queue(state, item):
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
                result = f"❌ No se pudo publicar tras {AUTO_TRIES} intentos. Pulsa Publicar para probar otra vez.\n{e}"
            else:
                result = f"❌ No se pudo publicar. Se volverá a intentar en el próximo arranque.\n{e}"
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
            result += f"Se deja fuera tras {AUTO_TRIES} intentos y se pasa a la siguiente.\n{e}"
        else:
            result += f"Se volverá a intentar en el próximo arranque.\n{e}"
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

    if pid not in state["pending"] or pid in FAILED_NOW or not is_due(state["pending"][pid]):
        return
    read_all_updates(state)   # un Descartar pulsado a tiempo cuenta aunque se lea ahora
    item = state["pending"].get(pid)
    if item is None or quota_full():
        return
    try:
        result = publish_item(state, pid)
        remove_buttons(item["message_id"])
    except Exception as e:
        FAILED_NOW.add(pid)
        item["fails"] = item.get("fails", 0) + 1
        result = f"❌ No se pudo publicar el resumen.\n{e}"
    save_and_push(state, "resumen de noticias")
    say(result, reply_to_message_id=item["message_id"])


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
            "digest": [[n["es"], n["link"], n["source"]] for n in news]}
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
    share_stories(state)
    read_all_updates(state)
    purge_pending(state)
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
        if handle_updates(state, wait):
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
