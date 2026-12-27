"""Limpieza de simbolos Go nuevos que quedaron sin uso (reemplaza al viejo "arreglo de cableado").

Caso real (PR #287, issue #195): el commit 8a1c679 estaba bien, pero el chequeo de alcance
encontro TracksForScene sin uso y le pidio a Aider "cablearlo". Aider lo conecto a la fuerza
en initMusic, que paso a filtrar con una funcion muerta que leia un roster.Music vacio:
con audio.music=true la radio quedaba muda (commit 450226b, "wip: cableado de simbolos").

La leccion: un simbolo nuevo que nadie usa es, casi siempre, codigo muerto que sobra.
Por eso la regla por defecto ahora es BORRARLO (junto con los helpers, campos y tests nuevos
que solo existian para el), no hacer que el codigo existente lo llame.

Solo pedimos cablear un simbolo si el issue o una decision lo nombra Y pide usarlo
(por ejemplo "cablear TracksForScene en initMusic"). Aun asi, el prompt prohibe reemplazar
un camino que ya funciona, y despues revisamos que no se haya perdido ninguna llamada previa.
"""
from __future__ import annotations

import os
import re

from .config import Config, log
from .git_ops import git
from .verificacion import GO_ENTRYPOINTS, GO_STANDARD_METHODS

BT = chr(96)  # backtick: lo escribimos asi para no confundir herramientas que usan Markdown

# ---------------------------------------------------------------- Texto Go sin comentarios ni strings


def texto_sin_literales_go(texto: str) -> list[str]:
    """Lineas del archivo sin comentarios y con el CONTENIDO de los strings vaciado.

    Por que vaciar strings: si contamos llaves o usos, una llave o un nombre de simbolo dentro
    de un string confundiria al analizador. Las comillas se conservan para no pegar tokens."""
    out: list[str] = []
    en_bloque = False
    raw = False  # string con backticks: puede seguir en la linea siguiente
    for linea in texto.split("\n"):
        res: list[str] = []
        i = 0
        comilla = BT if raw else ""
        while i < len(linea):
            c = linea[i]
            if en_bloque:
                if linea.startswith("*/", i):
                    en_bloque = False
                    i += 2
                    continue
                i += 1
                continue
            if comilla:
                if c == "\\" and comilla != BT and i + 1 < len(linea):
                    i += 2
                    continue
                if c == comilla:
                    res.append(c)
                    comilla = ""
                    raw = False
                i += 1
                continue
            if linea.startswith("//", i):
                break
            if linea.startswith("/*", i):
                en_bloque = True
                i += 2
                continue
            if c in ('"', "'", BT):
                comilla = c
                raw = c == BT
                res.append(c)
                i += 1
                continue
            res.append(c)
            i += 1
        out.append("".join(res))
    return out


# ---------------------------------------------------------------- Declaraciones

FUNC_RE = re.compile(
    r"^func\s+(?:\(\s*(?:\w+\s+)?\*?([A-Za-z_]\w*)(?:\[[^\]]*\])?\s*\)\s*)?([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*\("
)
TYPE_RE = re.compile(r"^type\s+([A-Za-z_]\w*)\b(.*)$")
VALUE_RE = re.compile(r"^(var|const)\s+([A-Za-z_]\w*)\b")
GROUP_START_RE = re.compile(r"^(var|const|type)\s*\(\s*$")
GROUP_ITEM_RE = re.compile(r"^\s+([A-Za-z_]\w*)\b")
FIELD_RE = re.compile(r"^\s+([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s+\S")
EMBED_RE = re.compile(r"^\s+\*?([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?)\s*(?:" + BT + r"[^" + BT + r"]*" + BT + r")?\s*$")


def _fin_de_bloque(lineas: list[str], inicio: int) -> int:
    """Ultima linea de la declaracion que empieza en inicio, contando llaves y parentesis."""
    llaves = parentesis = 0
    abierto = False
    j = inicio
    while j < len(lineas):
        ln = lineas[j]
        llaves += ln.count("{") - ln.count("}")
        parentesis += ln.count("(") - ln.count(")")
        if "{" in ln:
            abierto = True
        if abierto and llaves <= 0 and parentesis <= 0:
            return j
        if not abierto and parentesis <= 0:
            sigue = ln.rstrip().endswith((",", "=", "(", "[", "{", "+"))
            if not sigue:
                return j
        j += 1
    return len(lineas) - 1


def _inicio_con_doc(originales: list[str], inicio: int) -> int:
    """Sube hasta incluir el comentario de documentacion pegado arriba."""
    k = inicio
    while k > 0:
        prev = originales[k - 1].strip()
        if prev.startswith("//"):
            k -= 1
            continue
        if prev.endswith("*/"):
            m = k - 1
            while m > 0 and "/*" not in originales[m]:
                m -= 1
            k = m
            continue
        break
    return k


def declaraciones_go(texto: str) -> list[dict]:
    """Ubica las declaraciones de un archivo Go con su rango de lineas (0-based, inclusive).

    Cada declaracion es un dict: kind (func/method/type/var/const/field), name, recv (receptor
    de un metodo o struct de un campo), ini (incluye doc comment), decl, fin y exported."""
    originales = texto.split("\n")
    limpias = texto_sin_literales_go(texto)
    decls: list[dict] = []
    i = 0
    while i < len(limpias):
        ln = limpias[i]
        m = FUNC_RE.match(ln)
        if m:
            fin = _fin_de_bloque(limpias, i)
            recv = m.group(1) or ""
            decls.append({"kind": "method" if recv else "func", "name": m.group(2), "recv": recv,
                          "ini": _inicio_con_doc(originales, i), "decl": i, "fin": fin})
            i = fin + 1
            continue
        g = GROUP_START_RE.match(ln)
        if g:
            tipo = g.group(1)
            j = i + 1
            items: list[dict] = []
            while j < len(limpias) and not limpias[j].startswith(")"):
                item = GROUP_ITEM_RE.match(limpias[j])
                if item:
                    fin_item = _fin_de_bloque(limpias, j)
                    d = {"kind": tipo, "name": item.group(1), "recv": "",
                         "ini": max(_inicio_con_doc(originales, j), i + 1), "decl": j, "fin": fin_item,
                         "grupo": [i, None]}
                    items.append(d)
                    decls.append(d)
                    j = fin_item
                j += 1
            for d in items:
                d["grupo"][1] = j
            if tipo == "type":
                _agregar_campos(decls, originales, limpias, i, j)
            i = j + 1
            continue
        m = TYPE_RE.match(ln)
        if m:
            fin = _fin_de_bloque(limpias, i)
            decls.append({"kind": "type", "name": m.group(1), "recv": "",
                          "ini": _inicio_con_doc(originales, i), "decl": i, "fin": fin})
            if "struct" in m.group(2):
                _agregar_campos(decls, originales, limpias, i, fin, struct=m.group(1))
            i = fin + 1
            continue
        m = VALUE_RE.match(ln)
        if m:
            fin = _fin_de_bloque(limpias, i)
            decls.append({"kind": m.group(1), "name": m.group(2), "recv": "",
                          "ini": _inicio_con_doc(originales, i), "decl": i, "fin": fin})
            i = fin + 1
            continue
        i += 1
    for d in decls:
        d["exported"] = d["name"][:1].isupper()
    return decls


def _agregar_campos(decls: list[dict], originales: list[str], limpias: list[str], ini: int, fin: int,
                    struct: str = "") -> None:
    """Agrega los campos de structs declarados entre ini y fin (un campo por linea, lo habitual con gofmt)."""
    actual = struct
    profundidad = 0
    for k in range(ini, min(fin, len(limpias) - 1) + 1):
        ln = limpias[k]
        if "struct" in ln and "{" in ln and profundidad == 0:
            if not struct:
                m = re.search(r"([A-Za-z_]\w*)\s+struct\b", ln)
                actual = m.group(1) if m else ""
            profundidad = ln.count("{") - ln.count("}")
            continue
        if profundidad <= 0:
            continue
        antes = profundidad
        profundidad += ln.count("{") - ln.count("}")
        if antes != 1 or not actual:
            continue  # structs anonimos anidados: ahi no borramos campos
        if not ln.strip() or originales[k].strip().startswith("//"):
            continue
        if re.search(r"\b(struct|interface)\s*\{", ln):
            continue
        m = FIELD_RE.match(ln)
        if m:
            nombres = [n.strip() for n in m.group(1).split(",")]
            if len(nombres) != 1:
                continue  # "A, B int": no borramos para no romper el otro campo
            nombre = nombres[0]
        else:
            m2 = EMBED_RE.match(ln)
            if not m2:
                continue
            nombre = m2.group(1).split(".")[-1]
        decls.append({"kind": "field", "name": nombre, "recv": actual,
                      "ini": max(_inicio_con_doc(originales, k), ini + 1), "decl": k, "fin": k})


# ---------------------------------------------------------------- Que introdujo el PR


def _paquete(rel: str) -> str:
    return os.path.dirname(rel)


def _clave(rel: str, d: dict) -> tuple[str, str, str, str]:
    """Identidad de una declaracion: paquete + tipo + receptor/struct + nombre."""
    kind = "func" if d["kind"] in ("func", "method") else d["kind"]
    return (_paquete(rel), kind, d["recv"], d["name"])


def _archivos_go(repo_dir: str, tests: bool | None = None) -> list[str]:
    out = []
    for root, dirs, files in os.walk(repo_dir):
        dirs[:] = [d for d in dirs if d not in (".git", "vendor", "node_modules")]
        for fn in files:
            if not fn.endswith(".go"):
                continue
            if tests is None or tests == fn.endswith("_test.go"):
                out.append(os.path.relpath(os.path.join(root, fn), repo_dir))
    return sorted(out)


def _leer(path: str) -> str:
    with open(path, encoding="utf-8", errors="ignore") as f:
        return f.read()


def archivos_base(cfg: Config) -> dict[str, str]:
    """Contenido de los .go en origin/<base>: {ruta: texto}."""
    base = f"origin/{cfg.base_branch}"
    proc = git(cfg, "ls-tree", "-r", "--name-only", base, check=False)
    out: dict[str, str] = {}
    for rel in proc.stdout.splitlines():
        rel = rel.strip()
        if rel.endswith(".go"):
            show = git(cfg, "show", f"{base}:{rel}", check=False)
            if show.returncode == 0:
                out[rel] = show.stdout
    return out


def claves_declaradas(archivos: dict[str, str], tests: bool = False) -> set[tuple[str, str, str, str]]:
    claves = set()
    for rel, texto in archivos.items():
        if rel.endswith("_test.go") != tests:
            continue
        for d in declaraciones_go(texto):
            claves.add(_clave(rel, d))
    return claves


def leer_arbol_actual(cfg: Config) -> dict[str, str]:
    return {rel: _leer(os.path.join(cfg.repo_dir, rel)) for rel in _archivos_go(cfg.repo_dir)}


# ---------------------------------------------------------------- Borrado deterministico


def _borrar_rangos(texto: str, rangos: list[tuple[int, int]]) -> str:
    lineas = texto.split("\n")
    borrar: set[int] = set()
    for a, b in rangos:
        borrar.update(range(a, b + 1))
    nuevas = [ln for k, ln in enumerate(lineas) if k not in borrar]
    # Evitamos dejar tres o mas lineas en blanco seguidas donde habia una declaracion.
    out: list[str] = []
    for ln in nuevas:
        if ln.strip() == "" and len(out) >= 2 and out[-1].strip() == "" and out[-2].strip() == "":
            continue
        out.append(ln)
    return "\n".join(out)


IMPORT_LINE_RE = re.compile(r'^\s*(?:(\w+|\.|_)\s+)?"([^"]+)"')


def _import_sin_uso(m: re.Match, usados: set[str]) -> bool:
    alias, ruta = m.group(1), m.group(2)
    if alias in ("_", "."):
        return False  # imports por efecto o con punto: no sabemos, no tocamos
    nombre = alias or ruta.rstrip("/").split("/")[-1]
    # Si el nombre del paquete no coincide con el ultimo tramo (yaml.v3, go-x), ante la duda lo dejamos.
    if not alias and (re.fullmatch(r"v\d+", nombre) or "-" in nombre or "." in nombre):
        return False
    return nombre not in usados


def quitar_imports_sin_uso(texto: str) -> str:
    """Saca imports que quedaron sin uso despues de borrar codigo (si no, Go no compila).

    Por que a mano: gofmt no borra imports sin uso y goimports no esta en la imagen."""
    originales = texto.split("\n")
    limpias = texto_sin_literales_go(texto)
    bloques: list[tuple[int, int]] = []
    k = 0
    while k < len(limpias):
        ln = limpias[k].strip()
        if ln.startswith("import ("):
            j = k + 1
            while j < len(limpias) and not limpias[j].startswith(")"):
                j += 1
            bloques.append((k, j))
            k = j + 1
            continue
        if ln.startswith("import "):
            bloques.append((k, k))
        k += 1
    if not bloques:
        return texto
    dentro: set[int] = set()
    for a, b in bloques:
        dentro.update(range(a, b + 1))
    cuerpo = "\n".join(ln for k, ln in enumerate(limpias) if k not in dentro)
    usados = set(re.findall(r"\b([A-Za-z_]\w*)\s*\.", cuerpo))
    borrar: set[int] = set()
    for a, b in bloques:
        if a == b:
            m = IMPORT_LINE_RE.match(originales[a][len("import"):])
            if m and _import_sin_uso(m, usados):
                borrar.add(a)
            continue
        quedan = 0
        for k in range(a + 1, b):
            m = IMPORT_LINE_RE.match(originales[k])
            if not m:
                continue
            if _import_sin_uso(m, usados):
                borrar.add(k)
            else:
                quedan += 1
        if quedan == 0:
            borrar.update(range(a, b + 1))
    return "\n".join(ln for k, ln in enumerate(originales) if k not in borrar)


def _declaraciones_nuevas_muertas(actuales: dict[str, str], introducidos: set) -> list[dict]:
    """Declaraciones introducidas por el PR que ya no aparecen fuera de su propia declaracion."""
    usos: dict[str, int] = {}
    for rel, texto in actuales.items():
        if rel.endswith("_test.go"):
            continue
        for ln in texto_sin_literales_go(texto):
            s = ln.strip()
            if s.startswith("package ") or s.startswith("import "):
                continue
            for tok in re.findall(r"[A-Za-z_]\w*", ln):
                usos[tok] = usos.get(tok, 0) + 1
    propias: dict[str, int] = {}
    candidatas: list[dict] = []
    for rel, texto in actuales.items():
        if rel.endswith("_test.go"):
            continue
        limpias = texto_sin_literales_go(texto)
        for d in declaraciones_go(texto):
            if _clave(rel, d) not in introducidos or d["name"] in GO_ENTRYPOINTS:
                continue
            if d["kind"] in ("func", "method") and d["name"] in GO_STANDARD_METHODS:
                continue
            candidatas.append({**d, "file": rel})
            for ln in limpias[d["decl"]:d["fin"] + 1]:
                propias[d["name"]] = propias.get(d["name"], 0) + len(
                    re.findall(rf"\b{re.escape(d['name'])}\b", ln))
    return [d for d in candidatas if usos.get(d["name"], 0) - propias.get(d["name"], 0) <= 0]


def _borrar_tests_nuevos(cfg: Config, borrados: set[str], tests_base: set) -> list[str]:
    """Borra funciones de test NUEVAS que mencionan algun simbolo borrado (si no, go test no compila).

    Un test que ya existia en la base no se toca nunca."""
    notas: list[str] = []
    repo = cfg.repo_dir
    for rel in _archivos_go(repo, tests=True):
        path = os.path.join(repo, rel)
        texto = _leer(path)
        limpias = texto_sin_literales_go(texto)
        rangos = []
        for d in declaraciones_go(texto):
            if d["kind"] != "func" or (_paquete(rel), "func", "", d["name"]) in tests_base:
                continue
            cuerpo = "\n".join(limpias[d["decl"]:d["fin"] + 1])
            if set(re.findall(r"[A-Za-z_]\w*", cuerpo)) & borrados:
                rangos.append((d["ini"], d["fin"]))
                notas.append(f"{d['name']} ({rel})")
        if rangos:
            with open(path, "w", encoding="utf-8") as f:
                f.write(quitar_imports_sin_uso(_borrar_rangos(texto, rangos)))
    return notas


def borrar_simbolos_nuevos_sin_uso(cfg: Config, objetivos: list[dict], protegidos: set[str] | None = None) -> dict:
    """Borra, sin LLM, los simbolos objetivo y lo nuevo que solo existia para ellos.

    Pasos:
    1. Borrar las declaraciones objetivo (solo si las introdujo el PR).
    2. Borrar tests nuevos que mencionan algo borrado.
    3. Cierre: mientras alguna declaracion INTRODUCIDA por el PR (helper, tipo, campo, variable)
       quede sin ninguna aparicion fuera de su propia declaracion, borrarla tambien.
    4. Sacar imports que quedaron sin uso.
    Nunca borra nada que existiera en la base. Devuelve un resumen de lo borrado."""
    repo = cfg.repo_dir
    base = archivos_base(cfg)
    introducidos = claves_declaradas(leer_arbol_actual(cfg)) - claves_declaradas(base)
    tests_base = claves_declaradas(base, tests=True)
    nombres_objetivo = {x["name"] for x in objetivos}
    # Protegidos: simbolos que el issue pide cablear. El cierre no debe borrarlos aunque hoy no se usen.
    protegidos = set(protegidos or ())
    borrados: list[str] = []
    nombres_borrados: set[str] = set()

    def borrar_donde(condicion) -> list[str]:
        hechos = []
        for rel in _archivos_go(repo, tests=False):
            path = os.path.join(repo, rel)
            texto = _leer(path)
            rangos = []
            for d in declaraciones_go(texto):
                if _clave(rel, d) not in introducidos or not condicion(d):
                    continue
                rangos.append((d["ini"], d["fin"]))
                hechos.append((f"{d['recv']}." if d["recv"] else "") + f"{d['name']} ({rel})")
                nombres_borrados.add(d["name"])
            if rangos:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(_borrar_rangos(texto, rangos))
        return hechos

    # 1. Objetivos, por nombre: un simbolo puede ser funcion de paquete + metodo (caso #287).
    borrados += borrar_donde(lambda d: d["kind"] != "field" and d["name"] in nombres_objetivo
                             and d["name"] not in GO_ENTRYPOINTS)
    # 2. Tests nuevos que dependen de lo borrado.
    tests_borrados = _borrar_tests_nuevos(cfg, set(nombres_borrados), tests_base)
    # 3. Cierre de dependencias entre declaraciones nuevas.
    for _ in range(20):
        muertos = {d["name"] for d in _declaraciones_nuevas_muertas(leer_arbol_actual(cfg), introducidos)}
        muertos -= protegidos
        if not muertos:
            break
        hechos = borrar_donde(lambda d: d["name"] in muertos)
        if not hechos:
            break
        borrados += hechos
        tests_borrados += _borrar_tests_nuevos(cfg, set(nombres_borrados), tests_base)
    # 4. Imports sin uso y grupos var/const/type vacios.
    for rel in _archivos_go(repo):
        path = os.path.join(repo, rel)
        texto = _leer(path)
        nuevo = quitar_imports_sin_uso(texto)
        nuevo = re.sub(r"\n(?:var|const|type) \(\n\)\n", "\n", nuevo)
        if nuevo != texto:
            with open(path, "w", encoding="utf-8") as f:
                f.write(nuevo)
    if borrados:
        log(cfg, f"limpieza: borre {len(borrados)} declaracion(es) nueva(s) sin uso: {', '.join(borrados[:10])}"
                 + (f"; tests nuevos borrados: {', '.join(tests_borrados[:6])}" if tests_borrados else ""))
    else:
        log(cfg, "limpieza: no pude borrar de forma automatica los simbolos sin uso")
    return {"declaraciones": borrados, "tests": tests_borrados}


# ---------------------------------------------------------------- Controles posteriores

CALL_RE = re.compile(r"\b([A-Za-z_]\w*)\s*\(")


def _llamadas_de_funciones_base(archivos: dict[str, str], base_funcs: set) -> dict[tuple, set[str]]:
    """Para cada funcion que ya existia en la base: conjunto de nombres que llama."""
    out: dict[tuple, set[str]] = {}
    for rel, texto in archivos.items():
        if rel.endswith("_test.go"):
            continue
        limpias = texto_sin_literales_go(texto)
        for d in declaraciones_go(texto):
            if d["kind"] not in ("func", "method"):
                continue
            clave = _clave(rel, d)
            if clave not in base_funcs:
                continue
            cuerpo = "\n".join(limpias[d["decl"]:d["fin"] + 1])
            out.setdefault(clave, set()).update(CALL_RE.findall(cuerpo))
    return out


def llamadas_previas_perdidas(antes: dict[str, str], despues: dict[str, str], base: dict[str, str]) -> list[str]:
    """Llamadas que una funcion preexistente hacia ANTES de la limpieza y ya no hace DESPUES.

    Por que: en #287 el cableado reemplazo el filtro que funcionaba (featureflags.Enabled) por
    TracksForScene. Si una funcion que ya existia deja de llamar a algo que llamaba, sospechamos
    que se reemplazo un camino que andaba y deshacemos el paso."""
    base_funcs = claves_declaradas(base)
    a = _llamadas_de_funciones_base(antes, base_funcs)
    d = _llamadas_de_funciones_base(despues, base_funcs)
    perdidas = []
    for clave, llamadas in a.items():
        if clave not in d:
            continue  # la funcion entera ya no esta: lo mira declaraciones_base_borradas
        for nombre in sorted(llamadas - d[clave]):
            perdidas.append(f"{clave[2] + '.' if clave[2] else ''}{clave[3]} ya no llama a {nombre}")
    return perdidas


def declaraciones_base_borradas(antes: dict[str, str], despues: dict[str, str], base: dict[str, str]) -> list[str]:
    """Declaraciones que estaban en la base, seguian en el PR antes del paso y desaparecieron despues.

    Comparamos contra el estado previo al paso (no contra la base sola) porque el propio issue
    puede haber pedido borrar algo viejo antes; eso no es culpa de la limpieza."""
    en_base = claves_declaradas(base)
    faltan = (claves_declaradas(antes) & en_base) - claves_declaradas(despues)
    return sorted((k[2] + "." if k[2] else "") + k[3] for k in faltan)


# ---------------------------------------------------------------- Borrar o cablear

PEDIR_BORRADO = re.compile(
    r"\b(borra\w*|elimina\w*|quita\w*|saca\w*|remov\w*|remove\w*|delete\w*|drop\w*|muert\w*|dead)\b", re.I)
PEDIR_USO = re.compile(
    r"\b(usa\w*|usar|use|using|used|llama\w*|llamar|call\w*|cablea\w*|cablear|wiring|wired|wire|"
    r"conecta\w*|conectar|connect\w*|invoca\w*|invocar)\b", re.I)
NEGACION = re.compile(r"\b(no|not|don't|nunca|sin|without|instead of)\b|\ben vez de\b", re.I)


def _fragmentos(texto: str) -> list[str]:
    return [f for f in re.split(r"[\n.;]+", texto or "") if f.strip()]


def separar_por_intencion(sueltos: list[dict], issue: dict, decisions: list[str] | None) -> tuple[list[dict], list[dict]]:
    """Divide los simbolos sin uso en (a_borrar, a_cablear).

    Regla: por defecto se BORRA. Solo se pide cablear si el issue (titulo, cuerpo o comentarios)
    o una decision --decision nombra el simbolo y, en ese mismo fragmento, pide usarlo/llamarlo/
    cablearlo, sin pedir borrarlo y sin negacion ("no usar X"). Asi, una decision como
    "Borrar ... TracksForScene" cuenta como borrado aunque nombre el simbolo."""
    textos = [issue.get("title") or "", issue.get("body") or ""]
    textos += [(c.get("body") or "") for c in (issue.get("comments") or [])]
    textos += list(decisions or [])
    fragmentos = [f for t in textos for f in _fragmentos(t)]
    a_borrar: list[dict] = []
    a_cablear: list[dict] = []
    for s in sueltos:
        nombre = re.escape(s["name"])
        pide_uso = False
        for f in fragmentos:
            if not re.search(rf"\b{nombre}\b", f):
                continue
            if PEDIR_BORRADO.search(f) or NEGACION.search(f):
                continue
            if PEDIR_USO.search(f):
                pide_uso = True
        (a_cablear if pide_uso else a_borrar).append(s)
    return a_borrar, a_cablear


# ---------------------------------------------------------------- Deshacer un paso que salio mal


def guardar_punto(cfg: Config) -> str:
    """Anota el commit actual para poder volver a este estado si la limpieza sale mal."""
    return git(cfg, "rev-parse", "HEAD", check=False).stdout.strip()


def volver_al_punto(cfg: Config, punto: str) -> None:
    """Deja los archivos como estaban en el punto guardado, SIN mover la rama ni reescribir commits.

    Por que no usar reset: los commits WIP ya se pushearon, y el agente nunca hace push forzado.
    Si hay que deshacer algo ya commiteado, se restaura el contenido y se hace un commit nuevo."""
    if not punto:
        return
    # read-tree --reset -u deja indice y arbol igual que el punto, y borra archivos agregados despues.
    git(cfg, "read-tree", "--reset", "-u", punto, check=False)
    git(cfg, "clean", "-fdq", "-e", ".aider*", check=False)
    log(cfg, f"limpieza: volvi los archivos al estado anterior ({punto[:8]})")
