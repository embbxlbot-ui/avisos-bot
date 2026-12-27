"""Pone en la web los enlaces de las noticias del vídeo recién publicado.

Añade el día de reel/enlaces.json a videos.json en main, que lee index.html. No toca noticias.json.
"""
import json, pathlib, subprocess, sys, tempfile, time

DIA = json.loads(pathlib.Path("reel/enlaces.json").read_text(encoding="utf-8"))
PLAN = json.loads(pathlib.Path("reel/plan.json").read_text(encoding="utf-8"))
if DIA["date"] != PLAN["cuando"][:10]:
    sys.exit("enlaces.json es de otro día: no se cambia la web.")


def git(*a, en=".", check=True):
    return subprocess.run(["git", *a], cwd=en, check=check).returncode


for intento in range(5):   # el bot también sube a main: si se adelanta, se empieza de nuevo
    web = pathlib.Path(tempfile.mkdtemp()) / "web"
    git("fetch", "-q", "--depth", "1", "origin", "main")
    git("worktree", "add", "-q", "--detach", str(web), "FETCH_HEAD")
    f = web / "videos.json"
    dias = json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
    dias = sorted([DIA] + [d for d in dias if d["date"] != DIA["date"]], key=lambda d: d["date"], reverse=True)[:30]
    f.write_text(json.dumps(dias, ensure_ascii=False, indent=1), encoding="utf-8")
    git("add", "videos.json", en=web)
    if git("diff", "--cached", "--quiet", en=web, check=False) == 0:
        print("Los enlaces ya estaban en la web.")
        break
    git("commit", "-q", "-m", f"Enlaces del vídeo del {DIA['date']}", en=web)
    if git("push", "-q", "origin", "HEAD:main", en=web, check=False) == 0:
        print("Enlaces puestos en la web.")
        break
    time.sleep(5)
else:
    sys.exit("No se han podido subir los enlaces.")
