"""
Traducción al español con DeepL, la misma para resumen, avisos y tweets.

Los nombres propios y oficiales (barrios, calles, paradas, instituciones, empresas) se quedan como en
el original. Lo hacen dos cosas: las instrucciones que recibe DeepL (RULES) y las etiquetas que protegen
los nombres que DeepL traduciría de todas formas (KEEP). Para proteger otro nombre, añádelo a NAMES.
"""
import html, os, re

import requests

# DeepL admite 10 instrucciones de 300 caracteres como máximo
RULES = [
    "Never translate official or proper names: neighbourhoods, municipalities, streets, squares, stops, stations, "
    "airports, public bodies, courts, parliaments, city councils, associations, companies. Copy them exactly as in the source.",
    "Translate country, region and city names that have a usual Spanish name when they stand alone: "
    "Bruselas, Bélgica, Flandes, Valonia, Amberes, Gante, Lieja, Brujas, Lovaina, París.",
    "Translate job titles and common nouns: primer ministro, alcalde, policía, gobierno flamenco.",
    "Translate the full meaning. Do not summarise, omit or add information.",
    "Overnight means 'durante la noche' for something that happened at night, and 'de la noche a la mañana' only for a sudden change.",
    "Use respectful, neutral Spanish about people of any origin, religion, gender, orientation or disability, without changing "
    "the facts: 'persona migrante', 'en situación irregular' (never 'ilegal' for a person), 'persona con discapacidad', "
    "'persona sin hogar'. Keep quoted words as they are.",
]

# Nombres oficiales que se protegen siempre, tal como aparecen en los medios
NAMES = r"""Ville de Bruxelles|Stad Brussel|City of Brussels|Région de Bruxelles-Capitale|Région bruxelloise
Brussels Hoofdstedelijk Gewest|Brussels Airport|Brussels Airlines|Brussels South Charleroi Airport
Conseil d['’]État|Raad van State|Council of State|Cour constitutionnelle|Grondwettelijk Hof|Constitutional Court
Cour des comptes|Rekenhof|Court of Audit(?:ors)?|Parlement bruxellois|Brussels Parlement|Brussels Parliament
Office des [ÉE]trangers|Dienst Vreemdelingenzaken|Immigration Office|Ligue des familles|Gezinsbond
Centre de crise(?: national)?|Nationaal Crisiscentrum|National Crisis Cent(?:re|er)|De Lijn|Bruxelles Environnement
Leefmilieu Brussel|Bruxelles Mobilité|Brussel Mobiliteit|Brussels Mobility|Bruxelles Propreté|Net Brussel
Gare (?:Centrale|du Nord|du Midi)|Brussel-(?:Zuid|Noord|Centraal|Stad)|Bruxelles-(?:Midi|Nord|Central|Ville|Capitale)(?:-[A-Z][\w-]*)?
Quartier européen|Europese Wijk|European Quarter""".replace("\n", "|")
CAP = r"[A-ZÀ-ÖØ-Þ][\w'’-]*"
JOIN = r"(?:de la|de l['’]|des|du|de|d['’]|la|le|les|l['’])"
STREET = (r"(?:gare|place|porte|rue|avenue|boulevard|chaussée|pont|parc|bois|quai|square|parvis|galerie|rond-point|quartier)")
# en neerlandés el barrio o la calle va pegado al nombre: Alhambrawijk, Koning Albertlaan
DUTCH = (r"(?:[A-ZÀ-Þ][\w'’-]*\s+)*[A-ZÀ-Þ][\w'’-]*"
         r"(?:wijk|buurt|straat|laan|plein|steenweg|dreef|kaai|poort|brug|park)(?!\w)")
LINK = r"https?://\S+|\b[\w-]+(?:\.[\w-]+)*\.(?:be|brussels|es|eu|com|org|net)\b(?:/\S*)?"
KEEP = re.compile(rf"{LINK}|[@#]\w+|\b(?:{NAMES})\b|(?P<nl>\b{DUTCH})"
                  rf"|\b(?i:{STREET})\s+(?:{JOIN}\s*)?{CAP}(?:\s+(?:{JOIN}\s*)?{CAP})*")


def kept_names(text):
    """Lo que no se toca: (principio, final, texto)."""
    found = []
    for m in KEEP.finditer(text):
        opening = not re.search(r"[\w,;)-]\s*$", text[:m.start()])
        if m.group("nl") and opening and " " not in m.group(0):   # "Woonwijk ontruimd": solo abre la frase
            continue
        found.append((m.start(), m.end(), m.group(0)))
    return found


def tagged(text):
    """El texto en XML, con lo que no se toca entre etiquetas numeradas."""
    text = text.replace("<", "‹").replace(">", "›")
    out, pos = "", 0
    for i, (start, end, name) in enumerate(kept_names(text)):
        out += html.escape(text[pos:start], quote=False) + f'<k i="{i}">{html.escape(name, quote=False)}</k>'
        pos = end
    return out + html.escape(text[pos:], quote=False)


def restore(out, names):
    """Vuelve a poner cada nombre original: DeepL a veces le pega letras. None si falta o sobra alguno."""
    if sorted(re.findall(r'<k i="(\d+)">', out)) != sorted(str(i) for i in range(len(names))):
        return None
    out = re.sub(r'\w*<k i="(\d+)">.*?</k>\w*', lambda m: f"\x00{m.group(1)}\x00", out, flags=re.S)
    out = html.unescape(out)
    return None if "<" in out else re.sub("\x00(\\d+)\x00", lambda m: names[int(m.group(1))], out)


def deepl(text, src_lang, dest="es"):
    """Traduce un texto con la clave DEEPL_KEY. None si falta, no admite el idioma o falla."""
    key = os.environ.get("DEEPL_KEY", "").strip()
    if not key:
        return None
    body = {"source_lang": src_lang.upper(), "target_lang": dest.upper(), "custom_instructions": RULES}
    names = [name for _, _, name in kept_names(text)]
    if names:
        out = ask({**body, "text": [tagged(text)], "tag_handling": "xml", "ignore_tags": ["k"]}, key)
        out = restore(out, names) if out else None
        if out:
            return out
    return ask({**body, "text": [text]}, key)   # sin nombres que proteger, o se ha perdido alguna etiqueta


def ask(body, key):
    """Una consulta a DeepL. None si falla."""
    # las claves del plan gratuito y las de pago usan direcciones distintas: si una la rechaza, se prueba la otra
    for host in sorted(("api-free.deepl.com", "api.deepl.com"), reverse=not key.endswith(":fx")):
        try:
            r = requests.post(f"https://{host}/v2/translate", timeout=60,
                              headers={"Authorization": f"DeepL-Auth-Key {key}"}, json=body)
            if r.status_code == 403:
                continue
            r.raise_for_status()
            return r.json()["translations"][0]["text"]
        except Exception as e:
            print(f"DeepL no ha traducido: {type(e).__name__}")
            return None
    print("DeepL no acepta la clave")
    return None
