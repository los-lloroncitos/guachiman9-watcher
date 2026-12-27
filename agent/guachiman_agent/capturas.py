"""Capturas del cambio visual: elige escenarios de `cmd/hudshot`, los renderiza bajo xvfb,
revisa que muestren algo nuevo y los sube con `scripts/pr-shots.sh`.

Por que existe: cuando el agente detectaba un cambio visual, abria el PR en borrador con
"Pendiente de capturas ... scripts/pr-shots.sh" y una persona tenia que sacarlas. En el PR #292
ademas paso algo peor: el escenario nuevo `steer-notice` existia, pero `DrawHUDShot` no llamaba
a `drawSteerNotify()`, asi que la captura no mostraba el aviso. Por eso, despues de capturar,
comparamos cada escenario con una linea de base "sin el cambio":
- escenario que ya existia en la base: la misma captura hecha desde la base;
- escenario nuevo: la captura de la base que mas se le parece.
Si la diferencia es minima, la captura no muestra el cambio y el PR queda en borrador."""
from __future__ import annotations

import os
import re
import shutil
import struct
import tempfile
import zlib

from . import config
from .config import Config, log, redact, tail
from .git_ops import git

ENV_RENDER = {"CGO_ENABLED": "1", "LIBGL_ALWAYS_SOFTWARE": "1"}
XVFB = ["xvfb-run", "-a", "-s", "-screen 0 1280x720x24"]


# ---------------------------------------------------------------- Escenarios

def parsear_lista_escenarios(salida: str) -> dict[str, str]:
    """Convierte la salida de `go run ./cmd/hudshot -list` en {nombre: descripcion}.

    Cada linea es "<nombre>   <descripcion>"; el nombre nunca tiene espacios."""
    escenarios: dict[str, str] = {}
    for ln in (salida or "").splitlines():
        m = re.match(r"^(\S+)\s+(.*)$", ln.rstrip())
        if m and not ln.startswith("WARNING"):
            escenarios[m.group(1)] = m.group(2).strip()
    return escenarios


def listar_escenarios(repo_dir: str, timeout: float = 300) -> dict[str, str]:
    proc = config.run(["go", "run", "./cmd/hudshot", "-list"], cwd=repo_dir, timeout=timeout, extra_env=ENV_RENDER)
    if proc.returncode != 0:
        raise RuntimeError("no pude listar escenarios de hudshot: " + redact(tail((proc.stderr or "") + (proc.stdout or ""), 400)))
    return parsear_lista_escenarios(proc.stdout)


_NAME_RE = re.compile(r'Name:\s*"([^"]+)"')


def escenarios_en_diff(diff: str, escenarios: dict[str, str]) -> tuple[list[str], list[str]]:
    """Busca en el diff (git diff base...HEAD) los escenarios agregados y los tocados.

    - Agregado: una linea '+' con `Name: "x"` dentro de cmd/hudshot o hudshot.go.
    - Tocado: el nombre del escenario aparece en una linea cambiada, o el diff modifica
      el bloque donde se define (miramos el encabezado del hunk, que git llena con la
      funcion o el literal de arriba).
    Devuelve (agregados, tocados), en el orden en que aparecen."""
    agregados: list[str] = []
    tocados: list[str] = []
    archivo = ""
    contexto = ""
    for ln in (diff or "").splitlines():
        if ln.startswith("+++ "):
            archivo = ln[4:].strip()
            if archivo.startswith("b/"):
                archivo = archivo[2:]
            continue
        if ln.startswith("@@"):
            contexto = ln
            continue
        es_hudshot = "hudshot" in archivo
        if not (ln.startswith("+") or ln.startswith("-")):
            continue
        if es_hudshot:
            m = _NAME_RE.search(ln)
            if m and ln.startswith("+") and m.group(1) in escenarios and m.group(1) not in agregados:
                agregados.append(m.group(1))
        for nombre in escenarios:
            if nombre in agregados or nombre in tocados:
                continue
            # Nombre completo como palabra: "kill-feed" no debe confundirse con "kill-feed-icons".
            patron = r"(?<![\w-])" + re.escape(nombre) + r"(?![\w-])"
            if es_hudshot and (re.search(patron, ln) or re.search(patron, contexto)):
                tocados.append(nombre)
    return agregados, tocados


_PALABRA_RE = re.compile(r"[a-záéíóúñ0-9]+", re.I)
_VACIAS = {"para", "como", "este", "esta", "desde", "cuando", "with", "that", "the", "and", "los", "las",
           "del", "una", "por", "con", "que", "feat", "fix", "hud", "cmd", "client", "screens"}


def _palabras(texto: str) -> set[str]:
    return {p.lower() for p in _PALABRA_RE.findall(texto or "") if len(p) >= 4 and p.lower() not in _VACIAS}


def elegir_escenarios(diff: str, escenarios: dict[str, str], escenarios_base: set[str],
                      issue: dict, archivos: list[str], maximo: int = 3) -> tuple[list[str], str]:
    """Elige de 1 a `maximo` escenarios para mostrar el cambio. Devuelve (elegidos, motivo).

    Orden de preferencia:
    1. Escenarios que el diff agrega (son los que el autor preparo para este cambio).
    2. Escenarios existentes que el diff toca.
    3. Si no hay ninguno, el escenario cuya descripcion y nombre mas se parecen al titulo
       del issue y a los nombres de los archivos tocados (por ejemplo "steer_notice.go")."""
    agregados, tocados = escenarios_en_diff(diff, escenarios)
    # Un "agregado" que ya existia en la base es en realidad una modificacion.
    nuevos = [n for n in agregados if n not in escenarios_base]
    modificados = [n for n in agregados if n in escenarios_base] + [t for t in tocados if t not in agregados]
    elegidos = (nuevos + modificados)[:maximo]
    if elegidos:
        return elegidos, "escenarios agregados o tocados por el diff"
    claves = _palabras(issue.get("title", "")) | _palabras(" ".join(archivos).replace("_", " ").replace("/", " "))
    puntajes = []
    for nombre, desc in escenarios.items():
        puntos = len(claves & _palabras(nombre.replace("-", " ") + " " + desc))
        if puntos:
            puntajes.append((-puntos, nombre))
    if puntajes:
        puntajes.sort()
        return [n for _, n in puntajes[:max(1, min(maximo, 2))]], "escenarios parecidos al issue y a los archivos tocados"
    return [], "no encontre un escenario de hudshot relacionado con el cambio"


# ---------------------------------------------------------------- Imagenes PNG

def leer_png(path: str) -> tuple[int, int, bytes]:
    """Lee un PNG de 8 bits RGB o RGBA sin entrelazar (lo que genera hudshot) usando solo la biblioteca estandar.

    Devuelve (ancho, alto, pixeles RGB). No usamos Pillow para no sumar dependencias a la imagen."""
    with open(path, "rb") as f:
        data = f.read()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"{path} no es un PNG")
    pos = 8
    ancho = alto = 0
    tipo_color = 0
    idat = bytearray()
    while pos < len(data):
        largo, tipo = struct.unpack(">I4s", data[pos:pos + 8])
        cuerpo = data[pos + 8:pos + 8 + largo]
        pos += 12 + largo
        if tipo == b"IHDR":
            ancho, alto, prof, tipo_color, _, _, entrelazado = struct.unpack(">IIBBBBB", cuerpo)
            if prof != 8 or tipo_color not in (2, 6) or entrelazado:
                raise ValueError(f"PNG no soportado (profundidad {prof}, color {tipo_color}, entrelazado {entrelazado})")
        elif tipo == b"IDAT":
            idat += cuerpo
        elif tipo == b"IEND":
            break
    crudo = zlib.decompress(bytes(idat))
    canales = 3 if tipo_color == 2 else 4
    paso = ancho * canales
    salida = bytearray(ancho * alto * 3)
    anterior = bytearray(paso)
    p = 0
    for y in range(alto):
        filtro = crudo[p]
        fila = bytearray(crudo[p + 1:p + 1 + paso])
        p += 1 + paso
        for i in range(paso):
            a = fila[i - canales] if i >= canales else 0
            b = anterior[i]
            c = anterior[i - canales] if i >= canales else 0
            if filtro == 1:
                fila[i] = (fila[i] + a) & 0xFF
            elif filtro == 2:
                fila[i] = (fila[i] + b) & 0xFF
            elif filtro == 3:
                fila[i] = (fila[i] + (a + b) // 2) & 0xFF
            elif filtro == 4:
                pp = a + b - c
                pa, pb, pc = abs(pp - a), abs(pp - b), abs(pp - c)
                pred = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                fila[i] = (fila[i] + pred) & 0xFF
        for x in range(ancho):
            o = (y * ancho + x) * 3
            salida[o:o + 3] = fila[x * canales:x * canales + 3]
        anterior = fila
    return ancho, alto, bytes(salida)


def pixeles_distintos(img_a: tuple[int, int, bytes], img_b: tuple[int, int, bytes], tolerancia: int = 8) -> int | None:
    """Cantidad de pixeles que cambian entre dos imagenes. None si tienen distinto tamano.

    `tolerancia`: un pixel cuenta como distinto si algun canal cambia mas que eso, para no
    contar ruido minimo del render por software."""
    wa, ha, a = img_a
    wb, hb, b = img_b
    if (wa, ha) != (wb, hb):
        return None
    distintos = 0
    for i in range(0, len(a), 3):
        if abs(a[i] - b[i]) > tolerancia or abs(a[i + 1] - b[i + 1]) > tolerancia or abs(a[i + 2] - b[i + 2]) > tolerancia:
            distintos += 1
    return distintos


def revisar_captura(nombre: str, captura: tuple[int, int, bytes], base_mismo: tuple[int, int, bytes] | None,
                    bases: dict[str, tuple[int, int, bytes]], minimo: int) -> dict:
    """Control de cordura de una captura. Devuelve {ok, pixeles, referencia, motivo}.

    - Escenario existente: referencia = el mismo escenario en la base.
    - Escenario nuevo: referencia = la captura de la base mas parecida.
    Si cambian menos de `minimo` pixeles, la captura no muestra nada nuevo."""
    if base_mismo is not None:
        d = pixeles_distintos(captura, base_mismo)
        ref = f"{nombre} en la base"
    else:
        mejor = None
        ref = ""
        for otro, img in bases.items():
            d2 = pixeles_distintos(captura, img)
            if d2 is not None and (mejor is None or d2 < mejor):
                mejor, ref = d2, otro
        d = mejor
        ref = f"el escenario mas parecido de la base ({ref})" if ref else "la base"
    if d is None:
        return {"ok": True, "pixeles": None, "referencia": ref,
                "motivo": f"'{nombre}': la referencia tiene otro tamano; no puedo comparar, la doy por valida"}
    if d < minimo:
        return {"ok": False, "pixeles": d, "referencia": ref,
                "motivo": (f"la captura '{nombre}' casi no cambia respecto de {ref} ({d} pixeles distintos, "
                           f"minimo {minimo}): el escenario no muestra el cambio")}
    return {"ok": True, "pixeles": d, "referencia": ref,
            "motivo": f"'{nombre}' muestra cambios respecto de {ref} ({d} pixeles distintos)"}


# ---------------------------------------------------------------- Render y subida

def capturar(repo_dir: str, nombres: list[str], out_dir: str, timeout: float = 600) -> tuple[bool, str]:
    """Renderiza los escenarios pedidos (o todos si la lista esta vacia) bajo xvfb.

    Es el mismo comando que indica la plantilla del PR:
    xvfb-run -a -s "-screen 0 1280x720x24" go run ./cmd/hudshot -only a,b -out <dir>"""
    os.makedirs(out_dir, exist_ok=True)
    cmd = XVFB + ["go", "run", "./cmd/hudshot"]
    if nombres:
        cmd += ["-only", ",".join(nombres)]
    cmd += ["-out", out_dir]
    proc = config.run(cmd, cwd=repo_dir, timeout=timeout, extra_env=ENV_RENDER)
    salida = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        return False, redact(tail(salida.strip(), 600))
    faltan = [n for n in nombres if not os.path.isfile(os.path.join(out_dir, n + ".png"))]
    if faltan:
        return False, "hudshot no genero: " + ", ".join(faltan)
    return True, ""


def capturas_de_la_base(cfg: Config, nombres: list[str], out_dir: str) -> tuple[dict[str, str], str]:
    """Renderiza escenarios desde origin/<base> en un worktree aparte, sin tocar la rama del issue.

    Devuelve ({nombre: ruta png}, error). Si `nombres` esta vacio, renderiza todos los de la base."""
    wt = tempfile.mkdtemp(prefix="agente-base-")
    try:
        proc = git(cfg, "worktree", "add", "--detach", wt, f"origin/{cfg.base_branch}", check=False)
        if proc.returncode != 0:
            return {}, "no pude crear el worktree de la base: " + redact((proc.stderr or "").strip()[:300])
        try:
            if not nombres:
                try:
                    nombres = list(listar_escenarios(wt))
                except RuntimeError as e:
                    return {}, str(e)
            ok, err = capturar(wt, nombres, out_dir)
            if not ok:
                return {}, "fallo la captura de la base: " + err
            return {n: os.path.join(out_dir, n + ".png") for n in nombres
                    if os.path.isfile(os.path.join(out_dir, n + ".png"))}, ""
        finally:
            git(cfg, "worktree", "remove", "--force", wt, check=False)
    finally:
        shutil.rmtree(wt, ignore_errors=True)
        git(cfg, "worktree", "prune", check=False)


def subir_capturas(cfg: Config, pr: int, capturas: list[tuple[str, str]]) -> tuple[bool, str]:
    """Sube de 1 a 3 capturas a la rama pr-shots con scripts/pr-shots.sh (sin --edit).

    Sin --edit el script no toca la descripcion: devuelve el markdown y lo ponemos nosotros
    en la seccion "Capturas / clip" al reescribir el cuerpo con la plantilla."""
    script = os.path.join(cfg.repo_dir, "scripts", "pr-shots.sh")
    if not os.path.isfile(script):
        return False, "el repo no tiene scripts/pr-shots.sh"
    args = ["bash", script, str(pr)] + [f"{ruta}={desc}" for ruta, desc in capturas[:3]]
    proc = config.run(args, cwd=cfg.repo_dir, timeout=300, extra_env={"REPO": cfg.repo})
    if proc.returncode != 0:
        return False, "pr-shots.sh fallo: " + redact(tail(((proc.stderr or "") + (proc.stdout or "")).strip(), 400))
    md = (proc.stdout or "").strip()
    if "pr-shots" not in md:
        return False, "pr-shots.sh no devolvio el markdown de las capturas"
    return True, md
