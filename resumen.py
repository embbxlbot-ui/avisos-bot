"""
Resumen de noticias del final del día.

Lee los medios de resumen.json, elige las noticias de hoy más útiles para quien vive en Bruselas,
traduce el titular y la primera frase, y prepara la tarjeta y el texto. No publica nada: de eso
se encarga bot.py, y solo si "activo" es true.

Para ver una muestra sin publicar: python resumen.py   (deja resumen-muestra.jpg y .txt)
"""
import calendar, html, json, os, pathlib, re, warnings
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import feedparser
import requests
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning
from playwright.sync_api import sync_playwright

from traductor import deepl

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
CONFIG = pathlib.Path("resumen.json")
NEWS = pathlib.Path("noticias.json")   # lo ya publicado, lo escribe bot.py
TIMEZONE = ZoneInfo("Europe/Brussels")
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; avisos-bot/1.0)"}
MONTHS = ("enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre").split()
MAX_PHRASE = 200      # una primera frase más larga no se pone: cortarla podría cambiar lo que dice

CARD_PHRASE = 110     # en la tarjeta solo caben frases cortas; las demás van en el texto de la publicación


def config():
    return json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {"activo": False}


def plain(text):
    return " ".join(BeautifulSoup(text or "", "html.parser").get_text(" ").split())


def first_sentence(text):
    sentence = re.split(r"(?<=[.!?])\s+(?=[A-ZÀ-Ý\"«“])", text)[0].strip()
    ok = 30 <= len(sentence) <= MAX_PHRASE and sentence[-1] in ".!?" and not sentence.endswith(("...", "[…]"))
    return sentence if ok else ""


def read_sitemap(content):
    """Lista de noticias en formato Google News, para medios que no dan RSS. No trae resumen."""
    soup = BeautifulSoup(content.decode("utf-8", "replace").split("?>", 1)[-1], "html.parser")
    return [{"title": u.find("news:title").get_text(), "link": u.find("loc").get_text(strip=True),
             "published_parsed": datetime.fromisoformat(u.find("news:publication_date").get_text(strip=True))
             .astimezone(timezone.utc).timetuple()}
            for u in soup.find_all("url") if u.find("news:title") and u.find("news:publication_date")]


def page_phrase(url):
    """Primera frase de la descripción que el propio medio pone en la página, si la lista no la trae."""
    try:
        r = requests.get(url, headers=HEADERS, timeout=20)
        r.raise_for_status()
        tag = BeautifulSoup(r.content, "html.parser").find("meta", attrs={"name": "description"})
        return first_sentence(plain(tag.get("content"))) if tag else ""
    except Exception:
        return ""


def read_feed(src, today):
    """Noticias que el medio ha publicado hoy, hora de Bruselas."""
    r = requests.get(src["url"], headers=HEADERS, timeout=30)
    r.raise_for_status()
    entries = read_sitemap(r.content) if src.get("tipo") == "sitemap" else feedparser.parse(r.content).entries
    news = []
    for e in entries:
        stamp = e.get("published_parsed") or e.get("updated_parsed")
        if not (stamp and e.get("title") and e.get("link")):
            continue
        when = datetime.fromtimestamp(calendar.timegm(stamp), timezone.utc).astimezone(TIMEZONE)
        if when.date() != today:
            continue
        news.append({"title": plain(e["title"]), "phrase": first_sentence(plain(e.get("summary"))),
                     "lead": plain(e.get("summary")),
                     "link": e["link"], "source": src["nombre"], "lang": src["idioma"],
                     "local": src.get("local", False), "when": when.isoformat()})
    return news


def has(word, text):
    """Busca la palabra entera (o su plural). Con * al final, cualquier palabra que empiece así."""
    end = "" if word.endswith("*") else r"(?:s|es|en)?(?!\w)"
    return re.search(rf"(?<!\w){re.escape(word.rstrip('*'))}{end}", text) is not None


QUOTE = r"""(?<!\w)['‘"“«](.+?)['’"”»](?!\w)"""


def singles_out(text, cfg):
    """True si une un delito o un suceso con el origen, la religión o la identidad de alguien.

    La noticia se deja fuera en vez de reescribirla, porque los datos del medio no se cambian.
    Las que hablan de racismo o de discriminación sí entran. Tampoco entran las citas sobre un grupo:
    al traducirlas se pueden suavizar o endurecer, y serían palabras que nadie ha dicho."""
    r = cfg["respeto"]
    quotes = re.findall(QUOTE, text)
    if any(has(w, q) for q in quotes for w in r["grupos"]):
        return True
    return (any(has(w, text) for w in r["grupos"]) and any(has(w, text) for w in r["delitos"])
            and not any(has(w, text) for w in r["discriminacion"]))


def score(item, cfg):
    """Utilidad de la noticia. 0 si no trata de ningún tema de la lista."""
    title, text = item["title"].lower(), f"{item['title']} {item['phrase']}".lower()
    if any(has(w, text) for w in cfg["fuera"]):
        return 0
    if singles_out(text, cfg):
        return 0
    useful = cfg["temas"]["4"] + cfg["temas"]["2"]   # transporte, huelgas, avisos y Bruselas
    if any(has(w, text) for w in cfg["sucesos"]) and not item["local"] and not any(has(w, text) for w in useful):
        return 0   # un suceso de otra ciudad no interesa en Bruselas
    # lo que va entre comillas no cuenta para el tema: "loopt als een trein" no habla de trenes
    title, text = (re.sub(QUOTE, " ", t) for t in (title, text))
    points = 0
    for weight, words in cfg["temas"].items():
        if any(has(w, title) for w in words):
            points += int(weight)
        elif any(has(w, text) for w in words):
            points += int(weight) / 2
    local = item["local"] or has("bruxell*", title) or has("brussel*", title)
    return points + (1 if points and local else 0)


def same_story(a, b):
    """True si dos titulares en español cuentan lo mismo."""
    x, y = ({w for w in re.findall(r"\w+", t.lower()) if len(w) > 3} for t in (a, b))
    common = len(x & y)
    share = common / min(len(x), len(y)) if x and y else 0
    if share >= 0.5 or common >= 3 and share >= 0.4:
        return True
    # el mismo lugar y otras dos palabras de peso, contado con frases distintas
    place = topic(" ".join(re.findall(r"(?<=\s)[A-ZÁÉÍÓÚÑ]\w{3,}", a))) & topic(" ".join(re.findall(r"(?<=\s)[A-ZÁÉÍÓÚÑ]\w{3,}", b)))
    return bool(place) and len(topic(a) & topic(b)) >= 3


def topic(text):
    """Las palabras que dicen de qué va un titular, sin género ni número y sin las que salen en todos."""
    words = {w[:5] for w in re.findall(r"[^\W\d]+", text.lower()) if len(w) > 3}
    if words & {"penit", "prisi"}:   # cárcel, prisión y personal penitenciario son el mismo asunto
        words = words - {"penit", "prisi"} | {"cárce"}
    return words - {"bruse", "bélgi", "belga", "sobre", "desde", "hasta", "entre", "según", "tras", "para", "está", "será"}


def past_news(cfg, today):
    """Lo que ya salió en los resúmenes de los últimos días."""
    since = (today - timedelta(days=cfg["dias_sin_repetir"])).isoformat()
    days = json.loads(NEWS.read_text(encoding="utf-8")) if NEWS.exists() else []
    return [n for d in days if since <= d["date"] < today.isoformat() for n in d["news"]]


DATES = ("Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday|January|February|March|April|May|June|July|August|"
         "September|October|November|December|New|Year|Years|Eve|Christmas")   # en inglés van con mayúscula


def whose(item, cfg):
    """La empresa o la región de la que habla la noticia, si el titular no la dice.

    Sin eso, una subida de De Lijn en Flandes se lee en Bruselas como una subida de la STIB.
    Devuelve el texto que va delante del titular, "" si no hace falta y None si no se puede saber."""
    title = item["title"].lower()
    lead = f"{item.get('lead') or ''} {item['phrase']}".lower()
    where = cfg["ambito"]
    if any(has(w, title) for words in where["empresas"].values() for w in words):
        return ""
    names = [k for k, words in where["empresas"].items() if any(has(w, lead) for w in words)]
    if names:
        return names[0] if len(names) == 1 else " y ".join(", ".join(n.split(",")[0] for n in names).rsplit(", ", 1))
    places = [w for words in where["regiones"].values() for w in words] + where["sin_etiqueta"]
    if re.search(rf"\s(?!(?:{DATES})\b)[A-ZÀ-Þ]\w{{2,}}", item["title"]) or any(has(w, title) for w in places):
        return ""   # el titular ya nombra un sitio o a alguien
    regions = [k for k, words in where["regiones"].items() if any(has(w, lead) for w in words)]
    if any(has(w, lead) for w in where["sin_etiqueta"]):   # de Bruselas o de todo el país
        return ""
    if len(regions) == 1:
        return regions[0]
    return None if not regions and any(has(w, title) for w in where["dudosas"]) else ""


def headline(prefix, title):
    """'De Lijn, en Flandes: el autobús sube de precio'"""
    if not prefix:
        return title
    if re.match(r"(El|La|Los|Las|Un|Una|Unos|Unas)\s", title):
        title = title[0].lower() + title[1:]
    return f"{prefix}: {title}"


def already_told(item, past, cfg):
    """True si la noticia ya salió otro día y el titular nuevo no trae un cambio importante."""
    title, new = item["es"].lower(), topic(item["es"])
    for old in past:
        before = topic(old["title"])
        common = len(new & before)
        same = common >= 3 and common / min(len(new), len(before)) >= 0.4
        if (same or item["link"] == old["url"]) and not any(
                has(w, title) and not has(w, old["title"].lower()) for w in cfg["cambios"]):
            return True
    return False


def choose(cfg, today):
    """Las noticias del resumen, ya traducidas, de la más útil a la menos."""
    news = []
    for src in cfg["medios"]:
        try:
            found = read_feed(src, today)
            print(f"[resumen] {src['nombre']}: {len(found)} noticias de hoy")
            news += found
        except Exception as e:
            print(f"[resumen] {src['nombre']} no se pudo leer: {type(e).__name__}")
    for item in news:
        item["score"] = score(item, cfg)
    news = sorted((n for n in news if n["score"] >= 2), key=lambda n: (n["score"], n["when"]), reverse=True)
    chosen, per_source, past = [], {}, past_news(cfg, today)
    for item in news[:20]:   # tope de traducciones al día
        if len(chosen) >= cfg["maximo"]:
            break
        if per_source.get(item["source"], 0) >= cfg["por_medio"]:
            continue
        item["es"] = deepl(item["title"], item["lang"])
        if not item["es"] or any(same_story(item["es"], c["es"]) for c in chosen):
            continue
        if already_told(item, past, cfg):
            print(f"[resumen] ya salió otro día: {item['es']}")
            continue
        item["phrase"] = item["phrase"] or page_phrase(item["link"])
        prefix = whose(item, cfg)
        if prefix is None:
            print(f"[resumen] no se sabe de qué empresa o región habla: {item['es']}")
            continue
        item["es"] = headline(prefix, item["es"])
        item["phrase_es"] = deepl(item["phrase"], item["lang"]) if item["phrase"] else ""
        per_source[item["source"]] = per_source.get(item["source"], 0) + 1
        chosen.append(item)
    return chosen


def day_text(day):
    return f"{day.day} de {MONTHS[day.month - 1]}"


def caption(items, day):
    lines = [f"Noticias de hoy en Bruselas y Bélgica, {day_text(day)}", ""]
    for n in items:
        lines.append(n["es"])
        if n["phrase_es"]:
            lines.append(n["phrase_es"])
        lines += [f"{n['source']}: {n['link']}", ""]
    lines += ["Enlace en la bio a cada noticia.",
              "Titulares y frases traducidos automáticamente. El texto que vale es el del medio.", "",
              "Cuenta no oficial."]
    text = "\n".join(lines)
    if len(text) > 2200:   # tope de Instagram: se quitan las frases y quedan titulares y enlaces
        return caption([{**n, "phrase_es": ""} for n in items], day) if any(n["phrase_es"] for n in items) else text[:2200]
    return text


TILDE = "M0.0 50.8C57.6 18.0 115.2 0.0 179.2 0.0C281.6 0.0 358.4 82.0 460.8 82.0C524.8 82.0 582.4 64.0 640.0 31.2V125.2C582.4 158.0 524.8 176.0 460.8 176.0C358.4 176.0 281.6 94.0 179.2 94.0C115.2 94.0 57.6 112.0 0.0 144.8Z"
LOGO = '<svg viewBox="0 0 1648 932" width="150" height="85" style="flex: none"><path fill="#0F2341" d="M380 932Q325 932 276 911Q228 890 195 842H187L171 920H0V0H211V445H218Q238 422 265 408Q291 394 322 387Q352 380 380 380Q454 380 511 410Q567 440 599 501Q631 562 631 655Q631 749 599 811Q567 872 511 902Q454 932 380 932ZM314 781Q352 781 375 767Q398 753 408 729Q419 705 419 674V638Q419 608 408 584Q398 560 375 546Q352 531 314 531Q286 531 266 541Q246 550 234 566Q221 581 215 602Q209 623 209 646V666Q209 697 220 724Q230 750 254 765Q277 781 314 781ZM653 920L884 640L675 392H933L1031 528H1036L1134 392H1376L1164 645L1390 920H1134L1018 758H1013L897 920ZM1437 920V0H1648V920Z"/><path fill="#8E1B2C" d="M273.0 91.6C372.2 36.4 471.4 6.0 581.6 6.0C757.9 6.0 890.1 144.0 1066.4 144.0C1176.6 144.0 1275.8 113.6 1375.0 58.4V224.4C1275.8 279.6 1176.6 310.0 1066.4 310.0C890.1 310.0 757.9 172.0 581.6 172.0C471.4 172.0 372.2 202.4 273.0 257.6Z"/></svg>'

CARD = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<link href="https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@62..125,100..900&display=swap" rel="stylesheet">
<style>* { margin: 0; box-sizing: border-box; } .c { font-weight: 800; font-stretch: 78%; letter-spacing: -0.012em; }
.l { flex: 1; min-height: 0; overflow: hidden; padding: 44px 80px 0; display: flex; flex-direction: column; justify-content: space-evenly; font-size: 40px; }
.n h2 { font-size: 1em; line-height: 1.08; } .n p { font-size: .66em; line-height: 1.3; margin-top: .3em; font-weight: 500; } .n b { color: #8E1B2C; white-space: nowrap; }</style></head><body>
<div style="width: 1080px; height: 1350px; background: #FFFFFF; color: #0F2341; font-family: Archivo, 'DejaVu Sans', sans-serif; display: flex; flex-direction: column">
<div style="flex: none; background: #E3B23C; padding: 56px 80px 48px">
<svg viewBox="0 0 640 176" width="220" height="61" style="display: block"><path fill="#8E1B2C" d="__TILDE__"/></svg>
<h1 class="c" style="font-size: 104px; line-height: 1; margin-top: 30px">Noticias de hoy</h1>
<p style="font-size: 36px; font-weight: 600; margin-top: 12px">Bruselas y Bélgica, __DAY__</p></div>
<div class="l">__ITEMS__</div>
<div style="flex: none; padding: 36px 80px 40px; display: flex; justify-content: space-between; align-items: flex-end; gap: 40px">
<p style="font-size: 24px; line-height: 1.35; font-weight: 500; color: #4A5669">Enlace en la bio a cada noticia.<br>Traducción automática. Cuenta no oficial.<br>Compartido por @espana.bxl</p>__LOGO__</div>
</div></body></html>"""

# La letra más grande con la que cabe la lista
FIT = """() => { const l = document.querySelector('.l'); let s = 54;
  while (s > 24 && l.scrollHeight > l.clientHeight) l.style.fontSize = --s + 'px'; }"""


def short(n):
    phrase = n["phrase_es"] or ""
    return phrase if len(phrase) <= CARD_PHRASE else ""


def render(items, day, out_jpg):
    rows = "".join(
        f'<div class="n"><h2 class="c">{html.escape(n["es"])}</h2><p>{html.escape(short(n))} '
        f'<b>{html.escape(n["source"])}</b></p></div>' for n in items)
    page_html = (CARD.replace("__TILDE__", TILDE).replace("__LOGO__", LOGO)
                 .replace("__DAY__", f"{day_text(day)} de {day.year}").replace("__ITEMS__", rows))
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1080, "height": 1350})
        page.set_content(page_html, wait_until="networkidle")
        page.wait_for_timeout(500)
        page.evaluate(FIT)
        page.screenshot(path=str(out_jpg), type="jpeg", quality=92)
        browser.close()


if __name__ == "__main__":
    today = datetime.now(TIMEZONE).date()
    chosen = choose(config(), today)
    for n in chosen:
        print(n["score"], n["source"], "|", n["title"], "|", n["phrase"], "=>", n["es"], "|", n["phrase_es"])
    print("MUESTRA " + json.dumps(chosen, ensure_ascii=False))
    if chosen:
        render(chosen, today, "resumen-muestra.jpg")
        pathlib.Path("resumen-muestra.txt").write_text(caption(chosen, today), encoding="utf-8")
