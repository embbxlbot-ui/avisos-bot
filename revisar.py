"""
Guarda en revision.json la revisión del resumen de noticias. La lee bot.py antes de publicarlo.

La lanza revisar.yml con el texto de la revisión en la variable REVISION:
{"date": "2026-12-29", "reviewed": ["enlace", ...], "changes": {"enlace": {"title": "...", "text": "..."}},
 "remove": {"enlace": "motivo"}}
"""
import json, os, pathlib, re, sys


def check(r):
    """Los fallos de la revisión, o [] si está bien."""
    bad = []
    if not re.fullmatch(r"\d{4}-\d\d-\d\d", str(r.get("date"))):
        bad.append("falta la fecha")
    if set(r) != {"date", "reviewed", "changes", "remove"}:
        return bad + ["las claves son date, reviewed, changes y remove"]
    if not r["reviewed"] or not all(str(u).startswith("https://") for u in r["reviewed"]):
        bad.append("reviewed lleva los enlaces de todas las noticias")
    for url in [*r["changes"], *r["remove"]]:
        if url not in r["reviewed"]:
            bad.append(f"no está en reviewed: {url}")
    for url, new in r["changes"].items():
        if not new or not set(new) <= {"title", "text"} or not all(isinstance(v, str) for v in new.values()):
            bad.append(f"solo se cambian title y text: {url}")
        elif not 10 <= len(new.get("title", "x" * 10)) <= 200 or len(new.get("text", "")) > 300:
            bad.append(f"titular o frase de largo raro: {url}")
    return bad


if __name__ == "__main__":
    review = json.loads(os.environ["REVISION"])
    problems = check(review)
    if problems:
        sys.exit("\n".join(problems))
    pathlib.Path("revision.json").write_text(json.dumps(review, ensure_ascii=False, indent=1), encoding="utf-8")
